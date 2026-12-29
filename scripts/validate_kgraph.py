#!/usr/bin/env python3
"""校验 L1 知识点图：knowledge/kgraph/nodes.json + edges.json。

检查项：
- 节点 id 唯一、必填字段齐全
- 边两端存在、无自环、无重复、strength 取值合法
- 无环（DAG）
- 先修年级不晚于后续节点（warning）
- 传递约简候选（warning，不自动删边）
- 未建模节点（prerequisite_count=0 且无 root_reason）
- 每个弱连通分量的入口候选

用法：
  .venv/Scripts/python.exe -I scripts/validate_kgraph.py
  .venv/Scripts/python.exe -I scripts/validate_kgraph.py --strict
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict, deque
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DIR = ROOT / "knowledge" / "kgraph"

VALID_STRENGTH = {"hard", "soft", "unreviewed"}
VALID_NODE_TYPES = {"concept", "skill", "experiment", "exercise", "figure", "visual_element"}
VALID_EDGE_TYPES = {
    "prerequisites_for", "is_a", "relates_to", "appears_in", "leads_to", "is_part_of",
    "verifies", "tests_concept", "tests_skill", "contains_visual_element",
    "refers_to", "illustrates", "requires_figure", "supports_edge",
}
VALID_REVIEW = {"seed", "ai_reviewed", "human_reviewed", "revoked"}
# (source types, target types) 约束；未列出的类型不做端点类型限制。
RELATION_ENDPOINT_TYPES = {
    "prerequisites_for": ({"concept", "skill", "exercise"}, {"concept", "skill"}),
    "is_a": ({"concept", "skill", "experiment"}, {"concept", "skill"}),
    "verifies": ({"experiment"}, {"concept"}),
    "tests_concept": ({"exercise", "experiment", "concept"}, {"concept"}),
    "tests_skill": ({"exercise", "concept"}, {"skill"}),
    "contains_visual_element": ({"figure"}, {"visual_element"}),
    "refers_to": ({"figure"}, {"concept", "skill", "experiment", "exercise"}),
    "illustrates": ({"figure"}, {"concept", "experiment"}),
    "requires_figure": ({"exercise"}, {"figure"}),
    "supports_edge": ({"figure"}, {"concept", "skill", "experiment"}),
}
REQUIRED_NODE_FIELDS = {
    "id", "name", "subject", "stage", "grade", "chapter",
    "card_id", "prerequisite_count", "edge_status",
}


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def find_cycles(adjacency: dict[str, list[str]]) -> list[list[str]]:
    """返回所有找到的环（每个环一条路径，起点为环上最小 id）。"""
    color: dict[str, int] = {}
    stack: list[str] = []
    cycles: list[list[str]] = []

    def dfs(node: str) -> None:
        color[node] = 1
        stack.append(node)
        for neighbor in adjacency.get(node, ()):  # topic -> prerequisites
            state = color.get(neighbor, 0)
            if state == 0:
                dfs(neighbor)
            elif state == 1:
                start = stack.index(neighbor)
                cycles.append(stack[start:] + [neighbor])
        stack.pop()
        color[node] = 2

    for node in adjacency:
        if color.get(node, 0) == 0:
            dfs(node)
    return cycles


def other_path(
    adjacency: dict[str, list[str]],
    start: str,
    target: str,
    skip: tuple[str, str],
    *,
    hard_only: bool = False,
    strengths: dict[tuple[str, str], str] | None = None,
) -> list[str] | None:
    """在 topic -> prerequisites 图上，从 start 到 target 找一条不经过 skip 边的路径。

    ``hard_only=True`` 时只允许走 hard 边（用于 hard 边的传递约简判断：
    hard 直连只有在存在全 hard 替代路径时才算冗余）。
    """
    queue = deque([(start, [start])])
    seen = {start}
    while queue:
        node, path = queue.popleft()
        for neighbor in adjacency.get(node, ()):
            if (node, neighbor) == skip:
                continue
            if hard_only and (strengths or {}).get((node, neighbor)) != "hard":
                continue
            if neighbor == target:
                return path + [neighbor]
            if neighbor not in seen:
                seen.add(neighbor)
                queue.append((neighbor, path + [neighbor]))
    return None


def validate(directory: Path, strict: bool) -> int:
    nodes_path = directory / "nodes.json"
    edges_path = directory / "edges.json"
    if not nodes_path.exists() or not edges_path.exists():
        print(f"[kgraph] 缺少 {nodes_path} 或 {edges_path}，先运行 build_kgraph.py", file=sys.stderr)
        return 2

    nodes = read_json(nodes_path)
    edges = read_json(edges_path)
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    # ---- 节点 ----
    node_by_id: dict[str, dict[str, Any]] = {}
    for node in nodes:
        node_id = node.get("id")
        if not node_id:
            errors.append({"code": "node_missing_id", "message": "存在没有 id 的节点"})
            continue
        if node_id in node_by_id:
            errors.append({"code": "node_duplicate_id", "message": f"节点 id 重复：{node_id}"})
        node_by_id[node_id] = node
        missing_fields = sorted(REQUIRED_NODE_FIELDS - set(node))
        if missing_fields:
            errors.append({
                "code": "node_missing_fields",
                "message": f"{node_id} 缺少字段：{', '.join(missing_fields)}",
            })
        node_type = str(node.get("node_type") or "concept")
        if node_type not in VALID_NODE_TYPES:
            errors.append({
                "code": "node_invalid_type",
                "message": f"{node_id} node_type={node_type!r}",
            })

    # ---- 边 ----
    prerequisites: dict[str, list[str]] = defaultdict(list)
    dependents: dict[str, list[str]] = defaultdict(list)
    is_a_adjacency: dict[str, list[str]] = defaultdict(list)
    prereq_edges: list[dict[str, Any]] = []
    seen_edges: set[tuple[str, str, str]] = set()
    for edge in edges:
        edge_type = str(edge.get("type") or "prerequisites_for")
        source = str(edge.get("topicId") or edge.get("source") or "").strip()
        target = str(edge.get("prerequisiteId") or edge.get("target") or "").strip()
        strength = edge.get("strength")
        if edge_type not in VALID_EDGE_TYPES:
            errors.append({
                "code": "edge_invalid_type",
                "message": f"{source}->{target} type={edge_type!r}",
            })
            continue
        if not source or not target:
            errors.append({"code": "edge_missing_endpoint", "message": f"边缺少端点：{edge}"})
            continue
        if source == target:
            errors.append({"code": "edge_self_loop", "message": f"自环：{source}"})
        if source not in node_by_id:
            errors.append({"code": "edge_unknown_topic", "message": f"source 不存在：{source}"})
        if target not in node_by_id:
            errors.append({"code": "edge_unknown_prerequisite", "message": f"target 不存在：{target}"})
        if edge_type == "prerequisites_for" and strength not in VALID_STRENGTH:
            errors.append({
                "code": "edge_invalid_strength",
                "message": f"{source}->{target} strength={strength!r}",
            })
        review = edge.get("review")
        if review is not None and review not in VALID_REVIEW:
            errors.append({
                "code": "edge_invalid_review",
                "message": f"{source}->{target} review={review!r}",
            })
        if review in {"ai_reviewed", "human_reviewed"} and not edge.get("evidence"):
            warnings.append({
                "code": "edge_missing_evidence",
                "message": f"{edge_type} {source}->{target} 已审核但缺少 evidence",
            })
        allowed = RELATION_ENDPOINT_TYPES.get(edge_type)
        if allowed:
            source_type = str((node_by_id.get(source) or {}).get("node_type") or "concept")
            target_type = str((node_by_id.get(target) or {}).get("node_type") or "concept")
            if source_type not in allowed[0] or target_type not in allowed[1]:
                errors.append({
                    "code": "edge_type_mismatch",
                    "message": (
                        f"{edge_type} 端点类型不匹配：{source}({source_type}) -> "
                        f"{target}({target_type})"
                    ),
                })
        key = (edge_type, source, target)
        if key in seen_edges:
            errors.append({
                "code": "edge_duplicate",
                "message": f"重复边：{edge_type} {source}->{target}",
            })
        seen_edges.add(key)
        if edge_type == "prerequisites_for":
            prerequisites[source].append(target)
            dependents[target].append(source)
            prereq_edges.append(edge)
        elif edge_type == "is_a":
            is_a_adjacency[source].append(target)

    # ---- 环 ----
    cycles = find_cycles(prerequisites)
    for cycle in cycles:
        errors.append({"code": "cycle", "message": "存在先修环：" + " -> ".join(cycle)})
    is_a_cycles = find_cycles(is_a_adjacency)
    for cycle in is_a_cycles:
        errors.append({"code": "is_a_cycle", "message": "存在分类环：" + " -> ".join(cycle)})

    # ---- 年级顺序（仅先修边） ----
    for edge in prereq_edges:
        topic = node_by_id.get(str(edge.get("topicId") or edge.get("source") or ""))
        pre = node_by_id.get(str(edge.get("target") or edge.get("prerequisiteId") or ""))
        if not topic or not pre:
            continue
        topic_order = topic.get("grade_order")
        pre_order = pre.get("grade_order")
        if topic_order is None or pre_order is None:
            continue
        topic_sem = topic.get("semester")
        pre_sem = pre.get("semester")
        if (pre_order, pre_sem if pre_sem is not None else 0) > (
            topic_order,
            topic_sem if topic_sem is not None else 0,
        ):
            source_id = str(edge.get("topicId") or edge.get("source") or "")
            target_id = str(edge.get("prerequisiteId") or edge.get("target") or "")
            warnings.append({
                "code": "grade_order",
                "message": (
                    f"{source_id}({topic.get('grade')}) 的先修 "
                    f"{target_id}({pre.get('grade')}) 年级更晚"
                ),
            })

    # ---- 传递约简候选（仅先修边） ----
    # 与 README 约定一致：hard 边只有在存在“全 hard”替代路径时才算冗余；
    # soft / unreviewed 边存在任意其他路径即候选。
    prereq_strength = {
        (
            str(edge.get("topicId") or edge.get("source") or ""),
            str(edge.get("prerequisiteId") or edge.get("target") or ""),
        ): str(edge.get("strength") or "unreviewed")
        for edge in prereq_edges
    }
    redundant: list[dict[str, Any]] = []
    for edge in prereq_edges:
        topic = str(edge.get("topicId") or edge.get("source") or "")
        pre = str(edge.get("prerequisiteId") or edge.get("target") or "")
        if not topic or not pre or topic == pre:
            continue
        path = other_path(
            prerequisites,
            topic,
            pre,
            (topic, pre),
            hard_only=str(edge.get("strength") or "") == "hard",
            strengths=prereq_strength,
        )
        if path:
            redundant.append({
                "topicId": topic,
                "prerequisiteId": pre,
                "strength": edge.get("strength"),
                "path": path,
            })
    if redundant:
        warnings.append({
            "code": "redundant_edges",
            "message": f"{len(redundant)} 条边可由其他路径推出（传递约简候选，未自动删除）",
        })

    # ---- 未建模节点 ----
    # figure/visual_element cannot own prerequisites_for edges by schema, so
    # they are not "unmodeled" for prerequisite coverage.
    prerequisite_capable = [
        node for node in nodes
        if str(node.get("node_type") or "concept") in {"concept", "skill", "exercise"}
    ]
    missing_nodes = [
        node["id"] for node in prerequisite_capable
        if not node.get("prerequisite_count") and not node.get("root_reason")
    ]
    missing_with_root = [
        node["id"] for node in prerequisite_capable
        if not node.get("prerequisite_count") and node.get("root_reason")
    ]
    if missing_nodes:
        warnings.append({
            "code": "edges_missing",
            "message": f"{len(missing_nodes)} 个节点没有先修边且未标 root_reason",
        })

    # ---- 弱连通分量与入口（仅先修边） ----
    adjacency: dict[str, set[str]] = defaultdict(set)
    for edge in prereq_edges:
        topic = str(edge.get("topicId") or edge.get("source") or "")
        pre = str(edge.get("prerequisiteId") or edge.get("target") or "")
        if not topic or not pre:
            continue
        adjacency[topic].add(pre)
        adjacency[pre].add(topic)

    seen: set[str] = set()
    components: list[dict[str, Any]] = []
    for node_id in node_by_id:
        if node_id in seen:
            continue
        queue = deque([node_id])
        seen.add(node_id)
        members: list[str] = []
        while queue:
            current = queue.popleft()
            members.append(current)
            for neighbor in sorted(adjacency.get(current, ())):
                if neighbor not in seen:
                    seen.add(neighbor)
                    queue.append(neighbor)
        entries = sorted(item for item in members if not prerequisites.get(item))
        components.append({
            "size": len(members),
            "entry_candidates": entries,
        })
    components.sort(key=lambda item: (-item["size"], item["entry_candidates"]))
    multi_entry = [
        component for component in components
        if component["size"] > 1 and len(component["entry_candidates"]) > 1
    ]
    if multi_entry:
        warnings.append({
            "code": "multiple_entry_candidates",
            "message": f"{len(multi_entry)} 个连通分量有多个入口候选（可能是缺边或真多入口）",
        })

    # ---- 汇总 ----
    strengths = Counter(str(edge.get("strength") or "unreviewed") for edge in edges)
    edge_type_counts = Counter(str(edge.get("type") or "prerequisites_for") for edge in edges)
    node_type_counts = Counter(str(node.get("node_type") or "concept") for node in nodes)
    review_counts = Counter(str(edge.get("review") or "seed") for edge in edges)
    summary = {
        "nodes": len(nodes),
        "edges": len(edges),
        "edge_types": dict(sorted(edge_type_counts.items())),
        "node_types": dict(sorted(node_type_counts.items())),
        "review": dict(sorted(review_counts.items())),
        "nodes_with_edges": sum(1 for node in nodes if node.get("prerequisite_count")),
        "nodes_without_edges": missing_nodes + missing_with_root,
        "root_reason_nodes": missing_with_root,
        "strength": dict(sorted(strengths.items())),
        "components": len(components),
        "largest_component": components[0]["size"] if components else 0,
        "cycles": len(cycles) + len(is_a_cycles),
        "redundant_edges": len(redundant),
        "errors": len(errors),
        "warnings": len(warnings),
    }

    report = {
        "generated_by": "scripts/validate_kgraph.py",
        "ok": not errors,
        "strict": strict,
        "summary": summary,
        "errors": errors,
        "warnings": warnings,
        "cycles": cycles,
        "redundant_edges": redundant,
        "multi_entry_components": [
            {"size": component["size"], "entry_candidates": component["entry_candidates"]}
            for component in multi_entry
        ],
        "missing_prerequisite_nodes": missing_nodes,
        "root_reason_nodes": missing_with_root,
    }
    report_path = directory / "validation-report.json"
    with report_path.open("w", encoding="utf-8", newline="\n") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
        fh.write("\n")

    print(
        "[kgraph] validate: "
        f"nodes={summary['nodes']} edges={summary['edges']} "
        f"modeled={summary['nodes_with_edges']} missing={len(missing_nodes)} "
        f"cycles={summary['cycles']} redundant={summary['redundant_edges']} "
        f"errors={summary['errors']} warnings={summary['warnings']}"
    )
    for error in errors[:20]:
        print(f"[kgraph] ERROR {error['code']}: {error['message']}", file=sys.stderr)
    if len(errors) > 20:
        print(f"[kgraph] ... 其余 {len(errors) - 20} 条见 {report_path}", file=sys.stderr)
    print(f"[kgraph] wrote {report_path}")

    if errors:
        return 1
    if strict and warnings:
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="校验 L1 知识点图")
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIR)
    parser.add_argument("--strict", action="store_true", help="把 warning 也视为失败")
    args = parser.parse_args()
    return validate(args.dir, args.strict)


if __name__ == "__main__":
    raise SystemExit(main())
