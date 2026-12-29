#!/usr/bin/env python3
"""把 shuxuepai 全站目录提取结果整理为云端知识点导入索引。

输入（默认 data/shuxuepai/）：
  books.json              /api/catalog/books 全量书目
  nodes_by_book.json      {book_id: [catalog nodes]} 各册目录树
  resources_by_key.json   {"学科|知识点标题": {items:[...]}} 视频讲解 summary

输出：
  knowledge/k12/shuxuepai/index.json   去重后的知识点（按 学科+标题 合并）
  data/shuxuepai/occurrences.json      每册教材的完整出处映射

去重策略：同一「学科 + 知识点标题」在多版本教材重复出现时只保留一条知识点；
grade/chapter 取出现次数最多的教材位置，全部 node_id/book_id 保留在 meta 中。
导入云端后默认 auto_generate=false（仅展示，不自动触发知识卡/微课生成）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path
import time

ROOT = Path(__file__).resolve().parent.parent

SUBJECT_CODES = {
    "数学": "math",
    "物理": "physics",
    "化学": "chemistry",
    "生物": "biology",
    "地理": "geography",
}
STAGE_CODES = {"小学": "primary", "初中": "junior", "高中": "senior"}
STAGE_ORDER = {"primary": 0, "junior": 1, "senior": 2}
VISUAL_VOCAB = {
    "number-line", "plot", "motion-graph", "grid", "angle", "forces", "bars",
    "flow", "labeled", "chem-eq", "illustration", "cell-diagram", "formula",
    "table", "venn", "chart", "geometry-2d", "solid-3d", "molecule-3d",
    "crystal-3d", "circuit", "ray", "lens", "particle", "pedigree", "tree",
}


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def grade_label(book: dict) -> str:
    title = str(book.get("title") or "").strip()
    grade = str(book.get("grade") or "").strip()
    stage = str(book.get("stage") or "")
    if stage in ("小学", "初中") and grade:
        if "上册" in title:
            return grade + "上"
        if "下册" in title:
            return grade + "下"
        if "全一册" in title:
            return grade + "全一册"
        return grade
    if stage == "高中":
        return title.replace(" ", "")
    return title


def infer_visual(subject: str, title: str, summary: str) -> list[str]:
    text = f"{title} {summary}"
    out = ["flow"]

    def add(v: str) -> None:
        if v in VISUAL_VOCAB and v not in out:
            out.append(v)

    if subject == "math":
        if any(k in text for k in ("公式", "方程", "函数", "定理", "运算", "计算", "证明", "不等式", "数列", "向量")):
            add("formula")
        if any(k in text for k in ("立体", "空间", "棱柱", "棱锥", "球", "圆柱", "圆锥")):
            add("solid-3d")
        elif any(k in text for k in ("几何", "三角形", "角", "直线", "平面", "圆", "图形", "向量")):
            add("geometry-2d")
        if any(k in text for k in ("统计", "图表", "数据", "频率", "概率")):
            add("chart")
    elif subject == "physics":
        if any(k in text for k in ("电路", "电流", "电压", "电阻", "电功率")):
            add("circuit")
        if any(k in text for k in ("力", "运动", "速度", "加速度", "牛顿")):
            add("forces")
        if any(k in text for k in ("光", "反射", "折射", "透镜", "成像")):
            add("ray")
        if any(k in text for k in ("波", "振动", "声音")):
            add("plot")
    elif subject == "chemistry":
        if any(k in text for k in ("化学方程式", "反应", "离子", "氧化", "还原")):
            add("chem-eq")
        if any(k in text for k in ("分子", "原子", "结构", "晶体", "晶胞")):
            add("molecule-3d")
        if any(k in text for k in ("实验", "流程", "工业", "制备")):
            add("flow")
    elif subject == "biology":
        if any(k in text for k in ("细胞", "细胞器", "显微镜")):
            add("cell-diagram")
        if any(k in text for k in ("遗传", "系谱", "杂交", "基因")):
            add("pedigree")
        if any(k in text for k in ("分类", "进化", "系统", "生态")):
            add("tree")
    elif subject == "geography":
        if any(k in text for k in ("分布", "统计", "人口", "气候", "降水", "气温")):
            add("chart")
        if any(k in text for k in ("地图", "等高线", "经纬", "区域", "地形")):
            add("plot")
        if any(k in text for k in ("示意", "景观", "地貌")):
            add("illustration")
    return out[:3]


def main() -> int:
    ap = argparse.ArgumentParser(description="Build shuxuepai knowledge point import index")
    ap.add_argument("--data", default="data/shuxuepai")
    ap.add_argument("--out", default="knowledge/k12/shuxuepai/index.json")
    ap.add_argument("--occurrences", default="data/shuxuepai/occurrences.json")
    args = ap.parse_args()

    data_dir = Path(args.data)
    if not data_dir.is_absolute():
        data_dir = ROOT / data_dir
    books = read_json(data_dir / "books.json", []) or []
    nodes_by_book = read_json(data_dir / "nodes_by_book.json", {}) or {}
    resources_by_key = read_json(data_dir / "resources_by_key.json", {}) or {}
    book_by_id = {str(b.get("id")): b for b in books}

    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for book_index, (book_id, nodes) in enumerate(nodes_by_book.items()):
        book = book_by_id.get(book_id) or {"id": book_id, "title": "", "subject": "", "stage": ""}
        subject_cn = str(book.get("subject") or "")
        subject = SUBJECT_CODES.get(subject_cn, subject_cn or "other")
        stage_cn = str(book.get("stage") or "")
        stage = STAGE_CODES.get(stage_cn, "")
        by_id = {str(n.get("id")): n for n in nodes}
        for node in nodes:
            if node.get("kind") != "knowledge":
                continue
            title = str(node.get("title") or "").strip()
            if not title:
                continue
            chain = []
            cur = by_id.get(str(node.get("parent_id") or ""))
            guard = 0
            while cur and guard < 12:
                chain.append(cur)
                cur = by_id.get(str(cur.get("parent_id") or ""))
                guard += 1
            chapter = next((str(x.get("title") or "") for x in chain if x.get("kind") == "chapter"), "")
            section = next((str(x.get("title") or "") for x in chain if x.get("kind") == "section"), "")
            if not chapter:
                chapter = next((str(x.get("title") or "") for x in chain if x.get("kind") == "volume"), "")
            chapter_path = f"{chapter} · {section}" if chapter and section else (chapter or section)
            groups[(subject, title)].append({
                "book_id": book_id,
                "book_index": book_index,
                "book_label": str(book.get("label") or ""),
                "book_title": str(book.get("title") or ""),
                "textbook": str(book.get("textbook") or ""),
                "stage": stage,
                "grade": grade_label(book),
                "chapter": chapter_path,
                "chapter_title": chapter,
                "section": section,
                "node_id": str(node.get("id") or ""),
                "position": int(node.get("position") or 0),
                "subject_cn": subject_cn,
            })

    points = []
    occurrences_doc = {}
    missing_summaries = 0
    for (subject, title), occs in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[1][0]["stage"], kv[0][1])):
        occs.sort(key=lambda o: (STAGE_ORDER.get(o["stage"], 9), o["book_index"], o["position"], o["node_id"]))
        combo_counts = Counter((o["stage"], o["grade"], o["chapter"]) for o in occs)
        rep = min(
            occs,
            key=lambda o: (
                -combo_counts[(o["stage"], o["grade"], o["chapter"])],
                STAGE_ORDER.get(o["stage"], 9),
                o["book_index"],
                o["position"],
                o["node_id"],
            ),
        )
        resource_key = f"{rep['subject_cn']}|{title}"
        resource_entry = resources_by_key.get(resource_key) or {}
        items = resource_entry.get("items") or []
        summaries: list[str] = []
        resource_ids: list[str] = []
        durations: list[float] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            rid = str(it.get("id") or "")
            if rid:
                resource_ids.append(rid)
            summary = str(it.get("summary") or "").strip()
            if summary and summary not in summaries:
                summaries.append(summary)
            dur = ((it.get("files") or {}).get("main") or {}).get("duration")
            if isinstance(dur, (int, float)) and dur > 0:
                durations.append(float(dur))
        if not summaries:
            missing_summaries += 1
        definition_hint = summaries[0] if summaries else ""
        if len(definition_hint) > 1200:
            definition_hint = definition_hint[:1200]
        digest = hashlib.sha1(f"{subject}\0{title}".encode("utf-8")).hexdigest()[:12]
        pid = f"sxp-{subject}-{digest}"
        point = {
            "id": pid,
            "subject": subject,
            "stage": rep["stage"],
            "grade": rep["grade"],
            "chapter": rep["chapter"],
            "section": rep["section"],
            "title": title,
            "definition_hint": definition_hint,
            "prerequisites": [],
            "visual_needs": infer_visual(subject, title, " ".join(summaries)),
            "exam_weight": 2,
            "priority": "",
            "review": "seed",
            "source": "shuxuepai",
            "auto_generate": False,
            "book_id": rep["book_id"],
            "book_label": rep["book_label"],
            "textbook": rep["textbook"],
            "meta": {
                "source_site": "https://edu.shuxuepai.com",
                "source_url": "https://edu.shuxuepai.com/courses/platform?view=books",
                "auto_generate": False,
                "occurrence_count": len(occs),
                "book_ids": list(dict.fromkeys(o["book_id"] for o in occs)),
                "node_ids": [o["node_id"] for o in occs],
                "resource_ids": list(dict.fromkeys(resource_ids)),
                "summaries": summaries[1:],
                "total_duration_seconds": round(sum(durations), 2) if durations else 0,
            },
        }
        points.append(point)
        occurrences_doc[pid] = {
            "title": title,
            "subject": subject,
            "subject_cn": rep["subject_cn"],
            "occurrences": [
                {k: o[k] for k in ("book_id", "book_label", "book_title", "textbook", "stage", "grade", "chapter_title", "section", "node_id", "position")}
                for o in occs
            ],
        }

    by_subject = Counter(p["subject"] for p in points)
    payload = {
        "version": 1,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source": "https://edu.shuxuepai.com/courses/platform?view=books",
        "note": "shuxuepai 全站教材目录提取；按学科+标题去重；auto_generate=false 仅入库。",
        "total": len(points),
        "by_subject": dict(sorted(by_subject.items())),
        "points": points,
    }
    out_path = Path(args.out)
    if not out_path.is_absolute():
        out_path = ROOT / out_path
    write_json(out_path, payload)
    occ_path = Path(args.occurrences)
    if not occ_path.is_absolute():
        occ_path = ROOT / occ_path
    write_json(occ_path, occurrences_doc)

    print(f"wrote {out_path}")
    print(f"unique points: {len(points)}  (raw occurrences: {sum(len(v) for v in groups.values())})")
    print(f"by subject: {dict(sorted(by_subject.items()))}")
    print(f"missing summary: {missing_summaries}")
    print(f"occurrences: {occ_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
