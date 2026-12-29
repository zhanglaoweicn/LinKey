#!/usr/bin/env python3
"""管理长尾题的待归因队列（本地 SQLite，不依赖后端进程）。

示例：
  python scripts/knowledge_attributions.py list --status pending
  python scripts/knowledge_attributions.py assign --question "题目全文" --kp math-001
  python scripts/knowledge_attributions.py assign --canonical-hash <hash> --kp math-001
  python scripts/knowledge_attributions.py reject --canonical-hash <hash>
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_VENDOR = ROOT / "vendor" / "DeepTutor"
if str(_VENDOR) not in sys.path:
    sys.path.insert(0, str(_VENDOR))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage long-tail knowledge attributions")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List attributions")
    p_list.add_argument("--status", default="", choices=["", "pending", "assigned", "rejected"])
    p_list.add_argument("--limit", type=int, default=100)
    p_list.add_argument("--offset", type=int, default=0)

    p_assign = sub.add_parser("assign", help="Manually assign knowledge point(s)")
    p_assign.add_argument("--canonical-hash", default="")
    p_assign.add_argument("--question", default="")
    p_assign.add_argument("--kp", action="append", required=True, help="Knowledge card id (repeatable)")
    p_assign.add_argument("--note", default="")
    p_assign.add_argument("--actor", default="cli")

    p_reject = sub.add_parser("reject", help="Ignore a pending attribution")
    p_reject.add_argument("--canonical-hash", required=True)
    p_reject.add_argument("--note", default="")

    args = parser.parse_args(argv)
    from deeptutor.services.knowledge_attribution import (
        assign_attribution,
        list_attributions,
        reject_attribution,
    )

    if args.cmd == "list":
        out = list_attributions(status=args.status, limit=args.limit, offset=args.offset)
        print(json.dumps({"ok": True, **out}, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "reject":
        item = reject_attribution(args.canonical_hash, note=args.note)
        print(json.dumps({"ok": item is not None, "attribution": item}, ensure_ascii=False, indent=2))
        return 0 if item is not None else 1

    try:
        item = assign_attribution(
            canonical_hash=args.canonical_hash,
            question_text=args.question,
            kp_ids=args.kp,
            note=args.note,
            actor=args.actor,
        )
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps({"ok": item is not None, "attribution": item}, ensure_ascii=False, indent=2))
    return 0 if item is not None else 1


if __name__ == "__main__":
    raise SystemExit(main())
