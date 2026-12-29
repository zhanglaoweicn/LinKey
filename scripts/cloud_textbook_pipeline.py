#!/usr/bin/env python3
"""云端教材处理流水线（worker 后台线程执行 JobQueue 任务）。

任务类型：
- textbook_parse：从对象存储下载 raw PDF → PyMuPDF4LLM/MinerU 解析 → 上传
  parsed.tar.gz（Markdown + sections + images）→ 更新全局 textbook/structure.json
  与 textbook/manifests.json；
- kg_extract：下载 parsed.tar.gz → 调用模型逐节抽取节点/边（evidence/confidence）
  → 上传 raw 抽取结果到 kg/candidates/extracted/<book_id>/。

存储接口（与 CloudStorage 兼容）：
  storage.download(key, dest_path) -> bool
  storage.upload(src_path, key, content_type=..., cache_control=...)

本地测试可用 LocalStorage（见脚本底部）。
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
import tarfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import build_textbook_structure  # noqa: E402
import extract_kg_v2  # noqa: E402
import prepare_textbooks  # noqa: E402

_SAFE_BOOK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _safe_book_id(value: Any, field: str) -> str:
    text = str(value or "").strip()
    if not text or ".." in text or not _SAFE_BOOK_ID_RE.match(text):
        raise ValueError(f"invalid {field}: {value!r}")
    return text


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def make_tar_gz(src_dir: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with tarfile.open(tmp, "w:gz") as tf:
        for path in sorted(src_dir.rglob("*")):
            rel = path.relative_to(src_dir).as_posix()
            if any(part.startswith(".") or part.endswith(".tmp") for part in rel.split("/")):
                continue
            if path.is_file():
                tf.add(path, arcname=rel, recursive=False)
    tmp.replace(dest)


def extract_tar_gz(archive: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            name = member.name.replace("\\", "/").lstrip("./")
            if not name or name.startswith("/") or ".." in name.split("/"):
                continue
            src = tf.extractfile(member)
            if src is None:
                continue
            target = dest_dir / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(src.read())


class LocalStorage:
    """本地目录模拟对象存储（测试用）。"""

    def __init__(self, root: Path):
        self.root = Path(root)

    def download(self, key: str, dest: Path) -> bool:
        src = self.root / str(key).replace("\\", "/")
        if not src.is_file():
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        return True

    def upload(
        self,
        src: Path,
        key: str,
        *,
        content_type: str = "application/octet-stream",
        cache_control: str | None = None,
    ) -> None:
        dest = self.root / str(key).replace("\\", "/")
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".upload")
        shutil.copy2(src, tmp)
        tmp.replace(dest)


class CloudTextbookPipeline:
    def __init__(
        self,
        *,
        storage: Any,
        job_queue: Any,
        cfg: Any,
        knowledge_dir: Path,
        work_dir: Path,
        log: Callable[[str], None] = print,
        llm_client_factory: Callable[..., Any] | None = None,
        on_change: Callable[[], None] | None = None,
    ):
        self.storage = storage
        self.job_queue = job_queue
        self.cfg = cfg
        self.knowledge_dir = Path(knowledge_dir)
        self.work_dir = Path(work_dir)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.log = log
        self.llm_client_factory = llm_client_factory
        self.on_change = on_change
        self._lock = threading.RLock()

    # ---------- storage helpers ----------
    def _download_json(self, key: str, default: Any) -> Any:
        tmp = self.work_dir / f".dl-{uuid.uuid4().hex[:8]}.json"
        try:
            if not self.storage.download(key, tmp):
                return default
            return read_json(tmp, default)
        finally:
            tmp.unlink(missing_ok=True)

    def _upload_json(self, key: str, data: Any) -> None:
        tmp = self.work_dir / f".ul-{uuid.uuid4().hex[:8]}.json"
        try:
            write_json(tmp, data)
            self.storage.upload(tmp, key, content_type="application/json", cache_control="no-cache")
        finally:
            tmp.unlink(missing_ok=True)

    def raw_pdf_key(self, book_prefix: str) -> str:
        return f"textbook/raw/{book_prefix}.pdf"

    def parsed_tar_key(self, book_id: str) -> str:
        return f"textbook/parsed/{book_id}/parsed.tar.gz"

    def per_book_structure_key(self, book_id: str) -> str:
        return f"textbook/structure/{book_id}.json"

    def global_structure_key(self) -> str:
        return "textbook/structure.json"

    def manifests_key(self) -> str:
        return "textbook/manifests.json"

    def per_book_manifest_key(self, book_id: str) -> str:
        return f"textbook/manifests/{book_id}.json"

    def _local_manifests_path(self) -> Path:
        home = Path(getattr(self.cfg, "home", self.work_dir))
        return home / "textbook_manifests.json"

    def _load_manifests(self) -> dict[str, Any]:
        local = self._local_manifests_path()
        data = read_json(local, None)
        if not isinstance(data, dict):
            data = self._download_json(self.manifests_key(), {"schema_version": 1, "books": {}})
        if not isinstance(data, dict):
            data = {"schema_version": 1, "books": {}}
        if not isinstance(data.get("books"), dict):
            data["books"] = {}
        return data

    def _save_manifests(self, data: dict[str, Any], *, upload: bool = True) -> None:
        data["updated_at"] = _now()
        write_json(self._local_manifests_path(), data)
        if upload:
            self._upload_json(self.manifests_key(), data)

    def _upload_many(self, tasks: list[tuple[Path, str, str]]) -> None:
        """Upload independent artifacts concurrently to cut per-book job latency."""
        if not tasks:
            return
        workers = max(1, min(4, len(tasks), int(os.environ.get("TEXTBOOK_UPLOAD_WORKERS", "4") or 4)))
        first_error: BaseException | None = None
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(
                    self.storage.upload,
                    src,
                    key,
                    content_type=ctype,
                    cache_control="no-cache",
                )
                for src, key, ctype in tasks
            ]
            for fut in futures:
                try:
                    fut.result()
                except BaseException as exc:  # noqa: BLE001
                    if first_error is None:
                        first_error = exc
        if first_error is not None:
            raise first_error

    def list_textbooks(self) -> dict[str, Any]:
        return self._load_manifests()

    # ---------- textbook_parse ----------
    def parse_book(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw_book_id = str(payload.get("book_id") or "").strip()
        raw_book_prefix = str(payload.get("book_prefix") or raw_book_id).strip()
        if not raw_book_id or not raw_book_prefix:
            raise ValueError("book_id/book_prefix required")
        book_id = _safe_book_id(raw_book_id, "book_id")
        book_prefix = _safe_book_id(raw_book_prefix, "book_prefix")
        source_key = str(payload.get("source_key") or self.raw_pdf_key(book_prefix)).strip()
        if (
            not source_key.startswith("textbook/raw/")
            or ".." in source_key.split("/")
            or not source_key.endswith(".pdf")
        ):
            raise ValueError(f"invalid source_key: {source_key!r}")
        work = self.work_dir / book_id
        if work.exists():
            shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True, exist_ok=True)
        pdf_path = work / f"{book_prefix}.pdf"
        if not pdf_path.is_file():
            local_pdf = str(payload.get("local_pdf") or "").strip()
            if local_pdf and getattr(self.cfg, "skip_upload", False) and Path(local_pdf).is_file():
                shutil.copy2(local_pdf, pdf_path)
            elif not self.storage.download(source_key, pdf_path):
                raise FileNotFoundError(f"raw pdf not found in storage: {source_key}")
        head = pdf_path.open("rb").read(5)
        if head != b"%PDF-":
            raise ValueError(f"invalid PDF header for {book_prefix}: {head!r}")

        parsed_root = work / "parsed"
        book = {
            "book_id": book_id,
            "book_prefix": book_prefix,
            "title": payload.get("title") or payload.get("book_title") or book_id,
            "subject": payload.get("subject") or "",
            "stage": payload.get("stage") or "",
            "grade": payload.get("grade") or "",
            "edition": payload.get("edition") or "",
            "publisher": payload.get("publisher") or "",
            "source_pdf": str(pdf_path),
            "source_md": "",
        }
        engine = str(payload.get("engine") or os.environ.get("TEXTBOOK_ENGINE") or "pymupdf_fast")
        mineru_command = str(
            payload.get("mineru_command")
            or os.environ.get("MINERU_COMMAND")
            or "mineru"
        )
        extra_args = payload.get("mineru_args")
        if extra_args is None:
            extra_args = payload.get("extra_args") or []
        if isinstance(extra_args, str):
            extra_args = shlex.split(extra_args)
        if not isinstance(extra_args, list):
            extra_args = []
        prepared = prepare_textbooks.prepare_book(
            book,
            parsed_dir=parsed_root,
            overwrite=True,
            dry_run=False,
            engine=engine,
            mineru_command=mineru_command,
            extra_args=[str(x) for x in extra_args],
        )
        if prepared.get("status") != "ok":
            raise RuntimeError(f"prepare failed: {prepared.get('status')} {prepared.get('error') or ''}")
        self.log(f"[textbook] parsed {book_id} engine={engine} md={prepared.get('markdown_bytes')} bytes")

        # build per-book structure
        struct_result = build_textbook_structure.build_book_structure(
            book, parsed_dir=parsed_root, write_sections=True
        )
        if struct_result.get("status") != "ok" or not struct_result.get("section_entries"):
            raise RuntimeError(f"structure failed: {struct_result.get('status')}")
        entry = struct_result["section_entries"]
        write_json(work / "book_structure.json", entry)

        # merge into global structure (download from storage if local missing)
        with self._lock:
            local_struct_path = self.knowledge_dir / "textbook" / "structure.json"
            local_struct_path.parent.mkdir(parents=True, exist_ok=True)
            if not local_struct_path.is_file():
                tmp = work / "global_structure.download.json"
                if self.storage.download(self.global_structure_key(), tmp):
                    local_struct_path.write_text(tmp.read_text(encoding="utf-8"), encoding="utf-8")
            global_struct = read_json(local_struct_path, {"schema_version": 1, "books": []})
            if not isinstance(global_struct, dict):
                global_struct = {"schema_version": 1, "books": []}
            books = [
                b for b in (global_struct.get("books") or [])
                if isinstance(b, dict) and str(b.get("book_id") or "") != book_id
            ]
            books.append(entry)
            global_struct = {
                "schema_version": 1,
                "generated_at": _now(),
                "source_books_yaml": "knowledge/textbook/books.yaml",
                "books": books,
            }
            write_json(local_struct_path, global_struct)

        # build parsed artifact locally, then upload all per-book artifacts in parallel
        parsed_book_dir = parsed_root / book_id
        tar_path = work / "parsed.tar.gz"
        make_tar_gz(parsed_book_dir, tar_path)

        needs_ocr = bool(prepared.get("needs_ocr"))
        row_status = "needs_ocr" if needs_ocr else "parsed"
        row = {
            "book_id": book_id,
            "book_prefix": book_prefix,
            "title": book["title"],
            "subject": book["subject"],
            "stage": book["stage"],
            "grade": book["grade"],
            "status": row_status,
            "engine": engine,
            "chapters": struct_result.get("chapters"),
            "sections": struct_result.get("sections"),
            "markdown_bytes": prepared.get("markdown_bytes"),
            "images": prepared.get("images_copied"),
            "parsed_bytes": tar_path.stat().st_size,
            "parsed_key": self.parsed_tar_key(book_id),
            "structure_key": self.per_book_structure_key(book_id),
            "source_key": source_key,
            "text_chars": prepared.get("text_chars"),
            "page_count": prepared.get("page_count"),
            "needs_ocr": needs_ocr,
            "updated_at": _now(),
            "error": "",
        }
        with self._lock:
            manifests = self._load_manifests()
            manifests["books"][book_id] = row
            self._save_manifests(manifests, upload=False)
        per_book_manifest = work / "book_manifest.json"
        write_json(per_book_manifest, row)
        self._upload_many([
            (work / "book_structure.json", self.per_book_structure_key(book_id), "application/json"),
            (local_struct_path, self.global_structure_key(), "application/json"),
            (tar_path, self.parsed_tar_key(book_id), "application/gzip"),
            (self._local_manifests_path(), self.manifests_key(), "application/json"),
            (per_book_manifest, self.per_book_manifest_key(book_id), "application/json"),
        ])
        return {
            "book_id": book_id,
            "status": row_status,
            "needs_ocr": needs_ocr,
            "sections": row["sections"],
            "chapters": row["chapters"],
            "parsed_key": row["parsed_key"],
            "result_ref": self.per_book_manifest_key(book_id),
        }

    # ---------- kg_extract ----------
    def _ensure_parsed_local(self, book_id: str) -> tuple[Path, dict[str, Any]]:
        work = self.work_dir / book_id
        parsed_root = work / "parsed"
        book_dir = parsed_root / book_id
        if not (book_dir / "book.md").is_file() and not (book_dir / "sections").is_dir():
            tar_path = work / "parsed.tar.gz"
            if not self.storage.download(self.parsed_tar_key(book_id), tar_path):
                raise FileNotFoundError(f"parsed tar not found: {self.parsed_tar_key(book_id)}")
            extract_tar_gz(tar_path, book_dir)
        structure = self._download_json(
            self.per_book_structure_key(book_id),
            {"books": []},
        )
        if not isinstance(structure, dict) or not structure.get("books"):
            manifests = self._load_manifests()
            row = (manifests.get("books") or {}).get(book_id) or {}
            # fallback: build structure from parsed markdown
            book = {
                "book_id": book_id,
                "book_prefix": row.get("book_prefix") or book_id,
                "title": row.get("title") or book_id,
                "subject": row.get("subject") or "",
                "stage": row.get("stage") or "",
                "grade": row.get("grade") or "",
            }
            struct_result = build_textbook_structure.build_book_structure(
                book, parsed_dir=parsed_root, write_sections=False
            )
            if struct_result.get("status") == "ok":
                structure = {"books": [struct_result["section_entries"]]}
        return parsed_root, structure

    def extract_book(self, payload: dict[str, Any]) -> dict[str, Any]:
        book_id = _safe_book_id(payload.get("book_id"), "book_id")
        manifests = self._load_manifests()
        book_row = (manifests.get("books") or {}).get(book_id) or {}
        if str(book_row.get("status") or "") == "needs_ocr" or bool(book_row.get("needs_ocr")):
            raise ValueError(f"book needs OCR before kg_extract: {book_id}")
        parsed_root, structure = self._ensure_parsed_local(book_id)
        sections = extract_kg_v2.iter_sections(
            structure,
            parsed_dir=parsed_root,
            only_book=book_id,
        )
        wanted = payload.get("section_ids")
        if isinstance(wanted, list) and wanted:
            wanted_set = {str(x) for x in wanted}
            sections = [s for s in sections if str(s.get("section_id")) in wanted_set]
        if not sections:
            raise ValueError(f"no sections found for {book_id}")
        model = str(payload.get("model") or getattr(self.cfg, "model", "hy4-flash") or "hy4-flash")
        if self.llm_client_factory is not None:
            client = self.llm_client_factory(model=model)
        else:
            base_url = f"{getattr(self.cfg, 'gateway_url', '').rstrip('/')}/v1/ai/cloudbase"
            client = extract_kg_v2.OpenAICompatClient(
                base_url=base_url,
                api_key=str(getattr(self.cfg, "api_key", "") or ""),
                model=model,
                timeout=float(payload.get("timeout") or 180),
            )
        work = self.work_dir / book_id
        cache_dir = work / "kg_cache"
        limit = int(payload.get("limit") or 0)
        result = extract_kg_v2.run_extraction(
            sections,
            client=client,
            cache_dir=cache_dir,
            model=model,
            limit=limit,
        )
        out_dir = work / "extracted"
        if out_dir.exists():
            shutil.rmtree(out_dir, ignore_errors=True)
        out_dir.mkdir(parents=True, exist_ok=True)
        nodes_path = out_dir / "nodes_raw.jsonl"
        edges_path = out_dir / "edges_raw.jsonl"
        summarize_path = out_dir / "summary.json"
        extract_kg_v2.write_jsonl(nodes_path, result["nodes"])
        extract_kg_v2.write_jsonl(edges_path, result["edges"])
        summary = {
            "generated_at": _now(),
            "book_id": book_id,
            "model": model,
            "sections": result["sections"],
            "ok": result["ok"],
            "nodes": len(result["nodes"]),
            "edges": len(result["edges"]),
            "results": result["results"],
        }
        write_json(summarize_path, summary)
        prefix = f"kg/candidates/extracted/{book_id}"
        self._upload_many([
            (path, f"{prefix}/{path.name}", "application/json")
            for path in (nodes_path, edges_path, summarize_path)
        ])
        with self._lock:
            manifests = self._load_manifests()
            row = (manifests.get("books") or {}).get(book_id) or {"book_id": book_id}
            row.update({
                "extract_status": "extracted",
                "extract_model": model,
                "extract_sections": result["ok"],
                "extract_nodes": len(result["nodes"]),
                "extract_edges": len(result["edges"]),
                "extract_updated_at": _now(),
            })
            manifests["books"][book_id] = row
            self._save_manifests(manifests)
        return {
            "book_id": book_id,
            "status": "extracted",
            "sections": result["sections"],
            "ok_sections": result["ok"],
            "nodes": len(result["nodes"]),
            "edges": len(result["edges"]),
            "result_ref": f"{prefix}/summary.json",
        }

    # ---------- queue loop ----------
    def run_once(self, worker_id: str = "textbook-worker", *, lease_seconds: float = 1800.0) -> bool:
        job = self.job_queue.claim(
            worker_id,
            kinds=["textbook_parse", "kg_extract"],
            lease_seconds=lease_seconds,
        )
        if job is None:
            return False
        job_id = str(job.get("id") or "")
        kind = str(job.get("kind") or "")
        payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
        self.log(f"[textbook-job] claim {job_id} kind={kind} target={job.get('target_id')}")
        stop_hb = threading.Event()

        def _heartbeat() -> None:
            interval = max(10.0, min(lease_seconds / 3.0, 300.0))
            while not stop_hb.wait(interval):
                try:
                    self.job_queue.heartbeat(job_id, worker_id, extend_seconds=lease_seconds)
                except Exception:  # noqa: BLE001
                    pass

        hb_thread = threading.Thread(target=_heartbeat, daemon=True, name=f"hb-{job_id}")
        hb_thread.start()
        try:
            if kind == "textbook_parse":
                result = self.parse_book(payload)
            elif kind == "kg_extract":
                result = self.extract_book(payload)
            else:
                raise ValueError(f"unsupported job kind: {kind}")
            self.job_queue.complete(job_id, worker_id, result_ref=str(result.get("result_ref") or ""), result=result)
            self.log(f"[textbook-job] done {job_id} {kind}")
            if self.on_change:
                try:
                    self.on_change()
                except Exception:  # noqa: BLE001
                    pass
            return True
        except Exception as exc:  # noqa: BLE001
            detail = f"{type(exc).__name__}: {exc}"
            self.log(f"[textbook-job] failed {job_id} {kind}: {detail}")
            self.job_queue.fail(job_id, worker_id, detail, retryable=True)
            if self.on_change:
                try:
                    self.on_change()
                except Exception:  # noqa: BLE001
                    pass
            return True
        finally:
            stop_hb.set()

    def run_forever(
        self,
        worker_id: str = "textbook-worker",
        *,
        stop_event: Any = None,
        poll_seconds: float = 10.0,
    ) -> None:
        while True:
            if stop_event is not None and stop_event.is_set():
                return
            try:
                worked = self.run_once(worker_id)
            except Exception as exc:  # noqa: BLE001
                self.log(f"[textbook-job] loop error: {type(exc).__name__}: {exc}")
                worked = False
            if not worked:
                time.sleep(poll_seconds)


if __name__ == "__main__":
    print("cloud_textbook_pipeline is used by cloud_factory_worker; see tests for LocalStorage usage.")
