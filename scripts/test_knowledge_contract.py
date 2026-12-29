#!/usr/bin/env python3
"""Tests for the P0 knowledge contract, alignment pilot, manifest, and v3 upgrade.

Run standalone: python scripts/test_knowledge_contract.py
"""

from __future__ import annotations

import copy
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import add_curated_knowledge_batch  # noqa: E402
import build_knowledge_alignments  # noqa: E402
import build_knowledge_manifest  # noqa: E402
import knowledge_contract  # noqa: E402
import reconcile_prerequisites  # noqa: E402
import restore_quarantine_edges  # noqa: E402
import upgrade_cards_v3  # noqa: E402
from build_knowledge_cards import validate_card  # noqa: E402


def _sample_point() -> dict:
    return {
        "id": "math-t1",
        "subject": "math",
        "stage": "junior",
        "grade": "七年级上",
        "chapter": "有理数",
        "title": "正数和负数：用相反意义理解符号",
        "definition_hint": "正数大于0，负数小于0。",
        "prerequisites": [],
        "visual_needs": ["number-line"],
        "review": "seed",
        "priority": "",
        "book_id": "b1",
        "book_label": "人教版 · 七年级上册",
        "textbook": "人教版",
        "section": "1.1 正数和负数",
        "source": "测试",
    }


def _sample_card() -> dict:
    return {
        "id": "math-t1",
        "subject": "math",
        "grade": "七年级上",
        "chapter": "有理数",
        "title": "正数和负数：用相反意义理解符号",
        "definition": "正数表示高于基准的量，负数表示低于基准的量。",
        "key_points": ["0既不是正数也不是负数。", "负号表示与正方向相反的意义。"],
        "prerequisites": ["math-t0"],
        "teaching_steps": [
            {"step": "定基准", "detail": "先确定0对应的基准。", "visual": "number-line"},
            {"step": "定方向", "detail": "规定正方向，再给数量配符号。", "visual": "number-line"},
            {"step": "检验", "detail": "用相反意义的量检验符号。", "visual": "table"},
        ],
        "common_mistakes": [
            {"wrong": "把0当成正数", "why": "忽略0既不是正数也不是负数。", "fix": "回到数轴，指出0是正负分界。"},
            {"wrong": "计算时漏写负号", "why": "粗心导致符号丢失。", "fix": "最后一步检查符号与单位。"},
        ],
        "hints_ladder": ["先找基准", "再定正方向", "最后检查符号"],
        "example_problems": [
            {
                "question": "水位上升3米记作+3米，下降2米记作什么？",
                "answer": "-2米",
                "steps": ["确定上升为正方向。", "下降与上升相反，所以为负。", "写单位米。"],
                "check": "下降2米与+2米意义相反，符号与数值均合理。",
                "variants": ["下降5米记作什么？（-5米）"],
            }
        ],
        "visual_needs": ["number-line", "table"],
        "source": "自写讲义；测试",
        "schema_version": 1,
        "review": "seed",
        "meta": {"generated_by": "test"},
    }


def _sample_index() -> dict:
    p1 = _sample_point()
    p2 = {
        **p1,
        "id": "physics-t1",
        "subject": "physics",
        "title": "速度",
        "book_label": "人教版 · 八年级上册",
        "book_id": "b2",
        "textbook": "人教版",
        "chapter": "机械运动",
        "section": "1.1 长度和时间的测量",
    }
    p3 = {
        **p1,
        "id": "geography-t1",
        "subject": "geography",
        "title": "地球和地图",
        "book_label": "人教版 · 八年级上册",
        "book_id": "b3",
        "chapter": "地球",
        "section": "1.1 地球",
    }
    return {"points": [p1, p2, p3]}


def test_v3_upgrade_derives_structured_fields_and_is_idempotent() -> None:
    card = _sample_card()
    point = _sample_point()
    known = {"math-t1", "math-t0"}
    edges = {
        ("math-t1", "math-t0"): {
            "strength": "hard", "review": "human_reviewed",
            "reason": "先认识数轴再学相反意义的量",
        }
    }
    updated = upgrade_cards_v3.upgrade_card(card, edges_by_pair=edges)
    assert updated["schema_version"] == 3
    assert updated["knowledge_type"] in knowledge_contract.KNOWLEDGE_TYPES
    assert updated["mastery_evidence"]
    assert updated["diagnostic"]["prompt"]
    assert set(updated["diagnostic"]["response_levels"]) == {"gap", "partial", "full"}
    assert len(updated["diagnostic"]["error_patterns"]) == 2
    assert updated["diagnostic"]["error_patterns"][1]["kind"] == "performance"
    assert all(p.get("id") for p in updated["teaching_steps"])
    assert all(p.get("id") for p in updated["common_mistakes"])
    assert all(p.get("id") for p in updated["example_problems"])
    assert updated["prerequisite_edges"][0]["strength"] == "hard"
    assert knowledge_contract.validate_card_v3(updated, known_ids=known) == []
    assert not [e for e in validate_card(updated, point, known) if not e.startswith("警告: ")]

    # Stable IDs and diagnostics survive a second pass unchanged.
    again = upgrade_cards_v3.upgrade_card(updated, edges_by_pair=edges)
    assert again["diagnostic"] == updated["diagnostic"]
    assert again["teaching_steps"] == updated["teaching_steps"]
    assert again["common_mistakes"] == updated["common_mistakes"]
    assert again["example_problems"] == updated["example_problems"]


