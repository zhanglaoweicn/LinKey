#!/usr/bin/env python3
"""知识快照 v2 发布 / 激活 / 回滚 CLI（本地研究版）。

用法：
  python scripts/release_kg_snapshot.py release --note "首次试点快照"
  python scripts/release_kg_snapshot.py list
  python scripts/release_kg_snapshot.py activate ks_xxxx
  python scripts/release_kg_snapshot.py rollback
  python scripts/release_kg_snapshot.py verify
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import kg_snapshot_store as store  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="知识快照发布/激活/回滚")
    parser.add_argument("--store-dir", type=Path, default=ROOT / "out" / "cloud" / "snapshots")
    parser.add_argument("--knowledge-dir", type=Path, default=ROOT / "knowledge")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_rel = sub.add_parser("release")
    p_rel.add_argument("--note", default="")
    p_rel.add_argument("--no-activate", action="store_true")
    p_rel.add_argument("--json", action="store_true")
    sub.add_parser("list")
    p_act = sub.add_parser("activate")
    p_act.add_argument("snapshot_id")
    sub.add_parser("rollback")
    sub.add_parser("verify")
    args = parser.parse_args(argv)

    store_dir = args.store_dir if args.store_dir.is_absolute() else (ROOT / args.store_dir)
    knowledge_dir = args.knowledge_dir if args.knowledge_dir.is_absolute() else (ROOT / args.knowledge_dir)

    try:
        if args.cmd == "release":
            result = store.release_from_knowledge_dir(
                knowledge_dir, store_dir, note=args.note, activate=not args.no_activate
            )
            print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else
                  f"[snapshot] released {result['snapshot_id']} active={result['active_snapshot_id']} total={result['snapshots']}")
            return 0
        if args.cmd == "list":
            index = store.list_snapshots(store_dir)
            print(json.dumps(index, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "activate":
            result = store.activate_snapshot(store_dir, args.snapshot_id)
            print(f"[snapshot] active={result['active_snapshot_id']}")
            return 0
        if args.cmd == "rollback":
            result = store.rollback_snapshot(store_dir)
            print(f"[snapshot] rollback {result.get('rolled_back_from')} -> {result['active_snapshot_id']}")
            return 0
        if args.cmd == "verify":
            loaded = store.load_active(store_dir)
            if loaded is None:
                print("[snapshot] no active snapshot", file=sys.stderr)
                return 1
            manifest, files = loaded
            missing = [
                e.get("path") for e in manifest.get("files") or []
                if str(e.get("path") or "") not in files
            ]
            if missing:
                print(f"[snapshot] missing files: {missing[:5]}", file=sys.stderr)
                return 1
            import hashlib

            bad: list[str] = []
            for entry in manifest.get("files") or []:
                if not isinstance(entry, dict):
                    continue
                rel = str(entry.get("path") or "")
                data = files.get(rel)
                if not isinstance(data, (bytes, bytearray)):
                    continue
                expected_sha = str(entry.get("sha256") or "")
                if expected_sha and hashlib.sha256(data).hexdigest() != expected_sha:
                    bad.append(f"{rel}:sha256")
                    continue
                expected_bytes = entry.get("bytes")
                if expected_bytes is not None and len(data) != int(expected_bytes):
                    bad.append(f"{rel}:size")
            if bad:
                print(f"[snapshot] corrupted files: {bad[:5]}", file=sys.stderr)
                return 1
            print(
                f"[snapshot] verified {manifest.get('snapshot_id')} "
                f"files={len(files)} capabilities={manifest.get('capabilities')}"
            )
            return 0
    except Exception as exc:  # noqa: BLE001
        print(f"[snapshot] error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
