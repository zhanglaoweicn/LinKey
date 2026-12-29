#!/usr/bin/env python3
"""教材 PDF → 结构化 Markdown 准备（Step 0）。

读取 ``knowledge/textbook/books.yaml`` 登记表：
- 对每个有 ``source_pdf`` 的书调用 MinerU 解析（``<mineru> -p <pdf> -o <raw_dir>``）；
- 在 MinerU 输出里找到最佳 Markdown，复制为 ``data/textbooks/<book_id>/book.md``，
  同时保留图片目录与 content_list/middle JSON（用于页码/bbox 溯源）；
- 若已有 ``source_md`` 或目标 Markdown 已存在且未要求覆盖，则跳过。

不修改 books.yaml（避免破坏注释/格式）；解析结果与路径写入每本书的
``manifest.json``，供 ``build_textbook_structure.py`` 使用。

用法：
  python scripts/prepare_textbooks.py --book pep_math_7a_2024 --dry-run
  python scripts/prepare_textbooks.py --book pep_math_7a_2024
  python scripts/prepare_textbooks.py --filter-prefix math_7a_rjb --limit 1
  python scripts/prepare_textbooks.py --books knowledge/textbook/books.yaml
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BOOKS = ROOT / "knowledge" / "textbook" / "books.yaml"
DEFAULT_PARSED_DIR = ROOT / "data" / "textbooks"

_IGNORE_MD_STEMS = ("_content_list", "_model", "sections_index")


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
    if path.is_absolute():
        return path
    return (base / path).resolve()


def book_output_dir(book: dict[str, Any], parsed_dir: Path) -> Path:
    book_id = str(book.get("book_id") or book.get("book_prefix") or "").strip()
    return parsed_dir / book_id


def convert_with_pymupdf4llm(source_pdf: Path, out_dir: Path) -> dict[str, Any]:
    """无 MinerU 时的本地轻量转换：PyMuPDF4LLM -> Markdown + 图片 + 页码锚点。"""
    import pymupdf4llm  # type: ignore

    out_dir.mkdir(parents=True, exist_ok=True)
    images_dir = out_dir / "images"
    if images_dir.exists():
        shutil.rmtree(images_dir, ignore_errors=True)
    images_dir.mkdir(parents=True, exist_ok=True)
    chunks = pymupdf4llm.to_markdown(
        str(source_pdf),
        page_chunks=True,
        write_images=True,
        image_path=str(images_dir),
        image_format="png",
        dpi=120,
    )
    if not isinstance(chunks, list):
        raise RuntimeError("pymupdf4llm returned no page chunks")
    parts: list[str] = []
    content_list: list[dict[str, Any]] = []
    images_abs = str(images_dir).replace("\\", "/")
    for idx, chunk in enumerate(chunks):
        text = str((chunk or {}).get("text") or "") if isinstance(chunk, dict) else str(chunk)
        text = text.replace("\\", "/").replace(images_abs + "/", "images/")
        # some pymupdf versions emit file name only under image_path; normalize
        text = text.replace(str(images_dir.name) + "/", "images/")
        page_no = idx + 1
        parts.append(f"<!-- page: {page_no} -->\n{text.rstrip()}\n")
        content_list.append({"page": page_no, "chars": len(text)})
    markdown = "\n".join(parts)
    target_md = out_dir / "book.md"
    target_md.write_text(markdown, encoding="utf-8")
    (out_dir / "content_list.json").write_text(
        json.dumps(content_list, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    images_count = sum(1 for p in images_dir.rglob("*") if p.is_file())
    return {
        "output_md": str(target_md),
        "markdown_bytes": target_md.stat().st_size,
        "images_copied": images_count,
        "content_lists": ["content_list.json"],
        "engine": "pymupdf4llm",
    }



def convert_with_pymupdf_fast(source_pdf: Path, out_dir: Path) -> dict[str, Any]:
    """纯 PyMuPDF 快速解析：按页抽文本 + 字号/正则识别章节标题 + 页码锚点。

    面向云端批量解析 K12 教材（比 pymupdf4llm 快一个数量级）；不写图片。
    """
    import fitz  # type: ignore

    out_dir.mkdir(parents=True, exist_ok=True)
    doc = fitz.open(str(source_pdf))
    try:
        page_count = doc.page_count
        # Pass 1: collect lines and font sizes, estimate body font size by char count
        pages_lines: list[list[tuple[str, float]]] = []
        size_weight: dict[float, int] = {}
        for pi in range(page_count):
            page = doc[pi]
            try:
                data = page.get_text("dict")
            except Exception:
                data = {}
            rows: list[tuple[str, float]] = []
            for block in data.get("blocks") or []:
                if block.get("type") != 0:
                    continue
                for line in block.get("lines") or []:
                    spans = line.get("spans") or []
                    text = "".join(str(sp.get("text") or "") for sp in spans)
                    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text).strip()
                    if not text:
                        continue
                    max_size = max((float(sp.get("size") or 0) for sp in spans), default=0.0)
                    rows.append((text, max_size))
                    key = round(max_size, 1)
                    size_weight[key] = size_weight.get(key, 0) + len(text)
            pages_lines.append(rows)
        body_size = 0.0
        if size_weight:
            # weighted median-ish: most chars are body text
            body_size = max(size_weight.items(), key=lambda kv: kv[1])[0]
        body_size = body_size or 12.0

        re_chapter = re.compile(r"^第[一二三四五六七八九十百零〇0-9０-９]+章")
        re_section = re.compile(r"^[0-9０-９]+[.．][0-9０-９]+(?:[.．][0-9０-９]+)*")
        parts: list[str] = []
        for pi, rows in enumerate(pages_lines):
            page_no = pi + 1
            out_lines: list[str] = [f"<!-- page: {page_no} -->"]
            for text, size in rows:
                clean = " ".join(text.split())
                compact = "".join(clean.split())
                if not compact:
                    continue
                # skip tiny page numbers / footers
                if size < max(5.0, body_size * 0.45) and len(compact) <= 4:
                    continue
                if re_chapter.match(compact) and len(compact) <= 30:
                    out_lines.append(f"# {clean}")
                    continue
                m = re_section.match(compact)
                if m and len(compact) <= 42 and not re.search(r"[。！？；，,;]$", compact):
                    # count numeric segments to decide level
                    seg = m.group(0)
                    seg_count = len(re.findall(r"[0-9０-９]+", seg))
                    if size >= body_size * 2.0 and len(compact) > 0 and seg_count >= 2:
                        # likely subsection heading (e.g. 1.2.1) when size is close to section title
                        pass
                    level = 2 if seg_count <= 2 else 3
                    if size >= body_size * 1.25 or seg_count <= 2:
                        out_lines.append(f"{'#' * level} {clean}")
                        continue
                out_lines.append(clean)
            parts.append("\n".join(out_lines) + "\n")

        markdown = "\n".join(parts)
        target_md = out_dir / "book.md"
        target_md.write_text(markdown, encoding="utf-8")
        content_list = [{"page": i + 1, "lines": len(rows)} for i, rows in enumerate(pages_lines)]
        (out_dir / "content_list.json").write_text(
            json.dumps(content_list, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return {
            "output_md": str(target_md),
            "markdown_bytes": target_md.stat().st_size,
            "images_copied": 0,
            "content_lists": ["content_list.json"],
            "engine": "pymupdf_fast",
        }
    finally:
        doc.close()


def _engine_available(mineru_command: str) -> bool:
    try:
        first = shlex.split(mineru_command)[0]
    except Exception:  # noqa: BLE001
        first = mineru_command
    return shutil.which(first) is not None


def discover_markdown_output(raw_dir: Path) -> Path | None:
    """在 MinerU 输出目录里选择最合适的 Markdown。

    规则参考论文 prepare_textbooks：排除 content_list/model/sections_index；
    优先与目录同名或路径含 hybrid，其次更浅、更大。
    """
    if not raw_dir.is_dir():
        return None
    candidates = [
        path
        for path in raw_dir.rglob("*.md")
        if path.is_file()
        and not any(token in path.stem.lower() for token in _IGNORE_MD_STEMS)
    ]
    if not candidates:
        return None

    def rank(path: Path) -> tuple:
        rel = path.relative_to(raw_dir)
        lower = rel.as_posix().lower()
        return (
            0 if "hybrid" in lower else 1,
            len(rel.parts),
            -path.stat().st_size,
            lower,
        )

    candidates.sort(key=rank)
    return candidates[0]


def _copy_sidecars(raw_dir: Path, out_dir: Path) -> dict[str, Any]:
    """复制 MinerU 的图片/位置 JSON 等附属产物。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    copied_images = 0
    for name in ("images", "img", "figures"):
        src = raw_dir / name
        if src.is_dir():
            dst = out_dir / name
            if dst.exists():
                shutil.rmtree(dst, ignore_errors=True)
            shutil.copytree(src, dst)
            copied_images += sum(1 for p in dst.rglob("*") if p.is_file())
    content_lists: list[str] = []
    for path in sorted(raw_dir.rglob("*.json")):
        lower = path.name.lower()
        if "content_list" in lower or lower in {"middle.json", "layout.json", "model.json"}:
            dst = out_dir / "mineru" / path.relative_to(raw_dir)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dst)
            content_lists.append(dst.relative_to(out_dir).as_posix())
    return {"images_copied": copied_images, "content_lists": content_lists}


