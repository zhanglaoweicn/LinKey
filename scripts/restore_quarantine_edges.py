#!/usr/bin/env python3
"""Deterministic, fail-closed restoration of high-confidence quarantine edges.

The quarantine holds taxonomy-reference prerequisite edges (AI-reviewed but
without textbook quote evidence). This batch restores only edges that pass
all structural gates:
- endpoints exist and differ;
- edge type/strength legal;
- confidence >= threshold (default 0.95);
- evidence list is non-empty;
- prerequisite grade is not later than the dependent node;
- no duplicate edge;
- no prerequisite/is_a cycle introduced.

Every decision is written to a ledger; rejected edges stay in quarantine with
their blockers. Restored edges enter overrides.json with provenance
``taxonomy_reference_restore`` and review status ``ai_reviewed``.

Usage:
  python scripts/restore_quarantine_edges.py --dry-run
  python scripts/restore_quarantine_edges.py --apply
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_KGRAPH = ROOT / "knowledge" / "kgraph"
DEFAULT_QUARANTINE = ROOT / "knowledge" / "review" / "taxonomy-reference" / "overrides-candidates.json"
DEFAULT_REPORT = ROOT / "knowledge" / "review" / "taxonomy-reference" / "restore-batch-20261221.json"
BATCH_ID = "2026-12-21-safe-restore"

VALID_REVIEW = {"seed", "ai_reviewed", "human_reviewed", "revoked"}


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _endpoints(edge: dict[str, Any]) -> tuple[str, str]:
    source = edge.get("topicId") or edge.get("source") or ""
    target = edge.get("prerequisiteId") or edge.get("target") or ""
    return str(source).strip(), str(target).strip()


def _has_path(adjacency: dict[str, set[str]], start: str, goal: str) -> bool:
    if start == goal:
        return True
    seen = {start}
    queue = deque([start])
    while queue:
        current = queue.popleft()
        for nxt in adjacency.get(current, ()):
            if nxt == goal:
                return True
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
    return False


def _override_edges(overrides: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for key, value in (overrides.get("edges") or {}).items() if isinstance(overrides, dict) else []:
        if not isinstance(value, dict) or "->" not in str(key):
            continue
        source, target = [part.strip() for part in str(key).split("->", 1)]
        row = dict(value)
        row["source"] = source
        row["target"] = target
        row["topicId"] = source
        row["prerequisiteId"] = target
        out.append(row)
    return out


def _check_candidate(
    key: str,
    row: dict[str, Any],
    *,
    node_by_id: dict[str, dict[str, Any]],
    existing_keys: set[tuple[str, str, str]],
    prereq_adjacency: dict[str, set[str]],
    is_a_adjacency: dict[str, set[str]],
    min_confidence: float,
) -> tuple[bool, list[str]]:
    blockers: list[str] = []
    if "->" not in key:
        return False, ["bad_key"]
    source, target = [part.strip() for part in key.split("->", 1)]
    edge_type = str(row.get("type") or "prerequisites_for")
    if not source or not target:
        blockers.append("missing_endpoint")
    elif source == target:
        blockers.append("self_loop")
    elif source not in node_by_id or target not in node_by_id:
        blockers.append("unknown_endpoint")
    if edge_type not in {"prerequisites_for", "is_a"}:
        blockers.append("unsupported_type")
    if row.get("strength") not in {"hard", "soft"}:
        blockers.append("invalid_strength")
    if not row.get("evidence"):
        blockers.append("missing_evidence")
    try:
        confidence = float(row.get("confidence") or 0)
    except (TypeError, ValueError):
        confidence = 0.0
    if confidence < min_confidence:
        blockers.append("low_confidence")
    if (edge_type, source, target) in existing_keys:
        blockers.append("duplicate_edge")
    if edge_type in {"prerequisites_for", "is_a"} and source in node_by_id and target in node_by_id:
        topic = node_by_id.get(source) or {}
        pre = node_by_id.get(target) or {}
        topic_order = topic.get("grade_order")
        pre_order = pre.get("grade_order")
        if topic_order is not None and pre_order is not None:
            topic_sem = topic.get("semester")
            pre_sem = pre.get("semester")
            if (pre_order, pre_sem if pre_sem is not None else 0) > (
                topic_order, topic_sem if topic_sem is not None else 0
            ):
                blockers.append("grade_order")
    if edge_type == "prerequisites_for" and source in node_by_id and target in node_by_id:
        if _has_path(prereq_adjacency, target, source):
            blockers.append("prereq_cycle")
    if edge_type == "is_a" and source in node_by_id and target in node_by_id:
        if _has_path(is_a_adjacency, target, source):
            blockers.append("is_a_cycle")
    return (not blockers), blockers


def restore(
    *,
    kgraph_dir: Path = DEFAULT_KGRAPH,
    quarantine_path: Path = DEFAULT_QUARANTINE,
    report_path: Path = DEFAULT_REPORT,
    min_confidence: float = 0.95,
    dry_run: bool = True,
) -> dict[str, Any]:
    nodes = read_json(kgraph_dir / "nodes.json", [])
    edges = read_json(kgraph_dir / "edges.json", [])
    overrides = read_json(kgraph_dir / "overrides.json", {})
    quarantine = read_json(quarantine_path, {})
    if not isinstance(nodes, list) or not isinstance(edges, list):
        raise ValueError("nodes.json / edges.json 格式无效")
    node_by_id = {str(n.get("id")): n for n in nodes if isinstance(n, dict) and n.get("id")}
    existing_keys: set[tuple[str, str, str]] = {
        (str(e.get("type") or "prerequisites_for"), *_endpoints(e))
        for e in edges if isinstance(e, dict)
    }
    for edge in _override_edges(overrides):
        existing_keys.add((str(edge.get("type") or "prerequisites_for"), str(edge.get("source")), str(edge.get("target"))))

    prereq_adjacency: dict[str, set[str]] = defaultdict(set)
    is_a_adjacency: dict[str, set[str]] = defaultdict(set)
    for edge in list(edges) + _override_edges(overrides):
        if not isinstance(edge, dict):
            continue
        etype = str(edge.get("type") or "prerequisites_for")
        src, dst = _endpoints(edge)
        if not src or not dst:
            continue
        if etype == "prerequisites_for":
            prereq_adjacency[src].add(dst)
        elif etype == "is_a":
            is_a_adjacency[src].add(dst)

    q_edges = quarantine.get("edges") if isinstance(quarantine, dict) else {}
    if not isinstance(q_edges, dict):
        q_edges = {}
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    remaining: dict[str, Any] = {}
    for key in sorted(q_edges):
        row = q_edges[key]
        if not isinstance(row, dict):
            remaining[key] = row
            rejected.append({"key": key, "blockers": ["invalid_row"]})
            continue
        ok, blockers = _check_candidate(
            key,
            row,
            node_by_id=node_by_id,
            existing_keys=existing_keys,
            prereq_adjacency=prereq_adjacency,
            is_a_adjacency=is_a_adjacency,
            min_confidence=min_confidence,
        )
        if not ok:
            remaining[key] = row
            rejected.append({"key": key, "blockers": blockers})
            continue
        source, target = [part.strip() for part in key.split("->", 1)]
        edge_type = str(row.get("type") or "prerequisites_for")
        accepted.append({
            "key": key,
            "type": edge_type,
            "source": source,
            "target": target,
            "strength": row.get("strength"),
            "confidence": row.get("confidence"),
            "reason": row.get("reason") or "",
            "evidence": row.get("evidence") or [],
        })
        existing_keys.add((edge_type, source, target))
        if edge_type == "prerequisites_for":
            prereq_adjacency[source].add(target)
        elif edge_type == "is_a":
            is_a_adjacency[source].add(target)

    if not dry_run and accepted:
        out_overrides = overrides if isinstance(overrides, dict) else {}
        override_edges = out_overrides.get("edges")
        if not isinstance(override_edges, dict):
            override_edges = {}
            out_overrides["edges"] = override_edges
        for row in accepted:
            entry = {
                "type": row["type"],
                "strength": row["strength"],
                "reason": row["reason"]
                or f"外部参考边确定性复核通过（confidence={row['confidence']}）",
                "review": "ai_reviewed",
                "source_method": "taxonomy_reference_restore",
                "confidence": row["confidence"],
                "evidence": row["evidence"],
                "restore_batch": BATCH_ID,
            }
            override_edges[row["key"]] = entry
        out_overrides.setdefault(
            "_note",
            "人审覆盖层。roots: {节点id: 成为入口的理由}；edges: {\"source->target\": {...}}。",
        )
        write_json(kgraph_dir / "overrides.json", out_overrides)
        quarantine["edges"] = remaining
        quarantine["count"] = len(remaining)
        quarantine["last_restore_batch"] = {
            "id": BATCH_ID,
            "restored": len(accepted),
            "remaining": len(remaining),
        }
        write_json(quarantine_path, quarantine)
        report = {
            "schema_version": 1,
            "batch": BATCH_ID,
            "generated_by": "scripts/restore_quarantine_edges.py",
            "min_confidence": min_confidence,
            "accepted": len(accepted),
            "rejected": len(rejected),
            "remaining": len(remaining),
            "accepted_edges": accepted,
            "rejected_edges": rejected,
            "target": str(quarantine_path),
            "overrides": str(kgraph_dir / "overrides.json"),
        }
        write_json(report_path, report)
    else:
        report = {
            "schema_version": 1,
            "batch": BATCH_ID,
            "generated_by": "scripts/restore_quarantine_edges.py",
            "dry_run": bool(dry_run),
            "min_confidence": min_confidence,
            "accepted": len(accepted),
            "rejected": len(rejected),
            "remaining": len(remaining),
            "accepted_edges": accepted,
            "rejected_edges": rejected,
        }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="严格恢复隔离区高置信先修边")
    parser.add_argument("--kgraph-dir", type=Path, default=DEFAULT_KGRAPH)
    parser.add_argument("--quarantine", type=Path, default=DEFAULT_QUARANTINE)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--min-confidence", type=float, default=0.95)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    report = restore(
        kgraph_dir=args.kgraph_dir,
        quarantine_path=args.quarantine,
        report_path=args.report,
        min_confidence=args.min_confidence,
        dry_run=not args.apply,
    )
    print(json.dumps({k: v for k, v in report.items() if k not in {"accepted_edges", "rejected_edges"}}, ensure_ascii=False, indent=2))
    print("sample accepted:", [row["key"] for row in report["accepted_edges"][:8]])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
