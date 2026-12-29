"""build_prereq_lookup.py — 从 kgraph 节点/边构建 card_id→先修链查询表。

输出 knowledge/kgraph/prereq-lookup.json，cloud_factory_worker 在 _public_card_view
合并进 /v1/cards/match、/v1/assist/card 等响应（见 docs/plan-2026-12-20-prereq-lookup-wiring.md）。
幂等：同输入同输出（generated_at 显式传 --now 时）。

运行：仓库根  python -I scripts/build_prereq_lookup.py [--stdout]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from prereq_lookup import build_lookup  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
KG_DIR = ROOT / "knowledge" / "kgraph"
CARDS_DIR = ROOT / "knowledge" / "cards"
OUT = KG_DIR / "prereq-lookup.json"


def main() -> int:
    ap = argparse.ArgumentParser(description="build kgraph prereq-lookup.json")
    ap.add_argument("--stdout", action="store_true", help="打印结果而不写文件")
    ap.add_argument("--now", default=None, help="显式 generated_at（幂等对比用）")
    args = ap.parse_args()

    nodes = json.loads((KG_DIR / "nodes.json").read_text(encoding="utf-8"))
    edges = json.loads((KG_DIR / "edges.json").read_text(encoding="utf-8"))
    card_ids = {p.stem for p in CARDS_DIR.glob("*/*.json")}
    out = build_lookup(nodes, edges, card_ids, now=args.now)
    if args.stdout:
        print(json.dumps(out, ensure_ascii=False, indent=1)[:2000])
        return 0
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    n_cards = len(out.get("entries", {}))
    n_prereqs = sum(len(v) for v in out.get("entries", {}).values())
    print(json.dumps({"ok": True, "path": str(OUT), "cards": n_cards, "prereqs": n_prereqs},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