def prepare_book(
    book: dict[str, Any],
    *,
    parsed_dir: Path,
    mineru_command: str = "mineru",
    extra_args: list[str] | None = None,
    overwrite: bool = True,
    dry_run: bool = False,
    engine: str = "auto",
) -> dict[str, Any]:
    book_id = str(book.get("book_id") or book.get("book_prefix") or "").strip()
    if not book_id:
        return {"book_id": "", "status": "invalid_book_entry", "error": "missing book_id"}
    out_dir = book_output_dir(book, parsed_dir)
    manifest_path = out_dir / "manifest.json"

    source_pdf_raw = str(book.get("source_pdf") or "").strip()
    source_md_raw = str(book.get("source_md") or "").strip()
    source_pdf = resolve_path(source_pdf_raw) if source_pdf_raw else Path("")
    source_md = resolve_path(source_md_raw) if source_md_raw else Path("")
    default_md = out_dir / "book.md"

    result: dict[str, Any] = {
        "book_id": book_id,
        "book_prefix": book.get("book_prefix"),
        "title": book.get("title"),
        "subject": book.get("subject"),
        "stage": book.get("stage"),
        "grade": book.get("grade"),
        "source_pdf": str(source_pdf) if source_pdf_raw else "",
        "output_dir": str(out_dir),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "images_copied": 0,
        "content_lists": [],
    }

    # 已有显式 Markdown 时直接采用（不调用 MinerU）。
    if source_md_raw and source_md.is_file() and source_md.stat().st_size > 0:
        result.update(
            status="ready_source_md",
            output_md=str(source_md),
            markdown_bytes=source_md.stat().st_size,
        )
        if not dry_run:
            write_json(manifest_path, result)
        return result

    existing_md = source_md if source_md_raw else default_md
    if existing_md.is_file() and existing_md.stat().st_size > 0 and not overwrite:
        result.update(
            status="skipped_existing",
            output_md=str(existing_md),
            markdown_bytes=existing_md.stat().st_size,
        )
        if not dry_run:
            write_json(manifest_path, result)
        return result

    if not source_pdf_raw or not source_pdf.is_file():
        result.update(status="missing_source_pdf", error=f"source_pdf not found: {source_pdf}")
        if not dry_run:
            write_json(manifest_path, result)
        return result

    if dry_run:
        chosen = engine
        if engine == "auto":
            chosen = "mineru" if _engine_available(mineru_command) else "pymupdf4llm"
        result.update(status="would_convert", output_md=str(existing_md), engine=chosen)
        return result

    use_pymupdf = engine in {"pymupdf4llm", "pymupdf_fast"} or (
        engine == "auto" and not _engine_available(mineru_command)
    )
    if use_pymupdf:
        out_dir.mkdir(parents=True, exist_ok=True)
        target_md = existing_md if source_md_raw else default_md
        # convert into out_dir; target is out_dir/book.md by default
        try:
            if engine == "pymupdf_fast":
                from pdf_fast_parser import convert_with_pymupdf_fast as _fast

                converted = _fast(source_pdf, out_dir)
            else:
                converted = convert_with_pymupdf4llm(source_pdf, out_dir)
        except Exception as exc:  # noqa: BLE001
            result.update(status="pymupdf_failed", error=f"{type(exc).__name__}: {exc}")
            write_json(manifest_path, result)
            return result
        if target_md != Path(converted["output_md"]):
            target_md.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(converted["output_md"], target_md)
        result.update(
            status="ok",
            output_md=str(target_md),
            raw_dir=str(out_dir),
            engine=converted.get("engine", engine),
            markdown_bytes=target_md.stat().st_size,
            images_copied=converted.get("images_copied", 0),
            content_lists=converted.get("content_lists", []),
            page_count=converted.get("page_count"),
            text_chars=converted.get("text_chars"),
            avg_chars_per_page=converted.get("avg_chars_per_page"),
            needs_ocr=bool(converted.get("needs_ocr")),
        )
        write_json(manifest_path, result)
        return result

    raw_dir = out_dir / "mineru_output"
    if raw_dir.exists() and overwrite:
        shutil.rmtree(raw_dir, ignore_errors=True)
    raw_dir.mkdir(parents=True, exist_ok=True)

    cmd = [*shlex.split(mineru_command), "-p", str(source_pdf), "-o", str(raw_dir)]
    if extra_args:
        cmd.extend(extra_args)
    stdout_path = out_dir / "prepare_stdout.txt"
    stderr_path = out_dir / "prepare_stderr.txt"
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60 * 60 * 4,
            check=False,
        )
        stdout_path.write_text(proc.stdout or "", encoding="utf-8")
        stderr_path.write_text(proc.stderr or "", encoding="utf-8")
    except FileNotFoundError as exc:
        result.update(status="mineru_not_found", error=str(exc))
        write_json(manifest_path, result)
        return result
    except subprocess.TimeoutExpired as exc:
        result.update(status="mineru_timeout", error=str(exc))
        write_json(manifest_path, result)
        return result
    if proc.returncode != 0:
        result.update(
            status="mineru_failed",
            error=f"exit code {proc.returncode}: {(proc.stderr or '')[-500:]}",
        )
        write_json(manifest_path, result)
        return result

    md_path = discover_markdown_output(raw_dir)
    if md_path is None:
        result.update(status="markdown_not_found", error=f"no markdown under {raw_dir}")
        write_json(manifest_path, result)
        return result

    out_dir.mkdir(parents=True, exist_ok=True)
    target_md = existing_md if source_md_raw else default_md
    target_md.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(md_path, target_md)
    sidecars = _copy_sidecars(raw_dir, out_dir)
    result.update(
        status="ok",
        output_md=str(target_md),
        raw_markdown=str(md_path),
        raw_dir=str(raw_dir),
        engine="mineru",
        markdown_bytes=target_md.stat().st_size,
        images_copied=sidecars["images_copied"],
        content_lists=sidecars["content_lists"],
    )
    write_json(manifest_path, result)
    return result


