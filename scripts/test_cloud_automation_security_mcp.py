#!/usr/bin/env python3
"""全自动生成 / 教材证据 / 云端安全 / MCP 数据基础 回归测试。

运行：src-tauri/runtime/python/python.exe scripts/test_cloud_automation_security_mcp.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS = str(Path(__file__).resolve().parent)
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)


def _make_worker(td: Path, **overrides):
    old_home, old_key = os.environ.get("DEEPTUTOR_HOME"), os.environ.get("TCB_API_KEY")
    os.environ["DEEPTUTOR_HOME"] = str(td)
    os.environ["TCB_API_KEY"] = ""
    import cloud_factory_worker as w

    args = SimpleNamespace(ids="", timeout=5, skip_upload=True, force=False)
    cfg = w.Config(args)
    cfg.admin_token = overrides.get("admin_token", "admin-secret")
    cfg.content_api_token = overrides.get("content_api_token", "")
    cfg.upload_token = overrides.get("upload_token", "")
    cfg.strict_auth = overrides.get("strict_auth", True)
    cfg.auto_generate_all = overrides.get("auto_generate_all", True)
    cfg.card_queue_batch = overrides.get("card_queue_batch", 3)
    cfg.card_max_attempts = overrides.get("card_max_attempts", 3)
    cfg.mcp_require_auth = overrides.get("mcp_require_auth", True)
    cfg.mcp_enabled = overrides.get("mcp_enabled", True)
    cfg.rate_limit_rpm = 1000
    worker = w.Worker(cfg)
    worker.ready = True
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


def test_auto_pipeline_all_kps_batch_and_retry() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
        td = Path(raw)
        w, worker, old_home, old_key = _make_worker(td)
        try:
            # 全量自动生成：导入点位 auto_generate=false 也允许自动生成
            imported = next(
                (kp for kp in worker.kps_by_id.values() if kp.get("auto_generate") is False),
                None,
            )
            assert imported is not None, "expected imported kp with auto_generate=false"
            assert worker._kp_auto_generate(str(imported["id"])) is True
            # 自动补投递：无需任何点击，按 batch 上限自动入队且跳过已在队列中的点位
            # Simulate an empty catalog in memory even when every card ships locally.
            worker.cards_by_id = {}
            worker._auto_queue_missing_cards()
            jobs_first = {
                cid: job for cid, job in (worker.admin.get("card_jobs") or {}).items()
                if job.get("status") == "queued"
            }
            assert len(jobs_first) == 3, f"expected 3 queued, got {len(jobs_first)}"
            assert worker.card_job_queue.qsize() == 3
            # 下一轮继续自动补投递下一批不同点位
            worker._auto_queue_missing_cards()
            assert worker.card_job_queue.qsize() == 6
            drained = []
            while not worker.card_job_queue.empty():
                drained.append(worker.card_job_queue.get_nowait())
            worker._auto_queue_missing_cards()
            assert worker.card_job_queue.qsize() == 3
            next_ids = []
            while not worker.card_job_queue.empty():
                next_ids.append(worker.card_job_queue.get_nowait())
            assert not set(drained) & set(next_ids)
            # 失败重试信息记录 + attempts 上限
            cid = drained[0]
            worker._mark_card_job(cid, status="failed", error="审核未通过", attempts=1, next_retry_at=0)
            job = worker._card_job(cid)
            assert job["attempts"] == 1 and job["status"] == "failed"
            worker._mark_card_job(cid, status="failed", error="x", attempts=3, next_retry_at=0)
            # 超过上限的点位不再被自动补投递
            worker.admin["card_jobs"] = {cid: worker._card_job(cid)}
            worker._auto_queue_missing_cards()
            assert cid not in [worker.card_job_queue.get_nowait()] if not worker.card_job_queue.empty() else True
        finally:
            worker.job_queue.close()
            _restore_env(old_home, old_key)


def test_textbook_evidence_and_prompt_injection() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
        td = Path(raw)
        w, worker, old_home, old_key = _make_worker(td)
        try:
            kp = worker.kps_by_id.get("biology-001")
            assert isinstance(kp, dict)
            refs = worker.textbook_refs_for(kp)
            assert refs, "expected textbook evidence for biology-001"
            assert refs[0].get("section_id") and refs[0].get("book_title")
            assert refs[0].get("quote")
            block, refs2 = worker._textbook_prompt_block(kp)
            assert "教材依据" in block and refs2
            # 微课 prompt 读取 card.meta.textbook_refs
            from build_builtin_lessons import build_lesson_prompt

            card = json.loads(
                (ROOT / "knowledge" / "cards" / "biology" / "biology-001.json").read_text(
                    encoding="utf-8"
                )
            )
            card.setdefault("meta", {})["textbook_refs"] = refs
            prompt = build_lesson_prompt(card)
            assert "【教材依据】" in prompt
            assert refs[0]["book_title"] in prompt
        finally:
            worker.job_queue.close()
            _restore_env(old_home, old_key)


class _Server:
    def __init__(self, worker) -> None:
        import cloud_factory_worker as w

        w.ACTIVE_WORKER = worker
        self.httpd = w.ThreadingHTTPServer(("127.0.0.1", 0), w._HealthHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def request(
        self,
        method: str,
        path: str,
        *,
        body: dict | None = None,
        headers: dict[str, str] | None = None,
        ip: str = "10.0.0.1",
    ) -> tuple[int, dict, dict]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            method=method,
            headers={
                "Content-Type": "application/json",
                "X-Forwarded-For": ip,
                **(headers or {}),
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                try:
                    payload = json.loads(raw.decode("utf-8")) if raw else {}
                except Exception:  # noqa: BLE001
                    payload = {"raw": raw[:200].decode("utf-8", "replace")}
                return resp.status, payload, hdrs
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:  # noqa: BLE001
                payload = {"raw": raw[:200].decode("utf-8", "replace")}
            hdrs = {k.lower(): v for k, v in exc.headers.items()}
            return exc.code, payload, hdrs

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def test_security_auth_and_headers() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
        td = Path(raw)
        w, worker, old_home, old_key = _make_worker(
            td, upload_token="upload-secret", strict_auth=True,
        )
        srv = _Server(worker)
        try:
            # 未登录/错误令牌不能读管理接口
            code, payload, hdrs = srv.request("GET", "/admin/api/overview")
            assert code == 401, code
            assert hdrs.get("x-content-type-options") == "nosniff"
            assert hdrs.get("x-frame-options") == "SAMEORIGIN"
            code, _, _ = srv.request(
                "GET", "/admin/api/overview", headers={"X-Admin-Token": "wrong"}
            )
            assert code == 401
            code, payload, _ = srv.request(
                "GET", "/admin/api/overview", headers={"X-Admin-Token": "admin-secret"}
            )
            assert code == 200 and payload.get("counts", {}).get("kps") == len(worker.kps_by_id) == 5225
            # Non-ASCII admin token must yield 401, never crash the handler.
            code, _, _ = srv.request(
                "GET", "/admin/api/overview",
                headers={"X-Admin-Token": "é"},
                ip="10.11.11.11",
            )
            assert code == 401, code
            # Card/KP management mutations must pass the allowlist (reach handler -> 400/404, not 403).
            for method, path, body in (
                ("POST", "/admin/api/cards/nonexistent-card/review", {"action": "approve"}),
                ("POST", "/admin/api/kps", {"id": "bad id"}),
                ("PUT", "/admin/api/kps/nonexistent-kp", {}),
                ("PUT", "/admin/api/cards/nonexistent-card", {"card": {}}),
            ):
                code, _, _ = srv.request(
                    method, path, body=body,
                    headers={"X-Admin-Token": "admin-secret"},
                    ip="10.12.12.12",
                )
                assert code not in (401, 403), (method, path, code)
            # 严格模式下外部不可写：上传令牌也不能入队/提交
            code, _, _ = srv.request(
                "POST", "/v1/jobs",
                body={"kind": "knowledge_lesson"},
                headers={"X-Upload-Token": "upload-secret"},
            )
            assert code == 401, code
            code, _, _ = srv.request(
                "POST", "/v1/jobs",
                body={"kind": "knowledge_lesson"},
                headers={"X-Admin-Token": "admin-secret"},
            )
            assert code == 200
            code, _, _ = srv.request(
                "POST", "/v1/problem-lessons/contribute",
                body={"question_text": "x", "lesson_html": "<html></html>"},
                headers={"X-Upload-Token": "upload-secret"},
            )
            assert code == 401, code
            # 未授权访问 /status 不泄露运营数据
            code, payload, _ = srv.request("GET", "/status")
            assert code == 200 and "total_cards" not in payload and "published" not in payload
            code, payload, _ = srv.request(
                "GET", "/status", headers={"X-Admin-Token": "admin-secret"}
            )
            assert code == 200 and "total_cards" in payload
            code, payload, _ = srv.request("GET", "/healthz")
            assert code == 200 and payload.get("status") == "ok" and "done_today" not in payload
            # 登录爆破限流（使用独立 IP）
            for _ in range(10):
                code, _, _ = srv.request(
                    "GET", "/admin/api/overview",
                    headers={"X-Admin-Token": "bad"},
                    ip="10.9.9.9",
                )
                assert code == 401
            code, _, _ = srv.request(
                "GET", "/admin/api/overview",
                headers={"X-Admin-Token": "bad"},
                ip="10.9.9.9",
            )
            assert code == 429
            # 审计日志已落盘
            code, payload, _ = srv.request(
                "GET", "/admin/api/audit",
                headers={"X-Admin-Token": "admin-secret"},
            )
            assert code == 200 and payload.get("total", 0) >= 1
        finally:
            srv.close()
            worker.job_queue.close()
            _restore_env(old_home, old_key)


def test_content_token_and_mcp() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
        td = Path(raw)
        w, worker, old_home, old_key = _make_worker(
            td, content_api_token="content-key", mcp_require_auth=True,
        )
        srv = _Server(worker)
        try:
            # 配置 CONTENT_API_TOKEN 后只读内容接口也需要 Key
            code, _, _ = srv.request("GET", "/v1/lessons")
            assert code == 401, code
            code, payload, _ = srv.request(
                "GET", "/v1/lessons", headers={"X-API-Key": "content-key"}
            )
            assert code == 200 and "lessons" in payload
            # MCP 需要鉴权
            code, _, _ = srv.request(
                "POST", "/mcp", body={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
            )
            assert code == 401, code
            hdr = {"X-API-Key": "content-key"}
            code, payload, _ = srv.request(
                "POST", "/mcp", headers=hdr,
                body={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            )
            assert code == 200 and payload["result"]["serverInfo"]["name"] == "linkey-content"
            code, payload, _ = srv.request(
                "POST", "/mcp", headers=hdr,
                body={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            tools = [t["name"] for t in payload["result"]["tools"]]
            assert "search_knowledge_points" in tools and "get_textbook_section" in tools
            assert "recommend_for_question" in tools and "resolve_problem_lesson" in tools
            # WorkBuddy 复合推荐（题干 → 知识点/卡片提示+错因/教材依据）
            code, payload, _ = srv.request(
                "POST", "/mcp", headers=hdr,
                body={
                    "jsonrpc": "2.0", "id": 10, "method": "tools/call",
                    "params": {
                        "name": "recommend_for_question",
                        "arguments": {"question_text": "判断一个物体是不是生物，说明理由", "top_k": 2},
                    },
                },
            )
            assert code == 200, code
            rec = payload["result"]["structuredContent"]
            assert payload["result"]["isError"] is False
            assert rec["problem_lesson"]["hit"] is False
            assert rec["recommendations"], rec
            top = rec["recommendations"][0]
            assert top["card"].get("hints_ladder") and top["card"].get("common_mistakes")
            assert "answer" not in (top["card"].get("example_problems") or [{}])[0]
            # 教学视角卡片：默认答案锁，include_answers=true 才给例题答案
            code, payload, _ = srv.request(
                "POST", "/mcp", headers=hdr,
                body={
                    "jsonrpc": "2.0", "id": 11, "method": "tools/call",
                    "params": {"name": "get_knowledge_card", "arguments": {"id": "biology-001"}},
                },
            )
            card_locked = payload["result"]["structuredContent"]
            assert card_locked.get("hints_ladder") and card_locked.get("common_mistakes")
            assert "answer" not in (card_locked.get("example_problems") or [{}])[0]
            code, payload, _ = srv.request(
                "POST", "/mcp", headers=hdr,
                body={
                    "jsonrpc": "2.0", "id": 12, "method": "tools/call",
                    "params": {
                        "name": "get_knowledge_card",
                        "arguments": {"id": "biology-001", "include_answers": True},
                    },
                },
            )
            card_open = payload["result"]["structuredContent"]
            assert (card_open.get("example_problems") or [{}])[0].get("answer")
            # REST 内嵌 API 与 MCP 同 schema
            code, payload, _ = srv.request("POST", "/v1/assist/recommend", body={"question_text": "生物的特征"})
            assert code == 401, code
            code, payload, _ = srv.request(
                "POST", "/v1/assist/recommend", headers=hdr,
                body={"question_text": "生物的特征", "top_k": 1},
            )
            assert code == 200 and payload.get("recommendations"), payload
            code, payload, _ = srv.request(
                "POST", "/mcp", headers=hdr,
                body={
                    "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "get_knowledge_point", "arguments": {"id": "biology-001"}},
                },
            )
            assert code == 200 and payload["result"]["isError"] is False
            data = payload["result"]["structuredContent"]
            assert data["point"]["id"] == "biology-001" and data["textbook_refs"]
            code, payload, _ = srv.request(
                "POST", "/mcp", headers=hdr,
                body={
                    "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                    "params": {
                        "name": "search_knowledge_points",
                        "arguments": {"query": "生物的特征", "limit": 5},
                    },
                },
            )
            assert code == 200 and payload["result"]["isError"] is False
            items = payload["result"]["structuredContent"]["items"]
            assert any(item.get("id") == "biology-001" for item in items)
            # 教材小节工具：用 mappings.json 中第一节真实映射
            mappings = json.loads(
                (ROOT / "knowledge" / "textbook" / "mappings.json").read_text(encoding="utf-8")
            )
            first = mappings["items"][0]
            code, payload, _ = srv.request(
                "POST", "/mcp", headers=hdr,
                body={
                    "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                    "params": {
                        "name": "get_textbook_section",
                        "arguments": {"section_id": first["section_id"]},
                    },
                },
            )
            assert code == 200 and payload["result"]["isError"] is False
            sec_data = payload["result"]["structuredContent"]
            assert sec_data["section"]["section_id"] == first["section_id"]
            assert sec_data["related_knowledge_points"]
            # 统计工具
            code, payload, _ = srv.request(
                "POST", "/mcp", headers=hdr,
                body={
                    "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                    "params": {"name": "get_content_stats", "arguments": {}},
                },
            )
            stats = payload["result"]["structuredContent"]
            assert stats["knowledge_points"] == len(worker.kps_by_id) == 5225
            assert stats["textbooks"]["sections"] > 0
        finally:
            srv.close()
            worker.job_queue.close()
            _restore_env(old_home, old_key)


def test_snapshot_prune_keeps_active_and_recent() -> None:
    import kg_snapshot_store

    with tempfile.TemporaryDirectory() as raw:
        store = Path(raw) / "snapshot-store"
        ids = []
        for i in range(6):
            manifest = {
                "schema_version": 2,
                "snapshot_id": f"ks_test{i}",
                "created_at": f"2026-12-18T00:00:0{i}Z",
                "counts": {},
                "capabilities": {},
            }
            kg_snapshot_store.write_release(
                store, manifest, {"k12/index.json": b"{}"}, activate=True
            )
            ids.append(f"ks_test{i}")
            time.sleep(0.002)
        kg_snapshot_store.activate_snapshot(store, ids[1])
        result = kg_snapshot_store.prune_snapshots(store, keep=2)
        index = kg_snapshot_store.load_index(store)
        kept = {str(r.get("snapshot_id")) for r in index["snapshots"]}
        assert index["active_snapshot_id"] == ids[1]
        assert ids[1] in kept and ids[-1] in kept and ids[-2] in kept
        assert len(kept) == 3 and len(result["removed"]) == 3
        for sid in result["removed"]:
            assert not (store / "snapshots" / sid).exists()


def test_auto_publish_heals_legacy_unknown_card_version() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
        td = Path(raw)
        w, worker, old_home, old_key = _make_worker(td)
        try:
            cid = "biology-001"
            cur_cv = worker.card_versions[cid]
            worker.admin.setdefault("cards", {})[cid] = {
                "review_status": "approved",
                "review_source": "ai",
                "card_version": cur_cv,
                "ai_review": {"verdict": "pass", "card_version": cur_cv},
            }
            worker.reload_knowledge()
            worker.state["lessons"] = {cid: {"status": "done", "card_version": cur_cv}}
            worker.catalog = {
                "schema_version": 2,
                "engines": [],
                "lessons": [{
                    "lesson_id": f"{cid}:standard",
                    "card_id": cid,
                    "content_type": "knowledge",
                    "uploaded": True,
                    "published": False,
                    "status": "draft",
                    "card_version": "unknown",
                }],
            }
            changed = worker.auto_publish_catalog()
            assert changed >= 1
            entry = worker.catalog["lessons"][0]
            assert entry["published"] is True and entry["status"] == "published"
            assert entry["card_version"] == cur_cv
            assert entry.get("textbook_status") in ("unverified", "no_evidence")
            assert entry.get("textbook_publish_allowed") is True
        finally:
            worker.job_queue.close()
            _restore_env(old_home, old_key)


def test_textbook_check_and_lesson_audit_gate() -> None:
    vendor = str(ROOT / "vendor" / "DeepTutor")
    if vendor not in sys.path:
        sys.path.insert(0, vendor)
    from deeptutor.agents.video_lesson import textbook_check

    ev = json.loads(
        (ROOT / "knowledge" / "textbook" / "evidence_index.json").read_text(encoding="utf-8")
    )["items"]
    refs = ev["biology-001"]
    # A temporary grounded scene avoids depending on a removed built-in lesson.
    spec = {"scenes": [{"narration": item["quote"]} for item in refs if item.get("quote")]}
    assert spec["scenes"]
    text = textbook_check.spec_text(spec)
    good = textbook_check.assess_textbook_grounding(text, refs=refs)
    assert good["status"] == "grounded", good
    assert good["quote_coverage"] >= good["min_coverage"]
    bad = textbook_check.assess_textbook_grounding(
        "这节课我们讲一个完全无关的故事，只说天气和足球。", refs=refs
    )
    assert bad["status"] == "low_overlap"
    # 无证据是 no_evidence（默认不阻断）
    no_ev = textbook_check.assess_textbook_grounding(text, refs=[])
    assert no_ev["status"] == "no_evidence"

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
        td = Path(raw)
        w, worker, old_home, old_key = _make_worker(td)
        old_lessons = w.LESSONS
        old_strict = os.environ.get("TEXTBOOK_LESSON_GATE_STRICT")
        try:
            w.LESSONS = td / "lessons"
            cid = "biology-001"
            src = w.LESSONS / "biology" / cid / "source"
            src.mkdir(parents=True, exist_ok=True)
            (src / "lesson-spec.json").write_text(
                json.dumps(spec, ensure_ascii=False), encoding="utf-8"
            )
            (w.LESSONS / "biology" / cid / "meta.json").write_text(
                json.dumps({"title": "测试", "card_id": cid}, ensure_ascii=False),
                encoding="utf-8",
            )
            worker.cfg.textbook_gate_strict = True

            async def fake_pass(_card, _refs, _text):
                return {
                    "verdict": "pass", "summary": "紧扣教材",
                    "textbook_fit": "strong", "issues": [],
                }

            worker._ai_review_lesson_textbook = fake_pass
            card = dict(worker.kps_by_id[cid])
            card["meta"] = {"textbook_refs": refs}
            ok_audit = worker._audit_lesson_textbook(card, "biology", cid, "sha256:test")
            assert ok_audit["status"] == "grounded" and ok_audit["publish_allowed"] is True

            async def fake_fail(_card, _refs, _text):
                return {
                    "verdict": "fail",
                    "summary": "例题结论与教材矛盾",
                    "textbook_fit": "weak",
                    "issues": [{"severity": "high", "type": "example", "desc": "结论错误"}],
                }

            worker._ai_review_lesson_textbook = fake_fail
            bad_audit = worker._audit_lesson_textbook(card, "biology", cid, "sha256:test")
            assert bad_audit["status"] == "ungrounded"
            assert bad_audit["publish_allowed"] is False

            # 发布门禁：ungrounded 的课件即使卡片通过也不能自动发布
            cur_cv = worker.card_versions[cid]
            worker.admin.setdefault("cards", {})[cid] = {
                "review_status": "approved", "review_source": "ai",
                "card_version": cur_cv,
                "ai_review": {"verdict": "pass", "card_version": cur_cv},
            }
            worker.reload_knowledge()
            worker.catalog = {
                "schema_version": 2,
                "engines": [],
                "lessons": [{
                    "lesson_id": f"{cid}:standard",
                    "card_id": cid,
                    "content_type": "knowledge",
                    "uploaded": True,
                    "published": True,
                    "status": "published",
                    "card_version": cur_cv,
                    "textbook_status": "ungrounded",
                    "textbook_publish_allowed": False,
                    "textbook_grounding": worker._compact_lesson_audit(bad_audit),
                }],
            }
            changed = worker.auto_publish_catalog()
            assert changed >= 1
            entry = worker.catalog["lessons"][0]
            assert entry["published"] is False and entry["status"] == "draft"
            assert entry["unpublished_reason"] == "textbook_grounding"

            # 存量课件自动补标 textbook_status（不因标注而下架）
            worker.catalog["lessons"].append({
                "lesson_id": "legacy:standard",
                "card_id": "biology-002",
                "content_type": "knowledge",
                "uploaded": True,
                "published": True,
                "status": "published",
                "card_version": "sha256:x",
            })
            worker.auto_publish_catalog()
            legacy = worker.catalog["lessons"][1]
            assert legacy.get("textbook_status") in ("unverified", "no_evidence")
            assert legacy.get("textbook_publish_allowed") is True
        finally:
            w.LESSONS = old_lessons
            if old_strict is None:
                os.environ.pop("TEXTBOOK_LESSON_GATE_STRICT", None)
            else:
                os.environ["TEXTBOOK_LESSON_GATE_STRICT"] = old_strict
            worker.job_queue.close()
            _restore_env(old_home, old_key)


def test_restore_error_and_unpublish_guards() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
        td = Path(raw)
        w, worker, old_home, old_key = _make_worker(td)
        try:
            # 1) Transient restore failure must abort instead of overwriting remote seed.
            class _FailingStorage:
                def __init__(self):
                    self.uploads = []

                def download(self, key, dest):
                    if key.endswith("admin.json") or key == worker.cfg.admin_key:
                        raise RuntimeError("transient network failure")
                    return False

                def upload(self, src, key, **kwargs):
                    self.uploads.append(key)

            fake = _FailingStorage()
            worker.storage = fake
            worker.cfg.skip_upload = False
            failed = False
            try:
                worker.init_cloud_state()
            except RuntimeError:
                failed = True
            assert failed, "init_cloud_state should fail closed on restore error"
            assert fake.uploads == [], f"unexpected uploads: {fake.uploads}"
            worker.cfg.skip_upload = True

            # 2) Manual unpublish must not be immediately undone by auto_publish_catalog.
            worker._card_review_status = lambda cid: "approved"
            worker.cfg.publish = True
            entry = {
                "lesson_id": "manual-test:standard",
                "card_id": "manual-test",
                "content_type": "knowledge",
                "uploaded": True,
                "published": True,
                "status": "published",
                "card_version": "",
                "textbook_status": "no_evidence",
                "textbook_publish_allowed": True,
                "subject": "math",
                "grade": "七年级上",
            }
            worker.catalog["lessons"].append(entry)
            worker.set_lesson_published(entry["lesson_id"], False)
            assert entry.get("manual_unpublished") is True
            worker.auto_publish_catalog()
            assert entry.get("published") is False and entry.get("status") == "draft"
            worker.set_lesson_published(entry["lesson_id"], True)
            assert not entry.get("manual_unpublished")
            assert entry.get("published") is True
        finally:
            worker.job_queue.close()
            _restore_env(old_home, old_key)


def main() -> int:
    tests = [
        test_auto_pipeline_all_kps_batch_and_retry,
        test_textbook_evidence_and_prompt_injection,
        test_security_auth_and_headers,
        test_content_token_and_mcp,
        test_snapshot_prune_keeps_active_and_recent,
        test_auto_publish_heals_legacy_unknown_card_version,
        test_textbook_check_and_lesson_audit_gate,
        test_restore_error_and_unpublish_guards,
    ]
    failed = 0
    for test in tests:
        try:
            test()
            print(f"PASS {test.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback

            traceback.print_exc()
            print(f"FAIL {test.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
