#!/usr/bin/env python3
"""LinKey 自研 problem_lesson_bank（scripts 版）安全关键函数的单元测试。

与 vendor 版（deeptutor.services.problem_lesson_bank）不同，scripts 版是
LinKey 服务端实际运行的校验实现，含外部脚本拦截、meta 白名单、发布门禁等
安全逻辑，此前无任何自动化测试覆盖。本文件补齐这些纯函数的测试。

运行（用任意带 stdlib 的 Python 即可，纯函数无第三方依赖）：
    python scripts/test_problem_lesson_bank_security.py
"""

from __future__ import annotations

import base64
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import problem_lesson_bank as p  # noqa: E402


def _html_with_script(script_tag: str) -> str:
    return (
        "<!doctype html><html><head><meta charset='utf-8'></head>"
        f"<body><div id='player'></div>{script_tag}</body></html>"
    )


def _b64(s: str) -> str:
    return base64.b64encode(s.encode("utf-8")).decode("ascii")


GOOD_HTML = _html_with_script("<script>console.log('ok')</script>")


class TestValidateLessonHtml(unittest.TestCase):
    def test_accepts_valid_self_contained_page(self):
        p.validate_lesson_html(GOOD_HTML)  # 不应抛异常

    def test_rejects_external_script_src(self):
        for tag in [
            '<script src="https://evil.example/x.js"></script>',
            "<script src='//evil.example/x.js'></script>",
            '<script type="module" src="http://evil/x.js"></script>',
        ]:
            with self.assertRaises(p.ProblemLessonError):
                p.validate_lesson_html(_html_with_script(tag))

    def test_rejects_dynamic_import_of_remote(self):
        html = _html_with_script("<script>import('https://evil/x.js')</script>")
        with self.assertRaises(p.ProblemLessonError):
            p.validate_lesson_html(html)

    def test_rejects_oversized(self):
        html = GOOD_HTML + "x" * (p.MAX_LESSON_HTML_BYTES + 10)
        with self.assertRaises(p.ProblemLessonError) as cm:
            p.validate_lesson_html(html)
        self.assertEqual(cm.exception.status, 413)

    def test_rejects_tiny_or_non_html(self):
        with self.assertRaises(p.ProblemLessonError):
            p.validate_lesson_html("not html at all")
        with self.assertRaises(p.ProblemLessonError):
            p.validate_lesson_html("x" * 100)  # 无 <html>/<!doctype>

    def test_rejects_missing_player_mount(self):
        html = "<!doctype html><html><body>no player</body></html>"
        with self.assertRaises(p.ProblemLessonError):
            p.validate_lesson_html(html)

    def test_rejects_non_str(self):
        with self.assertRaises(p.ProblemLessonError):
            p.validate_lesson_html(None)  # type: ignore


class TestSanitizeMeta(unittest.TestCase):
    def test_keeps_only_whitelisted_fields_with_bounded_size(self):
        meta = p.sanitize_meta({
            "title": "t" * 500,          # 超长，应截到 160
            "question": "q" * 5000,      # 截到 3000
            "evil_field": "<script>",     # 白名单外，应丢弃
            "subject": "math",
            "duration_s": "abc",          # 非法整数 → 0
            "scene_count": 3,
        })
        self.assertEqual(len(meta["title"]), 160)
        self.assertEqual(len(meta["question"]), 3000)
        self.assertNotIn("evil_field", meta)
        self.assertEqual(meta["duration_s"], 0)
        self.assertEqual(meta["scene_count"], 3)

    def test_non_dict_returns_empty(self):
        self.assertEqual(p.sanitize_meta(None), {})
        self.assertEqual(p.sanitize_meta("not a dict"), {})

    def test_bounded_lists(self):
        meta = p.sanitize_meta({
            "kp_ids": ["a" * 200, "b", "c"] * 5,  # 15 项，截到 8；单项截到 80
            "purposes": ["p1", "p2", "p3", "p4", "p5", "p6", "p7"],
        })
        self.assertEqual(len(meta["kp_ids"]), 8)
        self.assertEqual(len(meta["kp_ids"][0]), 80)
        self.assertEqual(len(meta["purposes"]), 6)

    def test_chapters_bounded_and_typed(self):
        meta = p.sanitize_meta({
            "chapters": [
                {"title": "t", "start_s": "10", "frame": "5"},
                "not-a-dict",
                {"title": "x" * 100},
            ]
        })
        self.assertEqual(len(meta["chapters"]), 2)
        self.assertEqual(meta["chapters"][0]["start_s"], 10)
        self.assertEqual(len(meta["chapters"][1]["title"]), 32)


