#!/usr/bin/env python3
"""知识点 × 渲染能力 缺口报告（MVP）。

读取 knowledge/index.json，对照两条产品线现有的可视化能力：
  - video:  video_lesson/remotion/kit.tsx 导出的图元
  - anim:   DiagramRenderer / visualize 的 figure kind

输出 knowledge/gap-report.md 与控制台摘要。只做覆盖盘点，不修改任何产品代码。
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "knowledge" / "index.json"
REPORT = ROOT / "knowledge" / "gap-report.md"
KIT = ROOT / "vendor/DeepTutor/deeptutor/agents/video_lesson/remotion/kit.tsx"
DIAGRAM_TYPES = ROOT / "vendor/DeepTutor/web/components/homework/DiagramRenderer/types.ts"

# 规范化：知识点里写的 visual id → 两条产品线的能力 id
VIDEO_CAPABILITIES = {
    "number-line": "NumberLine",
    "grid": "Grid",
    "angle": "AngleMark",
    "forces": "Forces",
    "bars": "Bars",
    "callout": "Callout",
    "flow": "Flow",
    "labeled": "Labeled",
    "chem-eq": "ChemEq",
    "illustration": "Illustration",
    "timeline": "Timeline",
    "formula": "Formula",
    "fraction": "Frac",
    "plot": "Plot",
    "map": "ChinaMap",
    "circuit": "Circuit",
    "tree": "Tree",
    "particle": "Particle",
    "pedigree": "Pedigree",
    "table": "Table",
    "venn": "Venn",
    "chart": "Chart",
    "geometry-2d": "Geometry",
    "ray": "Optics",
    "lens": "Optics",
    "solid-3d": "Solid",
    "molecule-3d": "Solid",
    "crystal-3d": "Solid",
}

ANIM_CAPABILITIES = {
    "plot": "plot",
    "chart": "chartjs",
    "table": "table",
    "venn": "venn",
    "flow": "mermaid",
    "mindmap": "mermaid",
    "geometry-2d": "geometry",
    "forces": "force",
    "solid-3d": "scene3d",
    "molecule-3d": "scene3d",
    "crystal-3d": "scene3d",
    "circuit": "circuit",
    "ray": "optics",
    "lens": "optics",
    "particle": "particle",
    "pedigree": "pedigree",
    "tree": "tree",
    "labeled": "labeled",
    "chem-eq": "chem-eq",
    "number-line": "number-line",
    "formula": "formula",
    "angle": "geometry",
    "illustration": "labeled",
    "grid": "plot",
}

ALIASES = {
    "motion-graph": "plot",
    "cell-diagram": "illustration",
}


def canonical(visual: str) -> str:
    return ALIASES.get(visual, visual)


def kit_exports() -> set[str]:
    text = KIT.read_text(encoding="utf-8")
    return set(re.findall(r"export const ([A-Z][A-Za-z0-9]*)", text))


def anim_kinds() -> set[str]:
    text = DIAGRAM_TYPES.read_text(encoding="utf-8")
    return set(re.findall(r"kind:\s*'([a-z0-9-]+)'", text))


def status(visual: str, kind: str, kit: set[str], kinds: set[str]) -> str:
    visual = canonical(visual)
    if kind == "video":
        cap = VIDEO_CAPABILITIES.get(visual)
        if cap and cap in kit:
            return "covered"
        # 插图可以覆盖一部分"实体结构"，但不算精确图元
        if visual in {"cell-diagram", "illustration", "labeled"} and "Illustration" in kit:
            return "partial"
    else:
        cap = ANIM_CAPABILITIES.get(visual)
        if cap and cap in kinds:
            return "covered"
    # 另一条产品线有，也算"部分覆盖"（产品层面尚可用）
    other = ANIM_CAPABILITIES.get(visual) if kind == "video" else VIDEO_CAPABILITIES.get(visual)
    pool = kinds if kind == "video" else kit
    if other and other in pool:
        return "partial"
    return "missing"


def main() -> None:
    data = json.loads(INDEX.read_text(encoding="utf-8"))
    points = data.get("points") or []
    kit = kit_exports()
    kinds = anim_kinds()

    per_subject: dict[str, dict[str, Counter]] = defaultdict(lambda: {"video": Counter(), "anim": Counter()})
    missing: dict[str, Counter] = {"video": Counter(), "anim": Counter()}
    weighted_missing: dict[str, Counter] = {"video": Counter(), "anim": Counter()}
    weight_total: dict[str, dict[str, Counter]] = defaultdict(lambda: {"video": Counter(), "anim": Counter()})
    rows: list[tuple[str, str, str, str, str]] = []

    for point in points:
        subject = point.get("subject", "?")
        visuals = point.get("visual_needs") or []
        weight = int(point.get("exam_weight") or 2)
        for kind in ("video", "anim"):
            worst = "covered"
            for visual in visuals:
                st = status(visual, kind, kit, kinds)
                if st == "missing":
                    missing[kind][canonical(visual)] += 1
                    weighted_missing[kind][canonical(visual)] += weight
                if st == "missing":
                    worst = "missing"
                elif st == "partial" and worst == "covered":
                    worst = "partial"
            per_subject[subject][kind][worst] += 1
            weight_total[subject][kind][worst] += weight
        rows.append((subject, point.get("grade", ""), point.get("chapter", ""), point.get("title", ""), ",".join(visuals)))

    lines = ["# 知识点 × 渲染能力 缺口报告", "", f"- 知识点条目：{len(points)}", ""]
    lines.append("## 汇总")
    lines.append("")
    lines.append("| 学科 | 视频-覆盖 | 视频-部分 | 视频-缺失 | 视频-缺失权重 | 动画-覆盖 | 动画-部分 | 动画-缺失 | 动画-缺失权重 |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for subject in sorted(per_subject):
        v = per_subject[subject]["video"]
        a = per_subject[subject]["anim"]
        wv = weight_total[subject]["video"]
        wa = weight_total[subject]["anim"]
        lines.append(
            f"| {subject} | {v['covered']} | {v['partial']} | {v['missing']} | {wv['missing']} | "
            f"{a['covered']} | {a['partial']} | {a['missing']} | {wa['missing']} |"
        )
    lines += ["", "## 缺失最多的可视化能力", ""]
    for kind, label in (("video", "视频课件"), ("anim", "动画讲解")):
        lines.append(f"### {label}")
        lines.append("")
        if not missing[kind]:
            lines.append("（无）")
        else:
            for visual, count in missing[kind].most_common(12):
                lines.append(
                    f"- `{visual}`：{count} 个知识点需要（考试权重 {weighted_missing[kind][visual]}），当前缺失"
                )
        lines.append("")

    lines += ["## 明细", "", "| 学科 | 年级 | 章节 | 知识点 | 需要的可视化 |", "|---|---|---|---|---|"]
    for subject, grade, chapter, title, visuals in rows:
        lines.append(f"| {subject} | {grade} | {chapter} | {title} | {visuals} |")

    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(f"points={len(points)} report={REPORT}")
    for subject in sorted(per_subject):
        v = per_subject[subject]["video"]
        a = per_subject[subject]["anim"]
        print(f"{subject:9s} video {v['covered']:2d}/{v['partial']:2d}/{v['missing']:2d}  anim {a['covered']:2d}/{a['partial']:2d}/{a['missing']:2d}")
    print("missing video:", missing["video"].most_common(8))
    print("weighted    :", weighted_missing["video"].most_common(8))
    print("missing anim :", missing["anim"].most_common(8))


if __name__ == "__main__":
    main()
