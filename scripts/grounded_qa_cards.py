#!/usr/bin/env python3
"""知识卡质量审计 + 卡片/图谱 grounded QA 候选生成。

借鉴 K12-KGraph 的 node/edge-grounded QA 思路，但先用于“卡片自检/内容回归”，
不直接训练模型：
- 审计每张卡的字段完整度、教材证据、教材映射、图谱边覆盖；
- 从卡片 definition/key_points 生成确定性 grounded QA（答案与引用均来自卡片字段）；
- 从带 evidence 的图谱边生成先修/后继 QA（边没有 evidence 时不计入 grounded QA）；
- 输出 summary + card_audit.jsonl + grounded_qa.jsonl（候选目录，不直接进产线）。

用法：
  python scripts/grounded_qa_cards.py
  python scripts/grounded_qa_cards.py --limit 300 --out-dir knowledge/kgraph/candidates/card_qa
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CARDS = ROOT / "knowledge" / "cards"
DEFAULT_KGRAPH = ROOT / "knowledge" / "kgraph"
DEFAULT_EVIDENCE_INDEX = ROOT / "knowledge" / "textbook" / "evidence_index.json"
DEFAULT_OUT = ROOT / "knowledge" / "kgraph" / "candidates" / "card_qa"

REQUIRED_FIELDS = ("title", "definition", "key_points", "teaching_steps", "example_problems", "common_mistakes")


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


def load_cards(cards_dir: Path, limit: int = 0) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in sorted(cards_dir.glob("*/*.json")):
        card = read_json(path, None)
        if isinstance(card, dict) and card.get("id"):
            rows.append(card)
        if limit and len(rows) >= limit:
            break
    return rows


def card_audit(
    card: dict[str, Any],
    *,
    node: dict[str, Any] | None,
    prereq_edges: list[dict[str, Any]],
    successor_edges: list[dict[str, Any]],
    has_textbook_mapping: bool,
) -> dict[str, Any]:
    flags: list[str] = []
    for field in REQUIRED_FIELDS:
        value = card.get(field)
        if isinstance(value, str):
            ok = bool(value.strip())
        else:
            ok = bool(value)
        if not ok:
            flags.append(f"missing_{field}")
    if card.get("schema_version", 1) < 2:
        flags.append("schema_v1")
    if not card.get("evidence"):
        flags.append("no_card_evidence")
    if not has_textbook_mapping:
        flags.append("no_textbook_mapping")
    if not prereq_edges:
        flags.append("no_prereq_edge")
    if node is None:
        flags.append("no_kgraph_node")
    evidence_backed = sum(1 for e in prereq_edges + successor_edges if isinstance(e.get("evidence"), list) and e.get("evidence"))
    completeness = sum(1 for field in REQUIRED_FIELDS if card.get(field)) / len(REQUIRED_FIELDS)
    return {
        "card_id": str(card.get("id") or ""),
        "subject": str(card.get("subject") or ""),
        "grade": str(card.get("grade") or ""),
        "title": str(card.get("title") or ""),
        "flags": flags,
        "completeness": round(completeness, 3),
        "has_card_evidence": bool(card.get("evidence")),
        "has_textbook_mapping": has_textbook_mapping,
        "prereq_edges": len(prereq_edges),
        "successor_edges": len(successor_edges),
        "evidence_backed_edges": evidence_backed,
        "node_type": str((node or {}).get("node_type") or ""),
    }


def _item_id(kind: str, card_id: str, suffix: str = "") -> str:
    raw = f"{kind}:{card_id}:{suffix}"
    return "cardqa:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def generate_grounded_qa(
    card: dict[str, Any],
    *,
    node: dict[str, Any] | None = None,
    prereq_edges: list[dict[str, Any]] | None = None,
    successor_edges: list[dict[str, Any]] | None = None,
    node_by_id: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    card_id = str(card.get("id") or "")
    title = str(card.get("title") or "").strip()
    if not card_id or not title:
        return []
    node_by_id = node_by_id or {}
    items: list[dict[str, Any]] = []

    # 1) 定义 grounded QA：答案与引用都直接来自卡片 definition 字段。
    definition = str(card.get("definition") or "").strip()
    if definition:
        items.append({
            "id": _item_id("definition", card_id),
            "card_id": card_id,
            "subject": str(card.get("subject") or ""),
            "grade": str(card.get("grade") or ""),
            "kind": "definition",
            "question": f"请说明「{title}」的核心含义。",
            "answer": definition,
            "evidence": [{"source": "card", "field": "definition", "card_id": card_id, "quote": definition}],
            "grounded": True,
            "source_node_id": card_id if node is not None else "",
        })

    # 2) 关键要点 grounded QA。
    key_points = [str(point).strip() for point in (card.get("key_points") or []) if str(point).strip()]
    if key_points:
        answer = "；".join(key_points)
        items.append({
            "id": _item_id("key_points", card_id),
            "card_id": card_id,
            "subject": str(card.get("subject") or ""),
            "grade": str(card.get("grade") or ""),
            "kind": "key_points",
            "question": f"学习「{title}」时，需要掌握哪些关键要点？",
            "answer": answer,
            "evidence": [
                {"source": "card", "field": f"key_points[{idx}]", "card_id": card_id, "quote": point}
                for idx, point in enumerate(key_points)
            ],
            "grounded": True,
            "source_node_id": card_id if node is not None else "",
        })

    # 3) 边 grounded QA：只有带教材原文 quote 的边才算严格 grounded。
    def edge_items(edges: list[dict[str, Any]], *, kind: str, direction: str) -> None:
        anchored: list[tuple[dict[str, Any], dict[str, Any], str]] = []
        for edge in edges:
            edge_type = str(edge.get("type") or "prerequisites_for")
            if edge_type != "prerequisites_for":
                continue
            source = str(edge.get("source") or edge.get("topicId") or "")
            target = str(edge.get("target") or edge.get("prerequisiteId") or "")
            other_id = target if source == card_id else source
            other = node_by_id.get(other_id)
            if not other:
                continue
            evidence = [
                {
                    "source": "edge",
                    "edge_id": str(edge.get("id") or ""),
                    "book_id": str(item.get("book_id") or ""),
                    "section_id": str(item.get("section_id") or ""),
                    "page": item.get("page"),
                    "quote": str(item.get("quote") or ""),
                }
                for item in (edge.get("evidence") or [])
                if isinstance(item, dict) and str(item.get("quote") or "").strip()
            ]
            if not evidence:
                continue
            anchored.append((edge, other, str(other.get("name") or other_id)))
        if not anchored:
            return
        names: list[str] = []
        for _, _, name in anchored:
            if name not in names:
                names.append(name)
        evidence: list[dict[str, Any]] = []
        for edge, _other, _name in anchored:
            for item in edge.get("evidence") or []:
                if isinstance(item, dict) and str(item.get("quote") or "").strip():
                    evidence.append({
                        "source": "edge",
                        "edge_id": str(edge.get("id") or ""),
                        "book_id": str(item.get("book_id") or ""),
                        "section_id": str(item.get("section_id") or ""),
                        "page": item.get("page"),
                        "quote": str(item.get("quote") or ""),
                    })
        if direction == "prereq":
            question = f"学习「{title}」之前，需要先掌握哪些知识？"
        else:
            question = f"掌握「{title}」之后，可以继续学习哪些知识？"
        items.append({
            "id": _item_id(kind, card_id, ",".join(sorted(names))[:80]),
            "card_id": card_id,
            "subject": str(card.get("subject") or ""),
            "grade": str(card.get("grade") or ""),
            "kind": kind,
            "question": question,
            "answer": "；".join(names),
            "evidence": evidence[:6],
            "grounded": True,
            "source_node_id": card_id,
        })

    edge_items(prereq_edges or [], kind="prereq_grounded", direction="prereq")
    edge_items(successor_edges or [], kind="successor_grounded", direction="successor")
    return items


def generate_graph_edge_qa(
    edges: list[dict[str, Any]],
    node_by_id: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """从带教材 quote 的 prerequisites_for 边生成双向 grounded QA。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for edge in edges:
        if not isinstance(edge, dict) or str(edge.get("type") or "") != "prerequisites_for":
            continue
        source = str(edge.get("source") or edge.get("topicId") or "")
        target = str(edge.get("target") or edge.get("prerequisiteId") or "")
        if not source or not target or source not in node_by_id or target not in node_by_id:
            continue
        evidence = [
            {
                "source": "edge",
                "edge_id": str(edge.get("id") or ""),
                "book_id": str(item.get("book_id") or ""),
                "section_id": str(item.get("section_id") or ""),
                "page": item.get("page"),
                "quote": str(item.get("quote") or ""),
            }
            for item in (edge.get("evidence") or [])
            if isinstance(item, dict) and str(item.get("quote") or "").strip()
        ]
        if not evidence:
            continue
        source_name = str(node_by_id[source].get("name") or source)
        target_name = str(node_by_id[target].get("name") or target)
        for kind, card_id, question, answer in (
            (
                "edge_prereq",
                source,
                f"学习「{source_name}」之前，需要先掌握哪些知识？",
                target_name,
            ),
            (
                "edge_successor",
                target,
                f"掌握「{target_name}」之后，可以继续学习哪些知识？",
                source_name,
            ),
        ):
            item_id = _item_id(kind, card_id, f"{source}->{target}")
            if item_id in seen:
                continue
            seen.add(item_id)
            out.append({
                "id": item_id,
                "card_id": card_id,
                "subject": str(node_by_id[card_id].get("subject") or ""),
                "grade": str(node_by_id[card_id].get("grade") or ""),
                "kind": kind,
                "question": question,
                "answer": answer,
                "evidence": evidence[:6],
                "grounded": True,
                "source_node_id": card_id,
                "edge_id": str(edge.get("id") or ""),
            })
    return out