def test_v3_validation_rejects_bad_diagnostic_and_reteach() -> None:
    card = upgrade_cards_v3.upgrade_card(_sample_card(), edges_by_pair={})
    bad = copy.deepcopy(card)
    bad["diagnostic"]["error_patterns"][0]["kind"] = "not-a-kind"
    bad["diagnostic"]["error_patterns"][0]["reteach_prerequisite_id"] = "math-nope"
    errors = knowledge_contract.validate_card_v3(bad, known_ids={"math-t1", "math-t0"})
    assert any("kind" in e for e in errors)
    assert any("不存在" in e for e in errors)


def test_alignment_builder_filters_by_subject_and_rejects_mismatch() -> None:
    index = _sample_index()
    document = build_knowledge_alignments.build_document(
        index,
        pilot_specs=(("physics", "人教版 · 八年级上册"),),
        version="test",
    )
    # Same book label in geography must not leak into the physics pilot.
    assert [row["pointId"] for row in document["alignments"]] == ["physics-t1"]
    points_by_id = {p["id"]: p for p in index["points"]}
    assert knowledge_contract.validate_alignments(document, points_by_id) == []
    broken = copy.deepcopy(document)
    broken["alignments"][0]["grade"] = "九年级上"
    errors = knowledge_contract.validate_alignments(broken, points_by_id)
    assert any("grade" in e for e in errors)
    # Duplicate context identity fails.
    duplicate = copy.deepcopy(document)
    duplicate["alignments"].append(copy.deepcopy(duplicate["alignments"][0]))
    assert any("重复" in e for e in knowledge_contract.validate_alignments(duplicate, points_by_id))


def test_manifest_checksums_detect_stale_card_and_alignment() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "knowledge" / "k12").mkdir(parents=True)
        (root / "knowledge" / "kgraph").mkdir(parents=True)
        (root / "knowledge" / "cards" / "math").mkdir(parents=True)
        index = _sample_index()
        (root / "knowledge" / "k12" / "index.json").write_text(
            json.dumps(index, ensure_ascii=False), encoding="utf-8"
        )
        (root / "knowledge" / "kgraph" / "nodes.json").write_text(
            json.dumps([{"id": "math-t1"}], ensure_ascii=False), encoding="utf-8"
        )
        (root / "knowledge" / "kgraph" / "edges.json").write_text("[]", encoding="utf-8")
        doc = build_knowledge_alignments.build_document(
            index, pilot_specs=(("physics", "人教版 · 八年级上册"),), version="test"
        )
        (root / "knowledge" / "alignments.json").write_text(
            json.dumps(doc, ensure_ascii=False), encoding="utf-8"
        )
        card = _sample_card()
        (root / "knowledge" / "cards" / "math" / "math-t1.json").write_text(
            json.dumps(card, ensure_ascii=False), encoding="utf-8"
        )
        # Hidden state files are not part of the card corpus.
        (root / "knowledge" / "cards" / ".build-state.json").write_text("{}", encoding="utf-8")

        manifest = build_knowledge_manifest.build_manifest(root)
        assert manifest["counts"]["cards"] == 1
        assert manifest["cards"]["files"] == 1
        assert manifest["counts"]["alignments"] == 1
        errors = knowledge_contract.validate_manifest(
            manifest, root, alignments_document=doc, cards_dir=root / "knowledge" / "cards"
        )
        assert errors == []

        # Mutating a card makes both the corpus digest and manifest stale.
        changed = copy.deepcopy(card)
        changed["title"] += " changed"
        (root / "knowledge" / "cards" / "math" / "math-t1.json").write_text(
            json.dumps(changed, ensure_ascii=False), encoding="utf-8"
        )
        errors = knowledge_contract.validate_manifest(
            manifest, root, alignments_document=doc, cards_dir=root / "knowledge" / "cards"
        )
        assert any("cards.sha256" in e for e in errors)

        # Changing the alignment count without regenerating manifest fails.
        doc2 = copy.deepcopy(doc)
        doc2["alignments"] = []
        errors = knowledge_contract.validate_manifest(
            manifest, root, alignments_document=doc2, cards_dir=root / "knowledge" / "cards"
        )
        assert any("alignments" in e for e in errors)


