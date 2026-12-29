#!/usr/bin/env python3
"""内容反馈（微课/知识卡/解题卡）运营工具。

示例：
  python scripts/content_feedback.py list
  python scripts/content_feedback.py list --status open --category wrong_content
  python scripts/content_feedback.py stats
  python scripts/content_feedback.py resolve cfb_xxx --status resolved --note "已修复例题答案并重生成"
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
    parser = argparse.ArgumentParser(description="Content feedback operations")
    parser.add_argument("--home", default="", help="Override runtime home")
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="List feedback items")
    p_list.add_argument("--status", default="")
    p_list.add_argument("--target-type", default="")
    p_list.add_argument("--target-id", default="")
    p_list.add_argument("--category", default="")
    p_list.add_argument("--limit", type=int, default=100)
    p_list.add_argument("--offset", type=int, default=0)

    sub.add_parser("stats", help="Aggregate feedback counts")

    p_resolve = sub.add_parser("resolve", help="Update an item's status")
    p_resolve.add_argument("feedback_id")
    p_resolve.add_argument(
        "--status", default="resolved", choices=("open", "resolved", "dismissed")
    )
    p_resolve.add_argument("--note", default="")

    args = parser.parse_args(argv)
    home = args.home or None

    from deeptutor.services import content_feedback

    if args.command == "list":
        result = content_feedback.list_feedback(
            status=args.status,
            target_type=args.target_type,
            target_id=args.target_id,
            category=args.category,
            limit=args.limit,
            offset=args.offset,
            home=home,
        )
    elif args.command == "stats":
        result = content_feedback.feedback_stats(home=home)
    else:
        result = content_feedback.resolve_feedback(
            args.feedback_id,
            status=args.status,
            note=args.note,
            home=home,
        )

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
