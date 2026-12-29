#!/usr/bin/env python3
"""把 knowledge/cards 全量汇总成统一知识点索引（knowledge/k12/index.json）。

- 每个知识卡就是一个知识点；索引只保留轻量字段，不复制卡正文；
- 按 subject / grade / chapter / id 排序，便于匹配与分批生成课件；
- 输出覆盖统计：总知识点、各学科/年级数量、已有课件的 KP 数。

用法：
  python scripts/build_kp_index.py
  python scripts/build_kp_index.py --out knowledge/k12/index.json
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
import time

ROOT = Path(__file__).resolve().parent.parent


def stage_of(grade: str) -> str:
    if any(k in grade for k in ("必修", "选择性")):
        return "senior"
    if any(k in grade for k in ("七", "八", "九")):
        return "junior"
    return ""


def main() -> int:
    ap = argparse.ArgumentParser(description="汇总全量知识卡为统一知识点索引")
    ap.add_argument("--cards", default="knowledge/cards")
    ap.add_argument("--lessons", default="knowledge/lessons")
    ap.add_argument("--out", default="knowledge/k12/index.json")
    args = ap.parse_args()

    cards_dir = ROOT / args.cards if not Path(args.cards).is_absolute() else Path(args.cards)
    lessons_dir = ROOT / args.lessons if not Path(args.lessons).is_absolute() else Path(args.lessons)
    out_path = ROOT / args.out if not Path(args.out).is_absolute() else Path(args.out)

    points = []
    seen = set()
    for path in sorted(cards_dir.rglob("*.json")):
        try:
            card = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        cid = str(card.get("id") or "").strip()
        if not cid or cid in seen:
            continue
        seen.add(cid)
        grade = str(card.get("grade") or "")
        points.append({
            "id": cid,
            "subject": card.get("subject") or "",
            "stage": stage_of(grade),
            "grade": grade,
            "chapter": card.get("chapter") or "",
            "title": card.get("title") or "",
            "definition_hint": str(card.get("definition") or "")[:120],
            "prerequisites": card.get("prerequisites") or [],
            "visual_needs": card.get("visual_needs") or [],
            "review": card.get("review") or "",
            "priority": "",           # 由课程清单补充；全量索引不臆造
            "card_path": path.relative_to(ROOT).as_posix(),
        })

    # 已有课件的知识点（以 knowledge/lessons/<subject>/<id>/lesson.html 为准）
    has_lesson = 0
    for p in points:
        subject = str(p.get("subject") or "")
        if (lessons_dir / subject / p["id"] / "lesson.html").is_file():
            has_lesson += 1

    by_subject = Counter(p["subject"] for p in points)
    by_grade = Counter((p["subject"], p["grade"]) for p in points)
    index = {
        "version": 1,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "note": "全量知识点索引：每个知识卡一条。priority 以各年级课程清单为准。",
        "total": len(points),
        "has_lesson": has_lesson,
        "by_subject": dict(sorted(by_subject.items())),
        "points": points,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(index, ensure_ascii=False, indent=1) + "\n",
                        encoding="utf-8")

    print(f"index: {out_path}")
    print(f"points: {len(points)}  has_lesson: {has_lesson}")
    print("by subject:", dict(sorted(by_subject.items())))
    print("by subject/grade:")
    for (subject, grade), n in sorted(by_grade.items()):
        print(f"  {subject:9s} {grade:16s} {n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
