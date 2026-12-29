#!/usr/bin/env python3
"""Reconcile card / index prerequisites with the reviewed kgraph decisions.

Two drifts are repaired deterministically:

1. Human-rejected edges (`overrides.json` entries with ``"drop": true``) are
   removed from ``knowledge/cards/<subject>/<id>.json`` (both ``prerequisites``
   and ``prerequisite_edges``) and from ``knowledge/k12/index.json`` points, so
   the rejected prerequisites stop leaking into the knowledge-card page,
   teaching plans, diagnosis hints and lesson context.
2. Index points whose ``prerequisites`` disagree with their card (for example
   the imported ``sxp-*`` cards whose cards carry prerequisites while the
   index points were left empty) are aligned to the card, which is the source
   ``build_kgraph.py`` reads.

The script is idempotent: a second run plans no changes. Default mode is a
dry run; pass ``--apply`` to write files. Only changed card/index files are
rewritten and their existing line endings are preserved.

Usage:
  python scripts/reconcile_prerequisites.py --dry-run
  python scripts/reconcile_prerequisites.py --apply
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
KGRAPH = ROOT / "knowledge" / "kgraph"
CARDS_DIR = ROOT / "knowledge" / "cards"
INDEX_PATH = ROOT / "knowledge" / "k12" / "index.json"
REPORT_PATH = ROOT / "knowledge" / "review" / "prerequisite-reconciliation-20261223.json"


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def _newline_for(path: Path) -> str:
    try:
        raw = path.read_bytes()
    except OSError:
        return "\n"
    return "\r\n" if b"\r\n" in raw else "\n"


def write_json(path: Path, data: Any, newline: str) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if newline != "\n":
        text = text.replace("\n", newline)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(text.encode("utf-8"))
    tmp.replace(path)


def _card_files(cards_dir: Path) -> list[Path]:
    return sorted(
        path for path in cards_dir.rglob("*.json")
        if path.is_file()
        and not any(part.startswith(".") for part in path.relative_to(cards_dir).parts)
    )


def _drop_pairs(overrides: dict[str, Any]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    edges = overrides.get("edges") if isinstance(overrides, dict) else None
    if not isinstance(edges, dict):
        return pairs
    for key, value in edges.items():
        if not isinstance(value, dict) or not value.get("drop"):
            continue
        parts = [part.strip() for part in str(key).split("->")]
        if len(parts) == 2 and parts[0] and parts[1]:
            pairs.append((parts[0], parts[1]))
    return sorted(set(pairs))


def reconcile(
    *,
    root: Path = ROOT,
    apply: bool = False,
) -> dict[str, Any]:
    kgraph = root / "knowledge" / "kgraph"
    cards_dir = root / "knowledge" / "cards"
    index_path = root / "knowledge" / "k12" / "index.json"
    overrides = read_json(kgraph / "overrides.json") if (kgraph / "overrides.json").is_file() else {}
    drops = _drop_pairs(overrides)
    drop_by_topic: dict[str, set[str]] = {}
    for topic, prereq in drops:
        drop_by_topic.setdefault(topic, set()).add(prereq)

    cards: dict[str, dict[str, Any]] = {}
    card_paths: dict[str, Path] = {}
    for path in _card_files(cards_dir):
        card = read_json(path)
        if isinstance(card, dict) and card.get("id"):
            cid = str(card["id"])
            cards[cid] = card
            card_paths[cid] = path

    index = read_json(index_path)
    points = index.get("points") if isinstance(index, dict) else None
    if not isinstance(points, list):
        raise ValueError("knowledge/k12/index.json 缺少 points 数组")
    points_by_id = {
        str(p.get("id")): p for p in points if isinstance(p, dict) and p.get("id")
    }

    changed_cards: list[str] = []
    changed_points: list[str] = []
    dropped_from_cards: list[dict[str, str]] = []
    dropped_from_index: list[dict[str, str]] = []
    synced_points: list[dict[str, Any]] = []
    errors: list[str] = []

    # 1) Apply reviewed drops to cards (prerequisites + prerequisite_edges).
    for topic, prereqs in sorted(drop_by_topic.items()):
        card = cards.get(topic)
        if not isinstance(card, dict):
            errors.append(f"drop 端点 card 不存在: {topic}")
            continue
        current = [str(x) for x in (card.get("prerequisites") or []) if str(x)]
        kept = [pid for pid in current if pid not in prereqs]
        changed = kept != current
        if changed:
            card["prerequisites"] = kept
            for pid in sorted(prereqs & set(current)):
                dropped_from_cards.append({"topic": topic, "prerequisite": pid})
        edges = card.get("prerequisite_edges")
        if isinstance(edges, list):
            new_edges = [
                e for e in edges
                if not (isinstance(e, dict) and str(e.get("id") or "") in prereqs)
            ]
            if new_edges != edges:
                changed = True
                if new_edges:
                    card["prerequisite_edges"] = new_edges
                else:
                    card.pop("prerequisite_edges", None)
        elif edges == []:
            card.pop("prerequisite_edges", None)
            changed = True
        if changed:
            changed_cards.append(topic)

    # Normalize empty prerequisite_edges containers even when no drop applies.
    for cid, card in cards.items():
        if "prerequisite_edges" in card and not card.get("prerequisite_edges"):
            card.pop("prerequisite_edges", None)
            if cid not in changed_cards:
                changed_cards.append(cid)

    # 2) Align index point prerequisites to the card (graph build source).
    for cid, point in points_by_id.items():
        card = cards.get(cid)
        if not isinstance(card, dict):
            continue
        card_prereqs = [str(x) for x in (card.get("prerequisites") or []) if str(x)]
        point_prereqs = [str(x) for x in (point.get("prerequisites") or []) if str(x)]
        if point_prereqs != card_prereqs:
            synced_points.append({
                "id": cid,
                "before": point_prereqs,
                "after": card_prereqs,
            })
            point["prerequisites"] = list(card_prereqs)
            if cid not in changed_points:
                changed_points.append(cid)

    # 3) Validate prerequisite references after reconciliation.
    known_ids = set(cards) & set(points_by_id)
    for cid, card in cards.items():
        card_prereqs = [str(x) for x in (card.get("prerequisites") or []) if str(x)]
        if len(card_prereqs) != len(set(card_prereqs)):
            errors.append(f"card {cid} prerequisites 重复")
        for pid in card_prereqs:
            if pid not in known_ids:
                errors.append(f"card {cid} prerequisite 不存在: {pid}")
            if pid == cid:
                errors.append(f"card {cid} prerequisite 自指")
        edges = card.get("prerequisite_edges")
        if isinstance(edges, list):
            edge_ids = [str(e.get("id") or "") for e in edges if isinstance(e, dict)]
            if set(edge_ids) != set(card_prereqs):
                errors.append(f"card {cid} prerequisite_edges 与 prerequisites 不一致")

    # 4) Write only when applying and only changed files.
    if apply:
        for cid in sorted(set(changed_cards)):
            path = card_paths[cid]
            write_json(path, cards[cid], _newline_for(path))
        if changed_points:
            write_json(index_path, index, _newline_for(index_path))
        report = {
            "generated_by": "scripts/reconcile_prerequisites.py",
            "counts": {
                "drop_pairs": len(drops),
                "cards_changed": len(set(changed_cards)),
                "points_changed": len(set(changed_points)),
                "dropped_card_links": len(dropped_from_cards),
                "synced_index_prerequisites": len(synced_points),
                "errors": len(errors),
            },
            "dropped_from_cards": dropped_from_cards,
            "index_prerequisite_sync": synced_points,
            "errors": errors,
        }
        write_json(REPORT_PATH, report, "\n")
    else:
        report = {
            "dry_run": True,
            "counts": {
                "drop_pairs": len(drops),
                "cards_to_change": len(set(changed_cards)),
                "points_to_change": len(set(changed_points)),
                "dropped_card_links": len(dropped_from_cards),
                "synced_index_prerequisites": len(synced_points),
                "errors": len(errors),
            },
            "errors": errors,
        }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="对齐卡片/索引先修数据与图谱人审决策")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="只报告，不写文件（默认）")
    mode.add_argument("--apply", action="store_true", help="写入卡片与索引并记录报告")
    args = parser.parse_args(argv)
    report = reconcile(apply=args.apply)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if not report.get("errors") else 1


if __name__ == "__main__":
    raise SystemExit(main())
