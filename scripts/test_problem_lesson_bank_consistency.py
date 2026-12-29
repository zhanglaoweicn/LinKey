#!/usr/bin/env python3
"""problem_lesson_bank 双实现一致性（防漂移）测试。

仓库里存在两份 problem_lesson_bank：
* ``scripts/problem_lesson_bank.py`` —— 服务端唯一事实源
  （serve_cloud_lessons.py / cloud_factory_worker.py 共用：上传校验、meta 白名单、发布门禁）
* ``vendor/DeepTutor/deeptutor/services/problem_lesson_bank.py`` —— 客户端 SDK
  （capability.py / homework.py 用：贡献前准备 payload、复核云端返回）

二者职责不同不能合并为单文件，但共享的规则（题干 digest、template_key、
HTML 大小上限、meta 字段集合）一旦漂移，会出现「客户端算出的 hash 服务端
不认」「客户端写入的字段被服务端白名单静默丢弃」这类线上事故。

本测试把两版的共享规则锁死：任何一侧改动导致不一致时立刻失败。

运行：src-tauri/runtime/python/python.exe scripts/test_problem_lesson_bank_consistency.py
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

_spec = importlib.util.spec_from_file_location(
    "problem_lesson_bank_server", ROOT / "scripts" / "problem_lesson_bank.py"
)
server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(server)

from deeptutor.services import problem_lesson_bank as client  # noqa: E402


class TestSharedConstants(unittest.TestCase):
    """两版共享常量必须一致——客户端按上限准备 payload，服务端按上限验收。"""

    def test_max_question_chars_equal(self):
        self.assertEqual(server.MAX_QUESTION_CHARS, client.MAX_QUESTION_CHARS)

    def test_max_lesson_html_bytes_equal(self):
        self.assertEqual(server.MAX_LESSON_HTML_BYTES, client.MAX_LESSON_HTML_BYTES)


class TestQuestionDigestEquivalence(unittest.TestCase):
    """同一题干，客户端与服务端必须算出同一个 digest / template_key。

    否则客户端贡献时带的 question_hash 会被服务端重算判为 409，
    或客户端复核云端返回时 hash-mismatch 拒播。"""

    QUESTIONS = [
        "解方程：3x + 7 = 32 - 2x，求 x 的值。",
        "如图，求阴影部分的面积。",
        "  带  多余\t空白\n的题目  ",
        "阅读下面的材料，回答问题。（1）" + "很长的题干" * 500,  # 超 3000 字截断路径
        "The quick brown fox jumps over 42 lazy dogs.",
        "1+1=?",
    ]

    def test_digest_equivalent(self):
        for q in self.QUESTIONS:
            with self.subTest(question=q[:30]):
                self.assertEqual(
                    server.canonical_question_hash(q),
                    client.question_digest(q),
                )

    def test_template_key_equivalent(self):
        for q in self.QUESTIONS:
            with self.subTest(question=q[:30]):
                self.assertEqual(
                    server.question_template_key(q),
                    client.template_key(q),
                )

    def test_empty_question_both_empty(self):
        self.assertEqual(server.canonical_question_hash(""), client.question_digest(""))
        self.assertEqual(server.question_template_key("   "), client.template_key("   "))


class TestMetaFieldCompatibility(unittest.TestCase):
    """客户端 prepare_problem_contribution 写入 enriched_meta 的字段，
    必须全部被服务端 sanitize_meta 白名单保留（不允许静默丢弃）。"""

    def test_client_written_fields_survive_server_whitelist(self):
        # 客户端会强制写入/覆盖的字段（prepare_problem_contribution）
        client_meta = {
            "question": "解方程：x+1=2",
            "content_type": "problem",
            "question_hash": "a" * 32,
            "template_key": "t" * 32,
            "figure_hash": "fig-123",
            # 常见透传字段
            "title": "一元一次方程",
            "subject": "math",
            "grade": "七年级",
            "summary": "移项合并",
            "duration_s": 90,
            "language": "zh",
            "kp_ids": ["math-009"],
            "primary_kp": "math-009",
            "scene_count": 2,
        }
        out = server.sanitize_meta(client_meta)
        for key in client_meta:
            with self.subTest(field=key):
                self.assertIn(key, out, f"客户端字段 {key} 被服务端白名单丢弃")
        # 值未被篡改（字符串字段）
        self.assertEqual(out["question_hash"], "a" * 32)
        self.assertEqual(out["figure_hash"], "fig-123")
        self.assertEqual(out["content_type"], "problem")

    def test_html_size_boundary_accepted_both_sides(self):
        # 边界：恰好等于上限的 HTML，客户端会贡献，服务端也应接受大小校验
        # （此处只验证常量语义一致，具体 HTML 规则见 security 测试）
        self.assertEqual(
            server.MAX_LESSON_HTML_BYTES, client.MAX_LESSON_HTML_BYTES
        )


class TestExternalScriptRuleAlignment(unittest.TestCase):
    """服务端拒绝外部脚本；客户端贡献的 HTML 若含外部脚本必然 400。
    锁定「服务端规则不会松到放进外部脚本」这一安全不变量。"""

    def test_external_script_rejected_by_server(self):
        html = (
            '<!doctype html><html><body><div id="player"></div>'
            '<script src="https://evil.test/x.js"></script></body></html>'
        )
        with self.assertRaises(server.ProblemLessonError):
            server.validate_lesson_html(html)

    def test_external_script_rejected_case_insensitive(self):
        html = (
            '<!doctype html><html><body><div id="player"></div>'
            '<SCRIPT SRC="https://evil.test/x.js"></SCRIPT></body></html>'
        )
        with self.assertRaises(server.ProblemLessonError):
            server.validate_lesson_html(html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
