#!/usr/bin/env python3
"""合并抽取结果：节点对齐/新建 + 边解析为候选审核条目。

输入（extract_kg_v2.py 输出）：
  <extracted_dir>/nodes_raw.jsonl
  <extracted_dir>/edges_raw.jsonl
现有图谱：
  <kgraph_dir>/nodes.json
  <kgraph_dir>/extra_nodes.json（可选，之前新增的类型化节点）

输出：
  <out_dir>/nodes_candidates.jsonl   新发现节点（带来源，等待审核/入库）
  <out_dir>/edges_merged.jsonl       已解析端点的候选边（kg_candidate_review 兼容格式）
  <out_dir>/merge_summary.json

默认只写候选目录；加 ``--import`` 会：
  - 把新节点并入 <kgraph_dir>/extra_nodes.json（review=seed，source=textbook_extract）
  - 把候选边追加到 <kgraph_dir>/candidates/edges.jsonl（status=pending）

用法：
  python scripts/merge_kg_v2.py
  python scripts/merge_kg_v2.py --min-confidence 0.6 --import
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
import unicodedata
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import kg_candidate_review  # noqa: E402

DEFAULT_KGRAPH = ROOT / "knowledge" / "kgraph"
DEFAULT_EXTRACTED = DEFAULT_KGRAPH / "candidates" / "extracted"
DEFAULT_OUT = DEFAULT_KGRAPH / "candidates" / "merged"

_PUNCT_RE = re.compile(r"[\s\u3000·•,，。.、:：;；!！?？()（）\[\]【】\"'“”‘’\-—_/|]+")
_TYPE_PREFIX = {
    "concept": "c",
    "skill": "s",
    "experiment": "e",
    "exercise": "x",
    "figure": "f",
    "visual_element": "v",
}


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


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def normalize_name(name: Any) -> str:
    text = unicodedata.normalize("NFKC", str(name or "")).strip().lower()
    return _PUNCT_RE.sub("", text)


def _new_node_id(node_type: str, subject: str, name: str) -> str:
    prefix = _TYPE_PREFIX.get(node_type, "n")
    digest = hashlib.sha1(f"{subject}|{node_type}|{normalize_name(name)}".encode("utf-8")).hexdigest()[:8]
    return f"ext-{subject or 'x'}-{prefix}{digest}"


class NameIndex:
    def __init__(self, nodes: list[dict[str, Any]]):
        self.by_subject_name: dict[tuple[str, str], str] = {}
        self.global_name: dict[str, str] = {}
        self.node_by_id: dict[str, dict[str, Any]] = {}
        for node in nodes:
            if not isinstance(node, dict) or not node.get("id"):
                continue
            nid = str(node["id"])
            self.node_by_id[nid] = node
            subject = str(node.get("subject") or "")
            names = [node.get("name")]
            aliases = node.get("aliases")
            if isinstance(aliases, list):
                names.extend(aliases)
            for raw_name in names:
                norm = normalize_name(raw_name)
                if not norm:
                    continue
                self.by_subject_name.setdefault((subject, norm), nid)
                self.global_name.setdefault(norm, nid)

    def resolve(self, subject: str, name: str) -> str:
        norm = normalize_name(name)
        if not norm:
            return ""
        return self.by_subject_name.get((subject, norm)) or self.global_name.get(norm) or ""


def merge(
    *,
    existing_nodes: list[dict[str, Any]],
    extra_nodes: list[dict[str, Any]],
    raw_nodes: list[dict[str, Any]],
    raw_edges: list[dict[str, Any]],
    min_confidence: float = 0.0,
) -> dict[str, Any]:
    all_existing = [n for n in existing_nodes if isinstance(n, dict)] + [
        n for n in extra_nodes if isinstance(n, dict)
    ]
    index = NameIndex(all_existing)
    new_nodes: list[dict[str, Any]] = []
    new_nodes_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    section_local_map: dict[tuple[str, str], str] = {}
    section_name_map: dict[tuple[str, str], str] = {}
    counters = {
        "raw_nodes": len(raw_nodes),
        "nodes_matched": 0,
        "nodes_created": 0,
        "raw_edges": len(raw_edges),
        "edges_kept": 0,
        "edges_dropped_unresolved": 0,
        "edges_dropped_low_confidence": 0,
        "edges_dropped_duplicate": 0,
    }

    for raw in raw_nodes:
        if not isinstance(raw, dict):
            continue
        node_type = str(raw.get("node_type") or "concept")
        subject = str(raw.get("subject") or "")
        name = str(raw.get("name") or "").strip()
        if not name:
            continue
        section_id = str(raw.get("section_id") or "")
        local_id = str(raw.get("local_id") or "")
        resolved = index.resolve(subject, name)
        if resolved:
            counters["nodes_matched"] += 1
        else:
            nid = _new_node_id(node_type, subject, name)
            resolved = nid
            key = (subject, normalize_name(name))
            existing_new = new_nodes_by_key.get(key)
            if existing_new is None:
                refs = raw.get("source_refs") if isinstance(raw.get("source_refs"), list) else []
                node_row = {
                    "id": nid,
                    "node_type": node_type,
                    "name": name,
                    "subject": subject,
                    "stage": raw.get("stage") or "",
                    "grade": raw.get("grade") or "",
                    "chapter": raw.get("chapter_title") or raw.get("chapter") or "",
                    "source": "textbook_extract",
                    "source_method": "extract_kg_v2",
                    "review": "seed",
                    "source_refs": refs,
                    "aliases": raw.get("aliases") if isinstance(raw.get("aliases"), list) else [],
                }
                for field in (
                    "definition", "importance", "description", "instruments", "is_student",
                    "process", "phenomena", "conclusion", "stem", "answer", "difficulty",
                    "img_path", "textual_evidence", "role", "bbox", "bbox_conf", "text_on_img",
                ):
                    if raw.get(field) not in (None, "", []):
                        node_row[field] = raw[field]
                new_nodes_by_key[key] = node_row
                new_nodes.append(node_row)
                # also make it resolvable within this run
                index.by_subject_name[key] = nid
                index.global_name.setdefault(key[1], nid)
                index.node_by_id[nid] = node_row
                counters["nodes_created"] += 1
            resolved = existing_new["id"] if existing_new else resolved
        if section_id and local_id:
            section_local_map[(section_id, local_id)] = resolved
        if section_id:
            section_name_map[(section_id, normalize_name(name))] = resolved

    merged_edges: list[dict[str, Any]] = []
    seen_edges: dict[tuple[str, str, str], dict[str, Any]] = {}
    for raw in raw_edges:
        if not isinstance(raw, dict):
            continue
        edge_type = str(raw.get("type") or "")
        section_id = str(raw.get("section_id") or "")
        source = (
            section_local_map.get((section_id, str(raw.get("source_local_id") or "")))
            or section_name_map.get((section_id, normalize_name(raw.get("source_name"))))
            or ""
        )
        target = (
            section_local_map.get((section_id, str(raw.get("target_local_id") or "")))
            or section_name_map.get((section_id, normalize_name(raw.get("target_name"))))
            or ""
        )
        if not edge_type or not source or not target:
            counters["edges_dropped_unresolved"] += 1
            continue
        try:
            confidence = float(raw.get("confidence") if raw.get("confidence") is not None else 0.5)
        except (TypeError, ValueError):
            confidence = 0.5
        if confidence < min_confidence:
            counters["edges_dropped_low_confidence"] += 1
            continue
        strength = str(raw.get("strength") or "soft")
        if edge_type == "prerequisites_for" and strength not in {"hard", "soft"}:
            strength = "soft"
        key = (edge_type, source, target)
        candidate = {
            "id": kg_candidate_review.candidate_id(edge_type, source, target),
            "type": edge_type,
            "source": source,
            "target": target,
            "strength": strength,
            "confidence": round(confidence, 3),
            "evidence": raw.get("evidence") if isinstance(raw.get("evidence"), list) else [],
            "reason": str(raw.get("reason") or f"教材抽取 {raw.get('book_id', '')} {section_id}")[:300],
            "source_method": "textbook_extract",
            "status": "pending",
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "reviewed_at": "",
            "reviewer": "",
            "decision_reason": "",
        }
        existing = seen_edges.get(key)
        if existing is not None:
            counters["edges_dropped_duplicate"] += 1
            if candidate["confidence"] > existing["confidence"]:
                # keep higher confidence, merge evidence
                merged = {**existing, **candidate}
                evidence = []
                seen_ev = set()
                for item in list(existing.get("evidence") or []) + list(candidate.get("evidence") or []):
                    marker = json.dumps(item, ensure_ascii=False, sort_keys=True)
                    if marker not in seen_ev:
                        seen_ev.add(marker)
                        evidence.append(item)
                merged["evidence"] = evidence[:5]
                seen_edges[key] = merged
                merged_edges = [merged if e["id"] == merged["id"] else e for e in merged_edges]
            continue
        seen_edges[key] = candidate
        merged_edges.append(candidate)
        counters["edges_kept"] += 1

    return {
        "new_nodes": new_nodes,
        "edges": merged_edges,
        "counters": counters,
    }


def apply_import(
    *,
    kgraph_dir: Path,
    new_nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
) -> dict[str, int]:
    """把新节点并入 extra_nodes.json，候选边加入 candidates/edges.jsonl。"""
    extra_path = kgraph_dir / "extra_nodes.json"
    extra = read_json(extra_path, [])
    if not isinstance(extra, list):
        extra = []
    existing_ids = {str(n.get("id")) for n in extra if isinstance(n, dict)}
    nodes_added = 0
    for node in new_nodes:
        if node["id"] in existing_ids:
            continue
        extra.append(node)
        existing_ids.add(node["id"])
        nodes_added += 1
    if nodes_added:
        write_json(extra_path, extra)
    edges_added = 0
    for edge in edges:
        try:
            _row, created = kg_candidate_review.add_candidate(
                edge_type=edge["type"],
                source=edge["source"],
                target=edge["target"],
                strength=edge.get("strength") or "soft",
                confidence=edge.get("confidence"),
                evidence=edge.get("evidence") or [],
                reason=edge.get("reason") or "",
                kgraph_dir=kgraph_dir,
            )
            if created:
                edges_added += 1
        except Exception:  # noqa: BLE001
            continue
    return {"nodes_added": nodes_added, "edges_added": edges_added}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="合并抽取结果到图谱候选")
    parser.add_argument("--kgraph-dir", type=Path, default=DEFAULT_KGRAPH)
    parser.add_argument("--extracted-dir", type=Path, default=DEFAULT_EXTRACTED)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--min-confidence", type=float, default=0.0)
    parser.add_argument("--import", dest="do_import", action="store_true")
    args = parser.parse_args(argv)

    existing_nodes = read_json(args.kgraph_dir / "nodes.json", [])
    extra_nodes = read_json(args.kgraph_dir / "extra_nodes.json", [])
    raw_nodes = read_jsonl(args.extracted_dir / "nodes_raw.jsonl")
    raw_edges = read_jsonl(args.extracted_dir / "edges_raw.jsonl")
    if not raw_nodes and not raw_edges:
        print(f"[merge] 没有抽取结果：{args.extracted_dir}", file=sys.stderr)
        return 2
    result = merge(
        existing_nodes=existing_nodes if isinstance(existing_nodes, list) else [],
        extra_nodes=extra_nodes if isinstance(extra_nodes, list) else [],
        raw_nodes=raw_nodes,
        raw_edges=raw_edges,
        min_confidence=args.min_confidence,
    )
    out_dir = args.out_dir if args.out_dir.is_absolute() else (ROOT / args.out_dir)
    write_jsonl(out_dir / "nodes_candidates.jsonl", result["new_nodes"])
    write_jsonl(out_dir / "edges_merged.jsonl", result["edges"])
    summary = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "counters": result["counters"],
        "new_nodes": len(result["new_nodes"]),
        "edges": len(result["edges"]),
    }
    if args.do_import:
        kgraph_dir = args.kgraph_dir if args.kgraph_dir.is_absolute() else (ROOT / args.kgraph_dir)
        applied = apply_import(
            kgraph_dir=kgraph_dir,
            new_nodes=result["new_nodes"],
            edges=result["edges"],
        )
        summary["applied"] = applied
    write_json(out_dir / "merge_summary.json", summary)
    print("[merge] " + json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
