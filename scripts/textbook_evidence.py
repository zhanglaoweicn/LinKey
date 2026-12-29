#!/usr/bin/env python3
"""教材证据对齐：把已解析教材的章节原文对齐到 K12 知识点/知识卡。

产物（写入 knowledge/textbook/）：
- mappings.json        card_id/kp_id -> section_id 映射（供 backfill_card_evidence / 快照消费）
- evidence_index.json  kp_id -> 结构化教材出处 + 原文摘录（供云端生成知识卡/微课 / MCP 查询）

用法：
  python scripts/textbook_evidence.py build
  python scripts/textbook_evidence.py build --fetch-cloud   # 先下载云端 48 本 parsed.tar.gz
  python scripts/textbook_evidence.py stats
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tarfile
import time
import unicodedata
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INDEX = ROOT / "knowledge" / "k12" / "index.json"
DEFAULT_STRUCTURE = ROOT / "knowledge" / "textbook" / "structure.json"
DEFAULT_MAPPINGS = ROOT / "knowledge" / "textbook" / "mappings.json"
DEFAULT_EVIDENCE = ROOT / "knowledge" / "textbook" / "evidence_index.json"
DEFAULT_PARSED_ROOT = ROOT / "data" / "textbooks" / "cloud-run"
DEFAULT_MANIFESTS = ROOT / "data" / "textbooks" / "cloud_manifests.json"

_PAGE_RE = re.compile(r"^\s*<!--\s*page\s*:\s*(\d+)\s*-->\s*$", re.IGNORECASE)
_SENT_SPLIT = re.compile(r"(?<=[。！？；;!?])|\n+")
_PUNCT_RE = re.compile(r"[\s\u3000·•,，。.、:：;；!！?？()（）\[\]【】\"'“”‘’\-—_/|]+")

_SUBJECT_NAMES = {
    "math": "数学", "physics": "物理", "chemistry": "化学",
    "biology": "生物", "geography": "地理",
}


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def normalize_text(value: Any) -> str:
    return _PUNCT_RE.sub("", unicodedata.normalize("NFKC", str(value or "")).lower())


def bigrams(text: str) -> set[str]:
    norm = normalize_text(text)
    if len(norm) < 2:
        return {norm} if norm else set()
    return {norm[i:i + 2] for i in range(len(norm) - 1)}


def similarity(a: Any, b: Any) -> float:
    ga, gb = bigrams(str(a or "")), bigrams(str(b or ""))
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
            continue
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
            if len("".join(buffer)) >= 120:
                flush()
    flush()
    return rows


def grade_key(value: Any) -> str:
    text = normalize_text(value)
    text = text.replace("全一册", "全").replace("全册", "全")
    # "必修第一册" vs "必修1" 等常见写法归一
    cn = {"一": "1", "二": "2", "三": "3", "四": "4", "五": "5", "六": "6"}
    for ch, num in cn.items():
        text = text.replace(f"第{ch}册", f"{num}")
    return text


def grade_compatible(kp_grade: Any, book_grade: Any) -> bool:
    a, b = grade_key(kp_grade), grade_key(book_grade)
    if not a or not b:
        return False
    if a == b or a in b or b in a:
        return True
    # 全一册/全 覆盖上下册
    if "全" in a and b and b.rstrip("上下") in a:
        return True
    if "全" in b and a and a.rstrip("上下") in b:
        return True
    return False


def _safe_extract_tar(tar_path: Path, dest: Path) -> None:
    dest = dest.resolve()
    with tarfile.open(tar_path, "r:gz") as tf:
        for member in tf.getmembers():
            name = member.name.replace("\\", "/")
            if member.issym() or member.islnk():
                continue
            if not member.isfile() and not member.isdir():
                continue
            target = (dest / name).resolve()
            if dest != target and dest not in target.parents:
                raise ValueError(f"unsafe tar member: {member.name}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(member)
            if src is None:
                continue
            with target.open("wb") as fh:
                fh.write(src.read())


def fetch_cloud_parsed(
    structure: dict[str, Any],
    *,
    parsed_root: Path = DEFAULT_PARSED_ROOT,
    manifests_path: Path = DEFAULT_MANIFESTS,
    api_key_file: Path = ROOT / ".tmp-cb-apikey-v2.json",
) -> int:
    """下载云端 parsed.tar.gz 到本地 parsed_root（按 book_id 目录解包）。"""
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    try:
        from cloudbase_storage import CloudBaseDirectStorage
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"无法导入 cloudbase_storage: {exc}")
    api_key = os.environ.get("TCB_API_KEY", "").strip()
    if not api_key and api_key_file.is_file():
        raw = read_json(api_key_file, {})
        api_key = str(((raw.get("data") or {}) if isinstance(raw, dict) else {}).get("ApiKey") or "").strip()
    if not api_key:
        raise SystemExit("缺少 TCB_API_KEY 或 .tmp-cb-apikey-v2.json")
    env_id = os.environ.get("TCB_ENV_ID", "env-d2g836paydfc54e3f").strip()
    bucket = os.environ.get("CLOUDBASE_BUCKET", "linktutor-lessons").strip()
    client = CloudBaseDirectStorage(
        env_id=env_id,
        api_key=api_key,
        bucket=bucket,
        gateway_url=os.environ.get("CLOUDBASE_GATEWAY_URL", "").strip(),
        region=os.environ.get("TCB_REGION", "ap-shanghai").strip(),
    )
    manifests = read_json(manifests_path, {}) or {}
    rows = manifests.get("books") if isinstance(manifests.get("books"), dict) else {}
    downloaded = 0
    for book in structure.get("books") or []:
        if not isinstance(book, dict):
            continue
        bid = str(book.get("book_id") or "").strip()
        if not bid:
            continue
        dest_dir = parsed_root / bid
        if (dest_dir / "book.md").is_file() or (dest_dir / "sections").is_dir():
            continue
        row = rows.get(bid) if isinstance(rows, dict) else None
        row = row if isinstance(row, dict) else {}
        key = str(row.get("parsed_key") or f"textbook/parsed/{bid}/parsed.tar.gz")
        tmp_tar = parsed_root / f"{bid}.parsed.tar.gz"
        ok = client.download(key, tmp_tar)
        if not ok:
            print(f"[evidence] download failed {bid}: {key}", file=sys.stderr)
            continue
        _safe_extract_tar(tmp_tar, dest_dir)
        try:
            tmp_tar.unlink()
        except OSError:
            pass
        downloaded += 1
        print(f"[evidence] downloaded {bid}")
    return downloaded


def load_sections(
    structure: dict[str, Any],
    roots: list[Path],
) -> list[dict[str, Any]]:
    sections: list[dict[str, Any]] = []
    for book in structure.get("books") or []:
        if not isinstance(book, dict):
            continue
        book_id = str(book.get("book_id") or "")
        for chapter in book.get("chapters") or []:
            if not isinstance(chapter, dict):
                continue
            for section in chapter.get("sections") or []:
                if not isinstance(section, dict):
                    continue
                md_rel = str(section.get("md_path") or "")
                md_path: Path | None = None
                for root in roots:
                    candidate = root / book_id / md_rel
                    if candidate.is_file():
                        md_path = candidate
                        break
                sentences = []
                if md_path is not None:
                    try:
                        sentences = parse_sentences(
                            md_path.read_text(encoding="utf-8", errors="replace")
                        )
                    except OSError:
                        sentences = []
                sections.append({
                    "book_id": book_id,
                    "book_title": str(book.get("title") or ""),
                    "subject": str(book.get("subject") or ""),
                    "stage": str(book.get("stage") or ""),
                    "grade": str(book.get("grade") or ""),
                    "chapter_title": str(chapter.get("title") or ""),
                    "section_id": str(section.get("section_id") or ""),
                    "section_title": str(section.get("title") or ""),
                    "pages": section.get("pages") if isinstance(section.get("pages"), list) else [],
                    "md_path": str(md_path or ""),
                    "sentences": sentences,
                })
    return sections


def _dice(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    return 2.0 * inter / (len(a) + len(b))


def _pick_quote_prepared(
    sent_rows: list[tuple[set[str], str, Any]],
    query_grams: set[str],
    *,
    max_quotes: int = 3,
    max_chars: int = 420,
) -> str:
    scored: list[tuple[float, int, tuple[set[str], str, Any]]] = []
    for idx, row in enumerate(sent_rows):
        if len(row[1]) < 8:
            continue
        sim = _dice(query_grams, row[0])
        if sim > 0:
            scored.append((sim, idx, row))
    scored.sort(key=lambda item: (-item[0], item[1]))
    chosen = [row for _, _, row in scored[:max_quotes]]
    if not chosen:
        chosen = [row for row in sent_rows if len(row[1]) >= 8][:max_quotes]
    chosen_sorted = sorted(chosen, key=lambda r: sent_rows.index(r))
    parts: list[str] = []
    total = 0
    for _, text, page in chosen_sorted:
        piece = f"{text}（p.{page}）" if page else text
        if total + len(piece) > max_chars:
            piece = piece[: max(0, max_chars - total)].rstrip() + "…"
        parts.append(piece)
        total += len(piece)
        if total >= max_chars:
            break
    return "".join(parts)


def _prepare_sections(sections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    prepared: list[dict[str, Any]] = []
    for section in sections:
        sec_title = str(section.get("section_title") or "")
        ch_title = str(section.get("chapter_title") or "")
        sec_heading = f"{ch_title} {sec_title}"
        sent_rows: list[tuple[set[str], str, Any]] = []
        for row in (section.get("sentences") or [])[:200]:
            text = str(row.get("text") or "").strip()
            if len(text) < 2:
                continue
            sent_rows.append((bigrams(text), text, row.get("page")))
        prepared.append({
            "section": section,
            "subject": str(section.get("subject") or ""),
            "grade": grade_key(section.get("grade")),
            "title_grams": bigrams(sec_title),
            "heading_grams": bigrams(sec_heading),
            "chapter_grams": bigrams(ch_title),
            "sent_rows": sent_rows,
            "section_title": sec_title,
            "chapter_title": ch_title,
            "body_grams": bigrams(" ".join(t for _, t, _ in sent_rows[:120])),
        })
    return prepared


def _score_point_point_against_section(
    point: dict[str, Any],
    prep: dict[str, Any],
    *,
    title_grams: set[str],
    hint_grams: set[str],
    heading_grams: set[str],
    kp_section_grams: set[str],
) -> float:
    if point.get("subject") and prep["subject"] and point["subject"] != prep["subject"]:
        return 0.0
    if not grade_compatible(point.get("grade"), prep["section"].get("grade")):
        return 0.0
    score = 0.0
    score += _dice(title_grams, prep["title_grams"]) * 3.0
    score += _dice(title_grams, prep["heading_grams"]) * 1.5
    if heading_grams or kp_section_grams:
        score += max(
            _dice(heading_grams, prep["chapter_grams"]),
            _dice(heading_grams, prep["heading_grams"]),
            _dice(kp_section_grams, prep["title_grams"]),
        ) * 2.2
    best_sim = 0.0
    for grams, _text, _page in prep["sent_rows"][:160]:
        sim = _dice(title_grams | hint_grams, grams)
        if sim > best_sim:
            best_sim = sim
    score += best_sim * 2.5
    title = str(point.get("title") or "")
    if title:
        head = normalize_text(title[:8])
        if head and any(head in normalize_text(t) for _, t, _ in prep["sent_rows"][:120]):
            score += 0.6
    return score


def build_evidence(
    *,
    index_path: Path = DEFAULT_INDEX,
    structure_path: Path = DEFAULT_STRUCTURE,
    mappings_path: Path = DEFAULT_MAPPINGS,
    evidence_path: Path = DEFAULT_EVIDENCE,
    roots: list[Path] | None = None,
    min_score: float = 1.15,
    max_refs: int = 2,
) -> dict[str, Any]:
    index = read_json(index_path, {}) or {}
    points = index.get("points") if isinstance(index, dict) else index
    if not isinstance(points, list):
        raise SystemExit(f"知识点索引无 points: {index_path}")
    structure = read_json(structure_path, {}) or {}
    if not structure.get("books"):
        raise SystemExit(f"教材结构为空: {structure_path}")
    if roots is None:
        roots = [
            ROOT / "data" / "textbooks" / "cloud-run",
            ROOT / "data" / "textbooks" / "baidu-run",
            ROOT / "data" / "textbooks" / "ocr-run",
            ROOT / "data" / "textbooks",
        ]
    sections = load_sections(structure, roots)
    prepared = _prepare_sections(sections)
    by_subject: dict[str, list[dict[str, Any]]] = {}
    for prep in prepared:
        by_subject.setdefault(prep["subject"], []).append(prep)

    refs_by_kp: dict[str, list[dict[str, Any]]] = {}
    mapping_items: list[dict[str, Any]] = []
    matched = 0
    for point in points:
        if not isinstance(point, dict):
            continue
        pid = str(point.get("id") or "").strip()
        if not pid:
            continue
        subject = str(point.get("subject") or "")
        candidates = by_subject.get(subject) or []
        title = str(point.get("title") or "")
        chapter = str(point.get("chapter") or "")
        kp_section = str(point.get("section") or "")
        hint = str(point.get("definition_hint") or "")
        title_grams = bigrams(title)
        hint_grams = bigrams(hint[:140])
        heading_grams = bigrams(f"{chapter} {kp_section}")
        kp_section_grams = bigrams(kp_section)
        scored: list[tuple[float, dict[str, Any]]] = []
        for prep in candidates:
            score = _score_point_point_against_section(
                point, prep,
                title_grams=title_grams, hint_grams=hint_grams,
                heading_grams=heading_grams, kp_section_grams=kp_section_grams,
            )
            if score >= min_score:
                scored.append((score, prep))
        scored.sort(key=lambda item: -item[0])
        refs: list[dict[str, Any]] = []
        query_grams = title_grams | hint_grams
        for score, prep in scored[:max_refs]:
            section = prep["section"]
            quote = _pick_quote_prepared(prep["sent_rows"], query_grams)
            ref = {
                "book_id": section["book_id"],
                "book_title": section["book_title"],
                "chapter_title": section["chapter_title"],
                "section_id": section["section_id"],
                "section_title": section["section_title"],
                "pages": section["pages"][:4],
                "score": round(float(score), 3),
                "quote": quote,
            }
            refs.append(ref)
            mapping_items.append({
                "kp_id": pid,
                "card_id": pid,
                "book_id": section["book_id"],
                "section_id": section["section_id"],
                "pages": section["pages"][:4],
                "score": round(float(score), 3),
            })
        if refs:
            matched += 1
            refs_by_kp[pid] = refs

    generated_at = time.strftime("%Y-%m-%d %H:%M:%S")
    stats = {
        "books": len([b for b in structure.get("books") or [] if isinstance(b, dict)]),
        "sections": len(sections),
        "sections_with_text": sum(1 for s in sections if s.get("sentences")),
        "kps": len([p for p in points if isinstance(p, dict)]),
        "matched_kps": matched,
        "refs": sum(len(v) for v in refs_by_kp.values()),
        "min_score": min_score,
    }
    mappings = {
        "schema_version": 1,
        "generated_at": generated_at,
        "stats": stats,
        "items": mapping_items,
    }
    evidence = {
        "schema_version": 1,
        "generated_at": generated_at,
        "stats": stats,
        "items": refs_by_kp,
    }
    write_json(mappings_path, mappings)
    write_json(evidence_path, evidence)
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="教材证据对齐与索引构建")
    sub = parser.add_subparsers(dest="cmd")
    p_build = sub.add_parser("build")
    p_build.add_argument("--index", type=Path, default=DEFAULT_INDEX)
    p_build.add_argument("--structure", type=Path, default=DEFAULT_STRUCTURE)
    p_build.add_argument("--mappings", type=Path, default=DEFAULT_MAPPINGS)
    p_build.add_argument("--evidence", type=Path, default=DEFAULT_EVIDENCE)
    p_build.add_argument("--parsed-root", type=Path, default=DEFAULT_PARSED_ROOT)
    p_build.add_argument("--fetch-cloud", action="store_true")
    p_build.add_argument("--min-score", type=float, default=1.15)
    p_build.add_argument("--max-refs", type=int, default=2)
    sub.add_parser("stats")
    args = parser.parse_args(argv)
    if args.cmd == "stats" or args.cmd is None:
        ev = read_json(DEFAULT_EVIDENCE, {}) or {}
        print(json.dumps(ev.get("stats") or {}, ensure_ascii=False))
        return 0
    structure = read_json(args.structure, {}) or {}
    if args.fetch_cloud:
        n = fetch_cloud_parsed(structure, parsed_root=args.parsed_root)
        print(f"[evidence] fetched {n} parsed textbook(s)")
    roots = [
        args.parsed_root,
        ROOT / "data" / "textbooks" / "baidu-run",
        ROOT / "data" / "textbooks" / "ocr-run",
        ROOT / "data" / "textbooks",
    ]
    stats = build_evidence(
        index_path=args.index,
        structure_path=args.structure,
        mappings_path=args.mappings,
        evidence_path=args.evidence,
        roots=roots,
        min_score=args.min_score,
        max_refs=args.max_refs,
    )
    print("[evidence] " + json.dumps(stats, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
