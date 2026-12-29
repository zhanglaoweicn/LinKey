#!/usr/bin/env python3
"""K12 图谱边质量审计 / 候选边晋级工具。

目标：在补边前先把已有数据说清楚，避免把无证据或会造成环的边静默写入产线。

能力：
- ``stats``：汇总节点/边类型、审核状态、证据覆盖率、候选边分布与隔离区状态；
- ``restore-human``：把隔离区中仍为 ``human_reviewed`` 且有教材原文证据的边恢复到
  ``overrides.json``（不恢复纯 AI 复核边）；
- ``approve-pending``：对 pending 候选边做严格确定性校验后晋级为 ``ai_reviewed``：
  端点存在且类型合法、有原文 quote 证据、无重复、不制造先修环/分类环；
- 输出 ``audit-report.json`` 供追踪表和后续复核队列使用。

用法：
  python scripts/kg_edge_audit.py stats
  python scripts/kg_edge_audit.py restore-human
  python scripts/kg_edge_audit.py approve-pending --min-confidence 0.9 --dry-run
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter, defaultdict, deque
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import kg_candidate_review  # noqa: E402
import validate_kgraph  # noqa: E402

DEFAULT_KGRAPH = ROOT / "knowledge" / "kgraph"
DEFAULT_QUARANTINE = ROOT / "knowledge" / "review" / "taxonomy-reference" / "overrides-candidates.json"

REVIEW_ORDER = {"seed": 0, "unreviewed": 0, "ai_reviewed": 1, "human_reviewed": 2}
PREREQ_TYPES = {"prerequisites_for", "is_a"}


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


def _edge_endpoints(edge: dict[str, Any]) -> tuple[str, str]:
    source = edge.get("topicId") or edge.get("source") or ""
    target = edge.get("prerequisiteId") or edge.get("target") or ""
    return str(source).strip(), str(target).strip()


def _evidence_quotes(evidence: Any) -> list[str]:
    if not isinstance(evidence, list):
        return []
    quotes: list[str] = []
    for item in evidence:
        if isinstance(item, dict):
            quote = str(item.get("quote") or item.get("text") or "").strip()
            if quote:
                quotes.append(quote)
    return quotes


def _endpoint_types_ok(
    edge_type: str,
    source: str,
    target: str,
    node_by_id: dict[str, dict[str, Any]],
) -> bool:
    if source not in node_by_id or target not in node_by_id:
        return False
    allowed = validate_kgraph.RELATION_ENDPOINT_TYPES.get(edge_type)
    if not allowed:
        return True
    source_type = str(node_by_id[source].get("node_type") or "concept")
    target_type = str(node_by_id[target].get("node_type") or "concept")
    return source_type in allowed[0] and target_type in allowed[1]


def _has_path(adjacency: dict[str, set[str]], start: str, goal: str) -> bool:
    if start == goal:
        return True
    seen = {start}
    queue = deque([start])
    while queue:
        node = queue.popleft()
        for neighbor in adjacency.get(node, ()):
            if neighbor == goal:
                return True
            if neighbor not in seen:
                seen.add(neighbor)
                queue.append(neighbor)
    return False


def _override_edges(overrides: dict[str, Any]) -> list[dict[str, Any]]:
    """把 overrides.json 的 edges 映射还原为带端点的边字典，供环检查和邻接使用。"""
    out: list[dict[str, Any]] = []
    for key, override in (overrides.get("edges") or {}).items() if isinstance(overrides, dict) else []:
        if not isinstance(override, dict) or "->" not in str(key):
            continue
        source, target = [part.strip() for part in str(key).split("->", 1)]
        if not source or not target:
            continue
        row = dict(override)
        row["source"] = source
        row["target"] = target
        row["topicId"] = source
        row["prerequisiteId"] = target
        out.append(row)
    return out


def _relation_adjacency(
    edges: list[dict[str, Any]],
    edge_type: str,
) -> dict[str, set[str]]:
    adjacency: dict[str, set[str]] = defaultdict(set)
    for edge in edges:
        if not isinstance(edge, dict) or str(edge.get("type") or "prerequisites_for") != edge_type:
            continue
        src, dst = _edge_endpoints(edge)
        if src and dst:
            adjacency[src].add(dst)
    return adjacency


def candidate_recommendation(
    candidate: dict[str, Any],
    *,
    node_by_id: dict[str, dict[str, Any]],
    existing_keys: set[tuple[str, str, str]],
    prereq_adjacency: dict[str, set[str]],
    is_a_adjacency: dict[str, set[str]],
    min_confidence: float = 0.9,
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    edge_type = str(candidate.get("type") or "")
    source, target = str(candidate.get("source") or "").strip(), str(candidate.get("target") or "").strip()
    if edge_type not in kg_candidate_review.VALID_EDGE_TYPES:
        reasons.append("invalid_edge_type")
    if not source or not target:
        reasons.append("missing_endpoint")
    elif source == target:
        reasons.append("self_loop")
    elif source not in node_by_id or target not in node_by_id:
        reasons.append("unknown_endpoint")
    elif not _endpoint_types_ok(edge_type, source, target, node_by_id):
        reasons.append("endpoint_type_mismatch")
    if (edge_type, source, target) in existing_keys:
        reasons.append("duplicate_edge")
    if not _evidence_quotes(candidate.get("evidence")):
        reasons.append("missing_evidence_quote")
    try:
        confidence = float(candidate.get("confidence"))
    except (TypeError, ValueError):
        confidence = 0.0
    if confidence < min_confidence:
        reasons.append("low_confidence")
    if edge_type == "prerequisites_for" and source and target:
        if _has_path(prereq_adjacency, target, source):
            reasons.append("prereq_cycle")
    if edge_type == "is_a" and source and target:
        if _has_path(is_a_adjacency, target, source):
            reasons.append("is_a_cycle")
    if edge_type == "prerequisites_for" and str(candidate.get("strength") or "") not in {"hard", "soft"}:
        reasons.append("invalid_strength")
    return (not reasons), reasons


def audit(kgraph_dir: Path = DEFAULT_KGRAPH, quarantine_path: Path = DEFAULT_QUARANTINE) -> dict[str, Any]:
    nodes = read_json(kgraph_dir / "nodes.json", [])
    edges = read_json(kgraph_dir / "edges.json", [])
    overrides = read_json(kgraph_dir / "overrides.json", {})
    candidates = kg_candidate_review.load_candidates(kgraph_dir / "candidates" / "edges.jsonl")
    quarantine = read_json(quarantine_path, {})
    node_by_id = {str(n.get("id")): n for n in nodes if isinstance(n, dict) and n.get("id")}
    edge_by_type = Counter(str(e.get("type") or "prerequisites_for") for e in edges if isinstance(e, dict))
    edge_by_review = Counter(str(e.get("review") or "seed") for e in edges if isinstance(e, dict))
    reviewed_edges = [
        e for e in edges
        if isinstance(e, dict) and str(e.get("review") or "seed") in {"ai_reviewed", "human_reviewed"}
    ]
    reviewed_nodes: set[str] = set()
    reviewed_with_evidence = 0
    for edge in reviewed_edges:
        if _evidence_quotes(edge.get("evidence")):
            reviewed_with_evidence += 1
        src, dst = _edge_endpoints(edge)
        if src:
            reviewed_nodes.add(src)
        if dst:
            reviewed_nodes.add(dst)
    existing_keys = {
        (str(e.get("type") or "prerequisites_for"), *_edge_endpoints(e))
        for e in edges if isinstance(e, dict)
    }
    for key, override in (overrides.get("edges") or {}).items():
        if not isinstance(override, dict) or "->" not in str(key):
            continue
        src, dst = [part.strip() for part in str(key).split("->", 1)]
        existing_keys.add((str(override.get("type") or "prerequisites_for"), src, dst))
    combined_edges = list(edges) + _override_edges(overrides)
    prereq_adjacency = _relation_adjacency(combined_edges, "prerequisites_for")
    is_a_adjacency = _relation_adjacency(combined_edges, "is_a")
    pending_rows = [c for c in candidates if str(c.get("status") or "pending") == "pending"]
    recommended: list[str] = []
    pending_blockers: Counter[str] = Counter()
    for candidate in pending_rows:
        ok, reasons = candidate_recommendation(
            candidate,
            node_by_id=node_by_id,
            existing_keys=existing_keys,
            prereq_adjacency=prereq_adjacency,
            is_a_adjacency=is_a_adjacency,
        )
        if ok:
            recommended.append(str(candidate.get("id")))
        else:
            pending_blockers.update(reasons)
    quarantine_edges = (quarantine.get("edges") if isinstance(quarantine, dict) else {}) or {}
    quarantine_review = Counter(str(v.get("review") or "unknown") for v in quarantine_edges.values() if isinstance(v, dict))
    return {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "nodes": {
            "total": len(nodes),
            "by_type": dict(sorted(Counter(str(n.get("node_type") or "concept") for n in nodes if isinstance(n, dict)).items())),
        },
        "edges": {
            "total": len(edges),
            "by_type": dict(sorted(edge_by_type.items())),
            "by_review": dict(sorted(edge_by_review.items())),
            "reviewed_total": len(reviewed_edges),
            "reviewed_with_evidence": reviewed_with_evidence,
            "reviewed_evidence_ratio": round(reviewed_with_evidence / max(1, len(reviewed_edges)), 4),
            "reviewed_node_coverage": len(reviewed_nodes),
            "reviewed_node_coverage_ratio": round(len(reviewed_nodes) / max(1, len(nodes)), 4),
        },
        "candidates": {
            "total": len(candidates),
            "by_status": dict(sorted(Counter(str(c.get("status") or "pending") for c in candidates).items())),
            "by_type": dict(sorted(Counter(str(c.get("type") or "") for c in candidates).items())),
            "pending_total": len(pending_rows),
            "pending_recommended": len(recommended),
            "pending_recommended_ids": recommended,
            "pending_blockers": dict(sorted(pending_blockers.items())),
        },
        "quarantine": {
            "total": len(quarantine_edges),
            "by_review": dict(sorted(quarantine_review.items())),
            "human_with_evidence": sum(
                1 for v in quarantine_edges.values()
                if isinstance(v, dict) and v.get("review") == "human_reviewed" and _evidence_quotes(v.get("evidence"))
            ),
        },
    }


def restore_human_from_quarantine(
    kgraph_dir: Path = DEFAULT_KGRAPH,
    quarantine_path: Path = DEFAULT_QUARANTINE,
) -> dict[str, Any]:
    """恢复隔离区中带证据的人审边；不触碰 AI 复核边。"""
    quarantine = read_json(quarantine_path, {})
    if not isinstance(quarantine, dict) or not isinstance(quarantine.get("edges"), dict):
        return {"restored": 0, "skipped": 0}
    overrides = read_json(kgraph_dir / "overrides.json", {})
    if not isinstance(overrides, dict):
        overrides = {}
    edges = overrides.get("edges")
    if not isinstance(edges, dict):
        edges = {}
        overrides["edges"] = edges
    restored = 0
    skipped = 0
    remaining: dict[str, Any] = {}
    for key, value in quarantine["edges"].items():
        if not isinstance(value, dict):
            remaining[key] = value
            continue
        if value.get("review") == "human_reviewed" and _evidence_quotes(value.get("evidence")):
            entry = dict(value)
            entry.setdefault("source_method", "candidate_review")
            edges[str(key)] = entry
            restored += 1
        else:
            remaining[str(key)] = value
            skipped += 1
    quarantine["edges"] = remaining
    quarantine["count"] = len(remaining)
    quarantine["restored_human_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    overrides.setdefault("_note", "人审覆盖层。roots: {节点id: 成为入口的理由}；edges: {\"source->target\": {...}}。")
    write_json(kgraph_dir / "overrides.json", overrides)
    write_json(quarantine_path, quarantine)
    return {"restored": restored, "skipped": skipped, "remaining": len(remaining)}


def approve_pending(
    kgraph_dir: Path = DEFAULT_KGRAPH,
    *,
    min_confidence: float = 0.9,
    dry_run: bool = False,
) -> dict[str, Any]:
    nodes = read_json(kgraph_dir / "nodes.json", [])
    edges = read_json(kgraph_dir / "edges.json", [])
    overrides = read_json(kgraph_dir / "overrides.json", {})
    candidates = kg_candidate_review.load_candidates(kgraph_dir / "candidates" / "edges.jsonl")
    node_by_id = {str(n.get("id")): n for n in nodes if isinstance(n, dict) and n.get("id")}
    existing_keys = {
        (str(e.get("type") or "prerequisites_for"), *_edge_endpoints(e))
        for e in edges if isinstance(e, dict)
    }
    for key, override in (overrides.get("edges") or {}).items():
        if isinstance(override, dict) and "->" in str(key):
            src, dst = [part.strip() for part in str(key).split("->", 1)]
            existing_keys.add((str(override.get("type") or "prerequisites_for"), src, dst))
    combined_edges = list(edges) + _override_edges(overrides)
    prereq_adjacency = _relation_adjacency(combined_edges, "prerequisites_for")
    is_a_adjacency = _relation_adjacency(combined_edges, "is_a")
    approved: list[str] = []
    skipped: dict[str, list[str]] = {}
    for candidate in candidates:
        if str(candidate.get("status") or "pending") != "pending":
            continue
        ok, reasons = candidate_recommendation(
            candidate,
            node_by_id=node_by_id,
            existing_keys=existing_keys,
            prereq_adjacency=prereq_adjacency,
            is_a_adjacency=is_a_adjacency,
            min_confidence=min_confidence,
        )
        cid = str(candidate.get("id"))
        if not ok:
            skipped[cid] = reasons
            continue
        approved.append(cid)
        if dry_run:
            continue
        edge_type = str(candidate.get("type"))
        source, target = str(candidate.get("source")), str(candidate.get("target"))
        strength = str(candidate.get("strength") or "soft")
        kg_candidate_review.review_candidate(
            cid,
            "approve",
            strength=strength if edge_type == "prerequisites_for" else None,
            reason="自动证据校验通过：" + str(candidate.get("reason") or "")[:120],
            reviewer="ai_review",
            review_status="ai_reviewed",
            kgraph_dir=kgraph_dir,
        )
        existing_keys.add((edge_type, source, target))
        if edge_type in PREREQ_TYPES:
            adjacency = prereq_adjacency if edge_type == "prerequisites_for" else is_a_adjacency
            adjacency[source].add(target)
    return {"approved": len(approved), "approved_ids": approved, "skipped": skipped}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="K12 图谱边质量审计")
    parser.add_argument("command", choices=["stats", "restore-human", "approve-pending"])
    parser.add_argument("--kgraph-dir", type=Path, default=DEFAULT_KGRAPH)
    parser.add_argument("--quarantine", type=Path, default=DEFAULT_QUARANTINE)
    parser.add_argument("--min-confidence", type=float, default=0.9)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--write-report", action="store_true")
    args = parser.parse_args(argv)
    kg_dir = args.kgraph_dir if args.kgraph_dir.is_absolute() else (ROOT / args.kgraph_dir)
    quarantine = args.quarantine if args.quarantine.is_absolute() else (ROOT / args.quarantine)

    if args.command == "stats":
        report = audit(kg_dir, quarantine)
        if args.write_report:
            write_json(kg_dir / "audit-report.json", report)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if args.command == "restore-human":
        result = restore_human_from_quarantine(kg_dir, quarantine)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    result = approve_pending(kg_dir, min_confidence=args.min_confidence, dry_run=args.dry_run)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
