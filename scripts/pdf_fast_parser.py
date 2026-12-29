#!/usr/bin/env python3
"""Fast PyMuPDF textbook parser for cloud batch processing.

Uses plain page text extraction (fast even for large image-heavy PDFs) and
infers chapter/section headings from textbook numbering patterns:
  - 第X章 / 第X单元 ...       -> # chapter
  - 第X节 ...                 -> ## section
  - 1.1 ... / 1.1.2 ...       -> ## / ### (only after first chapter to skip TOC)
  - 课题N / 实验活动N ...      -> ## section (chemistry)
  - primary math unit TOC     -> # chapter (e.g. `1 大数的认识` + page number)

Outputs Markdown with `<!-- page: N -->` anchors + content_list.json.
Scanned PDFs with no text layer are flagged with `needs_ocr=True`; set
`TEXTBOOK_OCR_ENABLED=1` to run RapidOCR fallback on empty pages.
Use MinerU or pymupdf4llm when high-fidelity figures/formulas are needed.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_CHAPTER_RE = re.compile(r"^第[一二三四五六七八九十百零〇0-9０-９]+(?:章|单元)")
_CHAPTER_LINE_RE = re.compile(r"^第\s*([一二三四五六七八九十百零〇0-9０-９]+)\s*(章|单元)")
_CN_SECTION_RE = re.compile(r"^第[一二三四五六七八九十百零〇0-9０-９]+节")
_SECTION_RE = re.compile(r"^[1-9１-９][.．][1-9１-９](?:[.．][1-9１-９])*")
_LAB_SECTION_RE = re.compile(r"^(课题\s*[0-9０-９]+|实验活动\s*[0-9０-９]+)\s*(.*)$")
_BAD_CHARS_RE = re.compile(r"[。！？；：，,;:!?=＝<>＜＞%/％]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_SINGLE_CHAR_TITLES = {"角", "数", "力", "光", "电", "声", "图", "表", "式", "根"}
_TOC_LEADER_RE = re.compile(r"\s*[…·]+\s*\d{1,3}\s*$|\s*\.{2,}\s*\d{1,3}\s*$")
_TRAIL_PAGE_RE = re.compile(r"\s+\d{1,3}\s*$")
_TOC_NUM_A_RE = re.compile(r"^([1-9]|1[0-2])\s+(.+?)\s+(\d{1,3})$")
_TOC_NUM_B_RE = re.compile(r"^([1-9]|1[0-2])\s+(\d{1,3})\s+(.+)$")
_TOC_SEC_PAGE_RE = re.compile(r"^[0-9]+\.[0-9]+.*\s+\d{1,3}$")
_BODY_UNIT_RE = re.compile(r"^(.{2,20}?)\s+([1-9]|1[0-2])$")
_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９．", "0123456789.")


def _clean_line(raw: str) -> str:
    return " ".join(_CTRL_RE.sub("", raw).split())


def _cjk_only(text: str) -> str:
    return re.sub(r"[^一-鿿]", "", text)


def _strip_toc_tail(line: str) -> str:
    return _TOC_LEADER_RE.sub("", line).strip()


def _clean_toc_title(line: str) -> str:
    text = _strip_toc_tail(line)
    return _TRAIL_PAGE_RE.sub("", text).strip()


def _page_text(
    page: Any,
    ocr_engine: Any | None = None,
    *,
    ocr_dpi: int = 110,
    ocr_use_cls: bool = True,
) -> str:
    try:
        raw = page.get_text("text", sort=True) or ""
    except Exception:  # noqa: BLE001
        try:
            raw = page.get_text("text") or ""
        except Exception:  # noqa: BLE001
            raw = ""
    raw = _CTRL_RE.sub("", raw)
    if ocr_engine is not None and len("".join(raw.split())) < 5:
        try:
            pix = page.get_pixmap(dpi=ocr_dpi)
            try:
                result = ocr_engine(pix.tobytes("png"), use_cls=ocr_use_cls)
            except TypeError:
                result = ocr_engine(pix.tobytes("png"))
            txts = getattr(result, "txts", None) or []
            raw = "\n".join(str(t) for t in txts if t)
        except Exception:  # noqa: BLE001
            pass
    return raw


def _toc_like_page(lines: list[str]) -> bool:
    if not lines:
        return False
    joined = "".join(lines).replace(" ", "")
    if "目录" in joined:
        return True
    leaders = sum(1 for line in lines if _TOC_LEADER_RE.search(line))
    num_hits = 0
    for line in lines:
        norm = _strip_toc_tail(line).translate(_FULLWIDTH_DIGITS)
        if _TOC_NUM_A_RE.match(norm) or _TOC_NUM_B_RE.match(norm) or _TOC_SEC_PAGE_RE.match(norm):
            num_hits += 1
    return leaders >= 2 or num_hits >= 2


def _find_toc_pages(pages_lines: list[list[str]]) -> set[int]:
    limit = min(len(pages_lines), 16)
    start = None
    for pi in range(limit):
        if "目录" in "".join(pages_lines[pi]).replace(" ", ""):
            start = pi
            break
    if start is None:
        return set()
    pages = {start}
    pi = start + 1
    while pi < len(pages_lines) and pi < start + 6 and _toc_like_page(pages_lines[pi]):
        pages.add(pi)
        pi += 1
    return pages


def _collect_toc_maps(
    pages_lines: list[list[str]], toc_pages: set[int]
) -> tuple[dict[str, str], dict[str, str], dict[str, str], dict[str, str]]:
    """Scan TOC pages for unit/chapter/lab titles and primary-math unit titles."""
    chapter_titles: dict[str, str] = {}
    unit_titles: dict[str, str] = {}
    lab_titles: dict[str, str] = {}
    math_units: dict[str, str] = {}
    cur_unit = ""
    for pi in sorted(toc_pages):
        for line in pages_lines[pi]:
            clean = _strip_toc_tail(line)
            if not clean or "目录" in clean:
                continue
            cm = _CHAPTER_LINE_RE.match(clean)
            if cm:
                key = f"第{cm.group(1)}{cm.group(2)}"
                rest = clean[cm.end():].strip()
                if cm.group(2) == "单元":
                    title = _clean_toc_title(rest)
                    full = f"{key} {title}".strip() if title else key
                    if len(title) >= 2 and key not in unit_titles:
                        unit_titles[key] = full
                    cur_unit = key
                else:
                    title = _clean_toc_title(rest)
                    full = f"{key} {title}".strip() if title else key
                    if len(title) >= 2:
                        map_key = f"{cur_unit}:{key}" if cur_unit else key
                        chapter_titles.setdefault(map_key, full)
                        chapter_titles.setdefault(key, full)
                continue
            lm = _LAB_SECTION_RE.match(clean)
            if lm:
                lab_key = "".join(lm.group(1).split())
                rest = lm.group(2).strip()
                map_key = f"{cur_unit}:{lab_key}"
                if rest and _CJK_RE.search(rest) and map_key not in lab_titles:
                    lab_titles[map_key] = _clean_toc_title(clean)
                continue
            norm = clean.translate(_FULLWIDTH_DIGITS)
            m = _TOC_NUM_A_RE.match(norm) or _TOC_NUM_B_RE.match(norm)
            if m:
                unit = m.group(1)
                title = m.group(2) if _TOC_NUM_A_RE.match(norm) else m.group(3)
                title = title.strip()
                if title and _CJK_RE.search(title) and unit not in math_units:
                    math_units[unit] = title
    return chapter_titles, unit_titles, lab_titles, math_units


def convert_with_pymupdf_fast(source_pdf: Path, out_dir: Path) -> dict[str, Any]:
    import fitz  # type: ignore

    out_dir.mkdir(parents=True, exist_ok=True)
    ocr_enabled = os.environ.get("TEXTBOOK_OCR_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}
    ocr_dpi = int(os.environ.get("TEXTBOOK_OCR_DPI", "110") or "110")
    ocr_max_pages = int(os.environ.get("TEXTBOOK_OCR_MAX_PAGES", "0") or "0")
    ocr_use_cls = os.environ.get("TEXTBOOK_OCR_USE_CLS", "1").strip().lower() not in {"0", "false", "no", "off"}
    ocr_threads = int(os.environ.get("TEXTBOOK_OCR_THREADS", "0") or "0")
    ocr_progress = os.environ.get("TEXTBOOK_OCR_PROGRESS", "").strip().lower() in {"1", "true", "yes", "on"}
    doc = fitz.open(str(source_pdf))
    started_at = time.time()
    try:
        page_count = doc.page_count
        ocr_engine: Any | None = None
        if ocr_enabled:
            try:
                from rapidocr import RapidOCR  # type: ignore

                params: dict[str, Any] = {}
                if ocr_threads > 0:
                    params["EngineConfig.onnxruntime.intra_op_num_threads"] = ocr_threads
                    params["EngineConfig.onnxruntime.inter_op_num_threads"] = 1
                if params:
                    try:
                        ocr_engine = RapidOCR(params=params)
                    except TypeError:
                        ocr_engine = RapidOCR()
                else:
                    ocr_engine = RapidOCR()
            except Exception:  # noqa: BLE001
                ocr_engine = None
        pages_lines: list[list[str]] = []
        total_chars = 0
        ocr_pages = 0
        for pi in range(page_count):
            page = doc[pi]
            base_text = ""
            try:
                base_text = "".join((page.get_text("text") or "").split())
            except Exception:  # noqa: BLE001
                base_text = ""
            use_ocr = ocr_engine
            if use_ocr is not None and ocr_max_pages and ocr_pages >= ocr_max_pages:
                use_ocr = None
            raw_text = _page_text(page, use_ocr, ocr_dpi=ocr_dpi, ocr_use_cls=ocr_use_cls)
            page_lines = [clean for clean in (_clean_line(x) for x in raw_text.splitlines()) if clean]
            if use_ocr is not None and len(base_text) < 5 and page_lines:
                ocr_pages += 1
            pages_lines.append(page_lines)
            total_chars += sum(len(x) for x in page_lines)
            if ocr_progress and (pi + 1) % 20 == 0:
                print(
                    f"[ocr] {source_pdf.name} {pi + 1}/{page_count} "
                    f"elapsed={round(time.time() - started_at, 1)}s",
                    flush=True,
                )

        toc_pages = _find_toc_pages(pages_lines)
        chapter_titles, unit_titles, lab_titles, math_units = _collect_toc_maps(pages_lines, toc_pages)
        math_title_to_unit = {title: unit for unit, title in math_units.items()}
        has_zhang_chapters = False
        for pi, lines in enumerate(pages_lines):
            if pi in toc_pages:
                continue
            for line in lines:
                cm = _CHAPTER_LINE_RE.match(line)
                if cm and cm.group(2) == "章":
                    has_zhang_chapters = True
                    break
            if has_zhang_chapters:
                break

        started_chapter = False
        current_chapter_key = ""
        current_unit_key = ""
        seen_chapters: set[str] = set()
        seen_math_units: set[str] = set()
        seen_sections: set[str] = set()
        seen_lab_sections: set[str] = set()
        parts: list[str] = []
        content_list: list[dict[str, Any]] = []
        for pi, page_lines in enumerate(pages_lines):
            out_lines: list[str] = [f"<!-- page: {pi + 1} -->"]
            line_count = len(page_lines)
            if pi in toc_pages:
                parts.append("\n".join(out_lines) + "\n")
                content_list.append({"page": pi + 1, "lines": 0})
                continue
            for line_idx, clean in enumerate(page_lines):
                compact = "".join(clean.split())

                # 1) 第X章 / 第X单元
                cm = _CHAPTER_LINE_RE.match(clean)
                if cm and len(compact) <= 40:
                    key = f"第{cm.group(1)}{cm.group(2)}"
                    is_unit = cm.group(2) == "单元"
                    if is_unit:
                        current_unit_key = key
                        if has_zhang_chapters:
                            continue
                    dedupe_key = f"{current_unit_key}:{key}" if (not is_unit and current_unit_key) else key
                    if dedupe_key not in seen_chapters:
                        seen_chapters.add(dedupe_key)
                        started_chapter = True
                        current_chapter_key = dedupe_key
                        rest = _clean_toc_title(clean[cm.end():])
                        if is_unit:
                            title = unit_titles.get(key) or (f"{key} {rest}".strip() if rest else key)
                        else:
                            title = (
                                chapter_titles.get(dedupe_key)
                                or chapter_titles.get(key)
                                or (f"{key} {rest}".strip() if rest else key)
                            )
                        out_lines.append(f"# {title}")
                    continue

                # 2) primary math unit heading `1 大数的认识` / `大数的认识 1`
                if math_units:
                    unit = ""
                    title = ""
                    bm = _BODY_UNIT_RE.match(clean)
                    lead = re.match(r"^([1-9]|1[0-2])\s+(.+)$", clean)
                    if bm and bm.group(1).strip() in math_title_to_unit:
                        title = bm.group(1).strip()
                        unit = math_title_to_unit[title]
                    elif clean in math_title_to_unit:
                        title = clean
                        unit = math_title_to_unit[title]
                    elif lead and math_units.get(lead.group(1)) == lead.group(2).strip():
                        unit = lead.group(1)
                        title = lead.group(2).strip()
                    else:
                        for cand_unit, cand_title in math_units.items():
                            if clean == cand_title + cand_unit:
                                unit = cand_unit
                                title = cand_title
                                break
                            if line_idx < 3 and unit == "":
                                cj = _cjk_only(clean)
                                if len(cj) >= 3 and cj == _cjk_only(cand_title):
                                    unit = cand_unit
                                    title = cand_title
                                    break
                    if unit and title and unit not in seen_math_units:
                        seen_math_units.add(unit)
                        started_chapter = True
                        current_chapter_key = f"U{unit}"
                        out_lines.append(f"# {unit} {title}")
                        continue

                # 3) chemistry 课题N / 实验活动N
                lm = _LAB_SECTION_RE.match(clean)
                if started_chapter and lm and len(compact) <= 40:
                    lab_key = "".join(lm.group(1).split())
                    rest = lm.group(2).strip()
                    if rest and _CJK_RE.search(rest) and not _BAD_CHARS_RE.search(rest):
                        dedupe_key = f"{current_chapter_key}:{lab_key}"
                        if dedupe_key not in seen_lab_sections:
                            seen_lab_sections.add(dedupe_key)
                            title = lab_titles.get(f"{current_chapter_key}:{lab_key}") or _clean_toc_title(clean)
                            out_lines.append(f"## {title}")
                        continue

                # 4) 第X节 Chinese section headings
                sm = _CN_SECTION_RE.match(compact)
                if started_chapter and sm and len(compact) <= 40:
                    key = sm.group(0)
                    dedupe_key = f"{current_chapter_key}:{key}"
                    rest = compact[sm.end():]
                    if rest and _CJK_RE.match(rest[0]) and not _BAD_CHARS_RE.search(compact) and dedupe_key not in seen_sections:
                        seen_sections.add(dedupe_key)
                        out_lines.append(f"## {_clean_toc_title(clean)}")
                        continue

                # 5) numeric x.y sections
                m = _SECTION_RE.match(compact)
                if started_chapter and m and len(compact) <= 32:
                    rest = compact[m.end():]
                    dedupe_key = f"{current_chapter_key}:{rest}"
                    if (
                        (len(rest) >= 2 or rest in _SINGLE_CHAR_TITLES)
                        and _CJK_RE.match(rest[0])
                        and not _BAD_CHARS_RE.search(compact)
                        and not re.search(r"[0-9０-９]", rest)
                        and dedupe_key not in seen_sections
                    ):
                        segs = len(re.findall(r"[0-9０-９]+", m.group(0)))
                        if segs <= 3:
                            seen_sections.add(dedupe_key)
                            level = 2 if segs <= 2 else 3
                            out_lines.append(f"{'#' * level} {clean}")
                            continue
                out_lines.append(clean)
            parts.append("\n".join(out_lines) + "\n")
            content_list.append({"page": pi + 1, "lines": line_count})

        markdown = "\n".join(parts)
        target_md = out_dir / "book.md"
        target_md.write_text(markdown, encoding="utf-8")
        (out_dir / "content_list.json").write_text(
            json.dumps(content_list, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        avg_chars = total_chars / max(1, page_count)
        needs_ocr = total_chars < max(100, page_count * 20)
        return {
            "output_md": str(target_md),
            "markdown_bytes": target_md.stat().st_size,
            "images_copied": 0,
            "content_lists": ["content_list.json"],
            "engine": "pymupdf_fast",
            "page_count": page_count,
            "text_chars": total_chars,
            "avg_chars_per_page": round(avg_chars, 1),
            "needs_ocr": needs_ocr,
            "ocr_enabled": ocr_enabled,
            "ocr_pages": ocr_pages,
        }
    finally:
        doc.close()


__all__ = ["convert_with_pymupdf_fast"]