def run(
    *,
    cards_dir: Path,
    kgraph_dir: Path,
    evidence_index_path: Path,
    out_dir: Path,
    limit: int = 0,
    qa_limit: int = 0,
) -> dict[str, Any]:
    nodes = read_json(kgraph_dir / "nodes.json", [])
    edges = read_json(kgraph_dir / "edges.json", [])
    evidence_index = read_json(evidence_index_path, {})
    mapped_ids = set((evidence_index.get("items") or {}).keys()) if isinstance(evidence_index, dict) else set()
    node_by_id = {str(n.get("id")): n for n in nodes if isinstance(n, dict) and n.get("id")}
    edge_by_source: dict[str, list[dict[str, Any]]] = defaultdict(list)
    edge_by_target: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        source = str(edge.get("topicId") or edge.get("source") or "")
        target = str(edge.get("prerequisiteId") or edge.get("target") or "")
        if source and target:
            edge_by_source[source].append(edge)
            edge_by_target[target].append(edge)
    cards = load_cards(cards_dir, limit=limit)
    audits: list[dict[str, Any]] = []
    qa_items: list[dict[str, Any]] = []
    flag_counts: Counter[str] = Counter()
    by_subject: dict[str, Counter[str]] = defaultdict(Counter)
    for card in cards:
        cid = str(card.get("id") or "")
        node = node_by_id.get(cid)
        audit = card_audit(
            card,
            node=node,
            prereq_edges=edge_by_source.get(cid, []),
            successor_edges=edge_by_target.get(cid, []),
            has_textbook_mapping=cid in mapped_ids,
        )
        audits.append(audit)
        flag_counts.update(audit["flags"])
        by_subject[audit["subject"]]["cards"] += 1
        by_subject[audit["subject"]]["complete"] += 1 if audit["completeness"] >= 0.99 else 0
        by_subject[audit["subject"]]["with_evidence"] += 1 if audit["has_card_evidence"] else 0
    # 优先纳入有教材 quote 的图谱边 QA（数量少、价值高），再按稳定哈希抽卡片 QA。
    qa_items.extend(generate_graph_edge_qa(edges, node_by_id))
    if qa_limit and len(qa_items) > qa_limit:
        del qa_items[qa_limit:]
    qa_order = sorted(cards, key=lambda c: hashlib.sha1(str(c.get("id") or "").encode("utf-8")).hexdigest())
    for card in qa_order:
        if qa_limit and len(qa_items) >= qa_limit:
            break
        cid = str(card.get("id") or "")
        items = generate_grounded_qa(
            card,
            node=node_by_id.get(cid),
            prereq_edges=edge_by_source.get(cid, []),
            successor_edges=edge_by_target.get(cid, []),
            node_by_id=node_by_id,
        )
        for item in items:
            if qa_limit and len(qa_items) >= qa_limit:
                break
            qa_items.append(item)
    write_jsonl(out_dir / "card_audit.jsonl", audits)
    write_jsonl(out_dir / "grounded_qa.jsonl", qa_items)
    summary = {
        "schema_version": 1,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "cards": len(cards),
        "complete_cards": sum(1 for row in audits if row["completeness"] >= 0.99),
        "with_card_evidence": sum(1 for row in audits if row["has_card_evidence"]),
        "with_textbook_mapping": sum(1 for row in audits if row["has_textbook_mapping"]),
        "with_evidence_backed_edges": sum(1 for row in audits if row["evidence_backed_edges"] > 0),
        "grounded_qa_items": len(qa_items),
        "flags": dict(sorted(flag_counts.items())),
        "by_subject": {key: dict(sorted(value.items())) for key, value in sorted(by_subject.items())},
        "outputs": {
            "audit": str(out_dir / "card_audit.jsonl"),
            "qa": str(out_dir / "grounded_qa.jsonl"),
        },
    }
    write_json(out_dir / "summary.json", summary)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="知识卡质量审计与 grounded QA 候选生成")
    parser.add_argument("--cards-dir", type=Path, default=DEFAULT_CARDS)
    parser.add_argument("--kgraph-dir", type=Path, default=DEFAULT_KGRAPH)
    parser.add_argument("--evidence-index", type=Path, default=DEFAULT_EVIDENCE_INDEX)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--qa-limit", type=int, default=0)
    args = parser.parse_args(argv)

    def resolve(path: Path) -> Path:
        return path if path.is_absolute() else (ROOT / path)

    summary = run(
        cards_dir=resolve(args.cards_dir),
        kgraph_dir=resolve(args.kgraph_dir),
        evidence_index_path=resolve(args.evidence_index),
        out_dir=resolve(args.out_dir),
        limit=args.limit,
        qa_limit=args.qa_limit,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
