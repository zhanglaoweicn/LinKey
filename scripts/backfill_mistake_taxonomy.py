#!/usr/bin/env python3
"""One-time taxonomy backfill for mistake records (2026-11-25).

Fills two fields that older ingestion paths left empty:

- ``subject``: when it is empty/``other`` and the question matches a subject
  rule (math / physics / chemistry / biology);
- ``knowledge_points``: canonical labels from the local rule table.

Safety:

- dry-run by default; ``--apply`` writes;
- writes an atomic ``.bak-*`` backup first;
- never touches ``updated_at`` (backfill must not make old mistakes look new);
- ambiguous questions stay ``other`` / empty (no model calls, no guessing).

Usage (from the repo root):

    DEEPTUTOR_HOME=D:/linktutor/data-home \\
      .venv/Scripts/python.exe scripts/backfill_mistake_taxonomy.py

    ... --apply
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "vendor" / "DeepTutor"))

from deeptutor.services.mistakes.knowledge_points import classify  # noqa: E402
from deeptutor.services.mistakes.store import MistakeStore  # noqa: E402


def _counts(items: list[dict]) -> tuple[Counter, int]:
    subjects = Counter(str(m.get("subject") or "other") for m in items)
    missing = sum(
        1
        for m in items
        if not [p for p in (m.get("knowledge_points") or []) if str(p).strip()]
    )
    return subjects, missing


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--home",
        default=os.environ.get("DEEPTUTOR_HOME") or str(ROOT / "data-home"),
        help="runtime home containing mistakes/mistakes.json",
    )
    parser.add_argument("--apply", action="store_true", help="write changes")
    parser.add_argument("--verbose", action="store_true", help="print every changed record")
    args = parser.parse_args()

    store = MistakeStore(home=args.home)
    path = store.path
    if not path.exists():
        print(f"missing: {path}")
        return 1

    payload = json.loads(path.read_text(encoding="utf-8"))
    items = payload.get("mistakes") or []
    before_subjects, before_missing = _counts(items)

    changes: list[dict] = []
    for item in items:
        old_subject = str(item.get("subject") or "")
        old_points = [str(p) for p in (item.get("knowledge_points") or []) if str(p).strip()]
        new_subject, new_points = classify(
            old_subject,
            str(item.get("question_text") or ""),
            old_points,
        )
        subject_changed = (
            old_subject in {"", "other"}
            and new_subject not in {"", "other"}
        )
        points_changed = bool(new_points) and new_points != old_points
        if not (subject_changed or points_changed):
            continue
        if subject_changed:
            item["subject"] = new_subject
        if points_changed:
            item["knowledge_points"] = new_points
        changes.append(
            {
                "id": str(item.get("id") or ""),
                "subject": f"{old_subject or '<empty>'} -> {item.get('subject') or old_subject}",
                "points": f"{old_points or []} -> {item.get('knowledge_points') or old_points}",
                "question": str(item.get("question_text") or "").replace("\n", " ")[:64],
            }
        )

    after_subjects, after_missing = _counts(items)
    print(f"file: {path}")
    print(f"records: {len(items)}")
    print(f"subject before: {dict(before_subjects)}")
    print(f"subject after : {dict(after_subjects)}")
    print(f"missing knowledge_points: {before_missing} -> {after_missing}")
    print(f"changed: {len(changes)}")
    for change in changes:
        if args.verbose:
            print(
                f"  {change['id']} | {change['subject']} | "
                f"{change['points']} | {change['question']}"
            )

    if not args.apply:
        print("dry-run; pass --apply to write")
        return 0
    if not changes:
        print("nothing to write")
        return 0

    backup = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(path, backup)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    os.replace(tmp, path)
    print(f"backup: {backup}")
    print(f"wrote: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