class TestParseProblemContribution(unittest.TestCase):
    def _payload(self, html=GOOD_HTML, **meta_overrides):
        meta = {
            "title": "一元一次方程讲解",
            "question": "解方程：3x + 7 = 32 - 2x，求 x 的值。",
            "subject": "math",
            "duration_s": 90,
            "scene_count": 2,
        }
        meta.update(meta_overrides)
        return {"meta": meta, "lesson_html": _b64(html)}

    def test_valid_payload_derives_canonical_fields(self):
        out = p.parse_problem_contribution(self._payload())
        self.assertTrue(out["lesson_id"].startswith("problem:"))
        self.assertTrue(out["lesson_key"].startswith("sha256:"))
        self.assertEqual(out["question_hash"], p.canonical_question_hash(out["question"]))
        # html_sha256 与 lesson_key 都来自同一份 html 字节的 sha256，长度校验即可
        self.assertEqual(len(out["html_sha256"]), 64)
        self.assertEqual(len(out["meta_sha256"]), 64)

    def test_hash_mismatch_is_rejected(self):
        payload = self._payload()
        payload["question_hash"] = "0" * 32
        with self.assertRaises(p.ProblemLessonError) as cm:
            p.parse_problem_contribution(payload)
        self.assertEqual(cm.exception.status, 409)

    def test_invalid_base64_rejected(self):
        payload = self._payload()
        payload["lesson_html"] = "!!!not-base64!!!"
        with self.assertRaises(p.ProblemLessonError):
            p.parse_problem_contribution(payload)

    def test_question_too_short_rejected(self):
        payload = self._payload()
        payload["meta"]["question"] = "ab"
        with self.assertRaises(p.ProblemLessonError):
            p.parse_problem_contribution(payload)

    def test_invalid_figure_hash_format_rejected(self):
        payload = self._payload(figure_hash="../../etc/passwd")
        with self.assertRaises(p.ProblemLessonError):
            p.parse_problem_contribution(payload)

    def test_external_script_in_upload_rejected(self):
        html = _html_with_script('<script src="https://evil/x.js"></script>')
        with self.assertRaises(p.ProblemLessonError):
            p.parse_problem_contribution(self._payload(html=html))


class TestReviewGateAndUpdate(unittest.TestCase):
    def _entry(self, **overrides):
        e = {
            "content_type": "problem",
            "question": "解方程：3x + 7 = 32 - 2x，求 x 的值。",
            "question_hash": p.canonical_question_hash("解方程：3x + 7 = 32 - 2x，求 x 的值。"),
            "title": "一元一次方程",
            "duration_s": 90,
            "scene_count": 2,
            "assets": [{"path": "lesson.html"}, {"path": "meta.json"}],
        }
        e["lesson_id"] = f"problem:{e['question_hash']}"
        e.update(overrides)
        return e

    def test_valid_entry_passes_gate(self):
        ok, reason = p.review_gate(self._entry())
        self.assertTrue(ok, reason)

    def test_hash_mismatch_fails_gate(self):
        ok, _ = p.review_gate(self._entry(question_hash="0" * 32))
        self.assertFalse(ok)

    def test_missing_assets_fails_gate(self):
        ok, _ = p.review_gate(self._entry(assets=[]))
        self.assertFalse(ok)

    def test_review_update_approve_publishes(self):
        e = self._entry()
        p.review_update(e, "approve")
        self.assertTrue(e["published"])
        self.assertEqual(e["review_status"], "approved")

    def test_review_update_reject_and_revoke_unpublish(self):
        for action in ("reject", "revoke"):
            e = self._entry()
            p.review_update(e, action)
            self.assertFalse(e["published"])

    def test_review_update_bad_action_rejected(self):
        with self.assertRaises(p.ProblemLessonError):
            p.review_update(self._entry(), "delete")


class TestStorageKeyDir(unittest.TestCase):
    def test_sanitizes_key_to_safe_path_component(self):
        # 只允许字母数字下划线连字符，防路径穿越
        self.assertEqual(p.storage_key_dir("sha256:abc123"), "abc123")
        self.assertEqual(p.storage_key_dir("sha256:../../etc"), "etc")
        # `/` 和 `:` 被替换成 `_`，`\` 等其余字符被正则剔除
        self.assertEqual(p.storage_key_dir("sha256:a/b\\c:d"), "abc_d")
        self.assertEqual(p.storage_key_dir(""), "lesson")


if __name__ == "__main__":
    unittest.main(verbosity=2)
