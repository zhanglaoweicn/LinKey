#!/usr/bin/env python3
"""构建 L1 知识点图：knowledge/kgraph/nodes.json + edges.json。

数据来源只限本仓：
- knowledge/k12/index.json        全量知识点目录（基础 689 条；缺失时回退旧 index.json）
- knowledge/k12/shuxuepai/index.json  外部导入的教材目录知识点（如存在会合并进图节点）
- knowledge/index.json            旧 601 条目录（仅补 exam_weight/source 等元数据）
- knowledge/k12/math_g7/index.json 七上数学课程清单（补新增 88 个知识点的权重）
- knowledge/cards/<subject>/*.json 卡片里的 prerequisites 字段

不读取、不并入任何外部数据集。外部图谱（cn-math-taxonomy 等）只用于
knowledge/kgraph/coverage.md 的公开聚合数字对照，不进入构建产物。

用法：
  .venv/Scripts/python.exe -I scripts/build_kgraph.py
  .venv/Scripts/python.exe -I scripts/build_kgraph.py --out knowledge/kgraph
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict, deque
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
INDEX_PATH = ROOT / "knowledge" / "k12" / "index.json"
SHUXUEPAI_INDEX_PATH = ROOT / "knowledge" / "k12" / "shuxuepai" / "index.json"
LEGACY_INDEX_PATH = ROOT / "knowledge" / "index.json"
G7_INDEX_PATH = ROOT / "knowledge" / "k12" / "math_g7" / "index.json"
CARDS_DIR = ROOT / "knowledge" / "cards"
DEFAULT_OUT = ROOT / "knowledge" / "kgraph"

NODE_TYPES = {"concept", "skill", "experiment", "exercise", "figure", "visual_element"}
EDGE_TYPES = {
    "prerequisites_for", "is_a", "relates_to", "appears_in", "leads_to", "is_part_of",
    "verifies", "tests_concept", "tests_skill", "contains_visual_element",
    "refers_to", "illustrates", "requires_figure", "supports_edge",
}

CN_DIGITS = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}

# 上=0，下=1；全一册与上同级，排序时不会制造假逆序。
SEMESTER_ORDER = {"上": 0, "下": 1, "全": 0.5}

JUNIOR_RE = re.compile(r"^([一二三四五六七八九])年级\s*(上|下|全(?:一册)?)?$")
BOOK_RE = re.compile(r"^(选择性必修|必修)\s*第?\s*([0-9一二三四五六七八九十]+)\s*(.*)$")
ELECTIVE_RE = re.compile(r"选修\s*([①②③④⑤⑥⑦⑧⑨]|第?[一二三四五六七八九1-9])")


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


def make_edge(
    edge_type: str,
    src: str,
    dst: str,
    *,
    origin: str = "",
    **fields: Any,
) -> dict[str, Any]:
    edge: dict[str, Any] = {
        "id": f"edge:{edge_type}:{src}->{dst}",
        "type": edge_type,
        "source": src,
        "target": dst,
        "strength": "unreviewed",
        "review": "seed",
        "reason": "",
        "origin": origin,
    }
    if edge_type == "prerequisites_for":
        edge["topicId"] = src
        edge["prerequisiteId"] = dst
    for key, value in fields.items():
        if value is not None:
            edge[key] = value
    return edge


def parse_grade(raw: str) -> tuple[int | None, float | None]:
    """把 '七年级上' / '必修第一册' / '必修1 分子与细胞' 解析成可比较的序。

    返回 (order, semester)；order 越小越早。初中 7/8/9；高中必修 101-103；
    选择性必修 201-203。无法识别返回 (None, None)。
    """
    text = (raw or "").strip()
    match = JUNIOR_RE.match(text)
    if match:
        return CN_DIGITS[match.group(1)], SEMESTER_ORDER.get(match.group(2) or "上", 0.0)

    match = BOOK_RE.match(text)
    if match:
        prefix = 200 if match.group(1) == "选择性必修" else 100
        token = match.group(2)
        number = CN_DIGITS.get(token)
        if number is None:
            try:
                number = int(token)
            except ValueError:
                return None, None
        return prefix + number, 0.0

    match = ELECTIVE_RE.search(text)
    if match:
        token = match.group(1)
        circled = "①②③④⑤⑥⑦⑧⑨"
        number = circled.index(token) + 1 if token in circled else CN_DIGITS.get(token.lstrip("第"))
        if number is None:
            try:
                number = int(token)
            except ValueError:
                number = None
        if number is not None:
            return 250 + number, 0.0

    return None, None


def _metadata_fallback() -> dict[str, dict[str, Any]]:
    """旧目录/课程清单里的考点权重与来源标注，供 k12 全量索引补齐字段。"""
    meta: dict[str, dict[str, Any]] = {}
    for path in (LEGACY_INDEX_PATH, G7_INDEX_PATH):
        if not path.is_file():
            continue
        try:
            data = read_json(path)
        except (OSError, ValueError):
            continue
        for point in data.get("points") or []:
            pid = str(point.get("id") or "")
            if not pid:
                continue
            row = meta.setdefault(pid, {})
            for key in ("exam_weight", "source"):
                if point.get(key) not in (None, "") and row.get(key) in (None, ""):
                    row[key] = point.get(key)
    return meta


def build(index_path: Path, cards_dir: Path, out_dir: Path) -> int:
    if not index_path.is_file() and LEGACY_INDEX_PATH.is_file():
        index_path = LEGACY_INDEX_PATH
    index = read_json(index_path)
    points = list(index.get("points") or [])
    if not points:
        print(f"[kgraph] 索引为空：{index_path}", file=sys.stderr)
        return 2
    # 外部导入的教材目录知识点（例如 shuxuepai）与基础索引合并后一起入图；
    # 它们没有知识卡/先修边，只作为孤立知识点展示，不改变原有边的来源。
    if SHUXUEPAI_INDEX_PATH.is_file():
        extra = read_json(SHUXUEPAI_INDEX_PATH) or {}
        seen_ids = {str(p.get("id") or "") for p in points if isinstance(p, dict)}
        added = 0
        for point in extra.get("points") or []:
            if not isinstance(point, dict):
                continue
            pid = str(point.get("id") or "")
            if not pid or pid in seen_ids:
                continue
            points.append(point)
            seen_ids.add(pid)
            added += 1
        if added:
            print(f"[kgraph] merged shuxuepai points: +{added} -> {len(points)}")
    metadata = _metadata_fallback()
    try:
        source_index = index_path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        source_index = str(index_path)

    overrides_path = out_dir / "overrides.json"
    overrides = read_json(overrides_path) if overrides_path.exists() else {}
    root_overrides = overrides.get("roots") or {}
    edge_overrides = overrides.get("edges") or {}

    nodes: list[dict[str, Any]] = []
    edge_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    warnings: list[str] = []

    for point in points:
        node_id = point["id"]
        subject = point["subject"]
        card_path = cards_dir / subject / f"{node_id}.json"
        card = read_json(card_path) if card_path.exists() else {}
        prerequisites = list(card.get("prerequisites") or [])
        prerequisite_meta = {
            str(row.get("id") or ""): row
            for row in (card.get("prerequisite_edges") or [])
            if isinstance(row, dict) and row.get("id")
        }
        fallback = metadata.get(node_id, {})
        exam_weight = (
            point.get("exam_weight")
            if point.get("exam_weight") is not None
            else fallback.get("exam_weight")
        )
        source = point.get("source") or fallback.get("source")

        order, semester = parse_grade(point.get("grade", ""))
        if order is None:
            warnings.append(f"{node_id}: 无法解析 grade={point.get('grade')!r}")

        node_row = {
            "id": node_id,
            "name": point.get("title") or card.get("title") or node_id,
            "node_type": point.get("node_type") or "concept",
            "subject": subject,
            "stage": point.get("stage"),
            "grade": point.get("grade"),
            "grade_order": order,
            "semester": semester,
            "chapter": point.get("chapter"),
            "exam_weight": exam_weight,
            "visual_needs": point.get("visual_needs") or card.get("visual_needs") or [],
            "source": source,
            "review": point.get("review") or card.get("review") or "seed",
            "card_id": node_id,
            "is_knowledge_point": True,
            "root_reason": root_overrides.get(node_id),
        }
        for key in ("aliases", "definition", "importance", "source_refs"):
            if point.get(key) not in (None, "", []):
                node_row[key] = point[key]
        if card.get("knowledge_type"):
            node_row["knowledge_type"] = card["knowledge_type"]
        nodes.append(node_row)

        for prerequisite_id in prerequisites:
            edge_info = prerequisite_meta.get(str(prerequisite_id)) or {}
            strength = edge_info.get("strength")
            if strength not in {"hard", "soft", "unreviewed"}:
                strength = "unreviewed"
            review = edge_info.get("review")
            if review not in {"seed", "ai_reviewed", "human_reviewed", "revoked"}:
                review = "seed"
            fields: dict[str, Any] = {
                "origin": "card.prerequisites",
                "strength": strength,
                "reason": edge_info.get("reason")
                or "来自卡片 prerequisites 字段（未审核）",
                "review": review,
                "source_method": "card.prerequisites",
            }
            for key in ("evidence", "confidence"):
                if edge_info.get(key) not in (None, "", []):
                    fields[key] = edge_info[key]
            edge_map[("prerequisites_for", node_id, prerequisite_id)] = make_edge(
                "prerequisites_for", node_id, prerequisite_id, **fields
            )

    # 额外类型化节点（Skill/Experiment/Exercise/Figure/VisualElement 等）
    extra_nodes_path = out_dir / "extra_nodes.json"
    if extra_nodes_path.exists():
        try:
            extra_nodes = read_json(extra_nodes_path)
        except (OSError, ValueError):
            extra_nodes = []
        if isinstance(extra_nodes, list):
            existing_ids = {node["id"] for node in nodes}
            for raw in extra_nodes:
                if not isinstance(raw, dict):
                    continue
                nid = str(raw.get("id") or "").strip()
                if not nid or nid in existing_ids:
                    continue
                node_type = str(raw.get("node_type") or "concept")
                if node_type not in NODE_TYPES:
                    warnings.append(f"extra_nodes {nid}: 未知 node_type={node_type!r}")
                order, semester = parse_grade(raw.get("grade", ""))
                extra_subject = raw.get("subject") or ""
                # 辅助节点（教材抽取的 Figure/Exercise 等）不等同于知识卡点位：
                # 仅在确实存在对应卡片文件时才可作为知识地图节点展示。
                has_card = bool(extra_subject) and (
                    cards_dir / str(extra_subject) / f"{nid}.json"
                ).is_file()
                row = {
                    "id": nid,
                    "name": raw.get("name") or raw.get("title") or nid,
                    "node_type": node_type,
                    "subject": extra_subject,
                    "stage": raw.get("stage"),
                    "grade": raw.get("grade") or "",
                    "grade_order": raw.get("grade_order", order),
                    "semester": raw.get("semester", semester),
                    "chapter": raw.get("chapter") or "",
                    "exam_weight": raw.get("exam_weight"),
                    "visual_needs": raw.get("visual_needs") or [],
                    "source": raw.get("source") or "extra_nodes.json",
                    "review": raw.get("review") or "seed",
                    "card_id": raw.get("card_id") or (nid if has_card else None),
                    "is_knowledge_point": has_card,
                    "root_reason": raw.get("root_reason"),
                }
                for key in (
                    "definition", "description", "instruments", "is_student", "process",
                    "phenomena", "conclusion", "stem", "answer", "difficulty", "img_path",
                    "textual_evidence", "role", "bbox", "bbox_conf", "text_on_img",
                    "aliases", "importance", "source_refs",
                ):
                    if raw.get(key) not in (None, "", []):
                        row[key] = raw[key]
                nodes.append(row)
                existing_ids.add(nid)

    # 额外类型化边（含非先修关系），从 extra_edges.json 读取。
    extra_edges_path = out_dir / "extra_edges.json"
    if extra_edges_path.exists():
        try:
            extra_edges = read_json(extra_edges_path)
        except (OSError, ValueError):
            extra_edges = []
        if isinstance(extra_edges, list):
            node_ids = {node["id"] for node in nodes}
            for raw in extra_edges:
                if not isinstance(raw, dict):
                    continue
                etype = str(raw.get("type") or "prerequisites_for")
                source = str(raw.get("source") or raw.get("topicId") or "").strip()
                target = str(raw.get("target") or raw.get("prerequisiteId") or "").strip()
                if etype not in EDGE_TYPES:
                    warnings.append(f"extra_edges {source}->{target}: 未知 type={etype!r}")
                    continue
                if not source or not target:
                    warnings.append(f"extra_edges 缺少端点：{raw!r}")
                    continue
                if source not in node_ids or target not in node_ids:
                    warnings.append(f"extra_edges 端点不存在：{source}->{target}")
                    continue
                fields = {
                    "source_method": raw.get("source_method") or "extra_edges.json",
                }
                for key in ("strength", "review", "reason", "confidence", "evidence"):
                    if raw.get(key) is not None:
                        fields[key] = raw[key]
                edge_map[(etype, source, target)] = make_edge(
                    etype, source, target, origin="extra_edges.json", **fields
                )

    # 人审覆盖层：既能改已有边的 strength/reason，也能新增卡片里没有的图边。
    known_node_ids = {node["id"] for node in nodes}
    for key, override in edge_overrides.items():
        parts = [part.strip() for part in str(key).split("->")]
        if len(parts) != 2 or not parts[0] or not parts[1]:
            warnings.append(f"overrides.edges 键格式无效：{key!r}（应为 source->target）")
            continue
        source_id, target_id = parts
        override = override if isinstance(override, dict) else {}
        edge_type = str(override.get("type") or "prerequisites_for")
        if edge_type not in EDGE_TYPES:
            warnings.append(f"overrides.edges {key}: 未知 type={edge_type!r}")
            continue
        current = edge_map.get((edge_type, source_id, target_id))
        if override.get("drop"):
            # 人审判删：移除已有边（键须精确匹配已有 source->target）。
            # 若卡片/索引侧已按同一决策清理，此处为幂等 no-op；只有端点本身
            # 不存在时才提示，避免对已消化的 tombstone 反复告警。
            if current is not None:
                edge_map.pop((edge_type, source_id, target_id), None)
            elif source_id not in known_node_ids or target_id not in known_node_ids:
                warnings.append(f"overrides.edges {key}: drop 端点不存在")
            continue
        if current is None:
            current = make_edge(edge_type, source_id, target_id, origin="overrides.edges")
            edge_map[(edge_type, source_id, target_id)] = current
        for field in ("strength", "reason", "review", "evidence", "confidence", "source_method"):
            if override.get(field) not in (None, ""):
                current[field] = override[field]

    prerequisite_counts: dict[str, int] = defaultdict(int)
    for edge in edge_map.values():
        if str(edge.get("type") or "prerequisites_for") != "prerequisites_for":
            continue
        source_id = str(edge.get("source") or edge.get("topicId") or "")
        if source_id:
            prerequisite_counts[source_id] += 1

    for node in nodes:
        node.setdefault("node_type", "concept")
        count = prerequisite_counts.get(node["id"], 0)
        node["prerequisite_count"] = count
        node["edge_status"] = "modeled" if count else "missing"

    nodes.sort(key=lambda item: item["id"])
    edges = sorted(
        edge_map.values(),
        key=lambda item: (
            str(item.get("type") or "prerequisites_for"),
            str(item.get("source") or item.get("topicId") or ""),
            str(item.get("target") or item.get("prerequisiteId") or ""),
        ),
    )

    stats = compute_stats(nodes, edges, warnings, source_index=source_index)
    write_json(out_dir / "nodes.json", nodes)
    write_json(out_dir / "edges.json", edges)
    write_json(out_dir / "stats.json", stats)

    print(f"[kgraph] nodes={len(nodes)} edges={len(edges)} "
          f"modeled={stats['nodes_with_edges']} missing={stats['nodes_without_edges']}")
    for subject, count in stats["edges_by_subject"].items():
        print(f"[kgraph]   {subject}: {count} edges")
    if warnings:
        print(f"[kgraph] warnings={len(warnings)}（详见 stats.json）", file=sys.stderr)
    print(f"[kgraph] wrote {out_dir / 'nodes.json'}")
    print(f"[kgraph] wrote {out_dir / 'edges.json'}")
    print(f"[kgraph] wrote {out_dir / 'stats.json'}")
    return 0


def compute_stats(
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    warnings: list[str],
    source_index: str = "knowledge/k12/index.json",
) -> dict[str, Any]:
    node_by_id = {node["id"]: node for node in nodes}
    prereq_edges = [
        edge for edge in edges
        if str(edge.get("type") or "prerequisites_for") == "prerequisites_for"
    ]
    prerequisites: dict[str, list[str]] = defaultdict(list)
    dependents: dict[str, list[str]] = defaultdict(list)
    for edge in prereq_edges:
        source = str(edge.get("source") or edge.get("topicId") or "")
        target = str(edge.get("target") or edge.get("prerequisiteId") or "")
        if not source or not target:
            continue
        prerequisites[source].append(target)
        dependents[target].append(source)

    nodes_with_edges = sum(1 for node in nodes if node["prerequisite_count"] > 0)
    nodes_without_edges = len(nodes) - nodes_with_edges
    any_edge_ids: set[str] = set()
    for edge in edges:
        source = str(edge.get("source") or edge.get("topicId") or "")
        target = str(edge.get("target") or edge.get("prerequisiteId") or "")
        if source:
            any_edge_ids.add(source)
        if target:
            any_edge_ids.add(target)
    nodes_with_any_edge = sum(1 for node in nodes if node["id"] in any_edge_ids)

    edges_by_subject = Counter(
        node_by_id[str(edge.get("source") or edge.get("topicId"))]["subject"]
        for edge in prereq_edges
        if str(edge.get("source") or edge.get("topicId")) in node_by_id
    )
    strength = Counter(str(edge.get("strength") or "unreviewed") for edge in prereq_edges)
    edge_types = Counter(str(edge.get("type") or "prerequisites_for") for edge in edges)
    node_types = Counter(str(node.get("node_type") or "concept") for node in nodes)

    cross_grade = 0
    cross_stage = 0
    for edge in prereq_edges:
        topic = node_by_id.get(str(edge.get("source") or edge.get("topicId") or ""))
        pre = node_by_id.get(str(edge.get("target") or edge.get("prerequisiteId") or ""))
        if not topic or not pre:
            continue
        if topic.get("grade_order") is not None and pre.get("grade_order") is not None:
            if topic["grade_order"] > pre["grade_order"]:
                cross_grade += 1
        if topic.get("stage") and pre.get("stage") and topic["stage"] != pre["stage"]:
            cross_stage += 1

    # 无向弱连通分量
    adjacency: dict[str, set[str]] = defaultdict(set)
    for edge in prereq_edges:
        source = str(edge.get("source") or edge.get("topicId") or "")
        target = str(edge.get("target") or edge.get("prerequisiteId") or "")
        if not source or not target:
            continue
        adjacency[source].add(target)
        adjacency[target].add(source)
    seen: set[str] = set()
    component_sizes: list[int] = []
    for node in nodes:
        if node["id"] in seen:
            continue
        queue = deque([node["id"]])
        seen.add(node["id"])
        size = 0
        while queue:
            current = queue.popleft()
            size += 1
            for neighbor in adjacency.get(current, ()):
                if neighbor not in seen:
                    seen.add(neighbor)
                    queue.append(neighbor)
        component_sizes.append(size)
    component_sizes.sort(reverse=True)

    depth_cache: dict[str, int] = {}
    visiting: set[str] = set()

    def depth(node_id: str) -> int:
        if node_id in depth_cache:
            return depth_cache[node_id]
        if node_id in visiting:  # 有环时保护，校验脚本会单独报告
            return 0
        visiting.add(node_id)
        pre = prerequisites.get(node_id) or []
        value = 0 if not pre else 1 + max(depth(item) for item in pre)
        visiting.discard(node_id)
        depth_cache[node_id] = value
        return value

    longest = 0
    longest_node = None
    for node in nodes:
        value = depth(node["id"])
        if value > longest:
            longest = value
            longest_node = node["id"]

    return {
        "generated_by": "scripts/build_kgraph.py",
        "source_index": source_index,
        "source_cards": "knowledge/cards/<subject>/<id>.json",
        "note": "节点来自 K12 索引（含 shuxuepai 导入目录）；边来自本仓卡片 prerequisites 与 overrides（研究版含 AI 复核的 taxonomy 参考边，见 knowledge/review/taxonomy-reference/）。",
        "total_nodes": len(nodes),
        "knowledge_nodes": sum(
            1 for node in nodes if node.get("is_knowledge_point") is not False
        ),
        "auxiliary_nodes": sum(
            1 for node in nodes if node.get("is_knowledge_point") is False
        ),
        "total_edges": len(edges),
        "total_prerequisite_edges": len(prereq_edges),
        "nodes_with_edges": nodes_with_edges,
        "nodes_without_edges": nodes_without_edges,
        "nodes_with_edges_ratio": round(nodes_with_edges / len(nodes), 4) if nodes else 0,
        "nodes_with_any_edge": nodes_with_any_edge,
        "nodes_with_any_edge_ratio": round(nodes_with_any_edge / len(nodes), 4) if nodes else 0,
        "edges_by_subject": dict(sorted(edges_by_subject.items())),
        "edge_types": dict(sorted(edge_types.items())),
        "node_types": dict(sorted(node_types.items())),
        "nodes_by_subject": dict(sorted(Counter(node["subject"] for node in nodes).items())),
        "edge_strength": dict(sorted(strength.items())),
        "cross_grade_edges": cross_grade,
        "cross_stage_edges": cross_stage,
        "weak_components": len(component_sizes),
        "largest_component": component_sizes[0] if component_sizes else 0,
        "longest_chain_edges": longest,
        "longest_chain_tip": longest_node,
        "parse_warnings": warnings,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="构建 L1 知识点图（本仓数据）")
    parser.add_argument("--index", type=Path, default=INDEX_PATH)
    parser.add_argument("--cards", type=Path, default=CARDS_DIR)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    return build(args.index, args.cards, args.out)


if __name__ == "__main__":
    raise SystemExit(main())
