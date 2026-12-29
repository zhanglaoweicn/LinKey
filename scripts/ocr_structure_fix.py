#!/usr/bin/env python3
"""Post-process RapidOCR textbook markdown so chapter/section structure is usable.

OCR-only books expose two issues that plain text-layer books do not:
- the contents/outline pages are not preceded by the literal word "目录", so
  the parser treats them as body headings (wrong chapter order/pages);
- some headings are split across two OCR lines (e.g. ``课题1`` + ``金属材料``)
  or use two-digit section numbers (``16.1``) missed by the old regex.

This module fixes the already OCR'd ``book.md`` in place and rebuilds the
sections/tar/manifest for the book. It never re-runs OCR.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

RUN_DIR = ROOT / "data" / "textbooks" / "ocr-run"

_PAGE_RE = re.compile(r"^<!-- page: (\d+) -->$")
_CHAPTER_RE = re.compile(r"^第\s*([一二三四五六七八九十百零〇0-9０-９]+)\s*(章|单元)\s*(.*)$")
_SECTION_NUM_RE = re.compile(
    r"^([1-9１-９][0-9０-９]?)[.．]([1-9１-９][0-9０-９]?)(?:[.．]([0-9０-９]+))?\s*(.*)$"
)
_CN_SECTION_RE = re.compile(r"^第\s*[一二三四五六七八九十百零〇0-9０-９]+\s*节\s*(.*)$")
_LAB_LINE_RE = re.compile(r"^(课题\s*[0-9０-９]+|实验活动\s*[0-9０-９]+)\s*(.*)$")
_SPLIT_LAB_RE = re.compile(r"^(课题|实验活动)\s*[:：]?\s*([0-9０-９]+)\s*$")
_SPLIT_SEC_RE = re.compile(r"^第\s*[一二三四五六七八九十百零〇0-9０-９]+\s*节\s*$")
_SPLIT_NUM_RE = re.compile(r"^([1-9１-９][0-9０-９]?[.．][1-9１-９][0-9０-９]?(?:[.．][0-9０-９]+)?)\s*$")
_DOTS_RE = re.compile(r"\s*[…\.。·\-—]+\s*$")
_BAD_TITLE_RE = re.compile(r"[。！？；：，,;:!?=＝<>＜＞%/％]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_SINGLE_CHAR_TITLES = {"角", "数", "力", "光", "电", "声", "图", "表", "式", "根"}
_UNIT_NOISE_TITLES = {"个月", "年", "月", "日", "天", "小时", "分钟", "页", "厘米", "米", "克", "千克"}
_PAGE_NUM_RE = re.compile(r"^\d{1,3}$")

_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_RAW_BLOCK_RE = re.compile(
    r"<BLOCK>\s*[a-zA-Z_]+(?:\s*<LEVEL[0-9]+>)?\s*\[\s*\d+\s*,\s*\d+\s*,\s*\d+\s*,\s*\d+\s*\]\s*(?:<FORK>)?"
)



def _cn_to_int(text: str) -> int | None:
    raw = str(text or "").strip().translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    if raw.isdigit():
        return int(raw)
    if not raw:
        return None
    if "十" in raw:
        left, _, right = raw.partition("十")
        tens = _CN_DIGITS.get(left, 1) if left else 1
        ones = _CN_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    if len(raw) == 1:
        return _CN_DIGITS.get(raw)
    return None


def _clean_title(value: str) -> str:
    text = str(value or "").strip()
    # OCR chapter opener/TOC lines often append dots and a printed page number.
    for _ in range(3):
        text = re.sub(r"(?<=[一-鿿）)])[\s…\.。·\-—]*\d{1,3}$", "", text).strip()
        text = _DOTS_RE.sub("", text).strip()
    return re.sub(r"\s+", " ", text)


def _is_short_title(line: str, max_len: int = 24) -> bool:
    text = str(line or "").strip()
    if not text or len(text) > max_len:
        return False
    if _BAD_TITLE_RE.search(text):
        return False
    if not _CJK_RE.search(text):
        return False
    return True


def _section_heading_line(line: str) -> tuple[int, str] | None:
    text = str(line or "").strip()
    if not text or text.startswith("#"):
        return None
    if re.match(r"^(图|表|习题|例题|复习题|练习)\s*", text):
        return None
    m = _SECTION_NUM_RE.match(text)
    if m:
        title = m.group(4).strip()
        if not title:
            return None
        try:
            if int(m.group(2).translate(str.maketrans("０１２３４５６７８９", "0123456789"))) > 15:
                return None
        except ValueError:
            pass
        if len(text) > 60 or (_BAD_TITLE_RE.search(title) and "$" not in title):
            return None
        if len(_CJK_RE.findall(title)) < 2 and title not in _SINGLE_CHAR_TITLES:
            return None
        if not (_CJK_RE.match(title[0]) or title[0] in _SINGLE_CHAR_TITLES):
            return None
        if title in _UNIT_NOISE_TITLES:
            return None
        if re.search(r"[0-9０-９]", title) or re.search(r"(亿年|万年|千年|百万年)", text):
            return None
        # reject figure/table/example numbering with hyphen or punctuation
        if re.search(r"[0-9]-[0-9]", text):
            return None
        level = 3 if m.group(3) else 2
        return level, text
    m2 = _CN_SECTION_RE.match(text)
    if m2:
        rest = m2.group(1).strip()
        if rest and len(text) <= 36 and not _BAD_TITLE_RE.search(rest):
            return 2, text
    return None


def _parse_toc_title(line: str) -> str:
    text = str(line or "").strip()
    text = re.sub(r"^#+\s*", "", text).strip()
    text = _clean_title(text)
    text = re.sub(r"\s+\d{1,3}$", "", text).strip()
    return text


def fix_markdown(markdown: str, *, book_title: str = "") -> tuple[str, dict[str, Any]]:
    """Return fixed markdown and a small diagnostic summary."""
    raw_pages: list[tuple[int | None, list[str]]] = []
    current_page: int | None = None
    current_lines: list[str] = []
    expanded_lines: list[str] = []
    for raw_line in markdown.splitlines():
        if "<BLOCK>" in raw_line:
            # Qianfan occasionally emits inline tags like <BLOCK>title<LEVEL2>[...].
            cleaned = _RAW_BLOCK_RE.sub("\n", raw_line)
            expanded_lines.extend(cleaned.splitlines())
        else:
            expanded_lines.append(raw_line)
    for line in expanded_lines:
        pm = _PAGE_RE.match(line.strip())
        if pm:
            if current_lines or current_page is not None:
                raw_pages.append((current_page, current_lines))
            current_page = int(pm.group(1))
            current_lines = []
        else:
            current_lines.append(line)
    if current_lines or current_page is not None:
        raw_pages.append((current_page, current_lines))

    suffix_zhang: dict[str, str] = {}
    suffix_unit: dict[str, str] = {}
    chapter_by_suffix: dict[str, str] = {}
    chapter_by_num: dict[int, str] = {}
    chapter_by_num_zhang: dict[int, str] = {}
    unit_by_num: dict[int, str] = {}
    toc_pages: set[int] = set()

    # 1) Detect outline/TOC pages near the front of the book and harvest chapter titles.
    for idx, (page_no, lines) in enumerate(raw_pages):
        if page_no is None or page_no > 28:
            continue
        nonempty = [l.strip() for l in lines if l.strip()]
        if not nonempty:
            continue
        # Already converted by the old parser or still raw.
        chapter_lines = [
            l for l in nonempty
            if l.startswith("# ") or _CHAPTER_RE.match(re.sub(r"^#+\s*", "", l))
        ]
        section_lines = [
            l for l in nonempty
            if l.startswith("## ")
            or _SECTION_NUM_RE.match(l)
            or _LAB_LINE_RE.match(l)
            or _CN_SECTION_RE.match(l)
        ]
        numeric_lines = [l for l in nonempty if _PAGE_NUM_RE.match(l)]
        # TOC lines can carry their page number inline ("20.1 数据的集中趋势 111").
        inline_toc_lines = [
            l for l in nonempty
            if not l.startswith("#")
            and len(l) <= 70
            and _CJK_RE.search(l)
            and re.search(r"[^\d]\s*\d{1,3}$", l)
        ]
        prose_lines = [
            l for l in nonempty
            if not l.startswith("#")
            and not _PAGE_NUM_RE.match(l)
            and len(re.sub(r"\s+", "", l)) > 18
            and l not in inline_toc_lines
        ]
        is_outline = (
            (len(chapter_lines) >= 2 and len(prose_lines) <= 2)
            or (
                len(numeric_lines) >= 3
                and (len(section_lines) >= 2 or len(chapter_lines) >= 1)
                and len(prose_lines) <= 2
            )
            or (
                len(chapter_lines) == 1
                and len(section_lines) >= 3
                and len(prose_lines) <= 1
                and len(numeric_lines) >= 1
            )
            or (
                len(inline_toc_lines) >= 3
                and len(prose_lines) <= 2
                and (len(chapter_lines) >= 1 or len(section_lines) >= 2)
            )
        )
        if not is_outline:
            continue
        toc_pages.add(page_no)
        for raw in nonempty:
            text = re.sub(r"^#+\s*", "", raw).strip()
            text = _clean_title(text)
            text = re.sub(r"\s+\d{1,3}$", "", text).strip()
            cm = _CHAPTER_RE.match(text)
            if cm:
                full = _clean_title(f"{cm.group(1)}" and text)
                num = _cn_to_int(cm.group(1))
                label = f"第{cm.group(1)}{cm.group(2)}"
                if cm.group(3):
                    full = f"{label} {cm.group(3).strip()}"
                else:
                    full = label
                is_unit = cm.group(2) == "单元"
                if num is not None:
                    if is_unit:
                        unit_by_num[num] = full
                    else:
                        chapter_by_num_zhang[num] = full
                tail = (cm.group(3) or "").strip()
                if tail:
                    if is_unit:
                        suffix_unit[_norm_for_match(tail)] = full
                    else:
                        suffix_zhang[_norm_for_match(tail)] = full

    # Biology books have both units and chapters; use chapters as structure.
    # Chemistry uses units as its top-level chapters (no 章 headings).
    has_zhang = bool(chapter_by_num_zhang)
    chapter_by_num = chapter_by_num_zhang if has_zhang else unit_by_num
    chapter_by_suffix = suffix_zhang if has_zhang else suffix_unit

    # 2) Build output page by page.
    changed_pages = 0
    merged_headings = 0
    dropped_toc_sections = 0
    out_lines: list[str] = []
    current_chapter_num: int | None = None
    current_chapter_title = ""
    seen_chapter_nums: set[int] = set()

    def emit_page_marker(page_no: int | None) -> None:
        if page_no is not None:
            out_lines.append(f"<!-- page: {page_no} -->")

    for page_no, lines in raw_pages:
        if page_no is not None and page_no in toc_pages:
            # Keep only the page anchor so section page ranges stay correct.
            emit_page_marker(page_no)
            out_lines.append("")
            changed_pages += 1
            continue
        nonempty = [l.strip() for l in lines if l.strip()]
        chapter_idx = [
            i for i, l in enumerate(lines)
            if l.strip().startswith("# ") or _CHAPTER_RE.match(re.sub(r"^#+\s*", "", l.strip()))
        ]
        section_idx = [
            i for i, l in enumerate(lines)
            if l.strip().startswith("## ") or _LAB_LINE_RE.match(l.strip())
        ]
        prose_count = sum(
            1 for l in nonempty
            if not l.startswith("#")
            and not _PAGE_NUM_RE.match(l)
            and len(re.sub(r"\s+", "", l)) > 18
        )
        is_unit_opener = (
            len(chapter_idx) == 1
            and len(section_idx) >= 2
            and prose_count <= 1
        )
        if is_unit_opener:
            dropped_toc_sections += len(section_idx)
            changed_pages += 1
            out_lines.append(f"<!-- page: {page_no} -->" if page_no is not None else "")
            for i, line in enumerate(lines):
                if i in chapter_idx:
                    raw_title = re.sub(r"^#+\s*", "", line.strip())
                    cm = _CHAPTER_RE.match(_clean_title(raw_title))
                    if cm:
                        num = _cn_to_int(cm.group(1))
                        label = f"第{cm.group(1)}{cm.group(2)}"
                        rest = (cm.group(3) or "").strip()
                        current_chapter_title = chapter_by_num.get(
                            num, f"{label} {rest}".rstrip()
                        ) if num is not None else f"{label} {rest}".rstrip()
                        if num is not None:
                            current_chapter_num = num
                            seen_chapter_nums.add(num)
                        out_lines.append(f"# {current_chapter_title}")
                    else:
                        out_lines.append(f"# {_clean_title(raw_title)}")
            out_lines.append("")
            continue

        # Page-level work list (may merge split heading pairs).
        processed: list[str] = []
        i = 0
        while i < len(lines):
            raw = lines[i].strip()
            # Merge split lab/section headings such as "课题1" + "金属材料".
            if raw and not raw.startswith("#"):
                nm = _SPLIT_NUM_RE.match(raw)
                if nm and i + 1 < len(lines):
                    nxt = lines[i + 1].strip()
                    norm_num = nm.group(1).translate(str.maketrans("０１２３４５６７８９", "0123456789"))
                    num_parts = [p for p in re.split(r"[.．]", norm_num) if p]
                    section_ok = len(num_parts) >= 2 and int(num_parts[1]) <= 15
                    title_ok = len(_CJK_RE.findall(nxt)) >= 2 or nxt in _SINGLE_CHAR_TITLES
                    if section_ok and title_ok and _is_short_title(nxt, 20):
                        merged = f"{raw} {nxt}"
                        segs = len(num_parts)
                        processed.append(f"{'#' * (3 if segs >= 3 else 2)} {merged}")
                        merged_headings += 1
                        i += 2
                        continue
                sm = _SPLIT_LAB_RE.match(raw)
                if sm and i + 1 < len(lines):
                    nxt = lines[i + 1].strip()
                    if _is_short_title(nxt, 18):
                        processed.append(f"## {raw} {nxt}")
                        merged_headings += 1
                        i += 2
                        continue
                if _SPLIT_SEC_RE.match(raw) and i + 1 < len(lines):
                    nxt = lines[i + 1].strip()
                    if _is_short_title(nxt, 18):
                        processed.append(f"## {raw} {nxt}")
                        merged_headings += 1
                        i += 2
                        continue
            # Clean old headings generated from outline/unit lines.
            hm = re.match(r"^(#+)\s+(.*)$", raw)
            if hm:
                level = hm.group(1)
                title = _clean_title(hm.group(2))
                if level in ("##", "###") and re.match(r"^\d+[.．]\d+", title):
                    probe = _section_heading_line(title)
                    if probe is None:
                        i += 1
                        continue
                if level == "#":
                    cm = _CHAPTER_RE.match(title)
                    if cm and has_zhang and cm.group(2) == "单元":
                        i += 1
                        continue
                    if cm:
                        num = _cn_to_int(cm.group(1))
                        if num is not None and num in seen_chapter_nums:
                            i += 1
                            continue
                        if num is not None:
                            current_chapter_num = num
                            seen_chapter_nums.add(num)
                            title = chapter_by_num.get(num, title)
                        else:
                            label = f"第{cm.group(1)}{cm.group(2)}"
                            rest = (cm.group(3) or "").strip()
                            title = f"{label} {rest}".rstrip()
                    current_chapter_title = title
                elif level == "##" and current_chapter_title and _norm_for_match(title) == _norm_for_match(current_chapter_title):
                    i += 1
                    continue
                processed.append(f"{level} {title}" if title else raw)
                i += 1
                continue
            # Promote raw chapter headings (OCR often drops the markdown prefix).
            if raw and not raw.startswith("#"):
                cm_raw = _CHAPTER_RE.match(_clean_title(raw))
                if cm_raw and len(re.sub(r"\s+", "", raw)) <= 40 and not _BAD_TITLE_RE.search(raw):
                    if has_zhang and cm_raw.group(2) == "单元":
                        i += 1
                        continue
                    num = _cn_to_int(cm_raw.group(1))
                    if num is not None and num in seen_chapter_nums:
                        i += 1
                        continue
                    label = f"第{cm_raw.group(1)}{cm_raw.group(2)}"
                    rest = _clean_title(cm_raw.group(3) or "")
                    title = f"{label} {rest}".rstrip()
                    if num is not None:
                        current_chapter_num = num
                        seen_chapter_nums.add(num)
                        title = chapter_by_num.get(num, title)
                    current_chapter_title = title
                    processed.append(f"# {title}")
                    i += 1
                    continue
            # Promote section headings missed by old parser (two-digit chapters etc).
            sec = _section_heading_line(raw)
            if sec:
                level, title = sec
                processed.append(f"{'#' * level} {title}")
                i += 1
                continue
            processed.append(raw)
            i += 1

        # Remove chapter title line duplicated as plain text when injecting headings below.
        first_text_idx = next((i for i, l in enumerate(processed) if l.strip()), None)
        first_text = processed[first_text_idx].strip() if first_text_idx is not None else ""
        has_chapter_heading = any(l.strip().startswith("# ") for l in processed)
        inject_title = ""
        if not has_chapter_heading and first_text and _is_short_title(first_text, 18):
            key = _norm_for_match(first_text)
            if key in chapter_by_suffix:
                inject_title = chapter_by_suffix[key]
                processed.pop(first_text_idx)
                cn = _CHAPTER_RE.match(inject_title)
                if cn:
                    parsed_num = _cn_to_int(cn.group(1))
                    if parsed_num is not None:
                        current_chapter_num = parsed_num
                        seen_chapter_nums.add(parsed_num)
        # If still no chapter heading but the page starts a numbered section,
        # use the TOC chapter map only when the chapter actually changes.
        if not has_chapter_heading and not inject_title:
            for line in processed:
                heading_match = re.match(r"^#{2,3}\s+(.*)$", line.strip())
                if not heading_match:
                    continue
                sm = _SECTION_NUM_RE.match(heading_match.group(1))
                if sm:
                    num = _cn_to_int(sm.group(1))
                    if num in chapter_by_num and num != current_chapter_num:
                        inject_title = chapter_by_num[num]
                        current_chapter_num = num
                        seen_chapter_nums.add(num)
                    break
        if inject_title:
            emit_page_marker(page_no)
            out_lines.append(f"# {inject_title}")
            current_chapter_title = inject_title
            changed_pages += 1
        else:
            emit_page_marker(page_no)

        for line in processed:
            text = line.strip()
            cm_out = re.match(r"^#\s+(.*)$", text)
            if cm_out:
                cmn = _CHAPTER_RE.match(cm_out.group(1).strip())
                if cmn:
                    out_num = _cn_to_int(cmn.group(1))
                    if out_num is not None:
                        if out_num in seen_chapter_nums and out_num != current_chapter_num:
                            continue
                        if out_num != current_chapter_num:
                            current_chapter_num = out_num
                            seen_chapter_nums.add(out_num)
                            current_chapter_title = cm_out.group(1).strip()
            sm = re.match(r"^#{2,3}\s+(.*)$", text)
            if sm:
                num_m = _SECTION_NUM_RE.match(sm.group(1))
                if num_m:
                    num = _cn_to_int(num_m.group(1))
                    if (
                        num is not None
                        and num in chapter_by_num
                        and current_chapter_num != num
                    ):
                        out_lines.append(f"# {chapter_by_num[num]}")
                        current_chapter_num = num
                        seen_chapter_nums.add(num)
                        current_chapter_title = chapter_by_num[num]
                        changed_pages += 1
            out_lines.append(line)

    fixed = "\n".join(out_lines).strip() + "\n"
    # Collapse excessive blank lines that OCR/outline stripping may create.
    fixed = re.sub(r"\n{3,}", "\n\n", fixed)
    return fixed, {
        "toc_pages": sorted(toc_pages),
        "changed_pages": changed_pages,
        "merged_headings": merged_headings,
        "dropped_unit_sections": dropped_toc_sections,
        "chapter_map": {str(k): v for k, v in sorted(chapter_by_num.items())},
    }


def _norm_for_match(text: str) -> str:
    return re.sub(r"[\s\u3000]+", "", str(text or "")).lower()


def rebuild_book(work_dir: Path) -> dict[str, Any]:
    """Apply fix to work_dir/parsed/<book_id>/book.md and rebuild structure/tar/manifest."""
    from cloud_textbook_pipeline import make_tar_gz, write_json  # noqa: PLC0415
    import build_textbook_structure  # noqa: PLC0415

    manifest_path = work_dir / "book_manifest.json"
    row = json.loads(manifest_path.read_text(encoding="utf-8"))
    book_id = str(row["book_id"])
    parsed_root = work_dir / "parsed"
    book_dir = parsed_root / book_id
    md_path = book_dir / "book.md"
    original = md_path.read_text(encoding="utf-8")
    fixed, stats = fix_markdown(original, book_title=str(row.get("title") or ""))
    md_path.write_text(fixed, encoding="utf-8")
    book = {
        "book_id": book_id,
        "book_prefix": row.get("book_prefix") or book_id,
        "title": row.get("title") or book_id,
        "subject": row.get("subject") or "",
        "stage": row.get("stage") or "",
        "grade": row.get("grade") or "",
        "edition": row.get("edition") or "",
        "publisher": row.get("publisher") or "",
        "source_md": str(md_path),
    }
    struct_result = build_textbook_structure.build_book_structure(
        book, parsed_dir=parsed_root, write_sections=True
    )
    if struct_result.get("status") != "ok" or not struct_result.get("section_entries"):
        raise RuntimeError(f"structure failed for {book_id}: {struct_result.get('status')}")
    entry = struct_result["section_entries"]
    write_json(work_dir / "book_structure.json", entry)
    tar_path = work_dir / "parsed.tar.gz"
    make_tar_gz(book_dir, tar_path)
    old_parsed = int(row.get("parsed_bytes") or 0)
    row.update(
        {
            "chapters": struct_result.get("chapters"),
            "sections": struct_result.get("sections"),
            "markdown_bytes": md_path.stat().st_size,
            "parsed_bytes": tar_path.stat().st_size,
            "needs_ocr": False,
            "status": "parsed",
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
    )
    write_json(manifest_path, row)
    result_path = work_dir / "result.json"
    result = json.loads(result_path.read_text(encoding="utf-8")) if result_path.is_file() else {}
    result.update(
        {
            "book_id": book_id,
            "status": "parsed",
            "chapters": row["chapters"],
            "sections": row["sections"],
            "needs_ocr": False,
            "markdown_bytes": row["markdown_bytes"],
            "parsed_bytes": row["parsed_bytes"],
            "structure_fix": stats,
        }
    )
    write_json(result_path, result)
    return {
        "book_id": book_id,
        "chapters": row["chapters"],
        "sections": row["sections"],
        "markdown_bytes": row["markdown_bytes"],
        "fixed_toc_pages": stats["toc_pages"],
        "merged_headings": stats["merged_headings"],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Fix OCR textbook heading structure")
    ap.add_argument("--books", default="", help="comma-separated book ids; default all with result.json")
    args = ap.parse_args(argv)
    wanted = {x.strip() for x in args.books.split(",") if x.strip()}
    targets = [
        p.parent
        for p in sorted(RUN_DIR.glob("*/result.json"))
        if not wanted or p.parent.name in wanted
    ]
    failed = 0
    for work in targets:
        # Skip the stale smoke result if its full OCR has not run yet.
        try:
            res = rebuild_book(work)
            print(json.dumps(res, ensure_ascii=False))
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAILED {work.name}: {type(exc).__name__}: {exc}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
