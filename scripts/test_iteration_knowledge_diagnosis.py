#!/usr/bin/env python3
"""Standalone tests for local KG diagnosis, textbook citations, and cloud review fixes.

Run: python scripts/test_iteration_knowledge_diagnosis.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
VENDOR = ROOT / "vendor" / "DeepTutor"
SCRIPTS = ROOT / "scripts"
for path in (VENDOR, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _make_fixture(td: Path) -> Path:
    knowledge = td / "knowledge-synced" / "knowledge"
    k12 = {
        "version": 1,
        "points": [
            {
                "id": "math-p1",
                "subject": "math",
                "grade": "九年级上",
                "chapter": "一元二次方程",
                "title": "一元一次方程",
            },
            {
                "id": "math-t1",
                "subject": "math",
                "grade": "九年级上",
                "chapter": "一元二次方程",
                "title": "一元二次方程：先化一般形式",
                "prerequisites": ["math-p1"],
            },
        ],
    }
    _write(knowledge / "k12" / "index.json", k12)
    nodes = [
        {"id": "math-p1", "name": "一元一次方程", "node_type": "concept", "subject": "math", "grade": "九年级上", "chapter": "一元二次方程"},
        {"id": "math-t1", "name": "一元二次方程：先化一般形式", "node_type": "concept", "subject": "math", "grade": "九年级上", "chapter": "一元二次方程"},
    ]
    edges = [
        {
            "id": "e1",
            "type": "prerequisites_for",
            "source": "math-t1",
            "target": "math-p1",
            "topicId": "math-t1",
            "prerequisiteId": "math-p1",
            "strength": "hard",
            "review": "human_reviewed",
            "evidence": [
                {
                    "book_id": "book_math_9a",
                    "section_id": "book_math_9a:21.1",
                    "page": 5,
                    "quote": "只含有一个未知数，并且未知数的最高次数是2的方程叫做一元二次方程。",
                }
            ],
        }
    ]
    _write(knowledge / "kgraph" / "nodes.json", nodes)
    _write(knowledge / "kgraph" / "edges.json", edges)
    card = {
        "id": "math-t1",
        "subject": "math",
        "grade": "九年级上",
        "chapter": "一元二次方程",
        "title": "一元二次方程：先化一般形式",
        "definition": "先整理成 ax²+bx+c=0 的一般形式，再判断二次项系数。",
        "key_points": ["一般形式", "二次项系数不为0"],
        "common_mistakes": [{"wrong": "忽略 a≠0", "why": "只看次数", "fix": "先确认二次项系数"}],
        "source": "test",
    }
    _write(knowledge / "cards" / "math" / "math-t1.json", card)
    structure = {
        "schema_version": 1,
        "books": [
            {
                "book_id": "book_math_9a",
                "title": "义务教育教科书·数学九年级上册",
                "subject": "math",
                "grade": "九年级上",
                "chapters": [
                    {
                        "chapter_id": "book_math_9a:ch21",
                        "title": "第二十一章 一元二次方程",
                        "sections": [
                            {
                                "section_id": "book_math_9a:21.1",
                                "title": "第二十一章 一元二次方程",
                                "pages": [5, 33],
                            }
                        ],
                    }
                ],
            }
        ],
    }
    _write(knowledge / "textbook" / "structure.json", structure)
    return knowledge


def test_diagnosis_finds_gap_and_evidence() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
        td = Path(raw)
        knowledge = _make_fixture(td)
        old_sync, old_home = os.environ.get("LINKEY_KNOWLEDGE_SYNC_DIR"), os.environ.get("DEEPTUTOR_HOME")
        os.environ["LINKEY_KNOWLEDGE_SYNC_DIR"] = str(knowledge)
        os.environ["DEEPTUTOR_HOME"] = str(td)
        try:
            from deeptutor.services.kg_diagnosis import diagnose
            from deeptutor.services.mistakes.models import Mistake
            from deeptutor.services.mistakes.store import MistakeStore

            store = MistakeStore(home=td)
            m = Mistake(
                child_id="kid1",
                subject="math",
                question_text="把方程化成一元二次方程的一般形式",
                error_tags=["prerequisite_gap", "concept_confusion"],
                card_id="math-t1",
                mastery_probability=0.35,
                mastery_reason="前置断层",
            )
            store.add(m)
            result = diagnose(
                kp="一元二次方程",
                subject="math",
                child_id="kid1",
                home=td,
                mistake_ids=[m.id],
            )
            assert result["ok"] and result["matched"], result
            assert result["target"]["id"] == "math-t1", result["target"]
            codes = [c["code"] for c in result["probable_causes"]]
            assert "prerequisite_gap" in codes and "concept_confusion" in codes, codes
            assert result["prerequisites"], result["prerequisites"]
            p1 = next(p for p in result["prerequisites"] if p["id"] == "math-p1")
            assert p1["reviewed"] is True and p1["status"] == "reviewed", p1
            assert result["gaps"] and result["gaps"][0]["id"] == "math-p1", result["gaps"]
            assert result["evidence"], result["evidence"]
            label = result["evidence"][0]["label"]
            assert "《义务教育教科书·数学九年级上册》" in label, label
            assert label.count("第二十一章 一元二次方程") == 1, label
            assert "只含有一个未知数" in result["evidence"][0].get("quote", "")
            action_kinds = {a["kind"] for a in result["actions"]}
            assert "prerequisite" in action_kinds and "training" in action_kinds
        finally:
            if old_sync is None:
                os.environ.pop("LINKEY_KNOWLEDGE_SYNC_DIR", None)
            else:
                os.environ["LINKEY_KNOWLEDGE_SYNC_DIR"] = old_sync
            if old_home is None:
                os.environ.pop("DEEPTUTOR_HOME", None)
            else:
                os.environ["DEEPTUTOR_HOME"] = old_home


def test_diagnosis_fail_open() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
        td = Path(raw)
        old_sync = os.environ.get("LINKEY_KNOWLEDGE_SYNC_DIR")
        os.environ["LINKEY_KNOWLEDGE_SYNC_DIR"] = str(td / "missing")
        try:
            from deeptutor.services.kg_diagnosis import diagnose

            result = diagnose(kp="不存在的知识点", error_tags=["concept_confusion"], home=td)
            assert result["ok"] is True
            assert result["matched"] is False
            assert result["probable_causes"]
        finally:
            if old_sync is None:
                os.environ.pop("LINKEY_KNOWLEDGE_SYNC_DIR", None)
            else:
                os.environ["LINKEY_KNOWLEDGE_SYNC_DIR"] = old_sync


def test_textbook_location_and_grade_attachment() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
        td = Path(raw)
        knowledge = _make_fixture(td)
        old_sync, old_home = os.environ.get("LINKEY_KNOWLEDGE_SYNC_DIR"), os.environ.get("DEEPTUTOR_HOME")
        os.environ["LINKEY_KNOWLEDGE_SYNC_DIR"] = str(knowledge)
        os.environ["DEEPTUTOR_HOME"] = str(td)
        try:
            from deeptutor.services.textbook_structure import locate_curriculum_topic, resolve_reference

            located = locate_curriculum_topic(
                subject="math", grade="九年级上", chapter="一元二次方程", title="一元二次方程", home=td
            )
            assert located and located["kind"] == "curriculum_location", located
            assert located["label"].count("第二十一章 一元二次方程") == 1, located["label"]
            resolved = resolve_reference(
                {"book_id": "book_math_9a", "section_id": "book_math_9a:21.1", "page": 5}, home=td
            )
            assert resolved and "p.5" in resolved["label"], resolved
            from deeptutor.services.kg_diagnosis import diagnose

            diag = diagnose(
                kp_id="math-t1",
                question_text="一元二次方程的一般形式是什么",
                error_tags=["concept_confusion"],
                subject="math",
                child_id="kid1",
                home=td,
            )
            assert diag["ok"] and diag["target"]["id"] == "math-t1", diag
            # grade endpoint must stay wired to attach diagnosis (compile-level contract)
            grade_src = (VENDOR / "deeptutor" / "api" / "routers" / "homework.py").read_text(encoding="utf-8")
            assert "_attach_grade_diagnosis" in grade_src and 'resp["diagnosis"] = diag' in grade_src
        finally:
            if old_sync is None:
                os.environ.pop("LINKEY_KNOWLEDGE_SYNC_DIR", None)
            else:
                os.environ["LINKEY_KNOWLEDGE_SYNC_DIR"] = old_sync
            if old_home is None:
                os.environ.pop("DEEPTUTOR_HOME", None)
            else:
                os.environ["DEEPTUTOR_HOME"] = old_home


def test_diagnosis_http_route_and_lesson_context() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
        td = Path(raw)
        knowledge = _make_fixture(td)
        old_sync, old_home = os.environ.get("LINKEY_KNOWLEDGE_SYNC_DIR"), os.environ.get("DEEPTUTOR_HOME")
        os.environ["LINKEY_KNOWLEDGE_SYNC_DIR"] = str(knowledge)
        os.environ["DEEPTUTOR_HOME"] = str(td)
        try:
            from fastapi import FastAPI
            from fastapi.testclient import TestClient
            from deeptutor.api.routers.knowledge_cards import router
            from deeptutor.services.curriculum_context import format_lesson_kg_context

            app = FastAPI()
            app.include_router(router, prefix="/api")
            client = TestClient(app)
            res = client.post(
                "/api/knowledge-cards/kg-diagnosis",
                json={"kp": "一元二次方程", "subject": "math", "question_text": "化一般形式"},
            )
            assert res.status_code == 200, res.text
            payload = res.json()
            assert payload["ok"] and payload["matched"], payload
            assert payload["target"]["id"] == "math-t1"
            assert payload["visibility"] == "local-only"
            get_res = client.get(
                "/api/knowledge-cards/kg-diagnosis", params={"kp": "一元二次方程", "subject": "math"}
            )
            assert get_res.status_code == 200 and get_res.json()["matched"]
            text = format_lesson_kg_context("math-t1", home=td)
            assert "教材位置" in text and "义务教育教科书·数学九年级上册" in text, text
        finally:
            if old_sync is None:
                os.environ.pop("LINKEY_KNOWLEDGE_SYNC_DIR", None)
            else:
                os.environ["LINKEY_KNOWLEDGE_SYNC_DIR"] = old_sync
            if old_home is None:
                os.environ.pop("DEEPTUTOR_HOME", None)
            else:
                os.environ["DEEPTUTOR_HOME"] = old_home


def test_cloud_manual_review_and_auto_snapshot() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as raw:
        td = Path(raw)
        old_home, old_key = os.environ.get("DEEPTUTOR_HOME"), os.environ.get("TCB_API_KEY")
        os.environ["DEEPTUTOR_HOME"] = str(td)
        os.environ["TCB_API_KEY"] = ""
        import cloud_factory_worker as w

        args = SimpleNamespace(ids="", timeout=5, skip_upload=True, force=False)
        cfg = w.Config(args)
        cfg.snapshot_release_debounce = 0.05
        worker = w.Worker(cfg)
        try:
            cid = "biology-001"
            assert cid in worker.cards_by_id
            approved = worker.review_card(cid, "approve", "人工通过")
            assert approved["review_status"] == "approved"
            assert approved["review_source"] == "manual"
            assert approved["ai_review"].get("manual") is True
            assert worker._card_review_status(cid) == "approved"
            assert cid not in worker.pending_review_ids()
            # 5225 张 v3 卡 + 图谱 + 对齐构建快照约需十余秒，给足等待窗口。
            deadline = time.time() + 45
            active = ""
            while time.time() < deadline:
                index = w.kg_snapshot_store.load_index(cfg.snapshot_store)
                active = str(index.get("active_snapshot_id") or "")
                if active:
                    break
                time.sleep(0.05)
            assert active, "auto snapshot release did not run"
            reset = worker.review_card(cid, "reset", "重新审核")
            assert reset["review_status"] == "pending"
            assert reset["review_source"] == ""
            assert cid in worker.pending_review_ids()
            rejected = worker.review_card(cid, "reject", "人工驳回")
            assert rejected["review_status"] == "rejected"
            assert worker._card_review_status(cid) == "rejected"
            assert cid not in worker.pending_review_ids()
        finally:
            worker._snapshot_release_stop.set()
            worker._snapshot_release_event.set()
            worker.job_queue.close()
            if old_home is None:
                os.environ.pop("DEEPTUTOR_HOME", None)
            else:
                os.environ["DEEPTUTOR_HOME"] = old_home
            if old_key is None:
                os.environ.pop("TCB_API_KEY", None)
            else:
                os.environ["TCB_API_KEY"] = old_key


def main() -> int:
    tests = [
        test_diagnosis_finds_gap_and_evidence,
        test_diagnosis_fail_open,
        test_textbook_location_and_grade_attachment,
        test_diagnosis_http_route_and_lesson_context,
        test_cloud_manual_review_and_auto_snapshot,
    ]
    failed = 0
    for test in tests:
        try:
            test()
            print(f"PASS {test.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {test.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
