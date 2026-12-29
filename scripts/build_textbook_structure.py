#!/usr/bin/env python3
"""把解析后的教材 Markdown 切分为 section，并生成可分发教材结构。

输入：
- ``knowledge/textbook/books.yaml`` 登记表
- ``data/textbooks/<book_id>/book.md``（或 books.yaml 的 source_md）
- 可选 ``<book_dir>/toc.json``（显式目录：章节 → 节 → 起止页）
- Markdown 中的页码锚点 ``<!-- page: N -->``（可选）

输出：
- 每本书 ``<book_dir>/sections/*.md`` 与 ``sections_index.json``
- 全局 ``knowledge/textbook/structure.json``

切节策略：
1. 若存在 ``toc.json`` 且能对应页码 → 按目录页码范围切（有页码锚点时最准）；
2. 否则按 Markdown 标题层级：``#`` 章 / ``##`` 节；没有 ``#`` 时把 ``##`` 当节；
3. 完全没有标题时整本书作为一个节。

用法：
  python scripts/build_textbook_structure.py --book pep_math_7a_2024
  python scripts/build_textbook_structure.py
  python scripts/build_textbook_structure.py --dry-run
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BOOKS = ROOT / "knowledge" / "textbook" / "books.yaml"
DEFAULT_PARSED_DIR = ROOT / "data" / "textbooks"
DEFAULT_OUT = ROOT / "knowledge" / "textbook" / "structure.json"

_PAGE_RE = re.compile(r"^\s*<!--\s*page\s*:\s*(\d+)\s*-->\s*$", re.IGNORECASE)
_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*#*\s*$")
_IMG_RE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_HTML_IMG_RE = re.compile(r"<img[^>]+src=[\"']([^\"']+)[\"']", re.IGNORECASE)
_UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\r\n]+')


def read_yaml(path: Path) -> dict[str, Any]:
    try:
        import yaml  # type: ignore
    except Exception as exc:  # pragma: no cover
        raise SystemExit(f"PyYAML 不可用：{exc}")
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"invalid books yaml: {path}")
    return data


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def resolve_path(value: str | Path, base: Path = ROOT) -> Path:
    path = Path(str(value or "").strip())
    if not str(path):
        return Path("")
    return path if path.is_absolute() else (base / path).resolve()


def safe_slug(title: str, limit: int = 36) -> str:
    raw = re.sub(r"[\x00-\x1f\x7f]", "", str(title or ""))
    text = _UNSAFE_FILENAME_RE.sub(" ", raw).strip()
    text = re.sub(r"\s+", "-", text)
    text = text.strip(".-")
    if not text:
        return "section"
    return text[:limit]


def extract_images(markdown: str) -> list[str]:
    images: list[str] = []
    for match in _IMG_RE.finditer(markdown):
        value = match.group(1).strip()
        if value and not value.startswith("data:"):
            images.append(value)
    for match in _HTML_IMG_RE.finditer(markdown):
        value = match.group(1).strip()
        if value and not value.startswith("data:"):
            images.append(value)
    # de-dup preserve order
    return list(dict.fromkeys(images))


def _page_of_lines(lines: list[str]) -> list[int | None]:
    pages: list[int | None] = []
    current: int | None = None
    for line in lines:
        match = _PAGE_RE.match(line)
        if match:
            current = int(match.group(1))
        pages.append(current)
    return pages


def _split_by_toc(lines: list[str], toc: dict[str, Any]) -> list[dict[str, Any]] | None:
    """按 toc.json 的章节/页码切分；页码锚点缺失时返回 None 交给标题策略。"""
    chapters_raw = toc.get("chapters")
    if not isinstance(chapters_raw, list) or not chapters_raw:
        return None
    pages = _page_of_lines(lines)
    if not any(page is not None for page in pages):
        return None
    result: list[dict[str, Any]] = []
    for chapter in chapters_raw:
        if not isinstance(chapter, dict):
            continue
        sections_raw = chapter.get("sections")
        if not isinstance(sections_raw, list):
            sections_raw = []
        for section in sections_raw:
            if not isinstance(section, dict):
                continue
            start_page = section.get("start_page")
            end_page = section.get("end_page", start_page)
            if start_page is None:
                continue
            try:
                start_page = int(start_page)
                end_page = int(end_page if end_page is not None else start_page)
            except (TypeError, ValueError):
                continue
            if end_page < start_page:
                end_page = start_page
            chunk = [
                line
                for line, page in zip(lines, pages)
                if page is not None and start_page <= page <= end_page
            ]
            if not chunk:
                continue
            result.append({
                "chapter_title": str(chapter.get("title") or "未命名章节").strip(),
                "section_title": str(section.get("title") or f"第{start_page}页").strip(),
                "pages": [start_page, end_page],
                "lines": chunk,
            })
    return result or None


def _split_by_headings(lines: list[str], book_title: str) -> list[dict[str, Any]]:
    headings: list[tuple[int, int, str]] = []
    for idx, line in enumerate(lines):
        match = _HEADING_RE.match(line)
        if match:
            headings.append((idx, len(match.group(1)), match.group(2).strip()))
    if not headings:
        return [{
            "chapter_title": book_title or "全书",
            "section_title": book_title or "全书",
            "pages": _pages_summary(lines),
            "lines": lines,
        }]

    levels = {level for _, level, _ in headings}
    chapter_level: int | None = None
    section_level: int | None = None
    if 1 in levels:
        chapter_level = 1
        section_level = 2 if 2 in levels else None
    elif 2 in levels:
        # 没有一级标题：`##` 当作节，整本书归入一个默认章
        section_level = 2
    else:
        # 只有更深的标题：把最小层级当作 section
        section_level = min(levels)

    # Build section boundaries
    section_starts: list[tuple[int, str, str | None]] = []
    current_chapter: str | None = None
    chapter_points: list[tuple[int, str]] = []
    section_points: list[int] = []
    for idx, level, title in headings:
        if chapter_level is not None and level == chapter_level:
            current_chapter = title
            chapter_points.append((idx, title))
        if section_level is not None and level == section_level:
            section_starts.append((idx, title, current_chapter))
            section_points.append(idx)
        elif section_level is None and chapter_level is not None and level == chapter_level:
            # 只有章标题、没有节标题：每章作为一个节
            section_starts.append((idx, title, title))
    if section_level is not None and chapter_level is not None:
        for ci, (c_idx, c_title) in enumerate(chapter_points):
            next_idx = chapter_points[ci + 1][0] if ci + 1 < len(chapter_points) else len(lines)
            if not any(c_idx < sidx < next_idx for sidx in section_points):
                # 章内没有节标题：整章作为一个节保留
                section_starts.append((c_idx, c_title, c_title))
        section_starts.sort(key=lambda x: x[0])

    if not section_starts:
        return [{
            "chapter_title": book_title or "全书",
            "section_title": book_title or "全书",
            "pages": _pages_summary(lines),
            "lines": lines,
        }]

    # Page markers immediately before a section heading belong to that
    # following section, not to the previous section's trailing lines.
    adjusted: list[tuple[int, str, str | None]] = []
    for idx, title, chapter_title in section_starts:
        prev_boundary = adjusted[-1][0] if adjusted else 0
        start_idx = idx
        j = idx - 1
        moved = False
        while j >= prev_boundary:
            if _PAGE_RE.match(lines[j]):
                start_idx = j
                moved = True
                j -= 1
            elif not lines[j].strip():
                j -= 1
            else:
                break
        if not moved:
            start_idx = idx
        adjusted.append((start_idx, title, chapter_title))

    pages_all = _page_of_lines(lines)
    result: list[dict[str, Any]] = []
    for pos, (start_idx, title, chapter_title) in enumerate(adjusted):
        end_idx = adjusted[pos + 1][0] if pos + 1 < len(adjusted) else len(lines)
        # chapter-level heading may sit at start_idx when no section headings;
        # keep lines as-is so section md includes its heading.
        chunk = lines[start_idx:end_idx]
        chunk_pages = [p for p in pages_all[start_idx:end_idx] if p is not None]
        pages = [min(chunk_pages), max(chunk_pages)] if chunk_pages else []
        result.append({
            "chapter_title": chapter_title or book_title or "未分章",
            "section_title": title,
            "pages": pages,
            "lines": chunk,
        })
    return result


def _pages_summary(lines: list[str]) -> list[int]:
    pages = [p for p in _page_of_lines(lines) if p is not None]
    if not pages:
        return []
    return [min(pages), max(pages)]


def _find_markdown(book: dict[str, Any], book_dir: Path) -> Path | None:
    source_md_raw = str(book.get("source_md") or "").strip()
    candidates: list[Path] = []
    if source_md_raw:
        candidates.append(resolve_path(source_md_raw))
    candidates.extend([book_dir / "book.md", book_dir / "parsed.md"])
    for path in candidates:
        if path.is_file() and path.stat().st_size > 0:
            return path
    return None


def _load_toc(book_dir: Path) -> dict[str, Any] | None:
    path = book_dir / "toc.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def build_book_structure(
    book: dict[str, Any],
    *,
    parsed_dir: Path,
    write_sections: bool = True,
) -> dict[str, Any]:
    book_id = str(book.get("book_id") or book.get("book_prefix") or "").strip()
    book_dir = parsed_dir / book_id
    md_path = _find_markdown(book, book_dir)
    if md_path is None:
        return {"book_id": book_id, "status": "missing_markdown"}
    markdown = md_path.read_text(encoding="utf-8", errors="replace")
    lines = markdown.splitlines()

    toc = _load_toc(book_dir)
    pieces = _split_by_toc(lines, toc) if toc else None
    method = "toc"
    if not pieces:
        pieces = _split_by_headings(lines, str(book.get("title") or book_id))
        method = "headings"
    if not pieces:
        return {"book_id": book_id, "status": "no_sections"}

    sections_dir = book_dir / "sections"
    if write_sections and sections_dir.exists():
        # remove stale markdown only (keep images etc.)
        for old in sections_dir.glob("*.md"):
            try:
                old.unlink()
            except OSError:
                pass
    if write_sections:
        sections_dir.mkdir(parents=True, exist_ok=True)

    chapters: list[dict[str, Any]] = []
    chapter_by_title: dict[str, dict[str, Any]] = {}
    index_sections: list[dict[str, Any]] = []

    for piece in pieces:
        chapter_title = piece["chapter_title"]
        chapter = chapter_by_title.get(chapter_title)
        if chapter is None:
            chapter_no = len(chapters) + 1
            chapter = {
                "chapter_id": f"{book_id}:ch{chapter_no}",
                "title": chapter_title,
                "sections": [],
            }
            chapter_by_title[chapter_title] = chapter
            chapters.append(chapter)
        section_no = len(chapter["sections"]) + 1
        section_id = f"{book_id}:{len(chapters)}.{section_no}"
        title = piece["section_title"]
        md_text = "\n".join(piece["lines"]).rstrip() + "\n"
        images = extract_images(md_text)
        rel_path = f"sections/{len(chapters):02d}-{section_no:02d}-{safe_slug(title)}.md"
        if write_sections:
            (book_dir / rel_path).write_text(md_text, encoding="utf-8")
        section = {
            "section_id": section_id,
            "title": title,
            "pages": piece.get("pages") or [],
            "md_path": rel_path,
            "images": images,
        }
        chapter["sections"].append(section)
        index_sections.append({"section_id": section_id, **section})

    book_entry: dict[str, Any] = {
        "book_id": book_id,
        "title": book.get("title") or book_id,
        "subject": book.get("subject"),
        "stage": book.get("stage"),
        "grade": book.get("grade"),
        "edition": book.get("edition"),
        "publisher": book.get("publisher"),
        "source_md": str(md_path),
        "chapters": chapters,
    }
    if write_sections:
        write_json(book_dir / "sections_index.json", {
            "book_id": book_id,
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "method": method,
            "sections": index_sections,
        })
    return {
        "book_id": book_id,
        "status": "ok",
        "method": method,
        "chapters": len(chapters),
        "sections": len(index_sections),
        "section_entries": book_entry,
    }


def build_structure(
    *,
    books_path: Path,
    parsed_dir: Path,
    out_path: Path,
    only_books: set[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    data = read_yaml(books_path)
    books = [b for b in (data.get("books") or []) if isinstance(b, dict)]
    if only_books:
        books = [
            b for b in books
            if str(b.get("book_id") or "") in only_books
            or str(b.get("book_prefix") or "") in only_books
        ]

    results: list[dict[str, Any]] = []
    book_entries: list[dict[str, Any]] = []
    for book in books:
        row = build_book_structure(book, parsed_dir=parsed_dir, write_sections=not dry_run)
        results.append({k: v for k, v in row.items() if k != "section_entries"})
        if row.get("status") == "ok" and row.get("section_entries"):
            book_entries.append(row["section_entries"])

    structure = {
        "schema_version": 1,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source_books_yaml": str(books_path),
        "books": book_entries,
    }
    if not dry_run:
        # Merge with existing structure for books not selected this run
        if only_books and out_path.is_file():
            try:
                old = json.loads(out_path.read_text(encoding="utf-8"))
                old_books = old.get("books") or []
                kept = [
                    b for b in old_books
                    if isinstance(b, dict) and str(b.get("book_id") or "") not in {e["book_id"] for e in book_entries}
                ]
                structure["books"] = kept + book_entries
            except (OSError, ValueError):
                pass
        write_json(out_path, structure)
    return {
        "processed": len(results),
        "ok": sum(1 for r in results if r.get("status") == "ok"),
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="教材 Markdown 切节并生成 structure.json")
    parser.add_argument("--books", type=Path, default=DEFAULT_BOOKS)
    parser.add_argument("--parsed-dir", type=Path, default=DEFAULT_PARSED_DIR)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--book", action="append", default=[])
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    summary = build_structure(
        books_path=args.books,
        parsed_dir=args.parsed_dir,
        out_path=args.out,
        only_books=set(args.book) if args.book else None,
        dry_run=args.dry_run,
    )
    for row in summary["results"]:
        print(
            f"[textbook-structure] {row.get('book_id')}: {row.get('status')}"
            + (f" method={row.get('method')} chapters={row.get('chapters')} sections={row.get('sections')}"
               if row.get("status") == "ok" else "")
        )
    print(
        "[textbook-structure] SUMMARY "
        + json.dumps({"processed": summary["processed"], "ok": summary["ok"]}, ensure_ascii=False)
    )
    if not args.dry_run:
        print(f"[textbook-structure] wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
