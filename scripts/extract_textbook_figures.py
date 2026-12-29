#!/usr/bin/env python3
"""教材多模态视觉证据试点：从 PDF 抽取 Figure 候选（含页码/bbox/上下文/角色）。

对应 K12-KGraph v4 的 Figure 层，但不直接写产线图谱：
- 读取 ``knowledge/textbook/books.yaml`` 的 source_pdf 或显式 ``--pdf``；
- 读取 ``knowledge/textbook/structure.json`` 将页码映射到 book/section；
- 用 PyMuPDF 提取页面内嵌图像，过滤过小/细长装饰条，保留图片像素、页面 bbox、
  邻近图注原文和启发式视觉角色（六类，与论文角色体系对齐）；
- 输出候选 ``figures.jsonl`` + 图片资产目录 + summary；后续经人工/模型审核后再
  进入 ``extra_nodes.json`` / 视觉边。

用法：
  python scripts/extract_textbook_figures.py --book pep_math_7a_2024
  python scripts/extract_textbook_figures.py --book pep_math_7a_2024 --limit-pages 20 --dry-run
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BOOKS = ROOT / "knowledge" / "textbook" / "books.yaml"
DEFAULT_STRUCTURE = ROOT / "knowledge" / "textbook" / "structure.json"
DEFAULT_OUT_DIR = ROOT / "knowledge" / "kgraph" / "candidates" / "visual"
DEFAULT_IMAGE_ROOT = ROOT / "data" / "textbooks" / "figures"

ROLE_LABELS = (
    "explaining_concept",
    "real_life_context",
    "demonstrating_experiment",
    "assisting_problem_solving",
    "summarizing_consolidating",
    "presenting_data",
)
_CAPTION_RE = re.compile(r"(图\s*[0-9０-９][0-9０-９.．\-—]*|表\s*[0-9０-９][0-9０-９.．\-—]*|Figure\s*\d+|Fig\.\s*\d+)", re.IGNORECASE)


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


def read_yaml(path: Path) -> dict[str, Any]:
    try:
        import yaml  # type: ignore
    except Exception as exc:  # pragma: no cover
        raise SystemExit(f"PyYAML 不可用：{exc}")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def clean_text(text: Any) -> str:
    return " ".join(str(text or "").replace("\u3000", " ").split())


def classify_role(text: str) -> str:
    """用图注/邻近文本做可解释的启发式角色标注（后续可由模型复核）。"""
    value = clean_text(text)
    if any(token in value for token in ("实验", "探究", "观察", "测量", "操作")):
        return "demonstrating_experiment"
    if any(token in value for token in ("例题", "练习", "习题", "解答", "解题", "计算")):
        return "assisting_problem_solving"
    if any(token in value for token in ("总结", "归纳", "梳理", "小结", "知识结构")):
        return "summarizing_consolidating"
    if any(token in value for token in ("数据", "统计", "表格", "图象", "图像", "变化趋势", "统计图")):
        return "presenting_data"
    if any(token in value for token in ("生活", "实际", "情境", "场景", "应用")):
        return "real_life_context"
    return "explaining_concept"


def image_quality_ok(
    width: int,
    height: int,
    *,
    min_width: int = 100,
    min_height: int = 60,
    min_area: int = 8000,
    max_aspect: float = 6.0,
) -> bool:
    if width <= 0 or height <= 0:
        return False
    if width < min_width or height < min_height:
        return False
    if width * height < min_area:
        return False
    ratio = max(width / height, height / width)
    return ratio <= max_aspect


def _section_for_page(structure: dict[str, Any], book_id: str, page: int) -> dict[str, Any]:
    for book in structure.get("books") or []:
        if not isinstance(book, dict) or str(book.get("book_id") or "") != book_id:
            continue
        for chapter in book.get("chapters") or []:
            for section in chapter.get("sections") or []:
                pages = section.get("pages") or []
                if len(pages) >= 2:
                    try:
                        start, end = int(pages[0]), int(pages[1])
                    except (TypeError, ValueError):
                        continue
                    if start <= page <= end:
                        return {
                            "chapter_title": chapter.get("title") or "",
                            "section_id": section.get("section_id") or "",
                            "section_title": section.get("title") or "",
                        }
        return {}
    return {}


def nearby_caption(page: Any, rect: Any, full_text: str = "") -> tuple[str, str]:
    """返回 (图注, 邻近文本)。

    图注必须包含 ``图/表/Figure`` 编号；若没有，只把邻近文字放入 nearby_text，
    不把普通正文误当成 caption（提高 Figure 候选的精度）。
    """
    try:
        blocks = page.get_text("blocks") or []
    except Exception:
        blocks = []
    caption_candidates: list[tuple[float, str]] = []
    nearby_candidates: list[tuple[float, str]] = []
    for block in blocks:
        try:
            x0, y0, x1, y1, text = block[0], block[1], block[2], block[3], str(block[4] or "")
        except Exception:
            continue
        text = clean_text(text)
        if not text:
            continue
        # 同栏/水平重叠，位于图下方 0–60pt 或上方 0–35pt
        overlap = min(rect.x1, x1) - max(rect.x0, x0)
        if overlap <= 0:
            continue
        if rect.y1 - 2 <= y0 <= rect.y1 + 55:
            distance = max(0.0, y0 - rect.y1)
        elif rect.y0 - 35 <= y1 <= rect.y0 + 2:
            distance = max(0.0, rect.y0 - y1) + 15
        else:
            continue
        nearby_candidates.append((distance, text))
        match = _CAPTION_RE.search(text)
        if match:
            start = max(0, match.start() - 8)
            caption_candidates.append((distance, text[start:start + 140]))
    nearby = sorted(nearby_candidates, key=lambda item: item[0])[0][1] if nearby_candidates else ""
    if caption_candidates:
        return sorted(caption_candidates, key=lambda item: item[0])[0][1][:140], nearby[:160]
    if full_text:
        match = _CAPTION_RE.search(full_text)
        if match:
            start = max(0, match.start() - 8)
            return clean_text(full_text[start:start + 140]), nearby[:160]
    return "", nearby[:160]


def extract_figures(
    *,
    pdf_path: Path,
    book: dict[str, Any],
    structure: dict[str, Any],
    out_dir: Path,
    image_root: Path,
    min_width: int = 100,
    min_height: int = 60,
    min_area: int = 8000,
    max_aspect: float = 6.0,
    limit_pages: int = 0,
    include_front_matter: bool = False,
    dedupe_captioned: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    try:
        import pymupdf as fitz  # type: ignore
    except Exception:  # pragma: no cover
        import fitz  # type: ignore
    book_id = str(book.get("book_id") or "")
    subject = str(book.get("subject") or "")
    grade = str(book.get("grade") or "")
    stage = str(book.get("stage") or "")
    title = str(book.get("title") or "")
    doc = fitz.open(str(pdf_path))
    rows: list[dict[str, Any]] = []
    seen_xrefs: dict[int, dict[str, Any]] = {}
    skipped = {"too_small": 0, "aspect": 0, "duplicate_xref": 0, "extract_failed": 0, "outside_section": 0}
    page_count = doc.page_count
    try:
        for page_index in range(page_count):
            if limit_pages and page_index >= limit_pages:
                break
            page = doc[page_index]
            page_no = page_index + 1
            page_text = ""
            try:
                page_text = page.get_text() or ""
            except Exception:
                pass
            section_info = _section_for_page(structure, book_id, page_no)
            if not include_front_matter and not section_info:
                # 封面、目录、前言等不在任何教材 section 内，先不计入知识视觉证据。
                try:
                    skipped["outside_section"] += len(page.get_images(full=True) or [])
                except Exception:
                    pass
                continue
            images = []
            try:
                images = page.get_images(full=True) or []
            except Exception:
                images = []
            for image in images:
                xref = int(image[0])
                width = int(image[2] or 0)
                height = int(image[3] or 0)
                if not image_quality_ok(
                    width, height,
                    min_width=min_width, min_height=min_height,
                    min_area=min_area, max_aspect=max_aspect,
                ):
                    if width * height < min_area or width < min_width or height < min_height:
                        skipped["too_small"] += 1
                    else:
                        skipped["aspect"] += 1
                    continue
                if xref in seen_xrefs:
                    existing = seen_xrefs[xref]
                    existing.setdefault("pages", []).append(page_no)
                    skipped["duplicate_xref"] += 1
                    continue
                try:
                    rects = page.get_image_rects(xref) or []
                except Exception:
                    rects = []
                if not rects:
                    skipped["extract_failed"] += 1
                    continue
                rect = max(rects, key=lambda r: float(r.width) * float(r.height))
                caption, nearby_text = nearby_caption(page, rect, page_text)
                role = classify_role(caption or nearby_text or section_info.get("section_title") or "")
                digest = hashlib.sha1(f"{book_id}:{page_no}:{xref}".encode("utf-8")).hexdigest()[:10]
                figure_id = f"fig-{book_id}-{digest}"
                item: dict[str, Any] = {
                    "id": figure_id,
                    "node_type": "figure",
                    "name": (caption.split("：", 1)[0][:60] if caption else f"教材图示（第{page_no}页）"),
                    "subject": subject,
                    "stage": stage,
                    "grade": grade,
                    "chapter": section_info.get("chapter_title") or "",
                    "section_id": section_info.get("section_id") or "",
                    "section_title": section_info.get("section_title") or "",
                    "pages": [page_no],
                    "page": page_no,
                    "bbox": [round(float(rect.x0), 1), round(float(rect.y0), 1), round(float(rect.x1), 1), round(float(rect.y1), 1)],
                    "pixel_size": [width, height],
                    "aspect": round(max(width / height, height / width), 3),
                    "caption": caption,
                    "nearby_text": nearby_text,
                    "textual_evidence": caption or nearby_text,
                    "role": role,
                    "confidence": 0.82 if caption else 0.55,
                    "review": "seed",
                    "source": "textbook_figure_extract",
                    "source_method": "pymupdf_figure_extract",
                    "source_refs": [{
                        "book_id": book_id,
                        "book_title": title,
                        "section_id": section_info.get("section_id") or "",
                        "page": page_no,
                        "bbox": [round(float(rect.x0), 1), round(float(rect.y0), 1), round(float(rect.x1), 1), round(float(rect.y1), 1)],
                    }],
                    "xref": xref,
                    "img_path": "",
                }
                if not dry_run:
                    try:
                        extracted = doc.extract_image(xref) or {}
                        data = extracted.get("image") or b""
                        ext = str(extracted.get("ext") or "png").lower()
                        if ext not in {"png", "jpg", "jpeg", "webp"}:
                            ext = "png"
                        target_dir = image_root / book_id
                        target_dir.mkdir(parents=True, exist_ok=True)
                        target = target_dir / f"{figure_id}.{ext}"
                        target.write_bytes(data)
                        item["img_path"] = str(target.relative_to(ROOT)).replace("\\", "/")
                        item["image_bytes"] = len(data)
                    except Exception:
                        skipped["extract_failed"] += 1
                        continue
                rows.append(item)
                seen_xrefs[xref] = item
    finally:
        doc.close()
    rows.sort(key=lambda item: (item.get("page") or 0, item.get("bbox") or [], item.get("id") or ""))
    deduped_fragments = 0
    if dedupe_captioned:
        # PDF 常把一张插图拆成多个 image xref（同一页同一图注）；保留面积最大的作为
        # Figure 候选，其余作为碎片计数，避免同一图重复进入候选。
        groups: dict[tuple[int, str], list[dict[str, Any]]] = {}
        kept: list[dict[str, Any]] = []
        for row in rows:
            caption = str(row.get("caption") or "").strip()
            if not caption:
                kept.append(row)
                continue
            key = (int(row.get("page") or 0), caption)
            groups.setdefault(key, []).append(row)
        for group in groups.values():
            if len(group) == 1:
                kept.append(group[0])
                continue
            group.sort(key=lambda r: (r.get("pixel_size") or [0, 0])[0] * (r.get("pixel_size") or [0, 0])[1], reverse=True)
            primary = group[0]
            primary["fragment_count"] = len(group)
            primary["fragment_ids"] = [str(item.get("id") or "") for item in group[1:6]]
            kept.append(primary)
            deduped_fragments += len(group) - 1
        rows = kept
        rows.sort(key=lambda item: (item.get("page") or 0, item.get("bbox") or [], item.get("id") or ""))
    role_counts: dict[str, int] = {}
    for row in rows:
        role_counts[row["role"]] = role_counts.get(row["role"], 0) + 1
    def _portable(path: Path) -> str:
        try:
            return path.resolve().relative_to(ROOT).as_posix()
        except ValueError:
            return str(path)

    summary = {
        "schema_version": 1,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "book_id": book_id,
        "book_title": title,
        "pdf": _portable(pdf_path),
        "pages_scanned": min(page_count, limit_pages) if limit_pages else page_count,
        "figures": len(rows),
        "with_caption": sum(1 for row in rows if row.get("caption")),
        "with_section": sum(1 for row in rows if row.get("section_id")),
        "deduped_fragments": deduped_fragments,
        "roles": dict(sorted(role_counts.items())),
        "skipped": skipped,
        "thresholds": {
            "min_width": min_width, "min_height": min_height,
            "min_area": min_area, "max_aspect": max_aspect,
        },
        "output_jsonl": _portable(out_dir / f"figures-{book_id}.jsonl"),
        "image_root": _portable(image_root),
    }
    if not dry_run:
        write_jsonl(out_dir / f"figures-{book_id}.jsonl", rows)
        write_json(out_dir / f"summary-{book_id}.json", summary)
    return {"rows": rows, "summary": summary}


def resolve_book(books_path: Path, key: str, structure: dict[str, Any]) -> dict[str, Any]:
    data = read_yaml(books_path)
    for book in data.get("books") or []:
        if not isinstance(book, dict):
            continue
        if str(book.get("book_id") or "") == key or str(book.get("book_prefix") or "") == key:
            merged = dict(book)
            for structure_book in structure.get("books") or []:
                if str(structure_book.get("book_id") or "") == str(book.get("book_id") or ""):
                    merged.setdefault("title", structure_book.get("title") or "")
                    merged["_structure_book"] = structure_book
                    break
            return merged
    raise KeyError(f"book not found in books.yaml: {key}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="教材 Figure/VisualElement 视觉证据试点抽取")
    parser.add_argument("--book", required=True, help="book_id 或 book_prefix")
    parser.add_argument("--books", type=Path, default=DEFAULT_BOOKS)
    parser.add_argument("--structure", type=Path, default=DEFAULT_STRUCTURE)
    parser.add_argument("--pdf", type=Path, default=None)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--image-root", type=Path, default=DEFAULT_IMAGE_ROOT)
    parser.add_argument("--min-width", type=int, default=100)
    parser.add_argument("--min-height", type=int, default=60)
    parser.add_argument("--min-area", type=int, default=8000)
    parser.add_argument("--max-aspect", type=float, default=6.0)
    parser.add_argument("--limit-pages", type=int, default=0)
    parser.add_argument("--include-front-matter", action="store_true")
    parser.add_argument("--no-dedupe-captioned", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    books_path = args.books if args.books.is_absolute() else (ROOT / args.books)
    structure_path = args.structure if args.structure.is_absolute() else (ROOT / args.structure)
    structure = read_json(structure_path, {})
    try:
        book = resolve_book(books_path, args.book, structure)
    except KeyError as exc:
        print(f"[figures] {exc}", file=sys.stderr)
        return 2
    pdf_path = args.pdf or Path(str(book.get("source_pdf") or ""))
    if not pdf_path.is_absolute():
        pdf_path = (ROOT / pdf_path).resolve()
    if not pdf_path.is_file():
        print(f"[figures] PDF not found: {pdf_path}", file=sys.stderr)
        return 2
    out_dir = args.out_dir if args.out_dir.is_absolute() else (ROOT / args.out_dir)
    image_root = args.image_root if args.image_root.is_absolute() else (ROOT / args.image_root)
    result = extract_figures(
        pdf_path=pdf_path,
        book=book,
        structure=structure,
        out_dir=out_dir,
        image_root=image_root,
        min_width=args.min_width,
        min_height=args.min_height,
        min_area=args.min_area,
        max_aspect=args.max_aspect,
        limit_pages=args.limit_pages,
        include_front_matter=args.include_front_matter,
        dedupe_captioned=not args.no_dedupe_captioned,
        dry_run=args.dry_run,
    )
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
