#!/usr/bin/env python3
"""云端按题匹配 / 解法库 / 题目课件上传鉴权 回归测试。

覆盖：
1. 本地确定性匹配：数学幂次归一化、同科优势放行、拒绝纯计算/无关文本；
2. 卡片存储：同步快照聚合文件读取（避免逐卡扫描）；
3. Worker HTTP：
   - /v1/cards/match 使用云端内存覆盖卡（AI 生成/管理覆盖也能命中）；
   - /v1/solutions/lookup 与 /v1/solutions/template-lookup 返回可被客户端校验的解法；
   - 严格模式下 CLOUDFACTORY_ALLOW_UPLOAD_TOKEN=1 仅放行题目课件贡献（上传令牌），
     /v1/jobs 仍只认管理员令牌；allow=0 时上传令牌仍被拒绝。

运行：src-tauri/runtime/python/python.exe scripts/test_cloud_solutions_and_matching.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
for p in (ROOT / "scripts", ROOT / "vendor" / "DeepTutor"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from deeptutor.services.knowledge_cards import match, store  # noqa: E402


def test_matcher_rules() -> None:
    cards = [
        {
            "id": "c-linear",
            "subject": "math",
            "chapter": "一元一次方程",
            "title": "方程的解与解方程：辨概念·会移项·必检验",
            "definition": "移项、合并同类项、系数化为1",
            "key_points": ["移项要变号"],
        },
        {
            "id": "c-quad",
            "subject": "math",
            "chapter": "一元二次方程",
            "title": "解一元二次方程：降次思想与求根公式的选用",
            "definition": "二次方程先化一般形式，因式分解或求根公式",
            "key_points": ["降次", "求根公式"],
        },
        {
            "id": "c-physics-1",
            "subject": "physics",
            "chapter": "光现象",
            "title": "光的折射：抓法线定角，记介质判偏折",
            "definition": "光从一种介质斜射入另一种介质时发生折射",
            "key_points": ["入射角", "折射角"],
        },
        {
            "id": "c-physics-2",
            "subject": "physics",
            "chapter": "光",
            "title": "光的折射：先画法线再比较两角",
            "definition": "折射规律",
            "key_points": ["法线"],
        },
    ]
    hits = match.match_question("解方程：x^2-5x+6=0，求两根", cards=cards, top_k=1)
    assert hits and hits[0][0]["id"] == "c-quad", hits
    hits = match.match_question(
        "如图，一束光从空气斜射入水中，折射角与入射角的关系", cards=cards, top_k=1
    )
    assert hits and hits[0][0]["id"] == "c-physics-1", hits
    assert match.match_question("计算 -7+3-(-5)", cards=cards) == []
    assert match.match_question("今天天气真不错啊朋友们", cards=cards) == []
    assert match.match_question("好的", cards=cards) == []


def test_store_reads_aggregate_cards() -> None:
    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw) / "knowledge-synced" / "knowledge" / "cards"
        root.mkdir(parents=True)
        (root.parent / "snapshot.json").write_text(
            json.dumps({"snapshot_id": "ks_test"}), encoding="utf-8"
        )
        (root / "math.json").write_text(
            json.dumps([{"id": "agg-1", "title": "聚合卡", "subject": "math"}]),
            encoding="utf-8",
        )
        (root / "index.json").write_text("{}", encoding="utf-8")
        cards = store.list_cards(home=raw)
        assert [c["id"] for c in cards] == ["agg-1"], [c.get("id") for c in cards]
        by_id = store.cards_by_id(home=raw)
        assert by_id is store.cards_by_id(home=raw)


def _make_worker(td: Path, **overrides):
    old_home, old_key = os.environ.get("DEEPTUTOR_HOME"), os.environ.get("TCB_API_KEY")
    os.environ["DEEPTUTOR_HOME"] = str(td)
    os.environ["TCB_API_KEY"] = ""
    import cloud_factory_worker as w

    args = SimpleNamespace(ids="", timeout=5, skip_upload=True, force=False)
    cfg = w.Config(args)
    cfg.admin_token = overrides.get("admin_token", "admin-secret")
    cfg.content_api_token = ""
    cfg.upload_token = overrides.get("upload_token", "upload-secret")
    cfg.strict_auth = True
    cfg.allow_upload_token = overrides.get("allow_upload_token", False)
    cfg.rate_limit_rpm = 1000
    cfg.mcp_require_auth = True
    cfg.mcp_enabled = True
    worker = w.Worker(cfg)
    return w, worker, old_home, old_key


def _restore_env(old_home, old_key) -> None:
    if old_home is None:
        os.environ.pop("DEEPTUTOR_HOME", None)
    else:
        os.environ["DEEPTUTOR_HOME"] = old_home
    if old_key is None:
        os.environ.pop("TCB_API_KEY", None)
    else:
        os.environ["TCB_API_KEY"] = old_key


class _Server:
    def __init__(self, worker) -> None:
        import cloud_factory_worker as w

        w.ACTIVE_WORKER = worker
        self.httpd = w.ThreadingHTTPServer(("127.0.0.1", 0), w._HealthHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def request(self, method: str, path: str, body=None, headers=None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            method=method,
            headers={"Content-Type": "application/json", **(headers or {})},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                return exc.code, json.loads(raw.decode("utf-8"))
            except Exception:
                return exc.code, {"raw": raw[:200].decode("utf-8", "replace")}

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def test_worker_solutions_match_and_upload_auth() -> None:
    from urllib.parse import quote

    card = {
        "id": "zz-test-solution-card",
        "subject": "math",
        "grade": "七年级上",
        "chapter": "测试章节",
        "title": "测试方程归类：特殊移项法",
        "definition": "解方程时先移项再合并同类项，最后系数化为1。",
        "key_points": ["移项变号", "系数化为1"],
        "example_problems": [
            {
                "question": "解方程：9x + 2 = 20",
                "answer": "x = 2",
                "steps": ["9x = 18", "x = 2"],
                "check": "9×2+2=20",
            }
        ],
    }
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
        td = Path(raw)
        w, worker, old_home, old_key = _make_worker(td, allow_upload_token=True)
        srv = _Server(worker)
        try:
            # 模拟云端管理覆盖/AI 生成的新卡（不在镜像基线文件里）
            worker.admin.setdefault("kps", {})["zz-test-solution-card"] = {
                "id": "zz-test-solution-card",
                "subject": "math",
                "title": card["title"],
                "chapter": card["chapter"],
            }
            worker.admin.setdefault("cards", {})["zz-test-solution-card"] = {
                "card": card,
                "review_status": "approved",
                "review_source": "ai",
                "card_version": w.card_version_for_data(card),
            }
            worker.reload_knowledge()
            worker.build_solution_index_now()
            worker.ready = True

            q_match = "特殊移项法：解方程 9x + 2 = 20"
            code, data = srv.request(
                "GET", "/v1/cards/match?" + "q=" + quote(q_match) + "&top_k=1"
            )
            assert code == 200, (code, data)
            matches = data.get("matches") or []
            got_ids = [(m.get("score"), (m.get("card") or {}).get("id")) for m in matches]
            assert got_ids and got_ids[0][1] == "zz-test-solution-card", got_ids
            # Public match responses must not leak answer/example fields.
            matched_card = matches[0].get("card") or {}
            assert "example_problems" not in matched_card and "answer" not in matched_card, matched_card.keys()
            assert matched_card.get("title") == card["title"]

            q = "解方程：9x + 2 = 20"

            code, data = srv.request("POST", "/v1/solutions/lookup", {"question_text": q})
            assert code == 200 and data.get("hit") is True, (code, data)
            solution = data["solution"]
            from deeptutor.services.solution_bank import validate_remote_solution

            ok, reason = validate_remote_solution(q, solution)
            assert ok, reason

            # 同结构题型（换数字）模板查询
            code, data = srv.request(
                "POST", "/v1/solutions/template-lookup", {"question_text": "解方程：4x + 5 = 17"}
            )
            assert code == 200 and data.get("hit") is True, (code, data)
            assert data.get("template_key") == "解方程:#x+#=#", data
            from deeptutor.services.solution_templates import build_template_card

            tmpl = data["templates"][0]
            built = build_template_card("解方程：4x + 5 = 17", tmpl)
            assert built and built["answer"].replace(" ", "") == "x=3", built
            ok, reason = validate_remote_solution("解方程：4x + 5 = 17", built)
            assert ok, reason

            # 严格模式 + ALLOW_UPLOAD_TOKEN=1：题目课件贡献可用上传令牌（空 body 通过鉴权后 400）
            code, _ = srv.request(
                "POST",
                "/v1/problem-lessons/contribute",
                body={},
                headers={"X-Upload-Token": "upload-secret"},
            )
            assert code == 400, code
            # /v1/jobs 与后台仍只认管理员令牌
            code, _ = srv.request(
                "POST",
                "/v1/jobs",
                body={"kind": "x"},
                headers={"X-Upload-Token": "upload-secret"},
            )
            assert code == 401, code
            code, _ = srv.request(
                "GET", "/admin/api/overview", headers={"X-Upload-Token": "upload-secret"}
            )
            assert code == 401, code
            # 错误上传令牌仍拒绝
            code, _ = srv.request(
                "POST",
                "/v1/problem-lessons/contribute",
                body={},
                headers={"X-Upload-Token": "wrong"},
            )
            assert code == 401, code
        finally:
            srv.close()
            worker.job_queue.close()
            _restore_env(old_home, old_key)

    # allow_upload_token=0 时严格模式拒绝上传令牌
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
        td = Path(raw)
        w, worker, old_home, old_key = _make_worker(td, allow_upload_token=False)
        srv = _Server(worker)
        try:
            worker.ready = True
            code, _ = srv.request(
                "POST",
                "/v1/problem-lessons/contribute",
                body={},
                headers={"X-Upload-Token": "upload-secret"},
            )
            assert code == 401, code
        finally:
            srv.close()
            worker.job_queue.close()
            _restore_env(old_home, old_key)


def main() -> int:
    checks = [
        ("匹配规则", test_matcher_rules),
        ("聚合卡读取", test_store_reads_aggregate_cards),
        ("云端解法/匹配/上传鉴权", test_worker_solutions_match_and_upload_auth),
    ]
    for name, fn in checks:
        try:
            fn()
            print(f"PASS {name}")
        except AssertionError as exc:
            print(f"FAIL {name}: {exc}")
            return 1
    print(f"{len(checks)}/{len(checks)} passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
