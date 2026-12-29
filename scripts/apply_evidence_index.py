#!/usr/bin/env python3
"""把 knowledge/textbook/evidence_index.json 的教材引用回填到知识卡（schema v2）。

evidence_index 已有 2,268 个知识点/卡片的教材 section + 原文摘录，但此前卡片只有
3 张写入 evidence。本脚本不重新解析 PDF：
- 对每张卡 definition / key_points 字段，在 evidence_index 的 quote 中切句，
  查找直接包含或 bigram 高相似的原句；
- 只对达到阈值的字段写入 evidence（默认 score>=0.65，直接命中 >=0.75），
  保留 book_id/section_id/page/quote/alignment/score；
- 默认 dry-run，--apply 才改写卡片；支持 --limit 和 --out 报告。

用法：
  python scripts/apply_evidence_index.py --dry-run
  python scripts/apply_evidence_index.py --apply --min-score 0.65 --out work/card_evidence_report.jsonl
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CARDS = ROOT / "knowledge" / "cards"
DEFAULT_INDEX = ROOT / "knowledge" / "textbook" / "evidence_index.json"
DEFAULT_OUT = ROOT / "work" / "card_evidence_report.jsonl"

_PUNCT_RE = re.compile(r"[\s\u3000·•,，。.、:：;；!！?？()（）\[\]【】\"'“”‘’\-—_/|]+")
_PAGE_RE = re.compile(r"[（(]\s*p\.?\s*([0-9]{1,4})\s*[）)]", re.IGNORECASE)
_SENT_SPLIT = re.compile(r"(?<=[。！？；;!?])|[\n\r]+")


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


def normalize_text(value: Any) -> str:
    return _PUNCT_RE.sub("", unicodedata.normalize("NFKC", str(value or "")).lower())


def bigrams(text: str) -> set[str]:
    norm = normalize_text(text)
    if len(norm) < 2:
        return {norm} if norm else set()
    return {norm[i : i + 2] for i in range(len(norm) - 1)}


def similarity(a: Any, b: Any) -> float:
    ga, gb = bigrams(str(a or "")), bigrams(str(b or ""))
    if not ga or not gb:
        return 0.0
    inter = len(ga & gb)
    return 2.0 * inter / (len(ga) + len(gb))


def split_quote_sentences(quote: str) -> list[tuple[str, int | None]]:
    """把 evidence quote 切为句子，并尽量保留句尾/句内的页码。"""
    raw = str(quote or "")
    out: list[tuple[str, int | None]] = []
    for piece in _SENT_SPLIT.split(raw):
        text = piece.strip()
        if len(text) < 10:
            continue
        page: int | None = None
        match = _PAGE_RE.search(text)
        if match:
            try:
                page = int(match.group(1))
            except ValueError:
                page = None
            text = _PAGE_RE.sub("", text).strip()
        text = re.sub(r"^[#*\-\s]+", "", text).strip()
        text = re.sub(r"\s+", " ", text)
        if len(text) < 10:
            continue
        out.append((text[:180], page))
    if not out:
        cleaned = re.sub(r"\s+", " ", _PAGE_RE.sub("", raw)).strip()
        if cleaned:
            out.append((cleaned[:180], None))
    return out


def card_fields(card: dict[str, Any]) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    definition = str(card.get("definition") or "").strip()
    if definition:
        rows.append(("definition", definition))
    for idx, point in enumerate(card.get("key_points") or []):
        if isinstance(point, str) and point.strip():
            rows.append((f"key_points[{idx}]", point.strip()))
    return rows


def match_card_to_index(
    card: dict[str, Any],
    refs: list[dict[str, Any]],
    *,
    min_score: float = 0.65,
) -> list[dict[str, Any]]:
    card_id = str(card.get("id") or "")
    if not card_id or not refs:
        return []
    candidates: list[dict[str, Any]] = []
    for field, claim in card_fields(card):
        claim_norm = normalize_text(claim)
        best: dict[str, Any] | None = None
        for ref in refs:
            if not isinstance(ref, dict):
                continue
            book_id = str(ref.get("book_id") or "")
            section_id = str(ref.get("section_id") or "")
            base_page = (ref.get("pages") or [None])[0] if isinstance(ref.get("pages"), list) else None
            for sentence, page in split_quote_sentences(str(ref.get("quote") or "")):
                if len(sentence) < 8:
                    continue
                sent_norm = normalize_text(sentence)
                direct = bool(
                    claim_norm
                    and len(sent_norm) >= 10
                    and (
                        claim_norm in sent_norm
                        or (len(sent_norm) >= 12 and sent_norm in claim_norm)
                    )
                )
                score = 0.95 if direct else similarity(claim, sentence)
                if score < min_score:
                    continue
                if best is None or score > float(best["score"]):
                    best = {
                        "card_id": card_id,
                        "field": field,
                        "claim": claim,
                        "book_id": book_id,
                        "section_id": section_id,
                        "page": page if page is not None else base_page,
                        "quote": sentence,
                        "anchor_type": "textbook_quote_index",
                        "alignment": "direct" if direct else "paraphrase",
                        "score": round(score, 3),
                        "ref_score": ref.get("score"),
                    }
        if best:
            candidates.append(best)
    return candidates


def iter_cards(cards_dir: Path, limit: int = 0) -> list[tuple[Path, dict[str, Any]]]:
    out: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(cards_dir.glob("*/*.json")):
        card = read_json(path, None)
        if isinstance(card, dict) and card.get("id"):
            out.append((path, card))
        if limit and len(out) >= limit:
            break
    return out


def run(
    *,
    cards_dir: Path,
    index_path: Path,
    out_path: Path,
    apply: bool = False,
    min_score: float = 0.65,
    limit: int = 0,
) -> dict[str, Any]:
    evidence = read_json(index_path, {})
    items = evidence.get("items") if isinstance(evidence, dict) else {}
    items = items if isinstance(items, dict) else {}
    cards = iter_cards(cards_dir, limit=limit)
    report_rows: list[dict[str, Any]] = []
    upgraded = 0
    added_total = 0
    with_evidence_before = 0
    with_refs = 0
    fields_applied: Counter[str] = Counter()
    for path, card in cards:
        cid = str(card.get("id") or "")
        refs = items.get(cid) if isinstance(items.get(cid), list) else []
        if refs:
            with_refs += 1
        if card.get("evidence"):
            with_evidence_before += 1
        matched = match_card_to_index(card, refs, min_score=min_score)
        if not matched:
            continue
        existing = list(card.get("evidence") or []) if isinstance(card.get("evidence"), list) else []
        existing_keys = {
            (str(e.get("field") or ""), str(e.get("book_id") or ""), str(e.get("section_id") or ""), str(e.get("quote") or ""))
            for e in existing
            if isinstance(e, dict)
        }
        new_rows = []
        for row in matched:
            key = (row["field"], row["book_id"], row["section_id"], row["quote"])
            if key in existing_keys:
                continue
            existing_keys.add(key)
            new_rows.append({k: row[k] for k in (
                "field", "book_id", "section_id", "page", "quote",
                "anchor_type", "alignment", "score",
            )})
        if not new_rows:
            continue
        report_rows.append({
            "card_id": cid,
            "subject": card.get("subject") or "",
            "evidence_added": new_rows,
        })
        added_total += len(new_rows)
        for row in new_rows:
            fields_applied[row["field"].split("[", 1)[0]] += 1
        if apply:
            clean = dict(card)
            clean["evidence"] = existing + new_rows
            # Preserve a newer v3 card instead of downgrading it to v2.
            clean["schema_version"] = max(int(card.get("schema_version") or 1), 2)
            write_json(path, clean)
            upgraded += 1
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="\n") as fh:
        for row in report_rows:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    return {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "cards_scanned": len(cards),
        "cards_with_index_refs": with_refs,
        "cards_with_evidence_before": with_evidence_before,
        "cards_matched": len(report_rows),
        "cards_upgraded": upgraded if apply else 0,
        "evidence_added": added_total,
        "fields": dict(sorted(fields_applied.items())),
        "min_score": min_score,
        "apply": apply,
        "report": str(out_path),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="用 evidence_index 回填知识卡教材证据")
    parser.add_argument("--cards-dir", type=Path, default=DEFAULT_CARDS)
    parser.add_argument("--evidence-index", type=Path, default=DEFAULT_INDEX)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--min-score", type=float, default=0.65)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    def resolve(path: Path) -> Path:
        return path if path.is_absolute() else (ROOT / path)

    summary = run(
        cards_dir=resolve(args.cards_dir),
        index_path=resolve(args.evidence_index),
        out_path=resolve(args.out),
        apply=args.apply and not args.dry_run,
        min_score=args.min_score,
        limit=args.limit,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
