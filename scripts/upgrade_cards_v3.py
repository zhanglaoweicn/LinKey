#!/usr/bin/env python3
"""Upgrade a small, deterministic pilot of knowledge cards to schema v3.

The v3 layer is derived from fields already present in each card (key points,
common mistakes, example steps, textbook evidence, prerequisites). It does not
call a model and does not invent new subject facts; every generated diagnostic
is explicitly marked as a seed proposal for teaching review.

Usage:
  python scripts/upgrade_cards_v3.py --dry-run
  python scripts/upgrade_cards_v3.py --apply
  python scripts/upgrade_cards_v3.py --subjects physics,math --per-subject 50 --apply
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from knowledge_contract import (  # noqa: E402
    KNOWLEDGE_TYPES,
    validate_card_v3,
    stable_item_id,
)

DEFAULT_INDEX = ROOT / "knowledge" / "k12" / "index.json"
DEFAULT_CARDS = ROOT / "knowledge" / "cards"
DEFAULT_EDGES = ROOT / "knowledge" / "kgraph" / "edges.json"
DEFAULT_REPORT = ROOT / "knowledge" / "review" / "v3-pilot-report.json"
PILOT_VERSION = 1
PILOT_SALT = "linktutor-v3-pilot-20261221"


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


def clean(text: Any, limit: int = 400) -> str:
    return " ".join(str(text or "").split())[:limit].strip()


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _card_path(cards_dir: Path, subject: str, card_id: str) -> Path:
    return cards_dir / subject / f"{card_id}.json"


def infer_knowledge_type(card: dict[str, Any]) -> str:
    current = str(card.get("knowledge_type") or "").strip()
    if current in KNOWLEDGE_TYPES:
        return current
    title = str(card.get("title") or "")
    definition = str(card.get("definition") or "")
    steps = " ".join(
        str(step.get("detail") or "") if isinstance(step, dict) else str(step or "")
        for step in _as_list(card.get("teaching_steps"))[:2]
    )
    text = f"{title} {definition} {steps}"
    if any(key in text for key in (
        "读图", "图像", "图象", "示意图", "电路图", "数轴", "坐标", "作图",
        "画图", "受力图", "函数图", "光路图", "统计图", "几何图",
    )):
        return "representational"
    if any(key in text for key in (
        "计算", "求解", "解方程", "化简", "证明", "判断", "比较", "推导",
        "实验", "探究", "测量", "观察", "调查", "作图", "求",
    )):
        return "procedural"
    return "conceptual"


def derive_mastery_evidence(card: dict[str, Any]) -> list[str]:
    existing = [clean(x, 220) for x in _as_list(card.get("mastery_evidence")) if clean(x, 220)]
    if existing:
        return existing[:5]
    key_points = [clean(x, 180) for x in _as_list(card.get("key_points")) if clean(x, 180)]
    definition = clean(card.get("definition"), 180)
    primary = key_points[0] if key_points else definition
    secondary = key_points[1] if len(key_points) > 1 else primary
    rows = [f"能用自己的话准确说明：{primary}"]
    if secondary:
        rows.append(f"能在题目情境中运用：{secondary}")
    rows.append("能独立完成本卡例题与变式，并说明关键步骤的依据与检查方法")
    return rows[:3]


def infer_error_kind(text: str) -> str:
    if any(key in text for key in (
        "粗心", "看错", "抄错", "漏写", "漏乘", "漏掉", "算错", "计算错误",
        "笔误", "符号错", "单位错", "数错", "口算",
    )) and not any(key in text for key in ("概念", "定义", "公式不会", "不理解")):
        return "performance"
    if any(key in text for key in ("混淆", "混同", "分不清", "弄混")):
        return "interference"
    if any(key in text for key in ("尚未", "发展阶段", "年龄特点", "还没学")):
        return "developmental"
    return "misconception"


def _ensure_child_ids(card: dict[str, Any]) -> None:
    card_id = str(card.get("id") or "")
    for field, prefix in (
        ("teaching_steps", "step"),
        ("common_mistakes", "mistake"),
        ("example_problems", "example"),
    ):
        rows = card.get(field)
        if not isinstance(rows, list):
            continue
        seen: set[str] = set()
        for index, row in enumerate(rows, start=1):
            if not isinstance(row, dict):
                continue
            item_id = row.get("id")
            if not item_id or item_id in seen:
                item_id = stable_item_id(prefix, card_id, index)
                # Keep old cards idempotent even if a hand-written ID collided.
                if item_id in seen:
                    suffix = 2
                    while f"{item_id}-{suffix}" in seen:
                        suffix += 1
                    item_id = f"{item_id}-{suffix}"
                row["id"] = item_id
            seen.add(str(item_id))


def build_diagnostic(card: dict[str, Any]) -> dict[str, Any]:
    existing = card.get("diagnostic")
    if isinstance(existing, dict) and existing.get("prompt") and existing.get("error_patterns"):
        return existing

    card_id = str(card.get("id") or "")
    examples = [row for row in _as_list(card.get("example_problems")) if isinstance(row, dict)]
    example = examples[0] if examples else {}
    prompt = clean(example.get("question") or card.get("definition"), 900)
    answer = clean(example.get("answer"), 400)
    steps = [clean(x, 180) for x in _as_list(example.get("steps")) if clean(x, 180)]
    check_text = clean(example.get("check"), 240)
    key_points = [clean(x, 180) for x in _as_list(card.get("key_points")) if clean(x, 180)]
    mistakes = [row for row in _as_list(card.get("common_mistakes")) if isinstance(row, dict)]

    gap = "尚未形成本考点的正确思路。"
    if mistakes:
        wrong = clean(mistakes[0].get("wrong"), 180)
        why = clean(mistakes[0].get("why"), 180)
        gap = f"出现典型错误：{wrong}" + (f"（原因：{why}）" if why else "")
    partial = "能复述部分结论，但步骤不完整或缺少依据与检查。"
    if key_points:
        partial = f"能复述部分结论（如：{clean(key_points[0], 110)}），但步骤不完整或缺少依据与检查。"
    full = answer or "能完整写出结论与关键步骤"
    if steps:
        full = f"{full}；并能说明依据：{clean(steps[0], 160)}"
    if check_text:
        full = f"{full}；检查：{clean(check_text, 160)}"

    patterns: list[dict[str, Any]] = []
    for index, mistake in enumerate(mistakes[:8], start=1):
        wrong = clean(mistake.get("wrong"), 260)
        why = clean(mistake.get("why"), 260)
        fix = clean(mistake.get("fix"), 300)
        if not wrong:
            continue
        kind = infer_error_kind(f"{wrong} {why}")
        patterns.append({
            "id": stable_item_id("diag", card_id, index),
            "pattern": wrong,
            "kind": kind,
            "revealed_by": f"学生答案或解释中出现：{wrong}"[:320],
            "next_move": (fix or why or "回到本卡关键点，重新核对思路再试。")[:320],
            "distractor": None,
            "reteach_prerequisite_id": None,
        })
    if not patterns:
        patterns.append({
            "id": stable_item_id("diag", card_id, 1),
            "pattern": "只记结论，不能说明适用条件与步骤依据。",
            "kind": "misconception",
            "revealed_by": "学生能背出结论，但换一个情境就套错或说不清理由。",
            "next_move": "回到定义与关键点，用本卡例题逐步说明每一步依据。",
            "distractor": None,
            "reteach_prerequisite_id": None,
        })
    # Keep schema-valid kinds only.
    for pattern in patterns:
        if pattern["kind"] not in {"misconception", "myth", "developmental", "interference", "performance"}:
            pattern["kind"] = "misconception"

    probe_deeper = [
        "你能不看答案，把关键步骤重新讲一遍，并说明每一步用了哪个条件吗？",
        "如果把题目中的一个已知条件改掉，结论会怎样变化？",
    ]
    return {
        "prompt": prompt or clean(card.get("title"), 300),
        "response_levels": {
            "gap": gap[:500],
            "partial": partial[:500],
            "full": full[:700],
        },
        "error_patterns": patterns,
        "probe_deeper": probe_deeper,
        "poe_task": None,
    }


def _prereq_edges(
    card: dict[str, Any],
    edges_by_pair: dict[tuple[str, str], dict[str, Any]],
) -> list[dict[str, Any]]:
    card_id = str(card.get("id") or "")
    prereqs = [str(p) for p in _as_list(card.get("prerequisites")) if isinstance(p, str)]
    existing = card.get("prerequisite_edges")
    if isinstance(existing, list) and len(existing) == len(prereqs):
        existing_ids = [str(row.get("id") or "") for row in existing if isinstance(row, dict)]
        if set(existing_ids) == set(prereqs):
            return existing
    rows: list[dict[str, Any]] = []
    for prerequisite_id in prereqs:
        edge = edges_by_pair.get((card_id, prerequisite_id)) or {}
        strength = edge.get("strength") if edge.get("strength") in {"hard", "soft"} else "unreviewed"
        reason = clean(edge.get("reason"), 240) or "来自卡片 prerequisites 字段（未审核）"
        row: dict[str, Any] = {
            "id": prerequisite_id,
            "strength": strength,
            "reason": reason,
            "review": edge.get("review") or "seed",
        }
        if edge.get("evidence"):
            row["evidence"] = edge["evidence"]
        rows.append(row)
    return rows


def _sources_from_evidence(card: dict[str, Any]) -> list[dict[str, Any]]:
    existing = card.get("sources")
    if isinstance(existing, list) and existing:
        return existing
    card_id = str(card.get("id") or "")
    rows: list[dict[str, Any]] = []
    for index, item in enumerate(_as_list(card.get("evidence"))[:12], start=1):
        if not isinstance(item, dict):
            continue
        quote = clean(item.get("quote"), 400)
        if not quote:
            continue
        book_id = str(item.get("book_id") or "")
        section_id = str(item.get("section_id") or "")
        field_name = str(item.get("field") or "知识点")
        source_name = " ".join(part for part in (book_id, section_id) if part) or "教材证据"
        rows.append({
            "id": stable_item_id("ev", card_id, index),
            "claim": f"支撑 {field_name}"[:160],
            "source": source_name[:200],
            "book_id": book_id,
            "section_id": section_id,
            "page": item.get("page"),
            "quote": quote,
            "verified": False,
            "note": "教材证据候选；verified=false 表示尚未逐条人工核对。",
        })
    return rows


def upgrade_card(
    card: dict[str, Any],
    *,
    edges_by_pair: dict[tuple[str, str], dict[str, Any]],
) -> dict[str, Any]:
    updated = copy.deepcopy(card)
    card_id = str(updated.get("id") or "")
    updated["schema_version"] = 3
    updated["knowledge_type"] = infer_knowledge_type(updated)
    updated["mastery_evidence"] = derive_mastery_evidence(updated)
    _ensure_child_ids(updated)
    updated["diagnostic"] = build_diagnostic(updated)
    prereq_edges = _prereq_edges(updated, edges_by_pair)
    if prereq_edges:
        updated["prerequisite_edges"] = prereq_edges
    elif "prerequisite_edges" in updated:
        updated.pop("prerequisite_edges", None)
    sources = _sources_from_evidence(updated)
    if sources:
        updated["sources"] = sources
    if not isinstance(updated.get("review_meta"), dict):
        updated["review_meta"] = {
            "status": "seed",
            "confidence": "medium",
            "note": "v3 规则从现有卡片字段抽取的候选诊断与掌握证据，待教研复核。",
        }
    meta = updated.setdefault("meta", {})
    if isinstance(meta, dict):
        meta["v3_upgrade"] = {
            "script": "scripts/upgrade_cards_v3.py",
            "version": PILOT_VERSION,
            "source_method": "derived_from_existing_card_fields",
            "review": "seed",
        }
    return updated


def _selection_key(point: dict[str, Any], card: dict[str, Any]) -> tuple[Any, ...]:
    pid = str(point.get("id") or "")
    has_prereq = bool(card.get("prerequisites"))
    has_evidence = bool(card.get("evidence"))
    digest = hashlib.sha256(f"{pid}:{PILOT_SALT}".encode("utf-8")).hexdigest()
    return (0 if has_prereq else 1, 0 if has_evidence else 1, digest, pid)


def select_points(
    points: list[dict[str, Any]],
    cards_dir: Path,
    *,
    subjects: list[str],
    per_subject: int,
    all_cards: bool = False,
) -> tuple[list[tuple[dict[str, Any], dict[str, Any]]], dict[str, int], dict[str, int]]:
    selected: list[tuple[dict[str, Any], dict[str, Any]]] = []
    pools: dict[str, int] = {}
    already: dict[str, int] = {}
    for subject in subjects:
        candidates: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for point in points:
            if str(point.get("subject") or "") != subject:
                continue
            card_id = str(point.get("id") or "")
            path = _card_path(cards_dir, subject, card_id)
            if not path.is_file():
                continue
            try:
                card = read_json(path)
            except (OSError, ValueError):
                continue
            if not isinstance(card, dict):
                continue
            if not _as_list(card.get("common_mistakes")) or not _as_list(card.get("example_problems")):
                continue
            if not card.get("definition") or not card.get("key_points"):
                continue
            if not all_cards:
                # Pilot mode prefers textbook-mapped cards; the alignment pilot
                # can then join on book metadata.
                if not point.get("book_id"):
                    continue
            candidates.append((point, card))
        candidates.sort(key=lambda pair: _selection_key(pair[0], pair[1]))
        pools[subject] = len(candidates)
        # Selection is frozen by the candidate ranking, not by whether a card
        # was already upgraded. Rerunning therefore selects the same top N and
        # writes nothing once they are v3.
        chosen = candidates if all_cards else candidates[:per_subject]
        already[subject] = sum(
            1 for _, card in chosen if int(card.get("schema_version") or 1) >= 3
        )
        for point, card in chosen:
            if int(card.get("schema_version") or 1) >= 3:
                continue
            selected.append((point, card))
    return selected, pools, already


def run(
    *,
    index_path: Path = DEFAULT_INDEX,
    cards_dir: Path = DEFAULT_CARDS,
    edges_path: Path = DEFAULT_EDGES,
    subjects: list[str] | None = None,
    per_subject: int = 50,
    all_cards: bool = False,
    apply: bool = False,
    report_path: Path = DEFAULT_REPORT,
) -> dict[str, Any]:
    index = read_json(index_path)
    points = [p for p in index.get("points") or [] if isinstance(p, dict)]
    known_ids = {str(p.get("id") or "") for p in points if p.get("id")}
    if subjects:
        subjects = list(subjects)
    elif all_cards:
        subjects = sorted({str(p.get("subject") or "") for p in points if p.get("subject")})
    else:
        subjects = ["physics", "math"]
    edges = []
    if edges_path.is_file():
        raw_edges = read_json(edges_path)
        edges = raw_edges if isinstance(raw_edges, list) else raw_edges.get("edges") or []
    edges_by_pair: dict[tuple[str, str], dict[str, Any]] = {}
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        if str(edge.get("type") or "prerequisites_for") != "prerequisites_for":
            continue
        source = str(edge.get("topicId") or edge.get("source") or "")
        target = str(edge.get("prerequisiteId") or edge.get("target") or "")
        if source and target:
            edges_by_pair[(source, target)] = edge

    selected, pools, already_v3 = select_points(
        points, cards_dir, subjects=subjects, per_subject=per_subject,
        all_cards=all_cards,
    )
    cards_written: list[str] = []
    errors: list[str] = []
    type_counts: Counter[str] = Counter()
    kind_counts: Counter[str] = Counter()
    pattern_total = 0
    evidence_cards = 0
    prereq_cards = 0
    for point, original in selected:
        card = upgrade_card(original, edges_by_pair=edges_by_pair)
        card_id = str(card.get("id") or "")
        # Contract self-check before writing.
        local_errors = validate_card_v3(card, known_ids=known_ids)
        if local_errors:
            errors.extend(f"{card_id}: {e}" for e in local_errors[:3])
            continue
        type_counts[str(card.get("knowledge_type") or "unknown")] += 1
        patterns = (card.get("diagnostic") or {}).get("error_patterns") or []
        pattern_total += len(patterns)
        for pattern in patterns:
            kind_counts[str(pattern.get("kind") or "unknown")] += 1
        if card.get("sources"):
            evidence_cards += 1
        if card.get("prerequisite_edges"):
            prereq_cards += 1
        if apply:
            out = _card_path(cards_dir, str(point.get("subject") or ""), card_id)
            write_json(out, card)
            cards_written.append(card_id)
    report = {
        "schema_version": 1,
        "generated_by": "scripts/upgrade_cards_v3.py",
        "pilot_version": PILOT_VERSION,
        "mode": "all" if all_cards else "pilot",
        "apply": bool(apply),
        "subjects": subjects,
        "per_subject": None if all_cards else per_subject,
        "pools": pools,
        "already_v3_in_pilot_slots": already_v3,
        "selected": len(selected),
        "written": len(cards_written),
        "card_ids": [str(p.get("id") or "") for p, _ in selected],
        "knowledge_types": dict(sorted(type_counts.items())),
        "error_pattern_total": pattern_total,
        "error_kinds": dict(sorted(kind_counts.items())),
        "cards_with_sources": evidence_cards,
        "cards_with_prerequisite_edges": prereq_cards,
        "errors": errors,
        "note": (
            "v3 试点字段由现有卡片字段确定性派生（未调用模型、未虚构新学科事实）；"
            "所有改动保留 review=seed 与 v3_upgrade.source_method，等待教研复核。"
        ),
    }
    if apply and not errors:
        write_json(report_path, report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="升级知识卡 v3 试点（确定性派生）")
    parser.add_argument("--index", type=Path, default=DEFAULT_INDEX)
    parser.add_argument("--cards-dir", type=Path, default=DEFAULT_CARDS)
    parser.add_argument("--edges", type=Path, default=DEFAULT_EDGES)
    parser.add_argument("--subjects", default="", help="逗号分隔学科；--all 时默认全部")
    parser.add_argument("--per-subject", type=int, default=50)
    parser.add_argument("--all", action="store_true", help="升级全部学科/全部卡片（规则派生）")
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="只统计，不写卡（默认）")
    mode.add_argument("--apply", action="store_true", help="写入 v3 试点卡")
    args = parser.parse_args(argv)
    subjects = [s.strip() for s in args.subjects.split(",") if s.strip()]
    report = run(
        index_path=args.index,
        cards_dir=args.cards_dir,
        edges_path=args.edges,
        subjects=subjects or None,
        per_subject=args.per_subject,
        all_cards=bool(args.all),
        apply=bool(args.apply),
        report_path=args.report,
    )
    print(json.dumps({k: v for k, v in report.items() if k != "card_ids"}, ensure_ascii=False, indent=2))
    if report["errors"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
