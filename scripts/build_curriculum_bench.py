#!/usr/bin/env python3
"""课程认知评测集生成器（K12-Bench 风格，多选 / 确定性图查询）。

五类任务族（与 K12-KGraph 对齐，按当前图谱可用关系生成）：
- Ground   : Exercise ↔ Concept/Skill（tests_concept / tests_skill）
- Prereq   : 直接前置 / 直接后继（prerequisites_for）
- Neighbor : 直接相关（is_a / relates_to）
- Evidence : Experiment ↔ Concept（verifies）
- Locate   : 知识点所属章节（节点 chapter 属性 / 教材结构）

v2 变化：
- 干扰项优先从图邻域、同章兄弟节点中选择，再结合字符 3-gram 相似度分层
  （near / mid / far），过滤与正确项几乎同名的候选，避免纯随机同级抽样；
- 正确项数量 1–3 循环平衡，选项字母位置按题目摘要旋转，避免标签偏置；
- 默认限制 Locate 占比（默认 25%），并按学科/年级分层抽样；
- 输出质量摘要（任务族缺口、答案数量/字母分布、学科分布、干扰项来源）。

用法：
  python scripts/build_curriculum_bench.py --kgraph-dir knowledge/kgraph \
      --out knowledge/bench --min-review ai_reviewed --locate-ratio 0.25
  python scripts/build_curriculum_bench.py --min-review human_reviewed --no-balance
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
import time
import unicodedata
from collections import Counter, defaultdict, deque
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_KGRAPH = ROOT / "knowledge" / "kgraph"
DEFAULT_OUT = ROOT / "knowledge" / "bench"

SCHEMA_VERSION = 2
LABELS = ("A", "B", "C", "D")

REVIEW_RANK = {
    "seed": 0,
    "unreviewed": 0,
    "ai_reviewed": 1,
    "human_reviewed": 2,
}
MIN_REVIEW_RANK = {"any": 0, "ai_reviewed": 1, "human_reviewed": 2}

_STRIP_PUNCT = set(" \t\r\n\u3000·•,，。.、:：;；!！?？()（）[]【】\"'“”‘’-—_/|")


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    tmp.replace(path)


def _edge_endpoints(edge: dict[str, Any]) -> tuple[str, str]:
    # 兼容 v1 边（topicId/prerequisiteId，另带 source=来源说明）与 v2 边（topicId 或 source/target）
    source = edge.get("topicId") or edge.get("source") or ""
    target = edge.get("prerequisiteId") or edge.get("target") or ""
    return str(source).strip(), str(target).strip()


def _eligible_edges(edges: list[dict[str, Any]], min_review: str, edge_type: str) -> list[dict[str, Any]]:
    threshold = MIN_REVIEW_RANK.get(min_review, 0)
    result: list[dict[str, Any]] = []
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        etype = str(edge.get("type") or "prerequisites_for")
        if etype != edge_type:
            continue
        source, target = _edge_endpoints(edge)
        if not source or not target:
            continue
        review = str(edge.get("review") or "seed")
        if REVIEW_RANK.get(review, 0) < threshold:
            continue
        if threshold > 0 and str(edge.get("strength") or "") not in {"hard", "soft"}:
            continue
        result.append(edge)
    return result


def _unique_names(nodes: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """仅使用同 subject 内唯一名称的节点作为可出题实体，避免歧义。"""
    by_subject_name: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for node in nodes:
        name = str(node.get("name") or "").strip()
        if not name:
            continue
        by_subject_name[(str(node.get("subject") or ""), name)].append(node)
    unique: dict[str, dict[str, Any]] = {}
    for rows in by_subject_name.values():
        if len(rows) == 1:
            node = rows[0]
            unique[str(node.get("id"))] = node
    return unique


def _normalize_text(text: Any) -> str:
    raw = unicodedata.normalize("NFKC", str(text or "")).lower()
    return "".join(ch for ch in raw if ch not in _STRIP_PUNCT and not ch.isspace())


def _char_ngrams(text: Any, n: int = 3) -> set[str]:
    norm = _normalize_text(text)
    if not norm:
        return set()
    if len(norm) < n:
        n = max(1, len(norm))
    return {norm[i : i + n] for i in range(len(norm) - n + 1)}


def lexical_similarity(a: Any, b: Any) -> float:
    """字符 3-gram Jaccard 相似度；短名称自动回退到更短 n-gram。"""
    ga, gb = _char_ngrams(a), _char_ngrams(b)
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / len(ga | gb)


class _GraphIndex:
    """无向邻接索引，用于干扰项图邻域候选。"""

    def __init__(self, nodes: list[dict[str, Any]], edges: list[dict[str, Any]]):
        self.node_by_id = {str(n.get("id")): n for n in nodes if isinstance(n, dict) and n.get("id")}
        self.adj: dict[str, set[str]] = defaultdict(set)
        for edge in edges:
            if not isinstance(edge, dict):
                continue
            src, dst = _edge_endpoints(edge)
            if src in self.node_by_id and dst in self.node_by_id and src != dst:
                self.adj[src].add(dst)
                self.adj[dst].add(src)

    def distances(self, anchors: list[str], max_depth: int = 2) -> dict[str, int]:
        out: dict[str, int] = {}
        queue: deque[tuple[str, int]] = deque()
        for anchor in anchors:
            if anchor in self.node_by_id and anchor not in out:
                out[anchor] = 0
                queue.append((anchor, 0))
        while queue:
            node, depth = queue.popleft()
            if depth >= max_depth:
                continue
            for neighbor in self.adj.get(node, ()):
                if neighbor not in out:
                    out[neighbor] = depth + 1
                    queue.append((neighbor, depth + 1))
        return out


def _distractor_pool(
    target_node: dict[str, Any],
    nodes_by_subject: dict[str, list[dict[str, Any]]],
    *,
    prefer_same_grade: bool = True,
) -> list[dict[str, Any]]:
    subject = str(target_node.get("subject") or "")
    grade = str(target_node.get("grade") or "")
    rows = nodes_by_subject.get(subject, [])
    preferred = [n for n in rows if str(n.get("grade") or "") == grade] if prefer_same_grade else []
    preferred_ids = {str(n.get("id")) for n in preferred}
    others = [n for n in rows if str(n.get("id")) not in preferred_ids]
    preferred.sort(key=lambda n: str(n.get("id") or ""))
    others.sort(key=lambda n: str(n.get("id") or ""))
    return preferred + others


def _distractor_tier(graph_distance: int | None, same_chapter: bool, similarity: float) -> str:
    if graph_distance is not None and graph_distance <= 1:
        return "near"
    if same_chapter or (graph_distance is not None and graph_distance == 2):
        return "mid"
    if similarity >= 0.18:
        return "mid"
    return "far"


def _select_distractors(
    *,
    target_node: dict[str, Any],
    gold_ids: list[str],
    option_pool: list[dict[str, Any]],
    needed: int,
    rng: random.Random,
    node_by_id: dict[str, dict[str, Any]],
    graph_index: _GraphIndex | None,
) -> list[dict[str, Any]] | None:
    """按图邻域 / 同章兄弟 / 字面相似度分层选取干扰项。"""
    gold_names = {str(node_by_id[g].get("name") or "").strip() for g in gold_ids if g in node_by_id}
    anchor_ids = [str(target_node.get("id") or "")] + list(gold_ids)
    distances = graph_index.distances([a for a in anchor_ids if a]) if graph_index else {}
    anchor_names = [str(node_by_id[a].get("name") or "") for a in anchor_ids if a in node_by_id]
    if not anchor_names:
        anchor_names = [str(target_node.get("name") or "")]

    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    for node in option_pool:
        nid = str(node.get("id") or "")
        name = str(node.get("name") or "").strip()
        if not nid or not name or nid in gold_ids or name in gold_names or nid in seen:
            continue
        similarity = max((lexical_similarity(name, anchor) for anchor in anchor_names), default=0.0)
        # 与正确项/题面几乎同名会造成歧义，直接排除。
        if similarity >= 0.9:
            continue
        same_chapter = bool(
            target_node.get("chapter")
            and str(node.get("chapter") or "") == str(target_node.get("chapter") or "")
            and str(node.get("grade") or "") == str(target_node.get("grade") or "")
        )
        distance = distances.get(nid)
        tier = _distractor_tier(distance, same_chapter, similarity)
        source = "graph_1hop" if distance == 1 else (
            "graph_2hop" if distance == 2 else ("sibling_chapter" if same_chapter else "lexical")
        )
        candidates.append({
            "id": nid,
            "name": name,
            "grade": str(node.get("grade") or ""),
            "similarity": round(similarity, 4),
            "graph_distance": distance,
            "tier": tier,
            "source": source,
        })
        seen.add(nid)

    if len(candidates) < needed:
        return None

    by_tier: dict[str, list[dict[str, Any]]] = {"near": [], "mid": [], "far": []}
    for candidate in candidates:
        by_tier[candidate["tier"]].append(candidate)
    for tier in by_tier:
        # 同年级优先；同分按 id 稳定排序，再确定性打乱，避免总是前几个。
        by_tier[tier].sort(key=lambda c: (
            0 if c["grade"] == str(target_node.get("grade") or "") else 1,
            c["graph_distance"] if c["graph_distance"] is not None else 9,
            c["id"],
        ))
        rng.shuffle(by_tier[tier])

    selected: list[dict[str, Any]] = []
    used: set[str] = set()
    # 3 个干扰项时尽量覆盖 near / mid / far；不足时向其他层补齐。
    tier_order = ["near", "mid", "far"] if needed >= 3 else (["near", "far", "mid"] if needed == 2 else ["mid", "near", "far"])
    for tier in tier_order:
        for candidate in by_tier[tier]:
            if candidate["id"] in used:
                continue
            selected.append(candidate)
            used.add(candidate["id"])
            break
        if len(selected) >= needed:
            break
    if len(selected) < needed:
        rest = [c for c in candidates if c["id"] not in used]
        rng.shuffle(rest)
        for candidate in rest:
            selected.append(candidate)
            used.add(candidate["id"])
            if len(selected) >= needed:
                break
    if len(selected) < needed:
        return None
    return selected[:needed]


def _option_permutation(question: str, gold_count: int, rng: random.Random) -> tuple[list[str], list[str]]:
    """返回 (正确项标签列表, 全部标签顺序)，按题目摘要旋转以分散答案字母。"""
    variant = int(hashlib.sha1(question.encode("utf-8")).hexdigest()[:8], 16) % 4
    rotated = [LABELS[(variant + i) % 4] for i in range(4)]
    answer_labels = rotated[:gold_count]
    distractor_labels = rotated[gold_count:]
    # 正确项内部与干扰项内部顺序随机化，答案集合本身保持旋转后的分布。
    rng.shuffle(answer_labels)
    rng.shuffle(distractor_labels)
    return answer_labels, answer_labels + distractor_labels


def _make_item(
    *,
    family: str,
    subtask: str,
    question: str,
    gold_ids: list[str],
    option_pool: list[dict[str, Any]],
    rng: random.Random,
    node_by_id: dict[str, dict[str, Any]],
    subject: str,
    meta: dict[str, Any] | None = None,
    graph_index: _GraphIndex | None = None,
) -> dict[str, Any] | None:
    gold_ids = list(dict.fromkeys([g for g in gold_ids if g in node_by_id]))
    if not gold_ids or len(gold_ids) > 3:
        return None
    gold_names = [str(node_by_id[g].get("name")) for g in gold_ids]
    if len(set(gold_names)) != len(gold_names):
        return None
    needed = 4 - len(gold_ids)
    if needed < 1:
        return None
    target_node = node_by_id.get(gold_ids[0]) or {}
    distractors = _select_distractors(
        target_node=target_node,
        gold_ids=gold_ids,
        option_pool=option_pool,
        needed=needed,
        rng=rng,
        node_by_id=node_by_id,
        graph_index=graph_index,
    )
    if distractors is None:
        return None
    if len(set(gold_names) | {d["name"] for d in distractors}) != 4:
        return None
    answer_labels, label_order = _option_permutation(question, len(gold_ids), rng)
    options: dict[str, str] = {}
    option_ids: dict[str, str] = {}
    option_sources: dict[str, str] = {}
    option_similarity: dict[str, float] = {}
    answer: list[str] = []
    gold_pairs = list(zip(gold_ids, gold_names))
    rng.shuffle(gold_pairs)
    for label, (gid, gname) in zip(answer_labels, gold_pairs):
        options[label] = gname
        option_ids[label] = gid
        option_sources[label] = "gold"
        option_similarity[label] = 1.0
        answer.append(label)
    distractor_labels = [label for label in label_order if label not in answer_labels]
    for label, candidate in zip(distractor_labels, distractors):
        options[label] = candidate["name"]
        option_ids[label] = candidate["id"]
        option_sources[label] = candidate["source"]
        option_similarity[label] = candidate["similarity"]
    answer.sort()
    item_id = f"{family.lower()}:{subtask}:" + hashlib.sha1(
        (question + "|" + json.dumps(options, ensure_ascii=False, sort_keys=True)).encode("utf-8")
    ).hexdigest()[:12]
    return {
        "id": item_id,
        "family": family,
        "subtask": subtask,
        "question": question,
        "options": options,
        "answer": answer,
        "meta": {
            "subject": subject,
            "gold_ids": gold_ids,
            "option_ids": option_ids,
            "option_sources": option_sources,
            "option_similarity": option_similarity,
            "distractor_policy": "graph_lexical_tiered_v2",
            **(meta or {}),
        },
    }


def _cycle_gold(gold_ids: list[str], ordinal: int) -> list[str]:
    """在可用正确项中循环取 1–3 个，平衡答案数量。"""
    clean = list(dict.fromkeys(gold_ids))
    n = len(clean)
    if n <= 1:
        return clean
    max_k = min(3, n)
    size = 1 + (ordinal % max_k)
    shift = (ordinal // max_k) % n
    ordered = clean[shift:] + clean[:shift]
    return ordered[:size]


def _take_evenly(rows: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """按 (subject, grade) 分组轮转取样，避免某一年级占满。"""
    if limit <= 0 or len(rows) <= limit:
        return list(rows)
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
        key = (str(meta.get("subject") or ""), str(meta.get("grade") or ""))
        groups[key].append(row)
    for key in groups:
        groups[key].sort(key=lambda r: str(r.get("id") or ""))
    ordered_keys = sorted(groups)
    picked: list[dict[str, Any]] = []
    index = 0
    while len(picked) < limit:
        progressed = False
        for key in ordered_keys:
            bucket = groups[key]
            if index < len(bucket):
                picked.append(bucket[index])
                progressed = True
                if len(picked) >= limit:
                    break
        if not progressed:
            break
        index += 1
    return picked


def generate_items(
    *,
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    min_review: str = "any",
    limit_per_family: int = 1000,
    seed: int = 20261217,
    balance: bool = True,
    locate_ratio: float = 0.25,
    max_locate: int = 250,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rng = random.Random(seed)
    unique_nodes = _unique_names(nodes)
    node_by_id = unique_nodes
    nodes_by_subject: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for node in unique_nodes.values():
        nodes_by_subject[str(node.get("subject") or "")].append(node)
    for subject in nodes_by_subject:
        nodes_by_subject[subject].sort(key=lambda n: str(n.get("id") or ""))

    graph_index = _GraphIndex(nodes, edges)
    families: dict[str, list[dict[str, Any]]] = {
        "Ground": [], "Prereq": [], "Neighbor": [], "Evidence": [], "Locate": [],
    }
    seen_ids: set[str] = set()
    gold_ordinals: Counter[str] = Counter()

    def add(family: str, item: dict[str, Any] | None) -> bool:
        if item is None:
            return False
        if len(families[family]) >= limit_per_family:
            return False
        if item["id"] in seen_ids:
            return False
        seen_ids.add(item["id"])
        families[family].append(item)
        return True

    def make(
        *,
        family: str,
        subtask: str,
        question: str,
        gold_ids: list[str],
        target_node: dict[str, Any],
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        pool = _distractor_pool(target_node, nodes_by_subject)
        gold = _cycle_gold(gold_ids, gold_ordinals[family])
        gold_ordinals[family] += 1
        return _make_item(
            family=family,
            subtask=subtask,
            question=question,
            gold_ids=gold,
            option_pool=pool,
            rng=rng,
            node_by_id=node_by_id,
            subject=str(target_node.get("subject") or ""),
            meta=meta,
            graph_index=graph_index,
        )

    # ---- Prereq ----
    prereq_edges = _eligible_edges(edges, min_review, "prerequisites_for")
    prereq_by_topic: dict[str, list[str]] = defaultdict(list)
    succ_by_prereq: dict[str, list[str]] = defaultdict(list)
    for edge in prereq_edges:
        src, dst = _edge_endpoints(edge)
        if src in node_by_id and dst in node_by_id:
            if dst not in prereq_by_topic[src]:
                prereq_by_topic[src].append(dst)
            if src not in succ_by_prereq[dst]:
                succ_by_prereq[dst].append(src)
    for topic_id, prereqs in sorted(prereq_by_topic.items()):
        topic = node_by_id[topic_id]
        gold = prereqs[:3]
        if not gold:
            continue
        q = f"学习「{topic['name']}」之前，以下哪些知识点是它直接的前置知识？请选出所有正确选项。"
        add("Prereq", make(
            family="Prereq", subtask="prereq_direct", question=q,
            gold_ids=gold, target_node=topic,
            meta={"source_node_id": topic_id, "relation": "prerequisites_for"},
        ))
    for prereq_id, successors in sorted(succ_by_prereq.items()):
        prereq = node_by_id[prereq_id]
        gold = successors[:3]
        if not gold:
            continue
        q = f"以下哪些知识点的直接前置知识包含「{prereq['name']}」？请选出所有正确选项。"
        add("Prereq", make(
            family="Prereq", subtask="prereq_successor", question=q,
            gold_ids=gold, target_node=prereq,
            meta={"source_node_id": prereq_id, "relation": "prerequisites_for"},
        ))

    # ---- Neighbor ----
    neighbor_edges = _eligible_edges(edges, min_review, "is_a") + _eligible_edges(edges, min_review, "relates_to")
    neighbors_by_node: dict[str, list[str]] = defaultdict(list)
    for edge in neighbor_edges:
        src, dst = _edge_endpoints(edge)
        if src in node_by_id and dst in node_by_id:
            if dst not in neighbors_by_node[src]:
                neighbors_by_node[src].append(dst)
            if src not in neighbors_by_node[dst]:
                neighbors_by_node[dst].append(src)
    for node_id, neighbors in sorted(neighbors_by_node.items()):
        node = node_by_id[node_id]
        gold = neighbors[:3]
        q = f"以下哪些知识点与「{node['name']}」直接相关（分类或关联关系）？请选出所有正确选项。"
        add("Neighbor", make(
            family="Neighbor", subtask="neighbor_direct", question=q,
            gold_ids=gold, target_node=node,
            meta={"source_node_id": node_id, "relation": "is_a|relates_to"},
        ))

    # ---- Evidence ----
    evidence_edges = _eligible_edges(edges, min_review, "verifies")
    exp_by_concept: dict[str, list[str]] = defaultdict(list)
    concept_by_exp: dict[str, list[str]] = defaultdict(list)
    for edge in evidence_edges:
        src, dst = _edge_endpoints(edge)
        if src in node_by_id and dst in node_by_id:
            if src not in exp_by_concept[dst]:
                exp_by_concept[dst].append(src)
            if dst not in concept_by_exp[src]:
                concept_by_exp[src].append(dst)
    for concept_id, exps in sorted(exp_by_concept.items()):
        concept = node_by_id[concept_id]
        gold = exps[:3]
        q = f"以下哪些实验可以验证概念「{concept['name']}」？请选出所有正确选项。"
        add("Evidence", make(
            family="Evidence", subtask="evidence_concept", question=q,
            gold_ids=gold, target_node=concept,
            meta={"source_node_id": concept_id, "relation": "verifies"},
        ))
    for exp_id, concepts in sorted(concept_by_exp.items()):
        exp = node_by_id[exp_id]
        gold = concepts[:3]
        q = f"实验「{exp['name']}」可以验证以下哪些概念？请选出所有正确选项。"
        add("Evidence", make(
            family="Evidence", subtask="evidence_experiment", question=q,
            gold_ids=gold, target_node=exp,
            meta={"source_node_id": exp_id, "relation": "verifies"},
        ))

    # ---- Ground ----
    ground_edges = _eligible_edges(edges, min_review, "tests_concept") + _eligible_edges(edges, min_review, "tests_skill")
    exercises_by_target: dict[str, list[str]] = defaultdict(list)
    targets_by_exercise: dict[str, list[str]] = defaultdict(list)
    for edge in ground_edges:
        src, dst = _edge_endpoints(edge)
        if src in node_by_id and dst in node_by_id:
            if src not in exercises_by_target[dst]:
                exercises_by_target[dst].append(src)
            if dst not in targets_by_exercise[src]:
                targets_by_exercise[src].append(dst)
    for target_id, exercises in sorted(exercises_by_target.items()):
        target = node_by_id[target_id]
        gold = exercises[:3]
        q = f"概念/技能「{target['name']}」被以下哪些练习考查？请选出所有正确选项。"
        add("Ground", make(
            family="Ground", subtask="ground_target", question=q,
            gold_ids=gold, target_node=target,
            meta={"source_node_id": target_id, "relation": "tests_concept|tests_skill"},
        ))
    for exercise_id, targets in sorted(targets_by_exercise.items()):
        exercise = node_by_id[exercise_id]
        gold = targets[:3]
        name = str(exercise.get("stem") or exercise.get("name") or "").strip()[:60]
        q = f"练习「{name}」主要考查以下哪些概念或技能？请选出所有正确选项。"
        add("Ground", make(
            family="Ground", subtask="ground_exercise", question=q,
            gold_ids=gold, target_node=exercise,
            meta={"source_node_id": exercise_id, "relation": "tests_concept|tests_skill"},
        ))

    # ---- Locate（由知识点 chapter 属性派生，按学科/年级分层） ----
    by_subject_grade_chapter: dict[tuple[str, str], list[str]] = defaultdict(list)
    chapters_by_subject: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for node in unique_nodes.values():
        subject = str(node.get("subject") or "")
        grade = str(node.get("grade") or "")
        chapter = str(node.get("chapter") or "").strip()
        if chapter:
            key = (subject, grade)
            if chapter not in by_subject_grade_chapter[key]:
                by_subject_grade_chapter[key].append(chapter)
            pair = (grade, chapter)
            if pair not in chapters_by_subject[subject]:
                chapters_by_subject[subject].append(pair)
    for node_id in sorted(node_by_id):
        if len(families["Locate"]) >= limit_per_family:
            break
        node = node_by_id[node_id]
        chapter = str(node.get("chapter") or "").strip()
        if not chapter:
            continue
        subject = str(node.get("subject") or "")
        grade = str(node.get("grade") or "")
        same_grade_chapters = [c for c in by_subject_grade_chapter.get((subject, grade), []) if c != chapter]
        other_chapters = [c for (g, c) in chapters_by_subject.get(subject, []) if c != chapter and c not in same_grade_chapters]
        if len(same_grade_chapters) + len(other_chapters) < 3:
            continue
        rng_local = random.Random(seed + int(hashlib.sha1(node_id.encode()).hexdigest()[:8], 16))
        # 先取同年级章节，再补同科其他年级章节，保持“近-中-远”层次。
        pool_local = list(dict.fromkeys(same_grade_chapters + other_chapters))
        rng_local.shuffle(pool_local)
        distractors = pool_local[:3]
        options_list = [chapter] + distractors
        rng_local.shuffle(options_list)
        options = {LABELS[i]: options_list[i] for i in range(4)}
        answer = [LABELS[options_list.index(chapter)]]
        question = f"知识点「{node['name']}」所属的教材章节是以下哪一项？"
        item_id = "locate:chapter:" + hashlib.sha1(
            (question + "|" + json.dumps(options, ensure_ascii=False, sort_keys=True)).encode("utf-8")
        ).hexdigest()[:12]
        if item_id in seen_ids:
            continue
        seen_ids.add(item_id)
        families["Locate"].append({
            "id": item_id,
            "family": "Locate",
            "subtask": "locate_chapter",
            "question": question,
            "options": options,
            "answer": answer,
            "meta": {
                "subject": subject,
                "grade": grade,
                "gold_ids": [node_id],
                "gold_chapter": chapter,
                "option_ids": {labels: "" for labels in LABELS},
                "distractor_policy": "chapter_grade_tiered_v2",
            },
        })

    # ---- 平衡：Locate 占比上限 + 分层抽样 ----
    if balance:
        other_count = sum(len(rows) for family, rows in families.items() if family != "Locate")
        if other_count > 0 and locate_ratio > 0:
            allowed_locate = int(round(other_count * locate_ratio / max(1e-9, 1.0 - locate_ratio)))
            allowed_locate = max(1, min(limit_per_family, max_locate, allowed_locate))
        elif locate_ratio <= 0:
            allowed_locate = 0
        else:
            allowed_locate = min(limit_per_family, max_locate)
        families["Locate"] = _take_evenly(families["Locate"], allowed_locate)
        for family in families:
            if family != "Locate":
                families[family] = _take_evenly(families[family], limit_per_family)

    items: list[dict[str, Any]] = []
    for family in ("Ground", "Prereq", "Neighbor", "Evidence", "Locate"):
        rows = families[family]
        rng.shuffle(rows)
        items.extend(rows)
    counts = {family: len(families[family]) for family in families}
    subtasks: Counter[str] = Counter(item["subtask"] for item in items)
    answer_cardinality = Counter(str(len(item.get("answer") or [])) for item in items)
    answer_labels = Counter(label for item in items for label in (item.get("answer") or []))
    by_subject: Counter[str] = Counter(str((item.get("meta") or {}).get("subject") or "") for item in items)
    distractor_sources: Counter[str] = Counter()
    for item in items:
        for source in ((item.get("meta") or {}).get("option_sources") or {}).values():
            if source != "gold":
                distractor_sources[str(source)] += 1
    index = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "min_review": min_review,
        "seed": seed,
        "total": len(items),
        "families": counts,
        "subtasks": dict(sorted(subtasks.items())),
        "config": {
            "balance": balance,
            "locate_ratio": locate_ratio,
            "max_locate": max_locate,
            "limit_per_family": limit_per_family,
            "distractor_policy": "graph_lexical_tiered_v2",
        },
        "graph": {
            "nodes": len(nodes),
            "unique_named_nodes": len(unique_nodes),
            "edges": len(edges),
            "eligible": {
                "prerequisites_for": len(prereq_edges),
                "is_a_or_relates_to": len(neighbor_edges),
                "verifies": len(evidence_edges),
                "tests_concept_or_skill": len(ground_edges),
            },
        },
        "quality": {
            "missing_families": [f for f, n in counts.items() if n == 0],
            "answer_cardinality": dict(sorted(answer_cardinality.items())),
            "answer_labels": {label: answer_labels.get(label, 0) for label in LABELS},
            "by_subject": dict(sorted(by_subject.items())),
            "distractor_sources": dict(sorted(distractor_sources.items())),
        },
    }
    return items, index


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="课程认知评测集生成器")
    parser.add_argument("--kgraph-dir", type=Path, default=DEFAULT_KGRAPH)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--min-review", default="any", choices=sorted(MIN_REVIEW_RANK))
    parser.add_argument("--limit-per-family", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=20261217)
    parser.add_argument("--locate-ratio", type=float, default=0.25)
    parser.add_argument("--max-locate", type=int, default=250)
    parser.add_argument("--no-balance", action="store_true")
    args = parser.parse_args(argv)

    nodes = read_json(args.kgraph_dir / "nodes.json", [])
    edges = read_json(args.kgraph_dir / "edges.json", [])
    if not isinstance(nodes, list) or not isinstance(edges, list):
        print("[bench] invalid kgraph nodes/edges", file=sys.stderr)
        return 2
    items, index = generate_items(
        nodes=nodes,
        edges=edges,
        min_review=args.min_review,
        limit_per_family=args.limit_per_family,
        seed=args.seed,
        balance=not args.no_balance,
        locate_ratio=args.locate_ratio,
        max_locate=args.max_locate,
    )
    out = args.out if args.out.is_absolute() else (ROOT / args.out)
    write_jsonl(out / "items.jsonl", items)
    write_json(out / "index.json", index)
    print(
        "[bench] generated "
        + json.dumps({"total": index["total"], "families": index["families"],
                      "quality": index["quality"]}, ensure_ascii=False)
    )
    print(f"[bench] wrote {out / 'items.jsonl'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
