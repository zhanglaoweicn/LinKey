#!/usr/bin/env python3
"""知识卡字段级教材证据回填（候选生成）。

输入：
- knowledge/cards/<subject>/<id>.json（schema v1/v2 卡片）
- knowledge/textbook/structure.json + data/textbooks/<book_id>/sections/*.md
- 可选 knowledge/textbook/mappings.json（card_id → section/occurrence；无则按学段/年级/章节词面匹配）

输出：
- knowledge/textbook/evidence_candidates.jsonl（逐字段候选证据，带页码/原句/得分/alignment）
- 可选 --apply-threshold：只把 score >= 阈值 的候选写入卡片 evidence（schema_version=2）

用法：
  python scripts/backfill_card_evidence.py --dry-run
  python scripts/backfill_card_evidence.py --min-score 0.4
  python scripts/backfill_card_evidence.py --apply-threshold 0.85 --book pep_math_7a_2024
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import unicodedata
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CARDS = ROOT / "knowledge" / "cards"
DEFAULT_STRUCTURE = ROOT / "knowledge" / "textbook" / "structure.json"
DEFAULT_MAPPINGS = ROOT / "knowledge" / "textbook" / "mappings.json"
DEFAULT_PARSED = ROOT / "data" / "textbooks"
DEFAULT_OUT = ROOT / "knowledge" / "textbook" / "evidence_candidates.jsonl"

_PAGE_RE = re.compile(r"^\s*<!--\s*page\s*:\s*(\d+)\s*-->\s*$", re.IGNORECASE)
_SENT_SPLIT = re.compile(r"(?<=[。！？；;!?])|\n+")
_PUNCT_RE = re.compile(r"[\s\u3000·•,，。.、:：;；!！?？()（）\[\]【】\"'“”‘’\-—_/|]+")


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


def normalize_text(value: Any) -> str:
    return _PUNCT_RE.sub("", unicodedata.normalize("NFKC", str(value or "")).lower())


def bigrams(text: str) -> set[str]:
    norm = normalize_text(text)
    if len(norm) < 2:
        return {norm} if norm else set()
    return {norm[i:i + 2] for i in range(len(norm) - 1)}


def similarity(a: str, b: str) -> float:
    ga, gb = bigrams(a), bigrams(b)
    if not ga or not gb:
        return 0.0
    inter = len(ga & gb)
    return 2.0 * inter / (len(ga) + len(gb))


def parse_sentences(markdown: str) -> list[dict[str, Any]]:
    """切句并保留页码（由 <!-- page: N --> 锚点追踪）。"""
    rows: list[dict[str, Any]] = []
    current_page: int | None = None
    buffer: list[str] = []
    buffer_page: int | None = None

    def flush() -> None:
        nonlocal buffer, buffer_page
        text = "".join(buffer).strip()
        if text:
            rows.append({"text": text, "page": buffer_page})
        buffer = []
        buffer_page = None

    for line in markdown.splitlines():
        match = _PAGE_RE.match(line)
        if match:
            flush()
            current_page = int(match.group(1))
            continue
        if line.lstrip().startswith("#"):
            flush()
            heading = line.strip()
            if heading:
                rows.append({"text": heading, "page": current_page})
            continue
        # 图片 markdown / HTML 图片不是正文证据，先剔除
        line = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", line)
        line = re.sub(r"<img[^>]*>", "", line, flags=re.IGNORECASE)
        if not line.strip():
            continue
        for piece in _SENT_SPLIT.split(line):
            piece = piece.strip()
            if not piece:
                continue
            if buffer_page is None:
                buffer_page = current_page
            buffer.append(piece)
            if re.search(r"[。！？；;!?]$", piece):
                flush()
    flush()
    return rows


def load_sections(
    structure: dict[str, Any],
    *,
    parsed_dir: Path,
    only_book: str = "",
) -> list[dict[str, Any]]:
    sections: list[dict[str, Any]] = []
    for book in structure.get("books") or []:
        if not isinstance(book, dict):
            continue
        book_id = str(book.get("book_id") or "")
        if only_book and book_id != only_book and str(book.get("book_prefix") or "") != only_book:
            continue
        for chapter in book.get("chapters") or []:
            if not isinstance(chapter, dict):
                continue
            for section in chapter.get("sections") or []:
                if not isinstance(section, dict):
                    continue
                md_rel = str(section.get("md_path") or "")
                md_path = parsed_dir / book_id / md_rel
                if not md_path.is_file():
                    continue
                sentences = parse_sentences(md_path.read_text(encoding="utf-8", errors="replace"))
                sections.append({
                    "book_id": book_id,
                    "book_title": book.get("title") or "",
                    "subject": book.get("subject") or "",
                    "stage": book.get("stage") or "",
                    "grade": book.get("grade") or "",
                    "chapter_title": chapter.get("title") or "",
                    "section_id": str(section.get("section_id") or ""),
                    "section_title": section.get("title") or "",
                    "pages": section.get("pages") or [],
                    "sentences": sentences,
                })
    return sections


def _mapping_index(mappings: Any) -> dict[str, list[str]]:
    """支持 {card_id: {section_ids:[...]}} 或 {items:[{card_id,section_id}]} 或 {card_id:[{section_id}]}。"""
    out: dict[str, list[str]] = {}
    if not isinstance(mappings, dict):
        return out
    items = mappings.get("items")
    if isinstance(items, list):
        for row in items:
            if not isinstance(row, dict):
                continue
            cid = str(row.get("card_id") or row.get("kp_id") or "").strip()
            sid = str(row.get("section_id") or "").strip()
            if cid and sid:
                out.setdefault(cid, []).append(sid)
    for cid, value in mappings.items():
        if cid in {"items", "schema_version", "version"}:
            continue
        if isinstance(value, str):
            out.setdefault(cid, []).append(value)
        elif isinstance(value, dict):
            ids = value.get("section_ids") or value.get("sections") or []
            if isinstance(ids, str):
                ids = [ids]
            if isinstance(ids, list):
                for item in ids:
                    sid = str(item.get("section_id") if isinstance(item, dict) else item or "").strip()
                    if sid:
                        out.setdefault(cid, []).append(sid)
            if value.get("section_id"):
                out.setdefault(cid, []).append(str(value["section_id"]))
        elif isinstance(value, list):
            for item in value:
                sid = str(item.get("section_id") if isinstance(item, dict) else item or "").strip()
                if sid:
                    out.setdefault(cid, []).append(sid)
    return out


def candidate_sections_for_card(
    card: dict[str, Any],
    sections: list[dict[str, Any]],
    mapping: dict[str, list[str]],
) -> list[dict[str, Any]]:
    cid = str(card.get("id") or "")
    mapped_ids = set(mapping.get(cid) or [])
    if mapped_ids:
        rows = [s for s in sections if s["section_id"] in mapped_ids]
        if rows:
            return rows[:4]
    subject = str(card.get("subject") or "")
    grade = normalize_text(card.get("grade") or "")
    chapter = normalize_text(card.get("chapter") or "")
    title = normalize_text(card.get("title") or "")
    scored: list[tuple[float, dict[str, Any]]] = []
    for section in sections:
        if subject and section["subject"] and section["subject"] != subject:
            continue
        sec_grade = normalize_text(section["grade"])
        score = 0.0
        if grade and sec_grade:
            if grade == sec_grade:
                score += 2.0
            elif grade in sec_grade or sec_grade in grade:
                score += 1.0
            else:
                continue
        sec_chapter = normalize_text(section["chapter_title"])
        sec_title = normalize_text(section["section_title"])
        if chapter and sec_chapter:
            if chapter == sec_chapter:
                score += 2.0
            elif chapter in sec_chapter or sec_chapter in chapter:
                score += 1.5
            else:
                score += similarity(chapter, sec_chapter) * 1.0
        if title and sec_title:
            score += similarity(title, sec_title) * 2.0
        if score >= 1.5:
            scored.append((score, section))
    scored.sort(key=lambda item: -item[0])
    return [section for _, section in scored[:3]]


def card_fields(card: dict[str, Any]) -> list[tuple[str, str]]:
    fields: list[tuple[str, str]] = []
    definition = str(card.get("definition") or "").strip()
    if definition:
        fields.append(("definition", definition))
    for idx, point in enumerate(card.get("key_points") or []):
        if isinstance(point, str) and point.strip():
            fields.append((f"key_points[{idx}]", point.strip()))
    return fields


def match_card(
    card: dict[str, Any],
    sections: list[dict[str, Any]],
    mapping: dict[str, list[str]],
    *,
    min_score: float = 0.4,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for section in candidate_sections_for_card(card, sections, mapping):
        for field, claim in card_fields(card):
            best: dict[str, Any] | None = None
            for sentence in section["sentences"]:
                text = sentence["text"]
                if not text:
                    continue
                score = similarity(claim, text)
                if normalize_text(claim) and normalize_text(claim) in normalize_text(text):
                    score = max(score, 0.95)
                if score >= min_score and (best is None or score > best["score"]):
                    best = {
                        "field": field,
                        "claim": claim,
                        "section_id": section["section_id"],
                        "book_id": section["book_id"],
                        "section_title": section["section_title"],
                        "page": sentence.get("page"),
                        "quote": text[:160],
                        "alignment": "direct" if score >= 0.75 else "paraphrase",
                        "score": round(score, 3),
                        "anchor_type": "textbook_span",
                    }
            if best:
                candidates.append({"card_id": card.get("id"), **best, "status": "pending"})
    # dedupe (field, section_id) keep highest score; cap per field
    best_by_field: dict[str, dict[str, Any]] = {}
    for row in candidates:
        key = str(row["field"])
        if key not in best_by_field or row["score"] > best_by_field[key]["score"]:
            best_by_field[key] = row
    return sorted(best_by_field.values(), key=lambda r: (str(r["field"]), -float(r["score"])))


def iter_cards(cards_dir: Path, only_subject: str = "") -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = []
    for path in sorted(cards_dir.glob("*/*.json")):
        if only_subject and path.parent.name != only_subject:
            continue
        data = read_json(path, None)
        if isinstance(data, dict) and data.get("id"):
            data["_path"] = str(path)
            cards.append(data)
    return cards


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="知识卡字段级教材证据回填（候选生成）")
    parser.add_argument("--cards-dir", type=Path, default=DEFAULT_CARDS)
    parser.add_argument("--structure", type=Path, default=DEFAULT_STRUCTURE)
    parser.add_argument("--mappings", type=Path, default=DEFAULT_MAPPINGS)
    parser.add_argument("--parsed-dir", type=Path, default=DEFAULT_PARSED)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--book", default="")
    parser.add_argument("--subject", default="")
    parser.add_argument("--min-score", type=float, default=0.4)
    parser.add_argument("--limit-cards", type=int, default=0)
    parser.add_argument("--apply-threshold", type=float, default=0.0)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    structure = read_json(args.structure, {})
    if not isinstance(structure, dict) or not structure.get("books"):
        print(f"[evidence] structure.json 为空或不存在：{args.structure}", file=sys.stderr)
        return 2
    parsed_dir = args.parsed_dir if args.parsed_dir.is_absolute() else (ROOT / args.parsed_dir)
    sections = load_sections(structure, parsed_dir=parsed_dir, only_book=args.book)
    if not sections:
        print("[evidence] 没有可用的教材 section（检查 data/textbooks 下 Markdown 是否存在）", file=sys.stderr)
        return 2
    mappings = read_json(args.mappings, {}) if args.mappings.is_file() else {}
    mapping = _mapping_index(mappings)
    cards = iter_cards(args.cards_dir, only_subject=args.subject)
    if args.limit_cards:
        cards = cards[: args.limit_cards]
    candidates: list[dict[str, Any]] = []
    for card in cards:
        path = Path(str(card.get("_path") or ""))
        rows = match_card(card, sections, mapping, min_score=args.min_score)
        candidates.extend(rows)
    out = args.out if args.out.is_absolute() else (ROOT / args.out)
    if args.dry_run:
        print(f"[evidence] dry-run cards={len(cards)} sections={len(sections)} candidates={len(candidates)}")
        return 0
    write_jsonl(out, candidates)
    summary = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "cards": len(cards),
        "sections": len(sections),
        "candidates": len(candidates),
        "cards_with_candidates": len({c["card_id"] for c in candidates}),
        "min_score": args.min_score,
    }
    applied = 0
    if args.apply_threshold > 0:
        by_card: dict[str, list[dict[str, Any]]] = {}
        for row in candidates:
            if float(row.get("score") or 0) >= args.apply_threshold:
                by_card.setdefault(str(row["card_id"]), []).append(row)
        for card in cards:
            cid = str(card.get("id") or "")
            rows = by_card.get(cid) or []
            if not rows:
                continue
            path = Path(str(card.get("_path") or ""))
            evidence = list(card.get("evidence") or []) if isinstance(card.get("evidence"), list) else []
            existing = {
                (str(e.get("field") or ""), str(e.get("section_id") or ""), str(e.get("quote") or ""))
                for e in evidence if isinstance(e, dict)
            }
            added = False
            for row in rows:
                key = (str(row["field"]), str(row["section_id"]), str(row["quote"]))
                if key in existing:
                    continue
                evidence.append({
                    "field": row["field"],
                    "book_id": row.get("book_id") or "",
                    "section_id": row.get("section_id") or "",
                    "page": row.get("page"),
                    "quote": row.get("quote") or "",
                    "anchor_type": row.get("anchor_type") or "textbook_span",
                    "alignment": row.get("alignment") or "paraphrase",
                    "score": row.get("score"),
                })
                existing.add(key)
                added = True
            if added:
                clean = {k: v for k, v in card.items() if not k.startswith("_")}
                clean["evidence"] = evidence
                # Preserve a newer v3 card instead of downgrading it to v2.
                clean["schema_version"] = max(int(card.get("schema_version") or 1), 2)
                write_json(path, clean)
                applied += 1
        summary["applied_cards"] = applied
    write_json(out.with_suffix(".summary.json"), summary)
    print("[evidence] " + json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
