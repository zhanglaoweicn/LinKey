#!/usr/bin/env python3
"""从 L1 图谱产物生成缺口/复核队列：knowledge/kgraph/edge-review-queue.md。

只读本仓产物，不读取外部数据。用途：把“没有先修边”的节点按学科/年级/章节
排成人工复核队列，供后续补边（人审或 LLM 提议后必须人审）。

用法：
  .venv/Scripts/python.exe -I scripts/report_kgraph_gaps.py
"""

from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
KGRAPH = ROOT / "knowledge" / "kgraph"


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def main() -> int:
    nodes_path = KGRAPH / "nodes.json"
    edges_path = KGRAPH / "edges.json"
    if not nodes_path.exists() or not edges_path.exists():
        print("[kgraph] 缺少 nodes.json / edges.json，先运行 build_kgraph.py", file=sys.stderr)
        return 2

    nodes = read_json(nodes_path)
    edges = read_json(edges_path)
    node_by_id = {node["id"]: node for node in nodes}

    # Only concept/skill/exercise nodes may legally own prerequisites_for edges
    # (validate_kgraph rejects prerequisite edges from figure/visual_element).
    def _can_have_prereq(node: dict[str, Any]) -> bool:
        return str(node.get("node_type") or "concept") in {"concept", "skill", "exercise"}

    missing = [
        node for node in nodes
        if not node.get("prerequisite_count") and _can_have_prereq(node)
    ]
    modeled = [node for node in nodes if node.get("prerequisite_count")]
    non_prereq_nodes = [
        node for node in nodes
        if not node.get("prerequisite_count") and not _can_have_prereq(node)
    ]
    by_subject = Counter(node["subject"] for node in missing)
    prereq_edges = [
        edge for edge in edges
        if str(edge.get("type") or "prerequisites_for") == "prerequisites_for"
    ]
    edges_by_subject = Counter(
        node_by_id[str(edge.get("topicId") or edge.get("source"))]["subject"]
        for edge in prereq_edges
        if str(edge.get("topicId") or edge.get("source")) in node_by_id
    )

    # 按 学科 → 年级 → 章节 分组
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for node in missing:
        groups[(node["subject"], node.get("grade") or "?", node.get("chapter") or "?")].append(node)

    lines: list[str] = []
    lines.append("# 先修边复核队列（自动生成，勿手改）")
    lines.append("")
    lines.append(f"> 生成脚本：`scripts/report_kgraph_gaps.py`；数据源：本仓 `knowledge/k12/index.json` + `knowledge/cards/`。")
    lines.append(
        f"> 当前：{len(nodes)} 个节点，{len(edges)} 条边，{len(modeled)} 个节点已建模，"
        f"{len(missing)} 个节点待补先修边"
        + (f"（另有 {len(non_prereq_nodes)} 个图示/视觉元素节点不参与先修边）" if non_prereq_nodes else "")
        + "。"
    )
    lines.append("")
    lines.append("## 按学科")
    lines.append("")
    lines.append("| 学科 | 节点 | 已建模 | 待补 | 边 |")
    lines.append("|---|---:|---:|---:|---:|")
    for subject in sorted({node["subject"] for node in nodes}):
        total = sum(1 for node in nodes if node["subject"] == subject)
        done = sum(1 for node in modeled if node["subject"] == subject)
        todo = by_subject.get(subject, 0)
        lines.append(f"| {subject} | {total} | {done} | {todo} | {edges_by_subject.get(subject, 0)} |")
    lines.append("")
    lines.append("## 待补先修边的节点")
    lines.append("")
    lines.append("> 这些节点不是“根节点”，只是尚未建立先修关系。补边要求：先修年级不晚于本节点；")
    lines.append("> 只保留直接先修；补完后把 `overrides.json` 的 `edges` 写上 strength/reason，再重跑 build + validate。")
    lines.append("")
    for (subject, grade, chapter) in sorted(groups):
        items = sorted(groups[(subject, grade, chapter)], key=lambda node: node["id"])
        lines.append(f"### {subject} · {grade} · {chapter}（{len(items)}）")
        lines.append("")
        for node in items:
            lines.append(f"- `{node['id']}` {node['name']}")
        lines.append("")

    target = KGRAPH / "edge-review-queue.md"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    print(f"[kgraph] wrote {target}")
    print(f"[kgraph] missing={len(missing)} modeled={len(modeled)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
