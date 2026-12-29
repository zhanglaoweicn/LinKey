#!/usr/bin/env python3
"""本地 OCR 解析扫描版 K12 教材，并按云端教材产物契约上传。

适用场景：云端容器未安装 RapidOCR 时，用本机 CPU OCR 处理 ``needs_ocr``
教材，生成与 ``cloud_textbook_pipeline.parse_book`` 相同的产物并上传：

  textbook/parsed/<book_id>/parsed.tar.gz
  textbook/structure/<book_id>.json
  textbook/manifests/<book_id>.json
  textbook/structure.json          （合并后全局结构）
  textbook/manifests.json          （合并后全局清单）

用法：
  python scripts/local_ocr_textbooks.py parse --workers 4 --dpi 120
  python scripts/local_ocr_textbooks.py parse --books pep_math_7b,pep_physics_8b
  python scripts/local_ocr_textbooks.py upload
  python scripts/local_ocr_textbooks.py status
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

RUN_DIR = ROOT / "data" / "textbooks" / "ocr-run"
RAW_DIR = ROOT / "data" / "textbooks" / "raw"
CLOUD_MANIFEST_CACHE = ROOT / ".tmp-cloud-textbook-manifests.json"
KEY_FILE = ROOT / ".tmp-cb-apikey-v2.json"


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _load_targets(books_filter: set[str]) -> list[dict[str, Any]]:
    """从云端清单（或本地缓存）读取 needs_ocr 教材元数据。"""
    data = read_json(CLOUD_MANIFEST_CACHE, None)
    if not isinstance(data, dict) or not isinstance(data.get("books"), dict):
        try:
            from cloudbase_storage import CloudBaseDirectStorage

            storage = _make_storage()
            tmp = RUN_DIR / ".manifest-download.json"
            tmp.parent.mkdir(parents=True, exist_ok=True)
            if storage.download("textbook/manifests.json", tmp):
                data = read_json(tmp, {})
                tmp.unlink(missing_ok=True)
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(f"无法读取云端教材清单：{exc}") from exc
    rows = data.get("books") if isinstance(data, dict) else {}
    if not isinstance(rows, dict):
        rows = {}
    targets: list[dict[str, Any]] = []
    for bid, row in rows.items():
        if not isinstance(row, dict):
            continue
        if books_filter and str(bid) not in books_filter:
            continue
        if not books_filter and str(row.get("status") or "") != "needs_ocr":
            continue
        targets.append(row)
    targets.sort(key=lambda r: -int(r.get("page_count") or 0))
    return targets


def _make_storage():
    from cloudbase_storage import CloudBaseDirectStorage

    key_data = read_json(KEY_FILE, {}) or {}
    api_key = str(((key_data.get("data") or {}).get("ApiKey")) or "").strip()
    if not api_key:
        raise RuntimeError(f"missing API key file: {KEY_FILE}")
    env_id = str(
        (((key_data.get("meta") or {}).get("target") or {}).get("envId"))
        or "env-d2g836paydfc54e3f"
    ).strip()
    return CloudBaseDirectStorage(
        env_id=env_id,
        api_key=api_key,
        bucket=os.environ.get("CLOUDBASE_BUCKET", "linktutor-lessons").strip(),
        gateway_url=os.environ.get(
            "CLOUDBASE_GATEWAY_URL", f"https://{env_id}.api.tcloudbasegateway.com"
        ).rstrip("/"),
        region=os.environ.get("TCB_REGION", "ap-shanghai").strip(),
    )


def _render_pdf_page(doc: Any, page_index: int, dpi: int) -> bytes:
    page = doc[page_index]
    pix = page.get_pixmap(dpi=dpi)
    return pix.tobytes("png")


def _parse_with_baidu(
    task: dict[str, Any],
    work: Path,
    parsed_root: Path,
    pdf_path: Path,
    book: dict[str, Any],
    run_dir: Path,
) -> dict[str, Any]:
    """OCR each page with Baidu AIP accurate endpoint; cache per page to avoid rebilling."""
    import fitz  # type: ignore
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
    import ocr_structure_fix  # noqa: PLC0415
    from baidu_ocr_client import (  # noqa: PLC0415
        BaiduAipOcr,
        QianfanOcr,
        lines_from_accurate,
        load_baidu_settings,
        load_qianfan_api_key,
    )

    book_id = str(book["book_id"])
    dpi = int(task.get("dpi") or 150)
    concurrency = max(1, min(4, int(task.get("baidu_concurrency") or 2)))
    settings = load_baidu_settings(task.get("baidu_settings") or None)
    baidu_engine = str(task.get("baidu_engine") or "auto")
    qianfan_key = load_qianfan_api_key(task.get("baidu_settings") or None)
    use_qianfan = baidu_engine == "qianfan" or (baidu_engine == "auto" and bool(qianfan_key))
    if baidu_engine == "accurate":
        use_qianfan = False
    if use_qianfan:
        if not qianfan_key:
            raise RuntimeError("Qianfan API key (bce-v3/...) not found")
        client = QianfanOcr(qianfan_key)
        cache_subdir = f"qianfan-dpi{dpi}"
        ocr_engine_label = "qianfan-unlimited-ocr-2"
    else:
        client = BaiduAipOcr(settings)
        cache_subdir = f"dpi{dpi}"
        ocr_engine_label = "baidu-accurate"
    cache_dir = run_dir / ".baidu-cache" / book_id / cache_subdir
    cache_dir.mkdir(parents=True, exist_ok=True)
    parsed_book_dir = parsed_root / book_id
    parsed_book_dir.mkdir(parents=True, exist_ok=True)
    doc = fitz.open(str(pdf_path))
    started = time.time()
    try:
        page_count = doc.page_count
        page_results: dict[int, dict[str, Any]] = {}
        pending: dict[Any, int] = {}
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            for page_index in range(page_count):
                page_no = page_index + 1
                cache_path = cache_dir / f"p{page_no:04d}.json"
                cached = read_json(cache_path, None)
                if isinstance(cached, dict) and (
                    isinstance(cached.get("words_result"), list)
                    or isinstance(cached.get("blocks"), list)
                ):
                    page_results[page_no] = cached
                    continue
                png = _render_pdf_page(doc, page_index, dpi)
                fut = pool.submit(client.ocr_image, png)
                pending[fut] = page_no
                while len(pending) >= concurrency * 2:
                    done, _ = wait(list(pending), return_when=FIRST_COMPLETED)
                    for f in done:
                        pno = pending.pop(f)
                        data = f.result()
                        write_json(cache_dir / f"p{pno:04d}.json", data)
                        page_results[pno] = data
                if page_no % 20 == 0:
                    print(
                        f"[baidu-ocr] {book_id} rendered {page_no}/{page_count} "
                        f"cached={len(page_results)} elapsed={round(time.time() - started, 1)}s",
                        flush=True,
                    )
            for fut, pno in list(pending.items()):
                data = fut.result()
                write_json(cache_dir / f"p{pno:04d}.json", data)
                page_results[pno] = data
        pages_md: list[str] = []
        content_list: list[dict[str, Any]] = []
        total_chars = 0
        for page_no in range(1, page_count + 1):
            data = page_results[page_no]
            if use_qianfan:
                blocks = data.get("blocks") if isinstance(data.get("blocks"), list) else []
                kept = [
                    b for b in blocks
                    if isinstance(b, dict)
                    and str(b.get("type") or "").lower() not in ("footer", "page_number", "header")
                    and str(b.get("text") or "").strip()
                ]
                text = "\n".join(str(b.get("text") or "").strip() for b in kept)
                line_count = len(kept)
            else:
                lines = lines_from_accurate(data)
                text = "\n".join(str(ln.get("text") or "") for ln in lines if str(ln.get("text") or "").strip())
                line_count = len(lines)
            total_chars += len("".join(text.split()))
            pages_md.append(f"<!-- page: {page_no} -->\n{text}\n")
            content_list.append({"page": page_no, "lines": line_count, "chars": len(text)})
        raw_md = "\n".join(pages_md)
        fixed_md, fix_stats = ocr_structure_fix.fix_markdown(raw_md, book_title=str(book.get("title") or ""))
        target_md = parsed_book_dir / "book.md"
        target_md.write_text(fixed_md, encoding="utf-8")
        write_json(parsed_book_dir / "content_list.json", content_list)
        write_json(parsed_book_dir / "baidu_fix_stats.json", fix_stats)
        print(
            f"[baidu-ocr] {book_id} done pages={page_count} chars={total_chars} "
            f"elapsed={round(time.time() - started, 1)}s toc_fixed={fix_stats.get('toc_pages')}",
            flush=True,
        )
        return {
            "status": "ok",
            "engine": "baidu_ocr",
            "markdown_bytes": target_md.stat().st_size,
            "images_copied": 0,
            "content_lists": ["content_list.json"],
            "page_count": page_count,
            "text_chars": total_chars,
            "needs_ocr": False,
            "ocr_engine": ocr_engine_label,
        }
    finally:
        doc.close()


def parse_one(task: dict[str, Any]) -> dict[str, Any]:
    """Worker: OCR + structure + tar for one book."""
    book_id = str(task["book_id"])
    prefix = str(task.get("book_prefix") or book_id)
    dpi = int(task.get("dpi") or 120)
    engine = str(task.get("engine") or "pymupdf_fast")
    # Must be set before the parser initializes RapidOCR (process-local env).
    if engine not in ("mineru", "baidu"):
        os.environ["TEXTBOOK_OCR_ENABLED"] = "1"
        os.environ["TEXTBOOK_OCR_DPI"] = str(dpi)
        os.environ["TEXTBOOK_OCR_MAX_PAGES"] = str(int(task.get("max_pages") or 0))
        os.environ["TEXTBOOK_OCR_THREADS"] = "1"
        os.environ["TEXTBOOK_OCR_USE_CLS"] = "0"
        os.environ["TEXTBOOK_OCR_PROGRESS"] = "1"

    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import prepare_textbooks  # noqa: PLC0415
    import build_textbook_structure  # noqa: PLC0415
    from cloud_textbook_pipeline import make_tar_gz  # noqa: PLC0415

    pdf_path = RAW_DIR / f"{prefix}.pdf"
    if not pdf_path.is_file():
        raise FileNotFoundError(f"local PDF missing: {pdf_path}")
    run_dir = Path(task.get("run_dir") or RUN_DIR)
    work = run_dir / book_id
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    parsed_root = work / "parsed"
    book = {
        "book_id": book_id,
        "book_prefix": prefix,
        "title": task.get("title") or book_id,
        "subject": task.get("subject") or "",
        "stage": task.get("stage") or "",
        "grade": task.get("grade") or "",
        "edition": task.get("edition") or "",
        "publisher": task.get("publisher") or "",
        "source_pdf": str(pdf_path),
        "source_md": "",
    }
    started = time.time()
    print(f"[ocr-book] start {book_id} ({prefix}) pages={task.get('page_count')}", flush=True)
    if engine == "baidu":
        prepared = _parse_with_baidu(task, work, parsed_root, pdf_path, book, run_dir)
    else:
        mineru_extra = task.get("mineru_args") or []
        if isinstance(mineru_extra, str):
            import shlex

            mineru_extra = shlex.split(mineru_extra)
        prepared = prepare_textbooks.prepare_book(
            book,
            parsed_dir=parsed_root,
            overwrite=True,
            dry_run=False,
            engine=engine,
            mineru_command=str(task.get("mineru_command") or "mineru"),
            extra_args=[str(x) for x in mineru_extra],
        )
    if prepared.get("status") != "ok":
        raise RuntimeError(f"prepare failed for {book_id}: {prepared.get('status')} {prepared.get('error') or ''}")
    struct_result = build_textbook_structure.build_book_structure(
        book, parsed_dir=parsed_root, write_sections=True
    )
    if struct_result.get("status") != "ok" or not struct_result.get("section_entries"):
        raise RuntimeError(f"structure failed for {book_id}: {struct_result.get('status')}")
    entry = struct_result["section_entries"]
    write_json(work / "book_structure.json", entry)
    parsed_book_dir = parsed_root / book_id
    tar_path = work / "parsed.tar.gz"
    make_tar_gz(parsed_book_dir, tar_path)
    needs_ocr = bool(prepared.get("needs_ocr"))
    page_count = prepared.get("page_count")
    text_chars = prepared.get("text_chars")
    if text_chars is None:
        try:
            body_text = (parsed_book_dir / "book.md").read_text(encoding="utf-8", errors="replace")
            body_text = re.sub(r"<!-- page: \d+ -->", "", body_text)
            text_chars = len("".join(body_text.split()))
        except OSError:
            text_chars = None
    if page_count is None:
        try:
            import fitz  # type: ignore

            with fitz.open(str(pdf_path)) as doc:
                page_count = doc.page_count
        except Exception:  # noqa: BLE001
            page_count = None
    if engine in ("mineru", "baidu") and text_chars is not None:
        needs_ocr = False
    row = {
        "book_id": book_id,
        "book_prefix": prefix,
        "title": book["title"],
        "subject": book["subject"],
        "stage": book["stage"],
        "grade": book["grade"],
        "status": "needs_ocr" if needs_ocr else "parsed",
        "engine": "baidu_ocr" if engine == "baidu" else engine,
        "chapters": struct_result.get("chapters"),
        "sections": struct_result.get("sections"),
        "markdown_bytes": prepared.get("markdown_bytes"),
        "images": prepared.get("images_copied"),
        "parsed_bytes": tar_path.stat().st_size,
        "parsed_key": f"textbook/parsed/{book_id}/parsed.tar.gz",
        "structure_key": f"textbook/structure/{book_id}.json",
        "source_key": f"textbook/raw/{prefix}.pdf",
        "text_chars": text_chars,
        "page_count": page_count,
        "needs_ocr": needs_ocr,
        "ocr_engine": (
            "mineru" if engine == "mineru"
            else str(prepared.get("ocr_engine") or "baidu-accurate") if engine == "baidu"
            else "rapidocr-local"
        ),
        **({"ocr_dpi": dpi} if engine != "mineru" else {}),
        "updated_at": _now(),
        "error": "",
    }
    write_json(work / "book_manifest.json", row)
    result = {
        "book_id": book_id,
        "status": row["status"],
        "chapters": row["chapters"],
        "sections": row["sections"],
        "text_chars": row["text_chars"],
        "page_count": row["page_count"],
        "needs_ocr": needs_ocr,
        "markdown_bytes": row["markdown_bytes"],
        "parsed_bytes": row["parsed_bytes"],
        "elapsed_s": round(time.time() - started, 1),
    }
    write_json(work / "result.json", result)
    print(
        f"[ocr-book] done {book_id} status={row['status']} chapters={row['chapters']} "
        f"sections={row['sections']} chars={row['text_chars']} elapsed={result['elapsed_s']}s",
        flush=True,
    )
    return result


def cmd_parse(args: argparse.Namespace) -> int:
    books_filter = {x.strip() for x in str(args.books or "").split(",") if x.strip()}
    targets = _load_targets(books_filter)
    if not targets:
        print("no target books to parse")
        return 1
    if args.resume:
        remaining = []
        for row in targets:
            res = read_json(RUN_DIR / str(row["book_id"]) / "result.json", {}) or {}
            if res.get("status") == "parsed" and not res.get("needs_ocr"):
                print(f"[ocr] skip done {row['book_id']}")
                continue
            remaining.append(row)
        targets = remaining
        if not targets:
            print("all targets already parsed")
            return 0
    tasks = [
        {
            **row,
            "dpi": args.dpi,
            "max_pages": args.max_pages,
            "engine": args.engine,
            "mineru_command": args.mineru_command,
            "mineru_args": list(args.mineru_arg or []),
            "baidu_settings": args.baidu_settings,
            "baidu_concurrency": args.baidu_concurrency,
            "baidu_engine": args.baidu_engine,
            "run_dir": str(RUN_DIR),
        }
        for row in targets
    ]
    workers = max(1, min(int(args.workers or 4), len(tasks)))
    print(f"[ocr] parsing {len(tasks)} book(s) with {workers} worker(s), dpi={args.dpi}")
    failed: list[str] = []
    finished: list[dict[str, Any]] = []
    with ProcessPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(parse_one, task): str(task["book_id"]) for task in tasks}
        for fut in as_completed(futs):
            bid = futs[fut]
            try:
                res = fut.result()
                finished.append(res)
            except Exception as exc:  # noqa: BLE001
                failed.append(bid)
                print(f"[ocr] FAILED {bid}: {type(exc).__name__}: {exc}", flush=True)
    write_json(
        RUN_DIR / "parse-summary.json",
        {
            "finished_at": _now(),
            "ok": finished,
            "failed": failed,
        },
    )
    print(f"[ocr] parsed {len(finished)}/{len(tasks)} failed={failed}")
    return 0 if not failed else 1


def _download_cloud_json(storage: Any, key: str, default: Any) -> Any:
    tmp = RUN_DIR / f".download-{Path(key).name}"
    try:
        if storage.download(key, tmp):
            data = read_json(tmp, default)
            return data if data is not None else default
        return default
    finally:
        tmp.unlink(missing_ok=True)


def cmd_upload(args: argparse.Namespace) -> int:
    books_filter = {x.strip() for x in str(args.books or "").split(",") if x.strip()}
    existing = read_json(CLOUD_MANIFEST_CACHE, {}) or {}
    rows = existing.get("books") if isinstance(existing, dict) else {}
    rows = rows if isinstance(rows, dict) else {}
    targets = [
        bid
        for bid, row in rows.items()
        if isinstance(row, dict)
        and (
            (books_filter and bid in books_filter)
            or (not books_filter and str(row.get("status") or "") == "needs_ocr")
        )
    ]
    # include any locally parsed results even if cache missing
    for res_path in sorted(RUN_DIR.glob("*/result.json")):
        bid = res_path.parent.name
        if books_filter and bid not in books_filter:
            continue
        if bid not in targets:
            targets.append(bid)
    targets = sorted(set(targets))
    if not targets:
        print("no parsed results to upload")
        return 1
    storage = _make_storage()
    global_manifest = _download_cloud_json(
        storage, "textbook/manifests.json", {"schema_version": 1, "books": {}}
    )
    if not isinstance(global_manifest, dict):
        global_manifest = {"schema_version": 1, "books": {}}
    if not isinstance(global_manifest.get("books"), dict):
        global_manifest["books"] = {}
    global_structure = _download_cloud_json(
        storage, "textbook/structure.json", {"schema_version": 1, "books": []}
    )
    if not isinstance(global_structure, dict):
        global_structure = {"schema_version": 1, "books": []}
    books_list = [
        b for b in (global_structure.get("books") or []) if isinstance(b, dict)
    ]
    by_id = {str(b.get("book_id") or ""): b for b in books_list if b.get("book_id")}

    uploaded = 0
    for bid in targets:
        work = RUN_DIR / bid
        row = read_json(work / "book_manifest.json", None)
        entry = read_json(work / "book_structure.json", None)
        tar_path = work / "parsed.tar.gz"
        if not isinstance(row, dict) or not isinstance(entry, dict) or not tar_path.is_file():
            print(f"[upload] skip {bid}: missing local artifacts")
            continue
        # Upload per-book artifacts first (immutable-ish keys), then merge globals.
        storage.upload(
            work / "book_structure.json",
            row["structure_key"],
            content_type="application/json",
            cache_control="no-cache",
        )
        storage.upload(
            work / "book_manifest.json",
            f"textbook/manifests/{bid}.json",
            content_type="application/json",
            cache_control="no-cache",
        )
        storage.upload(
            tar_path,
            row["parsed_key"],
            content_type="application/gzip",
            cache_control="no-cache",
        )
        global_manifest["books"][bid] = row
        by_id[bid] = entry
        uploaded += 1
        print(
            f"[upload] {bid}: status={row.get('status')} "
            f"chapters={row.get('chapters')} sections={row.get('sections')}"
        )

    if not uploaded:
        print("nothing uploaded")
        return 1
    # merge globals deterministically
    merged_books = [by_id[k] for k in sorted(by_id)]
    global_structure = {
        "schema_version": 1,
        "generated_at": _now(),
        "source_books_yaml": "knowledge/textbook/books.yaml",
        "books": merged_books,
    }
    global_manifest = {
        "schema_version": 1,
        "updated_at": _now(),
        "books": {k: global_manifest["books"][k] for k in sorted(global_manifest["books"])},
    }
    global_struct_path = RUN_DIR / "global_structure.json"
    global_manifest_path = RUN_DIR / "global_manifests.json"
    write_json(global_struct_path, global_structure)
    write_json(global_manifest_path, global_manifest)
    storage.upload(
        global_struct_path,
        "textbook/structure.json",
        content_type="application/json",
        cache_control="no-cache",
    )
    storage.upload(
        global_manifest_path,
        "textbook/manifests.json",
        content_type="application/json",
        cache_control="no-cache",
    )
    # Update local repo textbook structure (runtime prefers synced snapshot, which
    # will refresh after the cloud snapshot is released).
    try:
        local_struct = ROOT / "knowledge" / "textbook" / "structure.json"
        write_json(local_struct, global_structure)
    except Exception as exc:  # noqa: BLE001
        print(f"[upload] local structure copy warning: {exc}")
    # Update cached manifest so subsequent status reads see parsed rows.
    try:
        status_counts: dict[str, int] = {}
        for row in global_manifest["books"].values():
            st = str((row or {}).get("status") or "unknown")
            status_counts[st] = status_counts.get(st, 0) + 1
        write_json(
            CLOUD_MANIFEST_CACHE,
            {
                "ok": True,
                "total": len(global_manifest["books"]),
                "status": status_counts,
                "updated_at": global_manifest["updated_at"],
                "books": global_manifest["books"],
            },
        )
    except Exception:  # noqa: BLE001
        pass
    print(
        f"[upload] complete: uploaded={uploaded} total_books={len(global_manifest['books'])} "
        f"global_structure_books={len(merged_books)}"
    )
    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    for res_path in sorted(RUN_DIR.glob("*/result.json")):
        res = read_json(res_path, {}) or {}
        print(
            f"{res.get('book_id')}: status={res.get('status')} "
            f"chapters={res.get('chapters')} sections={res.get('sections')} "
            f"chars={res.get('text_chars')} elapsed={res.get('elapsed_s')}s"
        )
    summary = read_json(RUN_DIR / "parse-summary.json", None)
    if isinstance(summary, dict):
        print("summary:", json.dumps({k: len(v) if isinstance(v, list) else v for k, v in summary.items()}, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="本地 OCR 解析扫描教材并上传云端")
    ap.add_argument("--run-dir", default="", help="override run directory (default data/textbooks/ocr-run)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("parse")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--dpi", type=int, default=120)
    p.add_argument("--engine", choices=["pymupdf_fast", "mineru", "baidu"], default="pymupdf_fast")
    p.add_argument("--mineru-command", default="mineru")
    p.add_argument("--mineru-arg", action="append", default=[])
    p.add_argument("--baidu-settings", default="")
    p.add_argument("--baidu-engine", choices=["auto", "qianfan", "accurate"], default="auto")
    p.add_argument("--baidu-concurrency", type=int, default=2)
    p.add_argument("--books", default="")
    p.add_argument("--max-pages", type=int, default=0)
    p.add_argument("--resume", action="store_true")
    p = sub.add_parser("upload")
    p.add_argument("--books", default="")
    sub.add_parser("status")
    args = ap.parse_args(argv)
    global RUN_DIR
    if getattr(args, "run_dir", ""):
        RUN_DIR = Path(args.run_dir).expanduser().resolve()
    if args.cmd == "parse":
        return cmd_parse(args)
    if args.cmd == "upload":
        return cmd_upload(args)
    return cmd_status(args)


if __name__ == "__main__":
    raise SystemExit(main())
