#!/usr/bin/env python3
"""Build/check knowledge/manifest.json (counts, coverage, checksums, corpus digest).

This is the deterministic generation half of the knowledge contract:
- counts and coverage are computed from the actual files;
- file checksums and the card-corpus digest make stale artifacts visible;
- no wall-clock timestamp is written, so a no-op check is byte-stable.

Default mode checks that the manifest matches; pass --write to update it.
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

from knowledge_contract import (  # noqa: E402
    cards_corpus_stats,
    normalize_lf,
    sha256_bytes,
)

DEFAULT_ROOT = ROOT
DEFAULT_OUT = ROOT / "knowledge" / "manifest.json"
DATASET_VERSION = "k12-2026-12-21-p0"
MANIFEST_VERSION = 1

HASHED_FILES = (
    "knowledge/k12/index.json",
    "knowledge/kgraph/nodes.json",
    "knowledge/kgraph/edges.json",
    "knowledge/alignments.json",
)


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def json_bytes(data: Any) -> bytes:
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _card_files(cards_dir: Path) -> list[Path]:
    return sorted(
        path for path in cards_dir.rglob("*.json")
        if path.is_file()
        and not any(part.startswith(".") for part in path.relative_to(cards_dir).parts)
    )


def build_manifest(root: Path = DEFAULT_ROOT) -> dict[str, Any]:
    knowledge = root / "knowledge"
    index_path = knowledge / "k12" / "index.json"
    cards_dir = knowledge / "cards"
    nodes_path = knowledge / "kgraph" / "nodes.json"
    edges_path = knowledge / "kgraph" / "edges.json"
    alignments_path = knowledge / "alignments.json"

    index = read_json(index_path) if index_path.is_file() else {"points": []}
    points = [p for p in index.get("points") or [] if isinstance(p, dict)]
    point_ids = {str(p.get("id") or "") for p in points if p.get("id")}
    subject_counts = Counter(str(p.get("subject") or "") for p in points)
    stage_counts = Counter(str(p.get("stage") or "") for p in points)

    schema_versions: Counter[str] = Counter()
    knowledge_types: Counter[str] = Counter()
    error_kinds: Counter[str] = Counter()
    card_ids: set[str] = set()
    with_evidence = 0
    evidence_entries = 0
    with_diagnostic = 0
    with_mastery = 0
    with_sources = 0
    with_prereq_edges = 0
    with_prereqs = 0
    error_pattern_total = 0
    for path in _card_files(cards_dir):
        try:
            card = read_json(path)
        except (OSError, ValueError):
            continue
        if not isinstance(card, dict):
            continue
        card_id = str(card.get("id") or "")
        if card_id:
            card_ids.add(card_id)
        version = str(card.get("schema_version") or 1)
        schema_versions[version] += 1
        if card.get("evidence"):
            with_evidence += 1
            evidence_entries += len(card.get("evidence") or [])
        if card.get("mastery_evidence"):
            with_mastery += 1
        if card.get("knowledge_type"):
            knowledge_types[str(card.get("knowledge_type"))] += 1
        if card.get("prerequisites"):
            with_prereqs += 1
        if card.get("prerequisite_edges"):
            with_prereq_edges += 1
        if card.get("sources"):
            with_sources += 1
        diagnostic = card.get("diagnostic")
        if isinstance(diagnostic, dict) and diagnostic.get("error_patterns"):
            with_diagnostic += 1
            patterns = diagnostic.get("error_patterns") or []
            error_pattern_total += len(patterns)
            for pattern in patterns:
                if isinstance(pattern, dict):
                    error_kinds[str(pattern.get("kind") or "unknown")] += 1

    nodes_count = 0
    edges_count = 0
    if nodes_path.is_file():
        nodes_doc = read_json(nodes_path)
        nodes_count = len(nodes_doc) if isinstance(nodes_doc, list) else len(nodes_doc.get("nodes") or [])
    if edges_path.is_file():
        edges_doc = read_json(edges_path)
        edges_count = len(edges_doc) if isinstance(edges_doc, list) else len(edges_doc.get("edges") or [])

    mapped_ids: set[str] = set()
    mappings_path = knowledge / "textbook" / "mappings.json"
    if mappings_path.is_file():
        mappings_doc = read_json(mappings_path)
        for item in (mappings_doc.get("items") or []) if isinstance(mappings_doc, dict) else []:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("kp_id") or item.get("card_id") or "")
            if pid:
                mapped_ids.add(pid)

    alignments_count = 0
    alignments_by_subject: Counter[str] = Counter()
    if alignments_path.is_file():
        align_doc = read_json(alignments_path)
        rows = align_doc.get("alignments") if isinstance(align_doc, dict) else []
        if isinstance(rows, list):
            alignments_count = len(rows)
            for row in rows:
                if isinstance(row, dict):
                    alignments_by_subject[str(row.get("subject") or "")] += 1

    files: dict[str, dict[str, Any]] = {}
    for rel in HASHED_FILES:
        path = root / rel
        if not path.is_file():
            continue
        raw = normalize_lf(path.read_bytes())
        files[rel] = {"bytes": len(raw), "sha256": sha256_bytes(raw)}

    cards_stats = cards_corpus_stats(cards_dir) if cards_dir.is_dir() else {
        "files": 0, "bytes": 0, "sha256": sha256_bytes(b""),
    }
    return {
        "schema_version": MANIFEST_VERSION,
        "dataset_version": DATASET_VERSION,
        "generated_by": "scripts/build_knowledge_manifest.py",
        "line_endings": "LF-normalized for checksums",
        "source_of_truth": {
            "points": "knowledge/k12/index.json",
            "cards": "knowledge/cards/",
            "kgraph": "knowledge/kgraph/{nodes,edges}.json",
            "alignments": "knowledge/alignments.json",
        },
        "counts": {
            "points": len(points),
            "cards": len(card_ids),
            "kgraph_nodes": nodes_count,
            "kgraph_edges": edges_count,
            "alignments": alignments_count,
            "card_schema_versions": dict(sorted(schema_versions.items())),
            "cards_with_evidence": with_evidence,
            "evidence_entries": evidence_entries,
            "cards_with_mastery_evidence": with_mastery,
            "cards_with_knowledge_type": sum(knowledge_types.values()),
            "cards_with_diagnostic": with_diagnostic,
            "error_patterns": error_pattern_total,
            "cards_with_sources": with_sources,
            "cards_with_prerequisites": with_prereqs,
            "cards_with_prerequisite_edges": with_prereq_edges,
            "knowledge_types": dict(sorted(knowledge_types.items())),
            "error_kinds": dict(sorted(error_kinds.items())),
        },
        "coverage": {
            "points_by_subject": dict(sorted(subject_counts.items())),
            "points_by_stage": dict(sorted(stage_counts.items())),
            "cards_without_index_point": sorted(card_ids - point_ids),
            "index_points_without_card": sorted(point_ids - card_ids),
            "cards_without_evidence": len(card_ids) - with_evidence,
            "cards_with_textbook_mapping": len(card_ids & mapped_ids),
            "cards_without_textbook_mapping": len(card_ids - mapped_ids),
            "cards_without_prerequisite_edges": len(card_ids) - with_prereq_edges,
            "alignments_by_subject": dict(sorted(alignments_by_subject.items())),
        },
        "files": files,
        "cards": cards_stats,
    }


def run(*, root: Path = DEFAULT_ROOT, out_path: Path = DEFAULT_OUT, write: bool = False) -> dict[str, Any]:
    manifest = build_manifest(root)
    payload = json_bytes(manifest)
    current = normalize_lf(out_path.read_bytes()) if out_path.is_file() else None
    changed = current != payload
    if write:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(payload)
    return {
        "ok": True,
        "write": bool(write),
        "out": str(out_path),
        "changed": changed,
        "stale": bool(changed and not write),
        "counts": manifest["counts"],
        "files": manifest["files"],
        "cards": manifest["cards"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成/校验 knowledge/manifest.json")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="只检查 manifest 是否陈旧（默认）")
    mode.add_argument("--write", action="store_true", help="写入 manifest")
    args = parser.parse_args(argv)
    result = run(root=args.root, out_path=args.out, write=args.write)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result["stale"] and not args.write:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