def test_manifest_generation_is_deterministic() -> None:
    root = Path(tempfile.mkdtemp())
    try:
        (root / "knowledge" / "k12").mkdir(parents=True)
        (root / "knowledge" / "kgraph").mkdir(parents=True)
        (root / "knowledge" / "cards" / "math").mkdir(parents=True)
        index = _sample_index()
        (root / "knowledge" / "k12" / "index.json").write_text(
            json.dumps(index, ensure_ascii=False), encoding="utf-8"
        )
        (root / "knowledge" / "kgraph" / "nodes.json").write_text("[]", encoding="utf-8")
        (root / "knowledge" / "kgraph" / "edges.json").write_text("[]", encoding="utf-8")
        (root / "knowledge" / "cards" / "math" / "math-t1.json").write_text(
            json.dumps(_sample_card(), ensure_ascii=False), encoding="utf-8"
        )
        out = root / "knowledge" / "manifest.json"
        first = build_knowledge_manifest.run(root=root, out_path=out, write=True)
        assert first["write"] is True
        payload1 = out.read_bytes()
        second = build_knowledge_manifest.run(root=root, out_path=out, write=False)
        assert second["changed"] is False and out.read_bytes() == payload1
    finally:
        import shutil
        shutil.rmtree(root, ignore_errors=True)


def test_alignment_section_scope_rows_validate() -> None:
    index = _sample_index()
    structure = {
        "books": [{
            "book_id": "pep_math_7a_2024", "title": "义务教育教科书·数学七年级上册",
            "edition": "人教版2024新版", "subject": "math", "stage": "junior", "grade": "七年级上",
            "chapters": [{"title": "第一章 有理数", "sections": [
                {"section_id": "pep_math_7a_2024:1.1", "title": "1.1 正数和负数"}
            ]}],
        }]
    }
    mappings = {"items": [{
        "kp_id": "math-t1", "card_id": "math-t1", "book_id": "pep_math_7a_2024",
        "section_id": "pep_math_7a_2024:1.1", "pages": [2, 3], "score": 1.8,
    }]}
    doc = build_knowledge_alignments.build_document(
        index, pilot_specs=(), structure=structure, mappings=mappings, version="test"
    )
    assert len(doc["alignments"]) == 1
    row = doc["alignments"][0]
    assert row["scope"] == "textbook_section" and row["sectionId"].startswith("pep_math_7a_2024:")
    assert knowledge_contract.validate_alignments(doc, {p["id"]: p for p in index["points"]}) == []


def test_restore_quarantine_edges_strict_gates() -> None:
    with tempfile.TemporaryDirectory() as td:
        kg = Path(td) / "kgraph"
        review = Path(td) / "review"
        kg.mkdir(parents=True)
        review.mkdir(parents=True)
        nodes = [
            {"id": "a", "subject": "math", "grade_order": 7, "semester": 0, "node_type": "concept"},
            {"id": "b", "subject": "math", "grade_order": 8, "semester": 0, "node_type": "concept"},
            {"id": "c", "subject": "math", "grade_order": 9, "semester": 0, "node_type": "concept"},
        ]
        edges = [{
            "id": "e0", "type": "prerequisites_for", "source": "b", "target": "a",
            "strength": "hard", "review": "human_reviewed", "topicId": "b", "prerequisiteId": "a",
        }]
        quarantine = {"edges": {
            "c->b": {"type": "prerequisites_for", "strength": "hard", "confidence": 0.99,
                     "reason": "valid", "review": "ai_reviewed", "evidence": [{"upstream_reason": "ok"}]},
            "c->a": {"type": "prerequisites_for", "strength": "soft", "confidence": 0.6,
                     "reason": "low conf", "review": "ai_reviewed", "evidence": [{"upstream_reason": "low"}]},
            "a->c": {"type": "prerequisites_for", "strength": "hard", "confidence": 0.99,
                     "reason": "cycle", "review": "ai_reviewed", "evidence": [{"upstream_reason": "cycle"}]},
            "a->b": {"type": "prerequisites_for", "strength": "hard", "confidence": 0.99,
                     "reason": "duplicate", "review": "ai_reviewed", "evidence": [{"upstream_reason": "dup"}]},
        }}
        (kg / "nodes.json").write_text(json.dumps(nodes), encoding="utf-8")
        (kg / "edges.json").write_text(json.dumps(edges), encoding="utf-8")
        (kg / "overrides.json").write_text(json.dumps({"edges": {}}), encoding="utf-8")
        qpath = review / "candidates.json"
        qpath.write_text(json.dumps(quarantine, ensure_ascii=False), encoding="utf-8")
        report = restore_quarantine_edges.restore(
            kgraph_dir=kg, quarantine_path=qpath, report_path=review / "report.json",
            min_confidence=0.95, dry_run=True,
        )
        assert report["accepted"] == 1 and report["rejected"] == 3
        assert not (review / "report.json").exists()
        report = restore_quarantine_edges.restore(
            kgraph_dir=kg, quarantine_path=qpath, report_path=review / "report.json",
            min_confidence=0.95, dry_run=False,
        )
        assert report["accepted"] == 1 and report["remaining"] == 3
        overrides = json.loads((kg / "overrides.json").read_text(encoding="utf-8"))
        assert overrides["edges"]["c->b"]["review"] == "ai_reviewed"
        assert overrides["edges"]["c->b"]["source_method"] == "taxonomy_reference_restore"
        remaining = json.loads(qpath.read_text(encoding="utf-8"))
        assert set(remaining["edges"]) == {"c->a", "a->c", "a->b"}


