#!/usr/bin/env python3
"""把本地 K12 教材 PDF 上传到云端对象存储并创建 textbook_parse 任务。

前置：tcb 已登录（tcb login --cloudbase-api-key ... -e env-xxx）。

用法：
  python scripts/sync_textbooks_to_cloud.py upload --workers 4
  python scripts/sync_textbooks_to_cloud.py enqueue
  python scripts/sync_textbooks_to_cloud.py status
  python scripts/sync_textbooks_to_cloud.py enqueue-extract   # 对已解析教材入队 kg_extract
  python scripts/sync_textbooks_to_cloud.py reparse --version v2   # 强制重解析全部教材
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
BOOKS = ROOT / "knowledge" / "textbook" / "books.yaml"
RAW_DIR = ROOT / "data" / "textbooks" / "raw"
DEFAULT_BASE = "https://linkey-cloud-factory-366349-14-1258703484.sh.run.tcloudbase.com"
BUCKET = os.environ.get("CLOUDBASE_BUCKET", "linktutor-lessons").strip()


def read_books() -> list[dict[str, Any]]:
    import yaml  # type: ignore

    data = yaml.safe_load(BOOKS.read_text(encoding="utf-8")) or {}
    return [b for b in (data.get("books") or []) if isinstance(b, dict)]


def _tcb_command(args: list[str]) -> list[str]:
    exe = shutil.which("tcb.cmd") or shutil.which("tcb") or "tcb"
    if os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
        return [os.environ.get("COMSPEC", "cmd.exe"), "/c", exe, *args]
    return [exe, *args]


def _run_upload(prefix: str, local: Path, key: str) -> tuple[str, bool, str]:
    cmd = _tcb_command([
        "storage", "objects", "upload",
        str(local), key, "-b", BUCKET,
        "--upsert", "--content-type", "application/pdf",
    ])
    env = os.environ.copy()
    env.setdefault("TCB_ENV_ID", "env-d2g836paydfc54e3f")
    try:
        r = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8",
            errors="replace", env=env, timeout=600, check=False,
        )
        ok = r.returncode == 0
        return prefix, ok, ("" if ok else ((r.stderr or r.stdout or "")[-300:]))
    except Exception as exc:  # noqa: BLE001
        return prefix, False, f"{type(exc).__name__}: {exc}"


def upload_all(workers: int = 4) -> int:
    books = read_books()
    jobs = []
    for book in books:
        prefix = str(book.get("book_prefix") or "")
        local = RAW_DIR / f"{prefix}.pdf"
        if local.is_file() and local.stat().st_size > 1000:
            jobs.append((prefix, local, f"textbook/raw/{prefix}.pdf"))
    print(f"[upload] files={len(jobs)} workers={workers}")
    failed = 0
    results = []
    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
        for prefix, ok, err in pool.map(lambda j: _run_upload(*j), jobs):
            results.append({"prefix": prefix, "ok": ok, "error": err})
            if ok:
                print(f"[upload] {prefix}: ok")
            else:
                failed += 1
                print(f"[upload] {prefix}: FAILED {err}")
    (ROOT / ".tmp-textbook-upload-result.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"[upload] done ok={len(results) - failed} failed={failed}")
    return 0 if failed == 0 else 1


def _post_json(url: str, payload: dict[str, Any], *, headers: dict[str, str] | None = None) -> tuple[int, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read().decode("utf-8", errors="replace")
            try:
                return r.status, json.loads(body)
            except ValueError:
                return r.status, body
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(body)
        except ValueError:
            return exc.code, body


def _get_json(url: str, *, headers: dict[str, str] | None = None) -> tuple[int, Any]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status, json.loads(r.read().decode("utf-8"))


def _admin_token() -> str:
    token = os.environ.get("FACTORY_ADMIN_TOKEN", "").strip()
    if token:
        return token
    path = ROOT / ".tmp-admin-token.txt"
    return path.read_text(encoding="utf-8").strip() if path.is_file() else ""


def enqueue_all(kind: str, base: str, *, force: bool = False, key_suffix: str = "") -> int:
    books = read_books()
    upload = {}
    res_path = ROOT / ".tmp-textbook-upload-result.json"
    if res_path.is_file():
        try:
            upload = {r["prefix"]: r["ok"] for r in json.loads(res_path.read_text(encoding="utf-8"))}
        except Exception:  # noqa: BLE001
            upload = {}
    ok_count = 0
    existed_count = 0
    token = _admin_token()
    auth_headers = {"X-Admin-Token": token} if token else {}
    status_by_id: dict[str, str] = {}
    try:
        _code, tb = _get_json(f"{base}/admin/api/textbooks", headers=auth_headers)
        if isinstance(tb, dict) and isinstance(tb.get("books"), dict):
            for bid, row in tb["books"].items():
                if isinstance(row, dict):
                    status_by_id[str(bid)] = str(row.get("status") or "")
    except Exception:  # noqa: BLE001
        status_by_id = {}
    parsed_ids: set[str] = set()
    if kind == "textbook_parse" and not force:
        parsed_ids = {bid for bid, st in status_by_id.items() if st in {"parsed", "needs_ocr"}}
    for book in books:
        prefix = str(book.get("book_prefix") or "")
        if str(book.get("book_id")) in parsed_ids:
            existed_count += 1
            print(f"[enqueue] {prefix}: skip (already parsed in cloud)")
            continue
        if kind == "kg_extract" and str(book.get("book_id")) in status_by_id:
            st = status_by_id[str(book.get("book_id"))]
            if st != "parsed":
                existed_count += 1
                print(f"[enqueue] {prefix}: skip extract (status={st})")
                continue
        local = RAW_DIR / f"{prefix}.pdf"
        if kind == "textbook_parse" and not local.is_file():
            continue
        if upload and not upload.get(prefix, False):
            continue
        payload = {
            "book_id": book["book_id"],
            "book_prefix": prefix,
            "title": book.get("title") or "",
            "subject": book.get("subject") or "",
            "stage": book.get("stage") or "",
            "grade": book.get("grade") or "",
            "edition": book.get("edition") or "",
            "publisher": book.get("publisher") or "",
            "source_key": f"textbook/raw/{prefix}.pdf",
        }
        body = {
            "kind": kind,
            "target_type": "textbook",
            "target_id": prefix,
            "idempotency_key": f"{kind}:{book['book_id']}{key_suffix}",
            "priority": 3,
            "max_attempts": 3,
            "payload": payload,
        }
        status, resp = _post_json(f"{base}/v1/jobs", body, headers=auth_headers)
        if status == 200 and isinstance(resp, dict) and resp.get("ok"):
            ok_count += 1
            if ok_count <= 5 or ok_count % 10 == 0:
                print(f"[enqueue] {prefix}: {'created' if resp.get('created') else 'exists'} {resp.get('job', {}).get('id')}")
        else:
            print(f"[enqueue] {prefix}: HTTP {status} {str(resp)[:200]}")
    print(f"[enqueue] {kind} accepted={ok_count}/{len(books)} skipped_parsed={existed_count}")
    return 0 if ok_count > 0 else 1


def status(base: str) -> int:
    token = _admin_token()
    headers = {"X-Admin-Token": token} if token else {}
    code, data = _get_json(f"{base}/admin/api/jobs?kind=textbook_parse&limit=200", headers=headers)
    print(f"[status] jobs HTTP {code}")
    if isinstance(data, dict):
        print(json.dumps(data.get("stats") or {}, ensure_ascii=False))
        for row in (data.get("jobs") or [])[:20]:
            print(row.get("id"), row.get("kind"), row.get("status"), row.get("target_id"), row.get("error"))
    try:
        code2, data2 = _get_json(f"{base}/admin/api/textbooks", headers=headers)
        print(f"[status] textbooks HTTP {code2}")
        if isinstance(data2, dict):
            print(json.dumps({k: data2.get(k) for k in ("total", "status", "updated_at")}, ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001
        print(f"[status] textbooks error {exc}")
    return 0



def _tcb_run(args: list[str], *, timeout: int = 120) -> subprocess.CompletedProcess:
    cmd = _tcb_command(args)
    env = os.environ.copy()
    env.setdefault("TCB_ENV_ID", "env-d2g836paydfc54e3f")
    return subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8",
        errors="replace", env=env, timeout=timeout, check=False,
    )


def _list_keys(prefix: str) -> list[str]:
    r = _tcb_run(["storage", "objects", "list", "-b", BUCKET, "--prefix", prefix, "--limit", "1000", "--json"])
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout or "")[-300:])
    data = json.loads(r.stdout)
    return [o["name"] for o in (data.get("data") or {}).get("objects") or []]


def repair_state() -> int:
    """从 per-book structure/manifest 重建全局 structure.json 与 manifests.json。"""
    import tempfile
    structure_keys = _list_keys("textbook/structure/")
    manifest_keys = _list_keys("textbook/manifests/")
    print(f"[repair] structure files={len(structure_keys)} manifest files={len(manifest_keys)}")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        structure_books: list[dict] = []
        manifests: dict[str, dict] = {}
        for key in structure_keys:
            dest = tmp / ("s-" + Path(key).name)
            r = _tcb_run(["storage", "objects", "download", key, str(dest), "-b", BUCKET])
            if r.returncode != 0 or not dest.is_file():
                continue
            try:
                data = json.loads(dest.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if isinstance(data, dict) and data.get("book_id"):
                structure_books.append(data)
        for key in manifest_keys:
            dest = tmp / ("m-" + Path(key).name)
            r = _tcb_run(["storage", "objects", "download", key, str(dest), "-b", BUCKET])
            if r.returncode != 0 or not dest.is_file():
                continue
            try:
                data = json.loads(dest.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if isinstance(data, dict) and data.get("book_id"):
                manifests[str(data["book_id"])] = data
        structure_books.sort(key=lambda b: str(b.get("book_id") or ""))
        global_struct = {
            "schema_version": 1,
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "source_books_yaml": "knowledge/textbook/books.yaml",
            "books": structure_books,
        }
        manifest_data = {
            "schema_version": 1,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "books": dict(sorted(manifests.items())),
        }
        local_struct = ROOT / "knowledge" / "textbook" / "structure.json"
        local_struct.parent.mkdir(parents=True, exist_ok=True)
        local_struct.write_text(json.dumps(global_struct, ensure_ascii=False, indent=2) + chr(10), encoding="utf-8")
        local_man = ROOT / "data" / "textbooks" / "cloud_manifests.json"
        local_man.write_text(json.dumps(manifest_data, ensure_ascii=False, indent=2) + chr(10), encoding="utf-8")
        for src, key in ((local_struct, "textbook/structure.json"), (local_man, "textbook/manifests.json")):
            r = _tcb_run(["storage", "objects", "upload", str(src), key, "-b", BUCKET, "--upsert", "--content-type", "application/json"])
            print(f"[repair] upload {key}: {'ok' if r.returncode == 0 else 'FAILED'}")
        print(f"[repair] books in structure={len(structure_books)} manifests={len(manifests)}")
        return 0 if structure_books else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="K12 教材云端上传/入队/状态")
    parser.add_argument("--base", default=os.environ.get("LINKEY_CLOUD_BASE") or DEFAULT_BASE)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_up = sub.add_parser("upload")
    p_up.add_argument("--workers", type=int, default=4)
    sub.add_parser("enqueue")
    sub.add_parser("enqueue-extract")
    p_re = sub.add_parser("reparse")
    p_re.add_argument("--version", default="v2")
    sub.add_parser("status")
    sub.add_parser("repair")
    args = parser.parse_args(argv)
    if args.cmd == "upload":
        return upload_all(args.workers)
    if args.cmd == "enqueue":
        return enqueue_all("textbook_parse", args.base)
    if args.cmd == "enqueue-extract":
        return enqueue_all("kg_extract", args.base)
    if args.cmd == "reparse":
        return enqueue_all("textbook_parse", args.base, force=True, key_suffix=f":{args.version}")
    if args.cmd == "status":
        return status(args.base)
    if args.cmd == "repair":
        return repair_state()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
