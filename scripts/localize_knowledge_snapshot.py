#!/usr/bin/env python3
"""Bake the versioned knowledge snapshot into the repository's local knowledge bundle.

Input defaults to the snapshot already synced under ``data-home/knowledge-synced/knowledge``
(5199 cards / K12 index / kgraph / taxonomy / textbook artifacts). The script:

- preserves existing per-card JSON files (the 689 rich base cards);
- adds every missing card as ``knowledge/cards/<subject>/<id>.json``;
- refreshes flattened K12/kgraph/taxonomy/textbook/crosswalk artifacts from the snapshot;
- writes a credential-free ``knowledge/snapshot.json`` describing the local bundle.

Run:
  python scripts/localize_knowledge_snapshot.py
  python scripts/localize_knowledge_snapshot.py --check
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SOURCE = ROOT / "data-home" / "knowledge-synced" / "knowledge"
DEFAULT_DEST = ROOT / "knowledge"
_SNAPSHOT_FILES = (
    "k12/index.json",
    "kgraph/nodes.json",
    "kgraph/edges.json",
    "taxonomy/topics.json",
    "textbook/evidence_index.json",
    "textbook/mappings.json",
    "textbook/structure.json",
    "crosswalk.json",
)
_SAFE_SUBJECT = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_snapshot_cards(source: Path) -> dict[str, dict[str, Any]]:
    cards_dir = source / "cards"
    if not cards_dir.is_dir():
        raise SystemExit(f"[error] missing cards directory: {cards_dir}")
    cards: dict[str, dict[str, Any]] = {}
    for path in sorted(cards_dir.glob("*.json")):
        if path.name == "index.json" or path.name.startswith("."):
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            continue
        for card in data:
            if isinstance(card, dict) and card.get("id"):
                cards[str(card["id"])] = card
    if not cards:
        raise SystemExit(f"[error] no cards found in snapshot: {cards_dir}")
    return cards


def _existing_card_ids(dest: Path) -> set[str]:
    ids: set[str] = set()
    cards_dir = dest / "cards"
    if not cards_dir.is_dir():
        return ids
    for path in cards_dir.rglob("*.json"):
        if path.name.startswith("."):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("id"):
            ids.add(str(data["id"]))
    return ids


def _write_card(path: Path, card: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(card, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--dest", type=Path, default=DEFAULT_DEST)
    parser.add_argument("--check", action="store_true", help="report without writing")
    args = parser.parse_args(argv)
    source: Path = args.source.resolve()
    dest: Path = args.dest.resolve()
    if not source.is_dir():
        raise SystemExit(f"[error] snapshot source not found: {source}")
    if not dest.is_dir():
        raise SystemExit(f"[error] destination knowledge directory not found: {dest}")

    snapshot_meta: dict[str, Any] = {}
    meta_path = source / "snapshot.json"
    if meta_path.is_file():
        try:
            snapshot_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            snapshot_meta = {}

    cards = _load_snapshot_cards(source)
    existing_ids = _existing_card_ids(dest)
    missing = [cid for cid in sorted(cards) if cid not in existing_ids]
    invalid = [cid for cid in cards if not _SAFE_ID.match(cid)]
    if invalid:
        raise SystemExit(f"[error] unsafe card ids: {invalid[:5]}")

    copied_cards = 0
    skipped_cards = 0
    if not args.check:
        for cid in missing:
            card = cards[cid]
            subject = str(card.get("subject") or "other").strip()
            if not _SAFE_SUBJECT.match(subject):
                subject = "other"
            target = dest / "cards" / subject / f"{cid}.json"
            if target.exists():
                skipped_cards += 1
                continue
            _write_card(target, card)
            copied_cards += 1

    artifact_actions: list[str] = []
    for rel in _SNAPSHOT_FILES:
        src = source / rel
        dst = dest / rel
        if not src.is_file():
            continue
        needs_copy = not dst.is_file() or _sha256(src) != _sha256(dst)
        artifact_actions.append(f"{rel}: {'copy' if needs_copy else 'same'}")
        if needs_copy and not args.check:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    total_after = len(set(existing_ids) | set(missing if not args.check else cards))
    counts = {
        "cards": total_after,
        "knowledge_points": total_after,
    }
    for key in ("kgraph_nodes", "kgraph_edges", "taxonomy_topics", "crosswalk_groups"):
        if isinstance((snapshot_meta.get("counts") or {}).get(key), int):
            counts[key] = snapshot_meta["counts"][key]
    local_meta = {
        "snapshot_id": str(snapshot_meta.get("snapshot_id") or "local-bundle"),
        "schema_version": int(snapshot_meta.get("schema_version") or 2),
        "source": "local-bundle",
        "localized_from": str(snapshot_meta.get("snapshot_id") or ""),
        "localized_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "counts": counts,
        "capabilities": snapshot_meta.get("capabilities") or {},
        "localized_cards_added": len(missing),
    }
    if not args.check:
        (dest / "snapshot.json").write_text(
            json.dumps(local_meta, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    print(
        json.dumps(
            {
                "source": str(source),
                "dest": str(dest),
                "check": args.check,
                "snapshot_cards": len(cards),
                "existing_before": len(existing_ids),
                "missing_before": len(missing),
                "copied_cards": copied_cards,
                "skipped_cards": skipped_cards,
                "total_after": total_after,
                "artifact_actions": artifact_actions,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
