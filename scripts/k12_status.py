#!/usr/bin/env python3
"""K12 内容生产状态：看 KP / 卡 / 课件 / bundle 的完成度。

用法：
  python scripts/k12_status.py
  python scripts/k12_status.py --index knowledge/k12/math_g7/index.json
  python scripts/k12_status.py --csv data/kp/math_g7_status.csv
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> int:
    ap = argparse.ArgumentParser(description="K12 内容生产状态")
    ap.add_argument("--index", default="knowledge/k12/math_g7/index.json")
    ap.add_argument("--csv", help="可选：导出逐条状态 CSV")
    args = ap.parse_args()

    idx_path = Path(args.index)
    if not idx_path.is_absolute():
        idx_path = ROOT / idx_path
    index = load_json(idx_path)
    points = index["points"]

    rows = []
    for p in points:
        pid = p["id"]
        card = ROOT / "knowledge" / "cards" / p["subject"] / f"{pid}.json"
        lesson_dir = ROOT / "knowledge" / "lessons" / p["subject"] / pid
        html = lesson_dir / "lesson.html"
        scene = lesson_dir / "scene.js"
        safe = f"{pid}_standard_v1.zip"
        bundle = ROOT / "out" / "lesson-bundles" / safe
        rows.append({
            "id": pid,
            "chapter": p.get("chapter", ""),
            "title": p.get("title", ""),
            "priority": p.get("priority", ""),
            "card": "yes" if card.is_file() else "",
            "lesson": "yes" if html.is_file() else "",
            "scene": "yes" if scene.is_file() else "",
            "bundle": "yes" if bundle.is_file() else "",
        })

    total = len(rows)
    cards = sum(1 for r in rows if r["card"])
    lessons = sum(1 for r in rows if r["lesson"])
    scenes = sum(1 for r in rows if r["scene"])
    bundles = sum(1 for r in rows if r["bundle"])
    p0 = [r for r in rows if r["priority"] == "P0"]
    print(f"index: {idx_path}")
    print(f"KP {total} | cards {cards} | lesson.html {lessons} | scene.js {scenes} | bundles {bundles}")
    print(f"P0 {len(p0)} | P0 cards {sum(1 for r in p0 if r['card'])} | P0 lessons {sum(1 for r in p0 if r['lesson'])}")
    print()
    print(f"{'id':<22} {'P':<3} {'card':<5} {'lesson':<7} {'scene':<6} {'bundle':<7} title")
    for r in rows:
        print(f"{r['id']:<22} {r['priority']:<3} {r['card']:<5} {r['lesson']:<7} {r['scene']:<6} {r['bundle']:<7} {r['title']}")

    if args.csv:
        out = Path(args.csv)
        if not out.is_absolute():
            out = ROOT / out
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)
        print(f"\nwritten {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
