#!/usr/bin/env python3
"""把教材 Figure 候选与同 section 知识点建立可审核的视觉边候选。

输入：
- knowledge/kgraph/candidates/visual/figures-*.jsonl（extract_textbook_figures.py 输出）
- knowledge/kgraph/nodes.json（现有点）
- knowledge/textbook/mappings.json（card/node -> section 映射）
- knowledge/cards/<subject>/*.json（补充卡片标题/定义做匹配）

输出：
- <out> 候选边 JSONL（illustrates / refers_to），带图注/邻近文本/bbox 证据；
- 默认只生成候选，不直接写 overrides/图谱；审核后再进入视觉边。

用法：
  python scripts/link_figures.py --dry-run
  python scripts/link_figures.py --out knowledge/kgraph/candidates/visual/figure_links.jsonl
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_VISUAL = ROOT / "knowledge" / "kgraph" / "candidates" / "visual"
DEFAULT_KGRAPH = ROOT / "knowledge" / "kgraph"
DEFAULT_MAPPINGS = ROOT / "knowledge" / "textbook" / "mappings.json"
DEFAULT_CARDS = ROOT / "knowledge" / "cards"
DEFAULT_OUT = DEFAULT_VISUAL / "figure_links.jsonl"

_PUNCT_RE = re.compile(r"[\s\u3000·•,，。.、:：;；!！?？()（）\[\]【】\"'“”‘’\-—_/|]+")


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not path.is_file():
        return rows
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


def normalize_text(value: Any) -> str:
    raw = unicodedata.normalize("NFKC", str(value or "")).lower()
    return _PUNCT_RE.sub("", raw)


def bigrams(text: Any) -> set[str]:
    norm = normalize_text(text)
    if len(norm) < 2:
        return {norm} if norm else set()
    return {norm[i : i + 2] for i in range(len(norm) - 1)}


def similarity(a: Any, b: Any) -> float:
    ga, gb = bigrams(a), bigrams(b)
    if not ga or not gb:
        return 0.0
    return 2.0 * len(ga & gb) / (len(ga) + len(gb))


def load_card_texts(cards_dir: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for path in cards_dir.glob("*/*.json"):
        card = read_json(path, None)
        if not isinstance(card, dict) or not card.get("id"):
            continue
        text = " ".join(str(card.get(key) or "") for key in ("title", "definition"))
        out[str(card["id"])] = text.strip()
    return out


def section_node_index(
    nodes: list[dict[str, Any]],
    mappings: dict[str, Any],
) -> dict[str, list[str]]:
    index: dict[str, list[str]] = defaultdict(list)
    node_ids = {str(n.get("id")) for n in nodes if isinstance(n, dict) and n.get("id")}
    for item in (mappings.get("items") or []) if isinstance(mappings, dict) else []:
        if not isinstance(item, dict):
            continue
        sid = str(item.get("section_id") or "").strip()
        nid = str(item.get("card_id") or item.get("kp_id") or "").strip()
        if sid and nid in node_ids and nid not in index[sid]:
            index[sid].append(nid)
    for node in nodes:
        if not isinstance(node, dict):
            continue
        nid = str(node.get("id") or "")
        for ref in node.get("source_refs") or []:
            if not isinstance(ref, dict):
                continue
            sid = str(ref.get("section_id") or "").strip()
            if sid and nid and nid not in index[sid]:
                index[sid].append(nid)
    return index


def link_figure(
    figure: dict[str, Any],
    *,
    section_nodes: list[str],
    node_by_id: dict[str, dict[str, Any]],
    card_texts: dict[str, str],
    min_score: float = 0.25,
    max_targets: int = 2,
) -> list[dict[str, Any]]:
    section_id = str(figure.get("section_id") or "").strip()
    caption = str(figure.get("caption") or "").strip()
    nearby = str(figure.get("nearby_text") or "").strip()
    query = f"{caption} {nearby}".strip()
    if not section_id or not query or not section_nodes:
        return []
    scored: list[tuple[float, str, bool]] = []
    for nid in section_nodes:
        node = node_by_id.get(nid)
        if not node or str(node.get("node_type") or "concept") in {"figure", "visual_element"}:
            continue
        name = str(node.get("name") or "")
        if not name:
            continue
        text = f"{name} {card_texts.get(nid, '')}".strip()
        core_name = re.split(r"[：:]", name, maxsplit=1)[0].strip()
        query_norm = normalize_text(query)
        direct = bool(
            len(normalize_text(core_name)) >= 2
            and normalize_text(core_name) in query_norm
        ) or bool(
            len(normalize_text(name)) >= 3
            and normalize_text(name) in query_norm
        )
        score = similarity(query, text) + (0.35 if direct else 0.0)
        if direct or score >= min_score:
            scored.append((score, nid, direct))
    scored.sort(key=lambda item: (-item[0], item[1]))
    out: list[dict[str, Any]] = []
    for score, nid, direct in scored[:max_targets]:
        edge_type = "illustrates" if str((node_by_id.get(nid) or {}).get("node_type") or "concept") in {"concept", "experiment"} else "refers_to"
        figure_id = str(figure.get("id") or "")
        edge_id = "cand_fig_" + hashlib.sha1(f"{figure_id}->{nid}".encode("utf-8")).hexdigest()[:12]
        quote = caption or nearby or str(figure.get("section_title") or "")
        out.append({
            "id": edge_id,
            "type": edge_type,
            "source": figure_id,
            "target": nid,
            "strength": "soft",
            "confidence": round(min(0.95, 0.45 + score), 3),
            "evidence": [{
                "book_id": (figure.get("source_refs") or [{}])[0].get("book_id", "") if isinstance(figure.get("source_refs"), list) and figure.get("source_refs") else "",
                "section_id": section_id,
                "page": figure.get("page"),
                "bbox": figure.get("bbox"),
                "quote": quote[:160],
            }],
            "reason": (
                f"教材图注直接提及节点名" if direct
                else f"同节图注/邻近文本与知识点词面相似（{score:.2f}）"
            ),
            "status": "pending",
            "source_method": "figure_link_v1",
        })
    return out


def run(
    *,
    visual_dir: Path,
    kgraph_dir: Path,
    mappings_path: Path,
    cards_dir: Path,
    out_path: Path,
    dry_run: bool = False,
    min_score: float = 0.12,
    max_targets: int = 2,
) -> dict[str, Any]:
    figures: list[dict[str, Any]] = []
    for path in sorted(visual_dir.glob("figures-*.jsonl")):
        figures.extend(read_jsonl(path))
    nodes = read_json(kgraph_dir / "nodes.json", [])
    mappings = read_json(mappings_path, {})
    node_by_id = {str(n.get("id")): n for n in nodes if isinstance(n, dict) and n.get("id")}
    card_texts = load_card_texts(cards_dir)
    section_nodes = section_node_index(nodes, mappings)
    links: list[dict[str, Any]] = []
    by_type: Counter[str] = Counter()
    figures_with_links = 0
    for figure in figures:
        section_id = str(figure.get("section_id") or "")
        rows = link_figure(
            figure,
            section_nodes=section_nodes.get(section_id, []),
            node_by_id=node_by_id,
            card_texts=card_texts,
            min_score=min_score,
            max_targets=max_targets,
        )
        if rows:
            figures_with_links += 1
        for row in rows:
            by_type[str(row["type"])] += 1
        links.extend(rows)
    summary = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "figures": len(figures),
        "figures_with_links": figures_with_links,
        "links": len(links),
        "by_type": dict(sorted(by_type.items())),
        "min_score": min_score,
        "max_targets": max_targets,
        "out": str(out_path),
        "dry_run": dry_run,
    }
    if not dry_run:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_suffix(out_path.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            for row in links:
                fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
        tmp.replace(out_path)
        report = out_path.with_suffix(".summary.json")
        report.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Figure 与同节知识点的视觉边候选")
    parser.add_argument("--visual-dir", type=Path, default=DEFAULT_VISUAL)
    parser.add_argument("--kgraph-dir", type=Path, default=DEFAULT_KGRAPH)
    parser.add_argument("--mappings", type=Path, default=DEFAULT_MAPPINGS)
    parser.add_argument("--cards-dir", type=Path, default=DEFAULT_CARDS)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--min-score", type=float, default=0.25)
    parser.add_argument("--max-targets", type=int, default=2)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    def resolve(path: Path) -> Path:
        return path if path.is_absolute() else (ROOT / path)

    summary = run(
        visual_dir=resolve(args.visual_dir),
        kgraph_dir=resolve(args.kgraph_dir),
        mappings_path=resolve(args.mappings),
        cards_dir=resolve(args.cards_dir),
        out_path=resolve(args.out),
        dry_run=args.dry_run,
        min_score=args.min_score,
        max_targets=args.max_targets,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
