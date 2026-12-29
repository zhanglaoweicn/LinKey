#!/usr/bin/env python3
"""Standalone tests for K12 upgrade foundation scripts (pytest-free).

Run: python scripts/test_k12_upgrade_scripts.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import apply_evidence_index  # noqa: E402
import backfill_card_evidence  # noqa: E402
import build_curriculum_bench  # noqa: E402
import build_textbook_structure  # noqa: E402
import cloud_job_queue  # noqa: E402
import eval_curriculum_bench  # noqa: E402
import extract_kg_v2  # noqa: E402
import extract_textbook_figures  # noqa: E402
import grounded_qa_cards  # noqa: E402
import kg_candidate_review  # noqa: E402
import kg_edge_audit  # noqa: E402
import kg_review_ops  # noqa: E402
import link_figures  # noqa: E402
import kg_snapshot_store  # noqa: E402
import cloud_textbook_pipeline  # noqa: E402
import knowledge_snapshot_v2  # noqa: E402
import merge_kg_v2  # noqa: E402
import taxonomy_reference  # noqa: E402


def test_textbook_structure_split_and_pages() -> None:
    with tempfile.TemporaryDirectory() as td:
        parsed = Path(td) / "parsed" / "pep_math_7a_2024"
        parsed.mkdir(parents=True)
        (parsed / "book.md").write_text(
            "<!-- page: 1 -->\n# 第一章 有理数\n"
            "<!-- page: 2 -->\n## 1.1 正数和负数\n大于0的数叫正数。\n"
            "![图1](images/p2_fig1.png)\n"
            "<!-- page: 4 -->\n## 1.2 有理数\n整数和分数统称有理数。\n",
            encoding="utf-8",
        )
        out = Path(td) / "structure.json"
        summary = build_textbook_structure.build_structure(
            books_path=ROOT / "knowledge" / "textbook" / "books.yaml",
            parsed_dir=Path(td) / "parsed",
            out_path=out,
            only_books={"pep_math_7a_2024"},
        )
        assert summary["ok"] == 1
        data = json.loads(out.read_text(encoding="utf-8"))
        sections = data["books"][0]["chapters"][0]["sections"]
        assert [s["section_id"] for s in sections] == [
            "pep_math_7a_2024:1.1",
            "pep_math_7a_2024:1.2",
        ]
        assert sections[0]["pages"] == [2, 2]
        assert sections[0]["images"] == ["images/p2_fig1.png"]
        assert sections[1]["pages"] == [4, 4]
        assert (parsed / sections[0]["md_path"]).is_file()


def test_candidate_review_roundtrip() -> None:
    with tempfile.TemporaryDirectory() as td:
        kg = Path(td)
        row, created = kg_candidate_review.add_candidate(
            edge_type="prerequisites_for",
            source="math-002",
            target="math-001",
            strength="hard",
            confidence=0.9,
            evidence=[{"book_id": "pep_math_7a_2024", "page": 3}],
            reason="test",
            kgraph_dir=kg,
        )
        assert created and row["status"] == "pending"
        again, created2 = kg_candidate_review.add_candidate(
            edge_type="prerequisites_for", source="math-002", target="math-001", kgraph_dir=kg
        )
        assert not created2 and again["id"] == row["id"]
        approved = kg_candidate_review.review_candidate(
            row["id"], "approve", strength="hard", reason="ok", kgraph_dir=kg
        )
        assert approved["status"] == "approved"
        overrides = json.loads((kg / "overrides.json").read_text(encoding="utf-8"))
        entry = overrides["edges"]["math-002->math-001"]
        assert entry["type"] == "prerequisites_for"
        assert entry["strength"] == "hard"
        assert entry["review"] == "human_reviewed"
        assert entry["evidence"][0]["page"] == 3
        stats = kg_candidate_review.candidate_stats(kg)
        assert stats["by_status"]["approved"] == 1


def test_job_queue_concurrency_and_retry() -> None:
    with tempfile.TemporaryDirectory() as td:
        q = cloud_job_queue.JobQueue(Path(td) / "jobs.sqlite3")
        try:
            job_ids = []
            for i in range(12):
                job, created = q.enqueue(
                    "lesson", target_id=str(i), idempotency_key=f"k{i}"
                )
                assert created
                job_ids.append(job["id"])
            dup, created = q.enqueue("lesson", target_id="0", idempotency_key="k0")
            assert not created and dup["id"] == job_ids[0]
            seen: list[str] = []
            lock = threading.Lock()

            def worker(wid: str) -> None:
                while True:
                    job = q.claim(wid, kinds=["lesson"], lease_seconds=30)
                    if not job:
                        return
                    with lock:
                        seen.append(job["id"])
                    assert q.heartbeat(job["id"], wid, extend_seconds=30)
                    assert q.complete(job["id"], wid, result_ref="ok")

            threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(3)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert len(seen) == 12 and len(set(seen)) == 12

            # lease expiry -> reclaim -> fail -> dead -> retry
            job, _ = q.enqueue("x", target_id="a", max_attempts=2)
            q.claim("w1", kinds=["x"], lease_seconds=0.05)
            time.sleep(0.12)
            rec = q.reclaim_expired()
            assert rec["requeued"] == 1
            claimed = q.claim("w2", kinds=["x"], lease_seconds=30)
            assert claimed and claimed["attempts"] == 2
            failed = q.fail(claimed["id"], "w2", "boom", base_backoff=0.01)
            assert failed and failed["status"] == "dead"
            assert q.retry_dead(claimed["id"])
            assert q.get(claimed["id"])["status"] == "queued"
        finally:
            q.close()


def test_snapshot_v2_build_manifest_hashes() -> None:
    manifest, files = knowledge_snapshot_v2.build_snapshot_v2_from_dir(ROOT / "knowledge")
    assert manifest["schema_version"] == 2
    assert manifest["snapshot_id"].startswith("ks_")
    assert "k12/index.json" in files and "kgraph/edges.json" in files
    for entry in manifest["files"]:
        data = files[entry["path"]]
        assert knowledge_snapshot_v2.sha256_bytes(data) == entry["sha256"]
        assert len(data) == entry["bytes"]


def test_curriculum_bench_generate_and_score() -> None:
    nodes = [
        {"id": "a", "name": "概念A", "subject": "math", "grade": "七上", "chapter": "第一章"},
        {"id": "b", "name": "概念B", "subject": "math", "grade": "七上", "chapter": "第一章"},
        {"id": "c", "name": "概念C", "subject": "math", "grade": "七上", "chapter": "第二章"},
        {"id": "d", "name": "概念D", "subject": "math", "grade": "七上", "chapter": "第三章"},
        {"id": "e", "name": "概念E", "subject": "math", "grade": "七上", "chapter": "第四章"},
    ]
    edges = [
        {
            "type": "prerequisites_for",
            "source": "a",
            "target": "b",
            "strength": "hard",
            "review": "human_reviewed",
        },
        {
            "type": "prerequisites_for",
            "source": "a",
            "target": "c",
            "strength": "soft",
            "review": "ai_reviewed",
        },
    ]
    items, index = build_curriculum_bench.generate_items(
        nodes=nodes, edges=edges, min_review="ai_reviewed", limit_per_family=100
    )
    assert index["families"]["Prereq"] >= 1
    assert index["families"]["Locate"] >= 1
    for item in items:
        assert len(item["options"]) == 4
        assert 1 <= len(item["answer"]) <= 3
        assert all(label in item["options"] for label in item["answer"])
    import eval_curriculum_bench

    report = eval_curriculum_bench.evaluate(
        items, {item["id"]: item["answer"] for item in items}
    )
    assert report["overall"]["em"] == 1.0 and report["overall"]["f1"] == 1.0


def test_extract_and_merge_pipeline() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        data_dir = root / "textbooks" / "pep_math_7a_2024"
        data_dir.mkdir(parents=True)
        md_path = data_dir / "book.md"
        md_path.write_text(
            "<!-- page: 3 -->\n## 1.1 正数和负数\n"
            "大于0的数叫正数，比如3。负数是小于0的数。\n",
            encoding="utf-8",
        )
        structure = {
            "books": [{
                "book_id": "pep_math_7a_2024",
                "title": "数学七年级上",
                "subject": "math",
                "stage": "junior",
                "grade": "七年级上",
                "chapters": [{
                    "title": "第一章 有理数",
                    "sections": [{
                        "section_id": "pep_math_7a_2024:1.1",
                        "title": "1.1 正数和负数",
                        "pages": [3, 3],
                        "md_path": "book.md",
                    }],
                }],
            }]
        }
        llm_output = json.dumps({
            "nodes": [
                {"local_id": "n1", "node_type": "concept", "name": "正数", "definition": "大于0的数"},
                {"local_id": "n2", "node_type": "concept", "name": "负数", "definition": "小于0的数"},
            ],
            "edges": [{
                "type": "prerequisites_for", "source": "n2", "target": "n1",
                "strength": "hard", "confidence": 0.9,
                "evidence": [{"quote": "大于0的数叫正数"}],
            }, {
                "type": "relates_to", "source": "n1", "target": "n2",
                "confidence": 0.8, "evidence": [],
            }],
        }, ensure_ascii=False)

        class FakeClient:
            def __init__(self):
                self.calls = 0

            def chat(self, prompt):
                self.calls += 1
                return llm_output

        client = FakeClient()
        sections = extract_kg_v2.iter_sections(
            structure, parsed_dir=root / "textbooks", only_book="pep_math_7a_2024"
        )
        assert len(sections) == 1
        result = extract_kg_v2.run_extraction(
            sections, client=client, cache_dir=root / "cache", model="fake"
        )
        assert result["ok"] == 1
        assert len(result["nodes"]) == 2
        assert len(result["edges"]) == 1  # edge without evidence dropped
        assert result["edges"][0]["evidence"][0]["page"] == 3
        # second run hits cache
        result2 = extract_kg_v2.run_extraction(
            sections, client=client, cache_dir=root / "cache", model="fake"
        )
        assert result2["ok"] == 1 and client.calls == 1

        kg = root / "kgraph"
        kg.mkdir()
        existing = [{"id": "math-001", "name": "正数", "subject": "math", "node_type": "concept"}]
        (kg / "nodes.json").write_text(json.dumps(existing, ensure_ascii=False), encoding="utf-8")
        (kg / "overrides.json").write_text("{}", encoding="utf-8")
        merged = merge_kg_v2.merge(
            existing_nodes=existing,
            extra_nodes=[],
            raw_nodes=result["nodes"],
            raw_edges=result["edges"],
        )
        assert merged["counters"]["nodes_matched"] == 1
        assert merged["counters"]["nodes_created"] == 1
        assert len(merged["edges"]) == 1
        edge = merged["edges"][0]
        assert edge["target"] == "math-001"
        assert edge["source"].startswith("ext-math-c")
        assert edge["status"] == "pending"
        applied = merge_kg_v2.apply_import(
            kgraph_dir=kg, new_nodes=merged["new_nodes"], edges=merged["edges"]
        )
        assert applied["nodes_added"] == 1 and applied["edges_added"] == 1
        extra = json.loads((kg / "extra_nodes.json").read_text(encoding="utf-8"))
        assert extra[0]["node_type"] == "concept"
        cands = kg_candidate_review.load_candidates(kg_candidate_review.candidates_path(kg))
        assert len(cands) == 1 and cands[0]["type"] == "prerequisites_for"


def test_backfill_card_evidence() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        parsed = root / "parsed" / "pep_math_7a_2024"
        parsed.mkdir(parents=True)
        (parsed / "book.md").write_text(
            "<!-- page: 2 -->\n## 1.1 正数和负数\n"
            "大于0的数叫正数，比如3。负数是小于0的数，表示相反意义。\n",
            encoding="utf-8",
        )
        structure_path = root / "structure.json"
        build_textbook_structure.build_structure(
            books_path=ROOT / "knowledge" / "textbook" / "books.yaml",
            parsed_dir=root / "parsed",
            out_path=structure_path,
            only_books={"pep_math_7a_2024"},
        )
        structure = json.loads(structure_path.read_text(encoding="utf-8"))
        sections = backfill_card_evidence.load_sections(
            structure, parsed_dir=root / "parsed"
        )
        assert sections[0]["sentences"][0]["text"].startswith("## 1.1")
        cards_dir = root / "cards" / "math"
        cards_dir.mkdir(parents=True)
        card = {
            "id": "math-001",
            "subject": "math",
            "grade": "七年级上",
            "chapter": "有理数",
            "title": "正数和负数：用相反意义定符号",
            "definition": "大于0的数叫正数",
            "key_points": ["负数是小于0的数"],
        }
        card_path = cards_dir / "math-001.json"
        card_path.write_text(json.dumps(card, ensure_ascii=False), encoding="utf-8")
        rows = backfill_card_evidence.match_card(card, sections, {}, min_score=0.3)
        fields = {r["field"]: r for r in rows}
        assert "definition" in fields and fields["definition"]["page"] == 2
        assert fields["definition"]["alignment"] == "direct"
        assert "key_points[0]" in fields
        # apply path (CLI main with temp card dir/structure)
        out = root / "evidence.jsonl"
        rc = backfill_card_evidence.main([
            "--cards-dir", str(root / "cards"),
            "--structure", str(structure_path),
            "--parsed-dir", str(root / "parsed"),
            "--out", str(out),
            "--min-score", "0.3",
            "--apply-threshold", "0.75",
        ])
        assert rc == 0
        updated = json.loads(card_path.read_text(encoding="utf-8"))
        assert updated["schema_version"] == 2
        assert updated["evidence"] and updated["evidence"][0]["section_id"] == "pep_math_7a_2024:1.1"


def test_snapshot_store_release_activate_rollback() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        kdir = root / "knowledge"
        for rel, payload in {
            "k12/index.json": {"version": "v1", "points": [{"id": "math-001", "subject": "math", "title": "t"}]},
            "cards/math/math-001.json": {"id": "math-001", "subject": "math", "title": "t"},
            "kgraph/nodes.json": [{"id": "math-001", "node_type": "concept"}],
            "kgraph/edges.json": [],
            "taxonomy/topics.json": {"topics": []},
        }.items():
            path = kdir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        store = root / "snapshots"
        r1 = kg_snapshot_store.release_from_knowledge_dir(kdir, store, note="v1")
        # change content -> new snapshot id
        (kdir / "k12" / "index.json").write_text(
            json.dumps({"version": "v2", "points": [{"id": "math-001", "subject": "math", "title": "v2"}]}, ensure_ascii=False),
            encoding="utf-8",
        )
        r2 = kg_snapshot_store.release_from_knowledge_dir(kdir, store, note="v2")
        assert r1["snapshot_id"] != r2["snapshot_id"]
        assert r2["active_snapshot_id"] == r2["snapshot_id"]
        loaded = kg_snapshot_store.load_active(store)
        assert loaded and loaded[0]["snapshot_id"] == r2["snapshot_id"]
        rb = kg_snapshot_store.rollback_snapshot(store)
        assert rb["active_snapshot_id"] == r1["snapshot_id"]
        assert kg_snapshot_store.load_active(store)[0]["snapshot_id"] == r1["snapshot_id"]
        act = kg_snapshot_store.activate_snapshot(store, r2["snapshot_id"])
        assert act["active_snapshot_id"] == r2["snapshot_id"]
        listing = kg_snapshot_store.list_snapshots(store)
        assert len(listing["snapshots"]) == 2 and listing["active_snapshot_id"] == r2["snapshot_id"]
        # tar export/import roundtrip (worker object-storage persistence)
        archive = kg_snapshot_store.export_tar(store)
        assert archive[:2] == b"\x1f\x8b"
        restored = root / "restored-store"
        kg_snapshot_store.import_tar(restored, archive)
        loaded2 = kg_snapshot_store.load_active(restored)
        assert loaded2 and loaded2[0]["snapshot_id"] == r2["snapshot_id"]
        assert kg_snapshot_store.list_snapshots(restored)["active_snapshot_id"] == r2["snapshot_id"]


def test_kg_review_ops_overrides() -> None:
    candidates = [{
        "id": "cand_1",
        "type": "prerequisites_for",
        "source": "math-002",
        "target": "math-001",
        "strength": "soft",
        "confidence": 0.9,
        "evidence": [{"book_id": "b", "page": 3, "quote": "..."}],
        "reason": "textbook",
    }]
    decisions: dict = {}
    overrides: dict = {}
    result = kg_review_ops.review_candidate(
        candidates, decisions, overrides, "cand_1",
        decision="approve", strength="hard", reason="ok", reviewer="tester",
    )
    assert result["candidate"]["status"] == "approved"
    assert overrides["math-002->math-001"]["strength"] == "hard"
    assert overrides["math-002->math-001"]["review"] == "human_reviewed"
    stats = kg_review_ops.candidate_stats(candidates, decisions)
    assert stats["by_status"]["approved"] == 1
    nodes = {
        "math-001": {"id": "math-001", "node_type": "concept"},
        "math-002": {"id": "math-002", "node_type": "concept"},
    }
    edges = [{
        "type": "prerequisites_for", "source": "math-002", "target": "math-001",
        "topicId": "math-002", "prerequisiteId": "math-001",
        "strength": "unreviewed", "review": "seed",
    }]
    applied = kg_review_ops.apply_edge_overrides(edges, nodes, overrides)
    assert applied[0]["strength"] == "hard" and applied[0]["review"] == "human_reviewed"
    assert applied[0]["evidence"][0]["page"] == 3
    # reject a fresh candidate -> no override
    cand2 = [{**candidates[0], "id": "cand_2", "source": "math-001", "target": "math-002"}]
    r2 = kg_review_ops.review_candidate(cand2, {}, {}, "cand_2", decision="reject", reason="no")
    assert r2["candidate"]["status"] == "rejected" and r2["edge_overrides"] == {}


def test_cloud_job_api() -> None:
    # API 端点测试依赖 fastapi TestClient（由 runtime 测试环境提供）；此处只验证模块函数。
    with tempfile.TemporaryDirectory() as td:
        q = cloud_job_queue.JobQueue(Path(td) / "jobs.sqlite3")
        try:
            job, created = q.enqueue("kg_extract", target_id="book1", idempotency_key="x")
            assert created and job["status"] == "queued"
            assert q.cancel(job["id"]) and q.get(job["id"])["status"] == "cancelled"
        finally:
            q.close()


def test_snapshot_payload_id_includes_textbook_structure() -> None:
    payload = {
        "schema_version": 1,
        "cards": [],
        "k12_index": {"points": []},
        "kgraph": {"nodes": [], "edges": []},
        "taxonomy": {"topics": []},
        "crosswalk": {"groups": []},
    }
    with tempfile.TemporaryDirectory() as td:
        kd = Path(td) / "knowledge"
        (kd / "textbook").mkdir(parents=True)
        (kd / "textbook" / "structure.json").write_text(
            json.dumps({"books": [{"book_id": "a"}]}), encoding="utf-8"
        )
        first = knowledge_snapshot_v2.snapshot_payload_id(payload, knowledge_dir=kd)
        (kd / "textbook" / "structure.json").write_text(
            json.dumps({"books": [{"book_id": "a", "chapters": []}]}), encoding="utf-8"
        )
        second = knowledge_snapshot_v2.snapshot_payload_id(payload, knowledge_dir=kd)
        assert first.startswith("ks_") and first != second


def test_textbook_pipeline_rejects_unsafe_payload_ids() -> None:
    class _Storage:
        def download(self, key, dest):
            return False

        def upload(self, *args, **kwargs):
            return None

    class _Cfg:
        skip_upload = True

    with tempfile.TemporaryDirectory() as td:
        pipeline = cloud_textbook_pipeline.CloudTextbookPipeline(
            storage=_Storage(),
            job_queue=object(),
            cfg=_Cfg(),
            knowledge_dir=Path(td) / "knowledge",
            work_dir=Path(td) / "work",
            log=lambda *a: None,
        )
        for payload in (
            {"book_id": "../evil", "book_prefix": "x"},
            {"book_id": "ok", "book_prefix": "../../x"},
            {"book_id": "ok", "book_prefix": "ok", "source_key": "secret/x.pdf"},
        ):
            try:
                pipeline.parse_book(payload)
            except ValueError:
                continue
            raise AssertionError(f"unsafe payload accepted: {payload}")


def test_job_fail_ignores_terminal_and_wrong_owner() -> None:
    with tempfile.TemporaryDirectory() as td:
        q = cloud_job_queue.JobQueue(Path(td) / "jobs.sqlite3")
        try:
            # cancelled job must not be resurrected by a late worker fail()
            job, _ = q.enqueue("x")
            claimed = q.claim("w1", kinds=["x"], lease_seconds=30)
            assert claimed and claimed["id"] == job["id"]
            assert q.cancel(job["id"])
            after = q.fail(job["id"], "w1", "late failure")
            assert after and after["status"] == "cancelled", after
            # succeeded job + wrong worker id must stay succeeded
            job2, _ = q.enqueue("x")
            claimed2 = q.claim("w1", kinds=["x"], lease_seconds=30)
            assert claimed2 and claimed2["id"] == job2["id"]
            assert q.complete(job2["id"], "w1", result_ref="ok")
            after2 = q.fail(job2["id"], "w1", "late failure")
            assert after2 and after2["status"] == "succeeded", after2
            # running job owned by another worker must not be failed
            job3, _ = q.enqueue("x")
            claimed3 = q.claim("w1", kinds=["x"], lease_seconds=30)
            assert claimed3 and claimed3["id"] == job3["id"]
            after3 = q.fail(job3["id"], "w2", "wrong owner")
            assert after3 and after3["status"] == "running", after3
        finally:
            q.close()


def test_snapshot_payload_id_covers_extra_files_and_verify_detects_corruption() -> None:
    payload = {
        "schema_version": 1,
        "cards": [],
        "k12_index": {"points": []},
        "kgraph": {"nodes": [], "edges": []},
        "taxonomy": {"topics": []},
        "crosswalk": {"groups": []},
    }
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        kd = root / "knowledge"
        (kd / "kgraph").mkdir(parents=True)
        extra_path = kd / "kgraph" / "extra_nodes.json"
        extra_path.write_text(json.dumps([{"id": "n1"}]), encoding="utf-8")
        first = knowledge_snapshot_v2.snapshot_payload_id(payload, knowledge_dir=kd)
        extra_path.write_text(json.dumps([{"id": "n1"}, {"id": "n2"}]), encoding="utf-8")
        second = knowledge_snapshot_v2.snapshot_payload_id(payload, knowledge_dir=kd)
        assert first.startswith("ks_") and first != second
        payload["snapshot_id"] = second
        manifest, files = knowledge_snapshot_v2.build_snapshot_v2_from_payload(
            payload, knowledge_dir=kd
        )
        assert manifest["snapshot_id"] == second
        assert "kgraph/extra_nodes.json" in files

        # verify CLI must detect corrupted file bytes against manifest hash/size
        (kd / "k12").mkdir(parents=True, exist_ok=True)
        (kd / "k12" / "index.json").write_text(
            json.dumps({"version": "v1", "points": [{"id": "m1", "subject": "math", "title": "t"}]}),
            encoding="utf-8",
        )
        (kd / "cards" / "math").mkdir(parents=True, exist_ok=True)
        (kd / "cards" / "math" / "m1.json").write_text(
            json.dumps({"id": "m1", "subject": "math", "title": "t"}), encoding="utf-8"
        )
        (kd / "kgraph" / "nodes.json").write_text(
            json.dumps([{"id": "m1", "node_type": "concept"}]), encoding="utf-8"
        )
        (kd / "kgraph" / "edges.json").write_text("[]", encoding="utf-8")
        (kd / "taxonomy").mkdir(parents=True, exist_ok=True)
        (kd / "taxonomy" / "topics.json").write_text(
            json.dumps({"topics": []}), encoding="utf-8"
        )
        store = root / "store"
        released = kg_snapshot_store.release_from_knowledge_dir(kd, store)
        import release_kg_snapshot

        assert release_kg_snapshot.main(
            ["--store-dir", str(store), "--knowledge-dir", str(kd), "verify"]
        ) == 0
        target = store / "snapshots" / released["snapshot_id"] / "files" / "k12" / "index.json"
        target.write_text(target.read_text(encoding="utf-8") + "corrupted", encoding="utf-8")
        assert release_kg_snapshot.main(
            ["--store-dir", str(store), "--knowledge-dir", str(kd), "verify"]
        ) != 0



def test_taxonomy_reference_match_and_candidates() -> None:
    assert taxonomy_reference.parse_grade("七年级上", "math") == (7, 0)
    assert taxonomy_reference.parse_grade("必修第一册", "physics") == (10, 0)
    assert taxonomy_reference.parse_grade("选择性必修第三册", "math") == (14, 0)
    assert taxonomy_reference.parse_grade("选择性必修第三册", "physics") == (15, 0)
    assert taxonomy_reference.parse_grade("高中地理选修①", "geography") == (None, None)

    upstream = [
        {"id": "cnm_t1", "name": "有理数的加减法", "grade": 7},
        {"id": "cnm_t2", "name": "正数和负数", "grade": 7},
        {"id": "cnm_t3", "name": "一元一次方程", "grade": 7},
    ]
    local = [
        {"id": "math-001", "subject": "math", "grade": "七年级上", "title": "正数和负数：用相反意义定符号"},
        {"id": "math-003", "subject": "math", "grade": "七年级上", "title": "有理数的加减法：先定符号，再算绝对值"},
        {"id": "math-777", "subject": "math", "grade": "八年级上", "title": "正数和负数：用相反意义定符号"},
        {"id": "math-778", "subject": "math", "grade": "七年级上", "title": "正数：用相反意义定符号"},
    ]
    crosswalk, stats = taxonomy_reference.match_topics(upstream, local)
    assert crosswalk["cnm_t1"]["local_id"] == "math-003"
    assert crosswalk["cnm_t2"]["local_id"] == "math-001"
    assert "cnm_t3" not in crosswalk
    assert stats["matched_upstream"] == 2 and stats["matched_local"] == 2

    deps = [
        {"topicId": "cnm_t1", "prerequisiteId": "cnm_t2", "strength": "hard", "reason": "先会正负数"},
        {"topicId": "cnm_t1", "prerequisiteId": "cnm_t3", "strength": "soft", "reason": "未映射端点"},
    ]
    names = {t["id"]: t["name"] for t in upstream}
    titles = {p["id"]: p["title"] for p in local}
    rows, skipped = taxonomy_reference.build_candidate_edges(
        deps,
        crosswalk,
        local_titles=titles,
        valid_nodes={"math-001", "math-003"},
        existing_edges=set(),
        upstream_names=names,
        upstream_version="test",
    )
    assert len(rows) == 1
    assert rows[0]["source"] == "math-003" and rows[0]["target"] == "math-001"
    assert rows[0]["strength"] == "hard" and rows[0]["status"] == "pending"
    assert rows[0]["source_method"] == "taxonomy_reference"
    assert rows[0]["evidence"][0]["upstream_prerequisite_name"] == "正数和负数"
    assert skipped == {}

    # existing edge skipped
    rows2, skipped2 = taxonomy_reference.build_candidate_edges(
        deps,
        crosswalk,
        local_titles=titles,
        valid_nodes={"math-001", "math-003"},
        existing_edges={("math-003", "math-001")},
        upstream_names=names,
        upstream_version="test",
    )
    assert rows2 == [] and skipped2.get("existing") == 1

    # candidate that would create a cycle is dropped
    cycle_deps = [{"topicId": "cnm_t2", "prerequisiteId": "cnm_t1", "strength": "soft", "reason": "cycle"}]
    rows3, skipped3 = taxonomy_reference.build_candidate_edges(
        cycle_deps,
        crosswalk,
        local_titles=titles,
        valid_nodes={"math-001", "math-003"},
        existing_edges={("math-003", "math-001")},
        upstream_names=names,
        upstream_version="test",
    )
    assert rows3 == [] and skipped3.get("cycle") == 1


def test_taxonomy_reference_append_candidates_idempotent() -> None:
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "edges.jsonl"
        rows = [{"id": "cand_a", "source": "m2", "target": "m1"}, {"id": "cand_b", "source": "m3", "target": "m2"}]
        assert taxonomy_reference.append_candidates(path, rows) == 2
        assert taxonomy_reference.append_candidates(path, rows) == 0
        lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        assert [row["id"] for row in lines] == ["cand_a", "cand_b"]



def test_taxonomy_reference_audit_and_relaxed() -> None:
    card = {
        "id": "math-001",
        "title": "正数的大小比较：看数轴",
        "definition": "正数比较大小看数轴位置。",
        "key_points": ["数轴上右边的数大于左边的数。"],
        "teaching_steps": [{"step": "读数轴", "detail": "比较正数大小。"}],
    }
    rubric = [
        {
            "card_id": "math-001",
            "card_title": card["title"],
            "subject": "math",
            "grade": "七年级上",
            "upstream_id": "cnm_t2",
            "upstream_name": "正数的大小比较",
            "match_score": 0.99,
            "upstream_mastery_criteria": ["能比较正数的大小", "能用数轴表示正数"],
        }
    ]
    audit = taxonomy_reference.audit_card_rubric(rubric, {"math-001": card})
    assert len(audit) == 1
    assert len(audit[0]["criteria"]) == 2
    assert audit[0]["avg_coverage"] > 0
    assert "数轴" in taxonomy_reference.card_text(card)

    upstream = [
        {"id": "cnm_t2", "name": "正数的大小比较", "grade": 7},
        {"id": "cnm_t9", "name": "相反数", "grade": 7},
    ]
    local = [
        {"id": "math-001", "subject": "math", "grade": "七年级上", "title": "正数的大小比较：看数轴位置", "card_path": "x"},
        {"id": "math-009", "subject": "math", "grade": "七年级上", "title": "相反数的意义与表示", "card_path": "y"},
    ]
    crosswalk = {"cnm_t9": {"upstream_id": "cnm_t9", "local_id": "math-009", "score": 0.99, "method": "exact"}}
    relaxed = taxonomy_reference.collect_relaxed_candidates(upstream, local, crosswalk)
    assert any(r["local_id"] == "math-001" and r["upstream_id"] == "cnm_t2" for r in relaxed)
    assert all(r["status"] == "pending_review" for r in relaxed)



def test_taxonomy_reference_question_seeds() -> None:
    crosswalk = {"cnm_t2": {"upstream_id": "cnm_t2", "local_id": "math-001", "score": 0.99, "method": "exact"}}
    topics = {"cnm_t2": {"id": "cnm_t2", "name": "正数的大小比较"}}
    points = {"math-001": {"id": "math-001", "title": "正数的大小比较：看数轴", "subject": "math", "grade": "七年级上", "card_path": "x"}}
    questions = [
        {"id": "cnm_t2_q1", "topicId": "cnm_t2", "difficulty": "basic", "type": "choice",
         "prompt": "较大的正数在数轴哪边？", "choices": [{"key": "A", "text": "右边"}], "answer": "A",
         "explanation": "数轴上右边的数更大。", "verify": "'A'"},
        {"id": "cnm_t2_q2", "topicId": "cnm_t2", "difficulty": "basic", "type": "numeric",
         "prompt": "1和2哪个大？", "answer": "2", "explanation": "2大"},
        {"id": "cnm_other_q1", "topicId": "cnm_other", "difficulty": "basic", "type": "numeric",
         "prompt": "未匹配", "answer": "0", "explanation": "未匹配题不应导出"},
    ]
    rows = taxonomy_reference.collect_question_seeds(
        questions, crosswalk, topics_by_id=topics, local_points_by_id=points
    )
    assert [r["question_id"] for r in rows] == ["cnm_t2_q1", "cnm_t2_q2"]
    assert rows[0]["status"] == "reference_only" and rows[0]["review_status"] == "unreviewed_ai"
    assert rows[0]["local_title"] == "正数的大小比较：看数轴" and rows[0]["has_card"] is True
    assert rows[1]["quality_flags"] == ["missing_verify", "short_explanation"]



def test_candidate_review_ai_reviewed_status() -> None:
    with tempfile.TemporaryDirectory() as td:
        kg = Path(td)
        row, created = kg_candidate_review.add_candidate(
            edge_type="prerequisites_for",
            source="math-002",
            target="math-001",
            strength="soft",
            confidence=0.9,
            reason="test ai",
            kgraph_dir=kg,
        )
        assert created
        approved = kg_candidate_review.review_candidate(
            row["id"], "approve", strength="soft", reason="ai ok",
            reviewer="ai_review", review_status="ai_reviewed", kgraph_dir=kg,
        )
        assert approved["review_status"] == "ai_reviewed"
        overrides = json.loads((kg / "overrides.json").read_text(encoding="utf-8"))
        assert overrides["edges"]["math-002->math-001"]["review"] == "ai_reviewed"


def test_curriculum_bench_v2_distractors_balance_and_validation() -> None:
    nodes = []
    for i in range(12):
        nodes.append({
            "id": f"n{i}",
            "name": f"概念{i}",
            "subject": "math",
            "grade": "七年级上",
            "chapter": f"第{i % 3 + 1}章",
        })
    nodes[5]["node_type"] = "exercise"
    edges = [
        {"type": "prerequisites_for", "source": "n1", "target": "n0", "strength": "hard", "review": "human_reviewed"},
        {"type": "prerequisites_for", "source": "n2", "target": "n0", "strength": "hard", "review": "human_reviewed"},
        {"type": "prerequisites_for", "source": "n3", "target": "n0", "strength": "hard", "review": "human_reviewed"},
        {"type": "relates_to", "source": "n1", "target": "n4", "strength": "hard", "review": "human_reviewed"},
        {"type": "tests_concept", "source": "n5", "target": "n1", "strength": "hard", "review": "human_reviewed"},
    ]
    items, index = build_curriculum_bench.generate_items(
        nodes=nodes, edges=edges, min_review="human_reviewed",
        limit_per_family=100, balance=True, locate_ratio=0.25,
    )
    assert index["schema_version"] == 2
    assert index["families"]["Prereq"] >= 1
    other = sum(n for f, n in index["families"].items() if f != "Locate")
    assert index["families"]["Locate"] <= max(1, round(other * 0.25 / 0.75))
    assert not eval_curriculum_bench.validate_items(items)
    prereq = [item for item in items if item["family"] == "Prereq"]
    assert prereq
    sources = {
        source
        for item in prereq
        for source in (item["meta"].get("option_sources") or {}).values()
        if source != "gold"
    }
    assert sources & {"graph_1hop", "graph_2hop", "sibling_chapter", "lexical"}
    assert set(index["quality"]["distractor_sources"]) <= {"graph_1hop", "graph_2hop", "sibling_chapter", "lexical"}
    cycle_sizes = [len(build_curriculum_bench._cycle_gold(["a", "b", "c"], i)) for i in range(6)]
    assert sorted(set(cycle_sizes)) == [1, 2, 3]


def test_eval_curriculum_bench_validation_and_grouping() -> None:
    items = [
        {
            "id": "x1", "family": "Prereq", "subtask": "prereq_direct", "question": "q",
            "options": {"A": "a", "B": "b", "C": "c", "D": "d"}, "answer": ["A"],
            "meta": {"subject": "math", "grade": "七年级上"},
        },
        {
            "id": "x2", "family": "Locate", "subtask": "locate_chapter", "question": "q",
            "options": {"A": "a", "B": "a", "C": "c", "D": "d"}, "answer": ["E"],
            "meta": {"subject": "physics", "grade": "八年级上"},
        },
    ]
    issues = eval_curriculum_bench.validate_items(items)
    codes = {issue["code"] for issue in issues}
    assert {"duplicate_option_text", "answer_label_out_of_range"} <= codes
    report = eval_curriculum_bench.evaluate(items, {"x1": ["A"], "x2": ["A"]})
    assert report["subjects"]["math"]["count"] == 1 and report["subjects"]["physics"]["count"] == 1
    assert report["grades"]["七年级上"]["count"] == 1
    assert report["cardinality"]["1"]["count"] == 1
    assert report["cardinality"]["0"]["count"] == 1
    assert report["validation"]["ok"] is False


def test_kg_edge_audit_restore_and_approve() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        kg = root / "kgraph"
        kg.mkdir()
        base = {"subject": "math", "stage": "junior", "grade": "七上", "chapter": "c", "prerequisite_count": 0, "edge_status": ""}
        nodes = [
            {"id": "a", "name": "A", "node_type": "concept", "card_id": "a", **base},
            {"id": "b", "name": "B", "node_type": "concept", "card_id": "b", **base},
            {"id": "c", "name": "C", "node_type": "concept", "card_id": "c", **base},
        ]
        (kg / "nodes.json").write_text(json.dumps(nodes, ensure_ascii=False), encoding="utf-8")
        (kg / "edges.json").write_text("[]", encoding="utf-8")
        (kg / "overrides.json").write_text("{}", encoding="utf-8")
        candidates = [
            {
                "id": "cand_ok", "type": "prerequisites_for", "source": "b", "target": "a",
                "strength": "hard", "confidence": 0.95,
                "evidence": [{"book_id": "x", "section_id": "x:1", "page": 1, "quote": "B 依赖 A"}],
                "reason": "textbook", "status": "pending",
            },
            {
                "id": "cand_low", "type": "prerequisites_for", "source": "c", "target": "a",
                "strength": "soft", "confidence": 0.5,
                "evidence": [{"quote": "C 依赖 A"}], "reason": "textbook", "status": "pending",
            },
        ]
        cand_path = kg / "candidates" / "edges.jsonl"
        cand_path.parent.mkdir(parents=True)
        cand_path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in candidates), encoding="utf-8")
        quarantine = root / "quarantine.json"
        quarantine.write_text(json.dumps({
            "edges": {
                "b->c": {
                    "type": "prerequisites_for", "strength": "hard", "review": "human_reviewed",
                    "reason": "人工复核", "evidence": [{"quote": "B 需要 C"}],
                },
                "c->b": {
                    "type": "prerequisites_for", "strength": "soft", "review": "ai_reviewed",
                    "reason": "AI 复核", "evidence": [{"quote": "C 需要 B"}],
                },
            },
            "count": 2,
        }, ensure_ascii=False), encoding="utf-8")
        restored = kg_edge_audit.restore_human_from_quarantine(kg, quarantine)
        assert restored["restored"] == 1 and restored["remaining"] == 1
        overrides = json.loads((kg / "overrides.json").read_text(encoding="utf-8"))
        assert "b->c" in overrides["edges"] and "c->b" not in overrides["edges"]
        result = kg_edge_audit.approve_pending(kg, min_confidence=0.9)
        assert result["approved"] == 1 and "cand_low" in result["skipped"]
        updated = kg_candidate_review.load_candidates(cand_path)
        assert next(row for row in updated if row["id"] == "cand_ok")["status"] == "approved"
        cycle_candidate = {
            "id": "cand_cycle", "type": "prerequisites_for", "source": "c", "target": "b",
            "strength": "hard", "confidence": 0.99,
            "evidence": [{"quote": "cycle"}], "reason": "cycle", "status": "pending",
        }
        rows = kg_candidate_review.load_candidates(cand_path) + [cycle_candidate]
        cand_path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        result2 = kg_edge_audit.approve_pending(kg, min_confidence=0.9)
        assert "cand_cycle" in result2["skipped"]
        assert "prereq_cycle" in result2["skipped"]["cand_cycle"]


def test_extract_textbook_figures_helpers() -> None:
    assert extract_textbook_figures.classify_role("探究光的反射规律实验") == "demonstrating_experiment"
    assert extract_textbook_figures.classify_role("例题：计算长度") == "assisting_problem_solving"
    assert extract_textbook_figures.classify_role("知识结构小结") == "summarizing_consolidating"
    assert extract_textbook_figures.classify_role("气温变化统计图") == "presenting_data"
    assert extract_textbook_figures.classify_role("生活中的温度计") == "real_life_context"
    assert extract_textbook_figures.classify_role("示意图") == "explaining_concept"
    assert extract_textbook_figures.image_quality_ok(200, 120)
    assert not extract_textbook_figures.image_quality_ok(90, 20)
    assert not extract_textbook_figures.image_quality_ok(1000, 50, max_aspect=6.0)
    structure = {"books": [{"book_id": "b", "chapters": [{"title": "章", "sections": [
        {"section_id": "b:1.1", "title": "节", "pages": [10, 12]}
    ]}]}]}
    info = extract_textbook_figures._section_for_page(structure, "b", 11)
    assert info["section_id"] == "b:1.1" and info["chapter_title"] == "章"

    class Rect:
        x0, y0, x1, y1 = 10, 10, 100, 80

    class Page:
        def get_text(self, *args, **_kwargs):
            if args and args[0] == "blocks":
                return [(10, 85, 100, 100, "图1-1 水泵示意图 正文", "block", 0)]
            return "图1-1 水泵示意图 正文"

    page = Page()
    caption, nearby = extract_textbook_figures.nearby_caption(page, Rect(), page.get_text())
    assert "图1-1" in caption and nearby

    class PageNoCaption:
        def get_text(self, *args, **_kwargs):
            if args and args[0] == "blocks":
                return []
            return "普通正文，没有编号"

    page2 = PageNoCaption()
    caption2, nearby2 = extract_textbook_figures.nearby_caption(page2, Rect(), page2.get_text())
    assert caption2 == "" and nearby2 == ""


def test_grounded_qa_cards_generation() -> None:
    card = {
        "id": "c1", "title": "正数和负数", "subject": "math", "grade": "七年级上",
        "definition": "正数大于0，负数小于0。",
        "key_points": ["0既不是正数也不是负数。", "负号不能省略。"],
        "teaching_steps": [{"step": "s"}], "example_problems": [{"question": "q"}],
        "common_mistakes": [{"wrong": "w"}], "schema_version": 1, "prerequisites": [],
    }
    node = {"id": "c1", "name": "正数和负数", "node_type": "concept", "subject": "math"}
    node2 = {"id": "c2", "name": "有理数", "node_type": "concept", "subject": "math"}
    edge = {
        "id": "e1", "type": "prerequisites_for", "source": "c2", "target": "c1",
        "review": "human_reviewed",
        "evidence": [{"book_id": "b", "section_id": "b:1", "page": 2, "quote": "先学正数和负数"}],
    }
    items = grounded_qa_cards.generate_grounded_qa(
        card, node=node, prereq_edges=[], successor_edges=[edge],
        node_by_id={"c1": node, "c2": node2},
    )
    kinds = {item["kind"] for item in items}
    assert {"definition", "key_points", "successor_grounded"} <= kinds
    assert all(item["grounded"] and item["evidence"] for item in items)
    edge_items = grounded_qa_cards.generate_graph_edge_qa([edge], {"c1": node, "c2": node2})
    assert len(edge_items) == 2
    assert any(item["kind"] == "edge_prereq" and item["answer"] == "正数和负数" for item in edge_items)
    audit = grounded_qa_cards.card_audit(
        card, node=node, prereq_edges=[], successor_edges=[edge], has_textbook_mapping=False
    )
    assert "schema_v1" in audit["flags"] and "no_card_evidence" in audit["flags"]
    assert "no_textbook_mapping" in audit["flags"] and "no_prereq_edge" in audit["flags"]


def test_apply_evidence_index_and_link_figures() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cards_dir = root / "cards" / "math"
        cards_dir.mkdir(parents=True)
        card = {
            "id": "m1", "title": "正数和负数", "subject": "math", "grade": "七年级上",
            "definition": "大于0的数叫正数，小于0的数叫负数。",
            "key_points": ["0既不是正数也不是负数。"],
            "schema_version": 1,
        }
        card_path = cards_dir / "m1.json"
        card_path.write_text(json.dumps(card, ensure_ascii=False), encoding="utf-8")
        index = {
            "items": {
                "m1": [{
                    "book_id": "b", "section_id": "b:1", "pages": [9],
                    "quote": "大于0的数叫正数，小于0的数叫负数。（p.9）0既不是正数也不是负数。",
                    "score": 3.0,
                }]
            }
        }
        index_path = root / "evidence_index.json"
        index_path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
        summary = apply_evidence_index.run(
            cards_dir=root / "cards", index_path=index_path,
            out_path=root / "report.jsonl", apply=False, min_score=0.55,
        )
        assert summary["cards_matched"] == 1 and summary["evidence_added"] == 2
        assert json.loads(card_path.read_text(encoding="utf-8")).get("schema_version") == 1
        applied = apply_evidence_index.run(
            cards_dir=root / "cards", index_path=index_path,
            out_path=root / "report.jsonl", apply=True, min_score=0.55,
        )
        assert applied["cards_upgraded"] == 1
        updated = json.loads(card_path.read_text(encoding="utf-8"))
        assert updated["schema_version"] == 2 and len(updated["evidence"]) == 2
        assert updated["evidence"][0]["section_id"] == "b:1"

        # Figure -> node 链接（核心名称直接命中）
        figure = {
            "id": "fig-1", "name": "图1-1 正数和负数", "subject": "math", "page": 9,
            "section_id": "b:1", "caption": "图1-1 正数和负数表示相反意义的量",
            "nearby_text": "正数大于0，负数小于0", "bbox": [1, 2, 3, 4],
            "source_refs": [{"book_id": "b"}],
        }
        nodes = [
            {"id": "m1", "name": "正数", "node_type": "concept"},
            {"id": "m2", "name": "负数", "node_type": "concept"},
            {"id": "m3", "name": "几何图形", "node_type": "concept"},
        ]
        links = link_figures.link_figure(
            figure,
            section_nodes=["m1", "m2", "m3"],
            node_by_id={n["id"]: n for n in nodes},
            card_texts={"m1": "正数和负数", "m3": "几何图形"},
            min_score=0.25,
        )
        assert links and any(row["target"] == "m1" for row in links)
        assert all(row["type"] == "illustrates" for row in links)
        assert links[0]["evidence"][0]["quote"].startswith("图1-1")


def main() -> int:
    tests = [
        test_textbook_structure_split_and_pages,
        test_candidate_review_roundtrip,
        test_candidate_review_ai_reviewed_status,
        test_job_queue_concurrency_and_retry,
        test_snapshot_v2_build_manifest_hashes,
        test_curriculum_bench_generate_and_score,
        test_curriculum_bench_v2_distractors_balance_and_validation,
        test_eval_curriculum_bench_validation_and_grouping,
        test_kg_edge_audit_restore_and_approve,
        test_extract_textbook_figures_helpers,
        test_grounded_qa_cards_generation,
        test_apply_evidence_index_and_link_figures,
        test_extract_and_merge_pipeline,
        test_backfill_card_evidence,
        test_snapshot_store_release_activate_rollback,
        test_kg_review_ops_overrides,
        test_cloud_job_api,
        test_snapshot_payload_id_includes_textbook_structure,
        test_textbook_pipeline_rejects_unsafe_payload_ids,
        test_job_fail_ignores_terminal_and_wrong_owner,
        test_snapshot_payload_id_covers_extra_files_and_verify_detects_corruption,
        test_taxonomy_reference_match_and_candidates,
        test_taxonomy_reference_append_candidates_idempotent,
        test_taxonomy_reference_audit_and_relaxed,
        test_taxonomy_reference_question_seeds,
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
