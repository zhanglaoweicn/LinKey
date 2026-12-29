#!/usr/bin/env python3
"""Validate the unified LinkTutor knowledge contract.

Checks:
- index points ↔ cards identity and per-card legacy + v3 contract
- v3 diagnostic error patterns, stable IDs, sources, prerequisite edges
- kgraph endpoints and prerequisite strength/type basics
- alignment pilot references and compatibility with the index
- manifest checksums, counts and card-corpus digest (stale manifest fails)

Usage:
  python scripts/validate_knowledge_assets.py
  python scripts/validate_knowledge_assets.py --strict
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from build_knowledge_cards import validate_card  # noqa: E402
from build_knowledge_manifest import build_manifest  # noqa: E402
from knowledge_contract import (  # noqa: E402
    VALID_PREREQ_STRENGTHS,
    validate_alignments,
    validate_manifest,
    validate_prerequisite_edges,
)
from prereq_lookup import build_lookup, load_prereq_lookup  # noqa: E402

DEFAULT_REPORT = ROOT / "knowledge" / "validation-report.json"


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def _card_paths(cards_dir: Path) -> list[Path]:
    return sorted(
        path for path in cards_dir.rglob("*.json")
        if path.is_file()
        and not any(part.startswith(".") for part in path.relative_to(cards_dir).parts)
    )


def validate_all(
    root: Path = ROOT,
    *,
    write_report: bool = True,
    report_path: Path | None = None,
) -> dict[str, Any]:
    knowledge = root / "knowledge"
    errors: list[str] = []
    warnings: list[str] = []

    index_path = knowledge / "k12" / "index.json"
    cards_dir = knowledge / "cards"
    nodes_path = knowledge / "kgraph" / "nodes.json"
    edges_path = knowledge / "kgraph" / "edges.json"
    alignments_path = knowledge / "alignments.json"
    manifest_path = knowledge / "manifest.json"

    index = read_json(index_path)
    points = [p for p in index.get("points") or [] if isinstance(p, dict)]
    points_by_id: dict[str, dict[str, Any]] = {}
    for point in points:
        pid = str(point.get("id") or "")
        if not pid:
            errors.append("index point 缺少 id")
            continue
        if pid in points_by_id:
            errors.append(f"index point id 重复: {pid}")
        points_by_id[pid] = point
    known_ids = set(points_by_id)

    cards: list[dict[str, Any]] = []
    card_by_id: dict[str, dict[str, Any]] = {}
    schema_versions: Counter[str] = Counter()
    for path in _card_paths(cards_dir):
        try:
            card = read_json(path)
        except (OSError, ValueError) as exc:
            errors.append(f"card JSON 无法读取: {path.relative_to(root)}: {exc}")
            continue
        if not isinstance(card, dict):
            errors.append(f"card 不是对象: {path.relative_to(root)}")
            continue
        card_id = str(card.get("id") or "")
        if not card_id:
            errors.append(f"card 缺少 id: {path.relative_to(root)}")
            continue
        if card_id in card_by_id:
            errors.append(f"card id 重复: {card_id}")
        card_by_id[card_id] = card
        cards.append(card)
        schema_versions[str(card.get("schema_version") or 1)] += 1

    for cid in sorted(set(card_by_id) - known_ids):
        errors.append(f"card 不在 index 中: {cid}")
    for pid in sorted(known_ids - set(card_by_id)):
        errors.append(f"index point 缺少 card: {pid}")

    for card in cards:
        card_id = str(card.get("id") or "")
        point = points_by_id.get(card_id)
        if point is None:
            continue
        problems = validate_card(card, point, known_ids)
        hard = [p for p in problems if not str(p).startswith("警告: ")]
        for problem in hard:
            errors.append(f"card {card_id}: {problem}")
        card_pre = [str(x) for x in (card.get("prerequisites") or []) if str(x)]
        point_pre = [str(x) for x in (point.get("prerequisites") or []) if str(x)]
        if card_pre != point_pre:
            errors.append(
                f"card {card_id}: prerequisites 与 index point 不一致 "
                f"(card={card_pre} index={point_pre})"
            )

    # ---- kgraph basics ----
    nodes_doc = read_json(nodes_path)
    nodes = nodes_doc if isinstance(nodes_doc, list) else nodes_doc.get("nodes") or []
    edges_doc = read_json(edges_path)
    edges = edges_doc if isinstance(edges_doc, list) else edges_doc.get("edges") or []
    node_ids: set[str] = set()
    for node in nodes:
        if not isinstance(node, dict):
            errors.append("kgraph node 非对象")
            continue
        nid = str(node.get("id") or "")
        if not nid:
            errors.append("kgraph node 缺少 id")
        elif nid in node_ids:
            errors.append(f"kgraph node id 重复: {nid}")
        node_ids.add(nid)
    seen_edges: set[tuple[str, str, str]] = set()
    for edge in edges:
        if not isinstance(edge, dict):
            errors.append("kgraph edge 非对象")
            continue
        etype = str(edge.get("type") or "prerequisites_for")
        source = str(edge.get("topicId") or edge.get("source") or "")
        target = str(edge.get("prerequisiteId") or edge.get("target") or "")
        if source not in node_ids or target not in node_ids:
            errors.append(f"kgraph edge 端点不存在: {etype} {source}->{target}")
        if source and source == target:
            errors.append(f"kgraph edge 自环: {source}")
        key = (etype, source, target)
        if key in seen_edges:
            errors.append(f"kgraph edge 重复: {key}")
        seen_edges.add(key)
        if etype == "prerequisites_for" and edge.get("strength") not in VALID_PREREQ_STRENGTHS:
            errors.append(f"kgraph edge strength 非法: {source}->{target} {edge.get('strength')!r}")
    errors.extend(validate_prerequisite_edges(cards, edges, known_ids))

    # 知识卡/索引里的每条先修都必须真实落在图谱边上（过审 drop 需同步清理源数据）。
    graph_prereq_pairs: set[tuple[str, str]] = set()
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        if str(edge.get("type") or "prerequisites_for") != "prerequisites_for":
            continue
        source = str(edge.get("topicId") or edge.get("source") or "")
        target = str(edge.get("prerequisiteId") or edge.get("target") or "")
        if source and target:
            graph_prereq_pairs.add((source, target))
    for card in cards:
        card_id = str(card.get("id") or "")
        for pid in card.get("prerequisites") or []:
            if str(pid) and (card_id, str(pid)) not in graph_prereq_pairs:
                errors.append(
                    f"card {card_id}: prerequisite {pid} 在图谱中缺少 prerequisites_for 边"
                )
    for node in nodes:
        if not isinstance(node, dict):
            continue
        nid = str(node.get("id") or "")
        if node.get("is_knowledge_point") is False:
            continue
        if nid and nid not in known_ids:
            errors.append(
                f"kgraph node {nid} 不在索引/卡片中，且未标记 is_knowledge_point=false"
            )
        card_id = str(node.get("card_id") or "")
        if card_id and card_id not in known_ids:
            errors.append(
                f"kgraph node {nid} 的 card_id={card_id} 不在索引/卡片中"
            )

    # 云端先修查询表必须与当前图谱边保持一致（防止陈旧产物上云）。
    lookup_path = knowledge / "kgraph" / "prereq-lookup.json"
    lookup_doc = load_prereq_lookup(lookup_path)
    expected_lookup = build_lookup(nodes, edges, set(card_by_id), now="check")
    if not lookup_path.is_file():
        errors.append("knowledge/kgraph/prereq-lookup.json 缺失（请重跑 build_prereq_lookup.py）")
    elif lookup_doc.get("entries") != expected_lookup.get("entries"):
        errors.append(
            "knowledge/kgraph/prereq-lookup.json 与当前图谱不一致（请重跑 build_prereq_lookup.py）"
        )

    # ---- alignment pilot ----
    alignments_doc: dict[str, Any] | None = None
    if alignments_path.is_file():
        alignments_doc = read_json(alignments_path)
        errors.extend(validate_alignments(alignments_doc, points_by_id))
    else:
        errors.append("knowledge/alignments.json 缺失")

    # ---- manifest + stale generated artifacts ----
    if not manifest_path.is_file():
        errors.append("knowledge/manifest.json 缺失")
        manifest: dict[str, Any] | None = None
    else:
        manifest = read_json(manifest_path)
        errors.extend(validate_manifest(
            manifest, root,
            alignments_document=alignments_doc,
            cards_dir=cards_dir,
        ))
        expected = build_manifest(root)
        if manifest != expected:
            # Keep a compact diff rather than dumping the whole manifest.
            for key in ("counts", "coverage", "files", "cards"):
                if manifest.get(key) != expected.get(key):
                    errors.append(f"manifest.{key} 与当前数据不一致（请重跑 build_knowledge_manifest.py --write）")

    # ---- local bundle metadata (sync/status reads this file) ----
    snapshot_path = knowledge / "snapshot.json"
    if snapshot_path.is_file():
        try:
            snapshot = read_json(snapshot_path)
        except (OSError, ValueError) as exc:
            errors.append(f"knowledge/snapshot.json 无法读取: {exc}")
            snapshot = None
        if isinstance(snapshot, dict):
            counts = snapshot.get("counts") if isinstance(snapshot.get("counts"), dict) else {}
            expected_counts = {
                "cards": len(card_by_id),
                "knowledge_points": len(points_by_id),
                "kgraph_nodes": len(node_ids),
                "kgraph_edges": len(edges),
            }
            if alignments_doc is not None:
                expected_counts["alignments"] = len(alignments_doc.get("alignments") or [])
            for key, want in expected_counts.items():
                if key in counts and counts.get(key) != want:
                    errors.append(
                        f"knowledge/snapshot.json counts.{key}={counts.get(key)} 与当前数据 {want} 不一致"
                    )

    # ---- non-fatal coverage summary ----
    v3_cards = sum(1 for card in cards if int(card.get("schema_version") or 1) >= 3)
    with_evidence = sum(1 for card in cards if card.get("evidence"))
    with_diagnostic = sum(
        1 for card in cards if isinstance(card.get("diagnostic"), dict)
        and card["diagnostic"].get("error_patterns")
    )
    if schema_versions.get("1", 0):
        warnings.append(f"{schema_versions['1']} 张卡仍为 schema v1")
    # 教材 evidence 只对有教材映射的卡可生成；无映射的卡没有对应教材文本，
    # 不计为“缺 evidence”，只对映射内缺口告警（可在 manifest 覆盖率中查看总数）。
    mappings_path = knowledge / "textbook" / "mappings.json"
    mapped_ids: set[str] = set()
    if mappings_path.is_file():
        try:
            mappings_doc = read_json(mappings_path)
            for item in (mappings_doc.get("items") or []) if isinstance(mappings_doc, dict) else []:
                if not isinstance(item, dict):
                    continue
                pid = str(item.get("kp_id") or item.get("card_id") or "")
                if pid:
                    mapped_ids.add(pid)
        except (OSError, ValueError):
            pass
    mapped_missing_evidence = sorted(
        cid for cid in mapped_ids
        if cid in card_by_id and not card_by_id[cid].get("evidence")
    )
    if mapped_missing_evidence:
        warnings.append(
            f"{len(mapped_missing_evidence)} 张有教材映射的卡尚无 evidence"
        )
    if not mapped_ids and with_evidence < len(cards):
        warnings.append(f"{len(cards) - with_evidence} 张卡尚无教材 evidence")
    if v3_cards < len(cards):
        warnings.append(f"{len(cards) - v3_cards} 张卡尚无 v3 诊断结构")

    report = {
        "generated_by": "scripts/validate_knowledge_assets.py",
        "ok": not errors,
        "summary": {
            "points": len(points_by_id),
            "cards": len(card_by_id),
            "card_schema_versions": dict(sorted(schema_versions.items())),
            "cards_with_v3_diagnostic": with_diagnostic,
            "cards_with_evidence": with_evidence,
            "cards_with_textbook_mapping": len(mapped_ids) if mapped_ids else None,
            "mapped_cards_missing_evidence": len(mapped_missing_evidence),
            "kgraph_nodes": len(node_ids),
            "kgraph_edges": len(edges),
            "alignments": len((alignments_doc or {}).get("alignments") or []),
            "errors": len(errors),
            "warnings": len(warnings),
        },
        "errors": errors,
        "warnings": warnings,
    }
    target = report_path or (knowledge / "validation-report.json")
    if write_report:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8", newline="\n") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验 LinkTutor 知识资产契约")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--strict", action="store_true", help="warning 也视为失败")
    parser.add_argument("--no-report", action="store_true", help="不写 validation-report.json")
    args = parser.parse_args(argv)
    report = validate_all(args.root, write_report=not args.no_report)
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    for error in report["errors"][:30]:
        print(f"[knowledge] ERROR {error}", file=sys.stderr)
    if len(report["errors"]) > 30:
        print(f"[knowledge] ... 其余 {len(report['errors']) - 30} 条见 validation-report.json", file=sys.stderr)
    if report["errors"]:
        return 1
    if args.strict and report["warnings"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
