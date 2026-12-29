#!/usr/bin/env python3
"""把 Markdown 知识点草案表导入为 K12 KP 索引 JSON。

输入：docs/kp-2026-12-13-math-g7-v1-draft.md
输出：knowledge/k12/math_g7/index.json

只解析表格中的目录级标题与自写一句话说明；不含教材正文。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MD = ROOT / "docs" / "kp-2026-12-13-math-g7-v1-draft.md"
DEFAULT_OUT = ROOT / "knowledge" / "k12" / "math_g7" / "index.json"

CHAPTER_RE = re.compile(r"^##\s+\d+\.\s+第([一二三四五六七八九十]+)章\s+(.+)$")
ROW_RE = re.compile(r"^\|\s*(\d+)\s*\|")

CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6,
          "七": 7, "八": 8, "九": 9, "十": 10}


def infer_visual(title: str, text: str) -> list[str]:
    t = title + text
    out: list[str] = []
    if any(k in t for k in ("数轴", "大小", "相反数", "绝对值")):
        out.append("number-line")
    if any(k in t for k in ("方程", "整式", "代数式", "乘方", "科学记数法", "公式")):
        out.append("formula")
    if any(k in t for k in ("几何", "线段", "射线", "直线", "角", "余角", "补角", "中点")):
        out.extend(["geometry-2d", "angle", "labeled"])
    if any(k in t for k in ("应用", "等量关系", "步骤", "混合运算", "运算顺序")):
        out.append("flow")
    if any(k in t for k in ("分类", "比较", "近似数", "精确度", "法则")):
        out.append("table")
    # 去重保序
    seen = set()
    result = []
    for v in out:
        if v not in seen:
            seen.add(v)
            result.append(v)
    return result or ["flow"]


def parse(md_path: Path) -> list[dict]:
    lines = md_path.read_text(encoding="utf-8").splitlines()
    chapter_no = 0
    chapter_name = ""
    rows: list[dict] = []
    for line in lines:
        m = CHAPTER_RE.match(line.strip())
        if m:
            chapter_no = CN_NUM.get(m.group(1), chapter_no + 1)
            chapter_name = m.group(2).strip()
            continue
        if not ROW_RE.match(line.strip()):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 7:
            continue
        num = int(cells[0])
        section = cells[1]
        title = cells[2]
        desc = cells[3]
        prereq_raw = cells[4]
        priority = cells[5]
        old_card = cells[6]
        rows.append({
            "num": num,
            "chapter_no": chapter_no,
            "chapter": chapter_name,
            "section": section,
            "title": title,
            "description": desc,
            "prereq_raw": prereq_raw,
            "priority": priority,
            "old_card": old_card,
        })
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description="导入 KP 草案为 JSON 索引")
    ap.add_argument("--md", default=str(DEFAULT_MD))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    args = ap.parse_args()

    md_path = Path(args.md)
    if not md_path.is_absolute():
        md_path = ROOT / md_path
    out_path = Path(args.out)
    if not out_path.is_absolute():
        out_path = ROOT / out_path

    rows = parse(md_path)
    if not rows:
        print(f"没有解析到表格行：{md_path}")
        return 1

    # 先按章节分配 id
    counters: dict[int, int] = {}
    for row in rows:
        c = row["chapter_no"] or 1
        counters[c] = counters.get(c, 0) + 1
        row["id"] = f"math-j3-c{c:02d}-kp{counters[c]:02d}"

    by_num = {r["num"]: r["id"] for r in rows}
    points: list[dict] = []
    for row in rows:
        prereq_ids: list[str] = []
        for token in re.findall(r"#(\d+)", row["prereq_raw"] or ""):
            pid = by_num.get(int(token))
            if pid and pid != row["id"]:
                prereq_ids.append(pid)
        weight = {"P0": 3, "P1": 2, "P2": 1}.get(row["priority"].upper(), 2)
        points.append({
            "id": row["id"],
            "subject": "math",
            "stage": "junior",
            "grade": "七年级上",
            "chapter": row["chapter"],
            "section": row["section"],
            "title": row["title"],
            "definition_hint": row["description"],
            "prerequisites": prereq_ids,
            "visual_needs": infer_visual(row["title"], row["description"]),
            "exam_weight": weight,
            "priority": row["priority"].upper(),
            "old_card": row["old_card"],
            "source": "人教版2024新版目录（自写标题，非原文）",
            "review": "seed",
            "meta": {
                "draft": True,
                "source_doc": str(md_path.relative_to(ROOT)).replace("\\", "/"),
                "note": "候选表导入；待教研审",
            },
        })

    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": "math_g7_2024_v0.1",
        "note": "人教版2024新版七年级上册数学 KP 候选；由 docs/kp-2026-12-13-math-g7-v1-draft.md 导入",
        "points": points,
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    p0 = sum(1 for p in points if p["priority"] == "P0")
    print(f"written {out_path} points={len(points)} P0={p0}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
