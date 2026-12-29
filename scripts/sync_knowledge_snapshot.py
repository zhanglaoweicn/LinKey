#!/usr/bin/env python3
"""同步云端版本化知识快照（知识卡 / K12 知识点 / kgraph / taxonomy）。

示例：
  python scripts/sync_knowledge_snapshot.py
  python scripts/sync_knowledge_snapshot.py --status
  python scripts/sync_knowledge_snapshot.py --force
  python scripts/sync_knowledge_snapshot.py --base-url http://127.0.0.1:8788
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_VENDOR = ROOT / "vendor" / "DeepTutor"
if str(_VENDOR) not in sys.path:
    sys.path.insert(0, str(_VENDOR))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync cloud knowledge snapshot")
    parser.add_argument("--base-url", default="")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--status", action="store_true", help="Only print local sync status")
    parser.add_argument("--home", default="", help="Override runtime home for synced root")
    args = parser.parse_args(argv)

    from deeptutor.services.knowledge_sync import sync_from_cloud, sync_status

    if args.status:
        print(json.dumps(sync_status(args.home or None), ensure_ascii=False, indent=2))
        return 0
    result = asyncio.run(
        sync_from_cloud(
            base_url=args.base_url or None,
            timeout=args.timeout,
            force=args.force,
            home=args.home or None,
        )
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