def select_books(
    books: list[dict[str, Any]],
    *,
    only_books: set[str],
    prefixes: set[str],
    limit: int | None,
) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    for book in books:
        if not isinstance(book, dict):
            continue
        book_id = str(book.get("book_id") or "")
        prefix = str(book.get("book_prefix") or "")
        if only_books and book_id not in only_books and prefix not in only_books:
            continue
        if prefixes and prefix not in prefixes and book_id not in prefixes:
            continue
        selected.append(book)
        if limit is not None and len(selected) >= limit:
            break
    return selected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="教材 PDF → 结构化 Markdown 准备（MinerU）")
    parser.add_argument("--books", type=Path, default=DEFAULT_BOOKS)
    parser.add_argument("--parsed-dir", type=Path, default=DEFAULT_PARSED_DIR)
    parser.add_argument("--book", action="append", default=[], help="指定 book_id/book_prefix，可重复")
    parser.add_argument("--filter-prefix", action="append", default=[], help="按 book_prefix 过滤")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--mineru-command", default="mineru")
    parser.add_argument("--engine", default="auto", choices=["auto", "mineru", "pymupdf4llm", "pymupdf_fast"],
                        help="PDF 解析引擎：auto=有 mineru 用它，否则回退 pymupdf4llm")
    parser.add_argument("--mineru-arg", action="append", default=[], help="追加给 MinerU 的参数")
    parser.add_argument("--no-overwrite", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--failure-report", type=Path, default=None)
    args = parser.parse_args(argv)

    data = read_yaml(args.books)
    books = data.get("books") or []
    if not isinstance(books, list):
        print("[textbook] books.yaml 缺少 books 列表", file=sys.stderr)
        return 2
    selected = select_books(
        books,
        only_books=set(args.book),
        prefixes=set(args.filter_prefix),
        limit=args.limit,
    )
    if not selected:
        print("[textbook] 没有匹配的教材条目", file=sys.stderr)
        return 2

    failures: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for book in selected:
        row = prepare_book(
            book,
            parsed_dir=args.parsed_dir,
            mineru_command=args.mineru_command,
            extra_args=list(args.mineru_arg or []),
            overwrite=not args.no_overwrite,
            dry_run=args.dry_run,
            engine=args.engine,
        )
        status = str(row.get("status") or "unknown")
        counts[status] = counts.get(status, 0) + 1
        print(
            f"[textbook] {row.get('book_id')}: {status}"
            + (f" -> {row.get('output_md')}" if row.get("output_md") else "")
            + (f" ({row.get('error')})" if row.get("error") else "")
        )
        if status not in {"ok", "ready_source_md", "skipped_existing", "would_convert"}:
            failures.append(row)

    if args.failure_report and failures:
        write_json(args.failure_report, failures)
    summary = {
        "processed": len(selected),
        "ok": sum(1 for row in selected if True) - len(failures),
        "failed": len(failures),
        "status_counts": counts,
    }
    print("[textbook] SUMMARY " + json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
