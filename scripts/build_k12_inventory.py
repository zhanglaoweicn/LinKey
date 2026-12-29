#!/usr/bin/env python3
"""生成 K12 全学科/全学段知识点建设总表（CSV）。

用途：把“学科 × 学段 × 年级 × 学期”的生产盘子列出来，作为内容建设台账。
不包含具体知识点内容；具体 KP 清单按学科/学期分批产出。

输出：data/kp/k12_inventory.csv（UTF-8 BOM，Excel 可直接打开）

用法：
  python scripts/build_k12_inventory.py
  python scripts/build_k12_inventory.py --out data/kp/k12_inventory.csv
"""

from __future__ import annotations

import argparse
import csv
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

GRADE_NAMES = {
    1: "一年级", 2: "二年级", 3: "三年级", 4: "四年级", 5: "五年级", 6: "六年级",
    7: "七年级", 8: "八年级", 9: "九年级",
    10: "高一", 11: "高二", 12: "高三",
}

# (subject, category, grades)
# category: core=数理核心, language=语言, humanities=人文, science=科学,
#           tech=技术, arts=艺术, pe=体育, labor=劳动
PRIMARY = [
    ("语文", "language", range(1, 7)),
    ("数学", "core", range(1, 7)),
    ("英语", "language", range(3, 7)),
    ("道德与法治", "humanities", range(1, 7)),
    ("科学", "science", range(1, 7)),
    ("信息科技", "tech", range(3, 7)),
    ("体育与健康", "pe", range(1, 7)),
    ("艺术（音乐）", "arts", range(1, 7)),
    ("艺术（美术）", "arts", range(1, 7)),
    ("劳动", "labor", range(1, 7)),
]

JUNIOR = [
    ("语文", "language", range(7, 10)),
    ("数学", "core", range(7, 10)),
    ("英语", "language", range(7, 10)),
    ("道德与法治", "humanities", range(7, 10)),
    ("历史", "humanities", range(7, 10)),
    ("地理", "humanities", range(7, 9)),
    ("生物", "science", range(7, 9)),
    ("物理", "science", range(8, 10)),
    ("化学", "science", range(9, 10)),
    ("信息科技", "tech", range(7, 10)),
    ("体育与健康", "pe", range(7, 10)),
    ("艺术（音乐）", "arts", range(7, 10)),
    ("艺术（美术）", "arts", range(7, 10)),
    ("劳动", "labor", range(7, 10)),
]

SENIOR = [
    ("语文", "language", range(10, 13)),
    ("数学", "core", range(10, 13)),
    ("英语", "language", range(10, 13)),
    ("思想政治", "humanities", range(10, 13)),
    ("历史", "humanities", range(10, 13)),
    ("地理", "humanities", range(10, 13)),
    ("物理", "science", range(10, 13)),
    ("化学", "science", range(10, 13)),
    ("生物", "science", range(10, 13)),
    ("信息技术", "tech", range(10, 13)),
    ("通用技术", "tech", range(10, 13)),
    ("体育与健康", "pe", range(10, 13)),
    ("艺术（音乐）", "arts", range(10, 13)),
    ("艺术（美术）", "arts", range(10, 13)),
]

STAGES = [
    ("小学", PRIMARY, "人教版2024新版（待核对）"),
    ("初中", JUNIOR, "人教版2024新版（待核对）"),
    ("高中", SENIOR, "统编/人教版（待核对）"),
]

HEADERS = [
    "stage", "grade", "term", "subject", "category", "edition", "volume",
    "kp_status", "kp_candidates", "kp_reviewed", "cards_reviewed",
    "lessons_published", "owner", "notes",
]


def edition_for(stage: str, subject: str) -> str:
    if stage == "高中":
        if subject in {"语文", "思想政治", "历史"}:
            return "统编版（待核对）"
        if subject in {"数学", "物理", "化学", "生物", "地理"}:
            return "人教版（待核对）"
        if subject == "英语":
            return "人教版/外研版（待核对）"
        return "待核对"
    # 小学/初中
    if subject in {"语文", "道德与法治", "历史"}:
        return "统编版2024新版（待核对）"
    if subject in {"数学", "物理", "化学", "生物", "地理"}:
        return "人教版2024新版（待核对）"
    if subject == "英语":
        return "人教版2024新版（待核对；版本需确认）"
    if subject == "科学":
        return "教科版/人教版（待核对）"
    return "待核对"


def volume_for(stage: str, grade: int, term: str) -> str:
    name = GRADE_NAMES[grade]
    if stage == "高中":
        return "待核对（必修/选择性必修）"
    return f"{name}{term}册"


def main() -> int:
    p = argparse.ArgumentParser(description="生成 K12 全学科建设总表")
    p.add_argument("--out", default="data/kp/k12_inventory.csv")
    args = p.parse_args()

    out = Path(args.out)
    if not out.is_absolute():
        out = ROOT / out
    out.parent.mkdir(parents=True, exist_ok=True)

    rows: list[dict[str, object]] = []
    for stage, subjects, _ in STAGES:
        for subject, category, grades in subjects:
            for grade in grades:
                for term in ("上", "下"):
                    row = {
                        "stage": stage,
                        "grade": GRADE_NAMES[grade],
                        "term": term,
                        "subject": subject,
                        "category": category,
                        "edition": edition_for(stage, subject),
                        "volume": volume_for(stage, grade, term),
                        "kp_status": "not_started",
                        "kp_candidates": "",
                        "kp_reviewed": "",
                        "cards_reviewed": "",
                        "lessons_published": "",
                        "owner": "",
                        "notes": "",
                    }
                    # 第一份已开工样张：初中数学七上（2024 新版）
                    if stage == "初中" and subject == "数学" and grade == 7 and term == "上":
                        row.update({
                            "kp_status": "draft_done",
                            "kp_candidates": 88,
                            "notes": "候选表 docs/kp-2026-12-13-math-g7-v1-draft.md；待教研审",
                        })
                    rows.append(row)

    with out.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=HEADERS)
        writer.writeheader()
        writer.writerows(rows)

    print(f"written {out} rows={len(rows)}")
    # 简单汇总
    by_stage: dict[str, int] = {}
    for row in rows:
        by_stage[row["stage"]] = by_stage.get(row["stage"], 0) + 1
    print("by stage:", by_stage)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
