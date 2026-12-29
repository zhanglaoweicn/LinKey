#!/usr/bin/env python3
"""候选图谱边审核工具（kgraph v2）。

候选边存放在 ``knowledge/kgraph/candidates/edges.jsonl``，一行一条：
  {"id","type","source","target","strength","confidence","evidence":[...],"reason","status",...}

审核通过后写入 ``knowledge/kgraph/overrides.json`` 的 edges（键为
``source->target``，带 type/strength/review/evidence/confidence），随后运行
``scripts/build_kgraph.py`` + ``scripts/validate_kgraph.py`` 生效。

用法：
  python scripts/kg_candidate_review.py stats
  python scripts/kg_candidate_review.py list --status pending
  python scripts/kg_candidate_review.py add --type prerequisites_for \
      --source math-002 --target math-001 --strength hard --confidence 0.9 \
      --reason "教材 1.1 节" --evidence-json '[{"book_id":"pep_math_7a_2024","page":3}]'
  python scripts/kg_candidate_review.py approve cand_xxx --strength hard --reason "教研确认"
  python scripts/kg_candidate_review.py reject cand_xxx --reason "证据不足"
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DIR = ROOT / "knowledge" / "kgraph"

VALID_EDGE_TYPES = {
    "prerequisites_for", "is_a", "relates_to", "appears_in", "leads_to", "is_part_of",
    "verifies", "tests_concept", "tests_skill", "contains_visual_element",
    "refers_to", "illustrates", "requires_figure", "supports_edge",
}
VALID_STRENGTH = {"hard", "soft", "unreviewed"}
VALID_STATUS = {"pending", "approved", "rejected"}


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def candidate_id(edge_type: str, source: str, target: str) -> str:
    raw = f"{edge_type}:{source}->{target}"
    return "cand_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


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


def candidates_path(kgraph_dir: Path = DEFAULT_DIR) -> Path:
    return kgraph_dir / "candidates" / "edges.jsonl"


def overrides_path(kgraph_dir: Path = DEFAULT_DIR) -> Path:
    return kgraph_dir / "overrides.json"


def load_candidates(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def save_candidates(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    tmp.replace(path)


def add_candidate(
    *,
    edge_type: str,
    source: str,
    target: str,
    strength: str = "soft",
    confidence: float | None = None,
    evidence: list[dict[str, Any]] | None = None,
    reason: str = "",
    kgraph_dir: Path = DEFAULT_DIR,
) -> tuple[dict[str, Any], bool]:
    edge_type = str(edge_type or "").strip()
    source = str(source or "").strip()
    target = str(target or "").strip()
    if edge_type not in VALID_EDGE_TYPES:
        raise ValueError(f"unknown edge type: {edge_type!r}")
    if not source or not target:
        raise ValueError("source/target required")
    if source == target:
        raise ValueError("source and target must differ")
    if strength not in VALID_STRENGTH:
        strength = "soft"
    path = candidates_path(kgraph_dir)
    rows = load_candidates(path)
    cid = candidate_id(edge_type, source, target)
    for row in rows:
        if row.get("id") == cid:
            return row, False
    row: dict[str, Any] = {
        "id": cid,
        "type": edge_type,
        "source": source,
        "target": target,
        "strength": strength,
        "confidence": confidence,
        "evidence": evidence or [],
        "reason": reason,
        "status": "pending",
        "created_at": _now(),
        "reviewed_at": "",
        "reviewer": "",
        "decision_reason": "",
    }
    rows.append(row)
    save_candidates(path, rows)
    return row, True


def review_candidate(
    candidate: str,
    decision: str,
    *,
    strength: str | None = None,
    reason: str = "",
    reviewer: str = "human",
    review_status: str = "human_reviewed",
    kgraph_dir: Path = DEFAULT_DIR,
) -> dict[str, Any]:
    if decision not in {"approve", "reject"}:
        raise ValueError("decision must be approve or reject")
    if review_status not in {"human_reviewed", "ai_reviewed"}:
        raise ValueError(f"review_status must be human_reviewed|ai_reviewed, got {review_status!r}")
    path = candidates_path(kgraph_dir)
    rows = load_candidates(path)
    row = next((item for item in rows if item.get("id") == candidate), None)
    if row is None:
        raise KeyError(f"candidate not found: {candidate}")
    if decision == "approve":
        chosen = strength or str(row.get("strength") or "soft")
        if chosen not in {"hard", "soft"}:
            raise ValueError(f"approved edge strength must be hard|soft, got {chosen!r}")
        row["strength"] = chosen
        row["status"] = "approved"
        row["decision_reason"] = reason
        row["reviewer"] = reviewer
        row["review_status"] = review_status
        row["reviewed_at"] = _now()
        # merge into overrides.json
        opath = overrides_path(kgraph_dir)
        overrides = read_json(opath, {})
        if not isinstance(overrides, dict):
            overrides = {}
        edges = overrides.get("edges")
        if not isinstance(edges, dict):
            edges = {}
            overrides["edges"] = edges
        key = f"{row['source']}->{row['target']}"
        entry = edges.get(key) if isinstance(edges.get(key), dict) else {}
        entry.update({
            "type": row["type"],
            "strength": chosen,
            "reason": reason or row.get("reason") or "",
            "review": review_status,
            "source_method": "candidate_review",
            "candidate_id": row["id"],
        })
        if row.get("confidence") is not None:
            entry["confidence"] = row["confidence"]
        if row.get("evidence"):
            entry["evidence"] = row["evidence"]
        edges[key] = entry
        overrides.setdefault(
            "_note",
            "人审覆盖层。roots: {节点id: 成为入口的理由}；edges: {\"source->target\": {...}}。",
        )
        write_json(opath, overrides)
    else:
        row["status"] = "rejected"
        row["decision_reason"] = reason
        row["reviewer"] = reviewer
        row["reviewed_at"] = _now()
    save_candidates(path, rows)
    return row


def candidate_stats(kgraph_dir: Path = DEFAULT_DIR) -> dict[str, Any]:
    rows = load_candidates(candidates_path(kgraph_dir))
    stats: dict[str, Any] = {"total": len(rows), "by_status": {}, "by_type": {}}
    for row in rows:
        status = str(row.get("status") or "pending")
        etype = str(row.get("type") or "")
        stats["by_status"][status] = stats["by_status"].get(status, 0) + 1
        stats["by_type"][etype] = stats["by_type"].get(etype, 0) + 1
    return stats


def _parse_evidence(raw_json: str, raw_file: str) -> list[dict[str, Any]]:
    data: Any = None
    if raw_file:
        data = read_json(Path(raw_file), None)
    elif raw_json:
        data = json.loads(raw_json)
    if data is None:
        return []
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    raise ValueError("evidence must be a JSON object or array of objects")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="候选图谱边审核工具")
    parser.add_argument("--kgraph-dir", type=Path, default=DEFAULT_DIR)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_stats = sub.add_parser("stats")
    p_stats.add_argument("--json", action="store_true")

    p_list = sub.add_parser("list")
    p_list.add_argument("--status", default="", choices=["", *sorted(VALID_STATUS)])
    p_list.add_argument("--json", action="store_true")

    p_add = sub.add_parser("add")
    p_add.add_argument("--type", required=True)
    p_add.add_argument("--source", required=True)
    p_add.add_argument("--target", required=True)
    p_add.add_argument("--strength", default="soft")
    p_add.add_argument("--confidence", type=float, default=None)
    p_add.add_argument("--reason", default="")
    p_add.add_argument("--evidence-json", default="")
    p_add.add_argument("--evidence-file", default="")
    p_add.add_argument("--json", action="store_true")

    for name in ("approve", "reject"):
        p = sub.add_parser(name)
        p.add_argument("candidate")
        p.add_argument("--strength", default="")
        p.add_argument("--reason", default="")
        p.add_argument("--reviewer", default="human")
        p.add_argument("--review-status", default="human_reviewed", choices=["human_reviewed", "ai_reviewed"])
        p.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    kgraph_dir = args.kgraph_dir

    if args.cmd == "stats":
        stats = candidate_stats(kgraph_dir)
        print(json.dumps(stats, ensure_ascii=False, indent=2) if args.json else
              f"[kgraph] candidates={stats['total']} by_status={stats['by_status']} by_type={stats['by_type']}")
        return 0

    if args.cmd == "list":
        rows = load_candidates(candidates_path(kgraph_dir))
        if args.status:
            rows = [row for row in rows if str(row.get("status") or "pending") == args.status]
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            for row in rows:
                print(
                    f"{row.get('id')} [{row.get('status')}] {row.get('type')} "
                    f"{row.get('source')}->{row.get('target')} strength={row.get('strength')} "
                    f"conf={row.get('confidence')} reason={row.get('reason') or ''}"
                )
            if not rows:
                print("[kgraph] no candidates")
        return 0

    if args.cmd == "add":
        try:
            evidence = _parse_evidence(args.evidence_json, args.evidence_file)
            row, created = add_candidate(
                edge_type=args.type,
                source=args.source,
                target=args.target,
                strength=args.strength,
                confidence=args.confidence,
                evidence=evidence,
                reason=args.reason,
                kgraph_dir=kgraph_dir,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[kgraph] error: {exc}", file=sys.stderr)
            return 2
        print(json.dumps({"created": created, "candidate": row}, ensure_ascii=False, indent=2)
              if args.json else
              f"[kgraph] {'added' if created else 'exists'}: {row['id']} {row['type']} {row['source']}->{row['target']}")
        return 0

    if args.cmd in {"approve", "reject"}:
        try:
            row = review_candidate(
                args.candidate,
                args.cmd,
                strength=(args.strength or None),
                reason=args.reason,
                reviewer=args.reviewer,
                review_status=args.review_status,
                kgraph_dir=kgraph_dir,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[kgraph] error: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(row, ensure_ascii=False, indent=2) if args.json else
              f"[kgraph] {row['id']} -> {row['status']} strength={row.get('strength')}")
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