def test_curated_gap_batch_is_valid_and_idempotent() -> None:
    report = add_curated_knowledge_batch.build(dry_run=True)
    assert report["errors"] == []
    # After the batch is applied, a rerun should plan no new points.
    assert report["planned_new"] == 0
    assert report["batch_size"] >= 20


def test_reconcile_prerequisites_applies_drops_and_syncs_index() -> None:
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "knowledge" / "k12").mkdir(parents=True)
        (root / "knowledge" / "kgraph").mkdir(parents=True)
        (root / "knowledge" / "cards" / "math").mkdir(parents=True)
        cards = {
            "a": {"id": "a", "prerequisites": ["b", "c"], "prerequisite_edges": [
                {"id": "b", "strength": "unreviewed", "review": "seed"},
                {"id": "c", "strength": "unreviewed", "review": "seed"},
            ]},
            "b": {"id": "b", "prerequisites": []},
            "c": {"id": "c", "prerequisites": []},
        }
        for cid, card in cards.items():
            (root / "knowledge" / "cards" / "math" / f"{cid}.json").write_text(
                json.dumps(card, ensure_ascii=False), encoding="utf-8"
            )
        index = {"points": [
            {"id": "a", "prerequisites": ["b", "c"]},
            {"id": "b", "prerequisites": []},
            {"id": "c", "prerequisites": []},
        ]}
        (root / "knowledge" / "k12" / "index.json").write_text(
            json.dumps(index, ensure_ascii=False), encoding="utf-8"
        )
        (root / "knowledge" / "kgraph" / "overrides.json").write_text(
            json.dumps({"edges": {"a->c": {"drop": True}}}), encoding="utf-8"
        )
        report = reconcile_prerequisites.reconcile(root=root, apply=True)
        assert report["counts"]["errors"] == 0
        assert report["counts"]["dropped_card_links"] == 1
        card_a = json.loads((root / "knowledge" / "cards" / "math" / "a.json").read_text(encoding="utf-8"))
        assert card_a["prerequisites"] == ["b"]
        assert [e["id"] for e in card_a["prerequisite_edges"]] == ["b"]
        idx_a = json.loads((root / "knowledge" / "k12" / "index.json").read_text(encoding="utf-8"))["points"][0]
        assert idx_a["prerequisites"] == ["b"]
        again = reconcile_prerequisites.reconcile(root=root, apply=True)
        assert again["counts"]["cards_changed"] == 0
        assert again["counts"]["points_changed"] == 0


def main() -> int:
    tests = [
        test_v3_upgrade_derives_structured_fields_and_is_idempotent,
        test_v3_validation_rejects_bad_diagnostic_and_reteach,
        test_alignment_builder_filters_by_subject_and_rejects_mismatch,
        test_alignment_section_scope_rows_validate,
        test_manifest_checksums_detect_stale_card_and_alignment,
        test_manifest_generation_is_deterministic,
        test_restore_quarantine_edges_strict_gates,
        test_curated_gap_batch_is_valid_and_idempotent,
        test_reconcile_prerequisites_applies_drops_and_syncs_index,
    ]
    for test in tests:
        test()
        print(f"ok - {test.__name__}")
    print(f"{len(tests)} passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
