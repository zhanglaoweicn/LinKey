#!/usr/bin/env python3
"""从本仓 knowledge/ 构建知识快照 v2 目录（manifest + 文件 + gzip）。

输出目录结构：
  out/snapshots/v2/manifest.json
  out/snapshots/v2/files/k12/index.json
  out/snapshots/v2/files/cards/math.json
  out/snapshots/v2/files/kgraph/nodes.json
  ...（与 manifest files[].path 一致）

用法：
  python scripts/build_kg_snapshot.py
  python scripts/build_kg_snapshot.py --knowledge-dir knowledge --out out/snapshots/v2
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from knowledge_snapshot_v2 import build_snapshot_v2_from_dir  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建知识快照 v2 目录")
    parser.add_argument("--knowledge-dir", type=Path, default=ROOT / "knowledge")
    parser.add_argument("--out", type=Path, default=ROOT / "out" / "snapshots" / "v2")
    args = parser.parse_args(argv)

    knowledge_dir = args.knowledge_dir if args.knowledge_dir.is_absolute() else (ROOT / args.knowledge_dir)
    out_dir = args.out if args.out.is_absolute() else (ROOT / args.out)
    manifest, files = build_snapshot_v2_from_dir(knowledge_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    files_dir = out_dir / "files"
    for rel, data in files.items():
        target = files_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        "[snapshot] "
        f"snapshot_id={manifest['snapshot_id']} files={len(files)} "
        f"bytes={manifest['counts']['snapshot_bytes']} "
        f"capabilities={manifest['capabilities']}"
    )
    print(f"[snapshot] wrote {out_dir / 'manifest.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
