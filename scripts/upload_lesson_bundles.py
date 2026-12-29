#!/usr/bin/env python3
"""按 upload-plan.json 上传课件到对象存储/管理 API（runbook 第 5 节）。

三种后端：

  dir      本地目录镜像（默认用于联调/验收，不是远端 bucket）
           python scripts/upload_lesson_bundles.py --backend dir --dest out/bucket

  api      方式 A：一次 multipart 上传 zip + manifest
           export API_BASE=https://api.example.com ADMIN_TOKEN=***
           python scripts/upload_lesson_bundles.py --backend api

  presign  方式 B：presign → PUT → commit
           python scripts/upload_lesson_bundles.py --backend presign

  cloudbase  用 CloudBase CLI 按 key 直传（先 tcb login && tcb env use <envId>）
           python scripts/upload_lesson_bundles.py --backend cloudbase

安全：
- token 只从环境变量读（默认 ADMIN_TOKEN），不写日志；
- 默认 --dry-run：只校验本地文件/sha256 并打印计划，不发网络请求；
- 409（同版本已存在）记为 skipped，不视为失败；
- api/presign 会先按需上传共享引擎（/admin/engines），可用 --skip-engine 关闭；
- 完成后写 out/cloud/upload-ledger.json，记录每个 lesson 的结果。

用法：
  python scripts/upload_lesson_bundles.py                       # dry-run
  python scripts/upload_lesson_bundles.py --backend dir --dest out/bucket
  python scripts/upload_lesson_bundles.py --backend dir --dest out/bucket --force
  python scripts/upload_lesson_bundles.py --backend api --lesson-id math-003:standard
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time

import requests

ROOT = Path(__file__).resolve().parent.parent


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _result_ok(status: object) -> bool:
    return str(status or "").strip().lower() not in {
        "failed", "error", "conflict", "checksum_mismatch", "timeout", "cancelled",
    }


def update_catalog_upload_state(
    cloud_dir: Path,
    plan: dict,
    results: list[dict],
    *,
    backend: str,
) -> None:
    """Reflect actual upload outcomes in catalog.json (uploaded/published/status)."""
    catalog_path = cloud_dir / "catalog.json"
    if not catalog_path.is_file():
        return
    try:
        catalog = load_json(catalog_path)
    except Exception:
        return
    plan_by_key = {
        str(obj.get("key") or ""): obj
        for obj in (plan.get("objects") or [])
        if isinstance(obj, dict)
    }
    seen: dict[tuple[str, int], int] = {}
    failed: dict[tuple[str, int], int] = {}
    engine_seen: dict[str, bool] = {}

    for row in results or []:
        if not isinstance(row, dict):
            continue
        key = str(row.get("key") or "")
        if key:
            if key.startswith("engine/"):
                parts = key.split("/")
                if len(parts) >= 2:
                    engine_seen[parts[1]] = _result_ok(row.get("status"))
                continue
            obj = plan_by_key.get(key) or {}
            lid = str(obj.get("lesson_id") or "")
            if not lid:
                continue
            try:
                ver = int(obj.get("version") or 0)
            except (TypeError, ValueError):
                ver = 0
            slot = (lid, ver)
            seen[slot] = seen.get(slot, 0) + 1
            if not _result_ok(row.get("status")):
                failed[slot] = failed.get(slot, 0) + 1
            continue
        # api / presign rows carry lesson identity directly.
        if row.get("lesson_id"):
            lid = str(row.get("lesson_id") or "")
            try:
                ver = int(row.get("version") or 0)
            except (TypeError, ValueError):
                ver = 0
            slot = (lid, ver)
            seen[slot] = seen.get(slot, 0) + 1
            review_failed = str(row.get("review_status") or "").startswith("failed:")
            if not _result_ok(row.get("status")) or review_failed:
                failed[slot] = failed.get(slot, 0) + 1
            continue
        if row.get("engine_version"):
            engine_seen[str(row.get("engine_version"))] = _result_ok(row.get("status"))

    now = time.strftime("%Y-%m-%d %H:%M:%S")
    for lesson in catalog.get("lessons") or []:
        if not isinstance(lesson, dict):
            continue
        try:
            slot = (str(lesson.get("lesson_id") or ""), int(lesson.get("version") or 0))
        except (TypeError, ValueError):
            continue
        if slot not in seen:
            continue
        if failed.get(slot, 0):
            lesson["uploaded"] = False
            lesson["published"] = False
            lesson["status"] = "draft"
        else:
            lesson["uploaded"] = True
            lesson["published"] = True
            lesson["status"] = "published"
            lesson["uploaded_at"] = now
            lesson["published_at"] = now
    for engine in catalog.get("engines") or []:
        if not isinstance(engine, dict):
            continue
        version = str(engine.get("engine_version") or "")
        if version in engine_seen:
            engine["uploaded"] = bool(engine_seen[version])
            if engine["uploaded"]:
                engine["uploaded_at"] = now
    catalog["updated_at"] = now
    catalog["last_upload_backend"] = backend
    write_json(catalog_path, catalog)


def select_lessons(catalog: dict, only: list[str], version: int | None, limit: int | None) -> list[dict]:
    rows = catalog.get("lessons") or []
    if only:
        wanted = set(only)
        rows = [r for r in rows if r.get("lesson_id") in wanted]
    if version is not None:
        rows = [r for r in rows if int(r.get("version") or 0) == version]
    if limit is not None:
        rows = rows[:limit]
    return rows


def local_path_for(cloud_dir: Path, key: str) -> Path:
    return cloud_dir / key


def validate_plan(cloud_dir: Path, plan: dict) -> tuple[list[str], int]:
    """校验 plan 中每个对象存在且 sha256 一致。返回 (errors, total_bytes)。"""
    errors: list[str] = []
    total = 0
    for obj in plan.get("objects") or []:
        path = local_path_for(cloud_dir, obj["key"])
        if not path.is_file():
            errors.append(f"缺文件 {path}")
            continue
        size = path.stat().st_size
        total += size
        if size != int(obj["bytes"]):
            errors.append(f"大小不一致 {path}: {size} != {obj['bytes']}")
        digest = sha256_file(path)
        if digest != obj["sha256"]:
            errors.append(f"sha256 不一致 {path}: {digest} != {obj['sha256']}")
    return errors, total


def upload_dir(cloud_dir: Path, plan: dict, dest: Path, force: bool) -> list[dict]:
    results = []
    for obj in plan.get("objects") or []:
        src = local_path_for(cloud_dir, obj["key"])
        dst = dest / obj["key"]
        status = "uploaded"
        if dst.is_file():
            if dst.stat().st_size == obj["bytes"] and sha256_file(dst) == obj["sha256"]:
                status = "unchanged"
            elif not force:
                status = "conflict"
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                verify = sha256_file(dst)
                status = "uploaded" if verify == obj["sha256"] else "checksum_mismatch"
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            verify = sha256_file(dst)
            status = "uploaded" if verify == obj["sha256"] else "checksum_mismatch"
        results.append({"key": obj["key"], "status": status})
    return results


def _direct_storage(bucket: str):
    """Return a direct HTTP storage client when CloudBase credentials exist.

    The tcb CLI can hang on login/lock in the worker container (caused four
    900s upload timeouts); the worker itself already talks to the storage HTTP
    API directly, so prefer the same path here and keep CLI as fallback.
    """
    flag = os.environ.get("CLOUDBASE_DIRECT_STORAGE", "1").strip().lower()
    if flag in {"0", "false", "no", "off"}:
        return None
    env_id = os.environ.get("TCB_ENV_ID", "").strip()
    api_key = os.environ.get("TCB_API_KEY", "").strip()
    if not (env_id and api_key):
        return None
    try:
        from cloudbase_storage import CloudBaseDirectStorage

        return CloudBaseDirectStorage(
            env_id=env_id,
            api_key=api_key,
            bucket=bucket,
            gateway_url=os.environ.get("CLOUDBASE_GATEWAY_URL", "").strip(),
            region=os.environ.get("TCB_REGION", "").strip() or "ap-shanghai",
            timeout=120.0,
        )
    except Exception:
        return None


def upload_cloudbase(cloud_dir: Path, plan: dict, lessons: list[dict], tcb_bin: str,
                     bucket: str, cloud_prefix: str, skip_engine: bool) -> list[dict]:
    """按 key 上传：优先 CloudBase 直连 HTTP，失败/无凭证时回退 CLI。"""
    wanted = {l["lesson_id"] for l in lessons}
    engines_wanted = {l.get("engine_version") for l in lessons if l.get("engine_version")}
    tcb = shlex.split(tcb_bin)
    resolved = shutil.which(tcb[0])
    if resolved:
        tcb[0] = resolved
    needs_cmd = os.name == "nt" and tcb[0].lower().endswith((".cmd", ".bat"))
    raw_prefix = (cloud_prefix or "").strip().strip("/")
    prefix = f"{raw_prefix}/" if raw_prefix else ""
    direct = _direct_storage(bucket)
    results = []
    for obj in plan.get("objects") or []:
        lid = obj.get("lesson_id")
        if lid:
            if lid not in wanted:
                continue
        else:
            if skip_engine:
                continue
            key = obj["key"]
            if key.startswith("engine/"):
                if key.split("/")[1] not in engines_wanted:
                    continue
        local = local_path_for(cloud_dir, obj["key"])
        cloud_path = f"{prefix}{obj['key']}"
        last_error = ""
        if direct is not None:
            try:
                direct.upload(
                    local,
                    cloud_path,
                    content_type=obj.get("mime") or "application/octet-stream",
                    cache_control=obj.get("cache_control") or "max-age=3600",
                )
                results.append({"key": obj["key"], "status": "uploaded",
                                "cloud_path": cloud_path, "bucket": bucket,
                                "via": "direct"})
                continue
            except Exception as exc:  # noqa: BLE001 — fall back to CLI once
                last_error = f"direct: {type(exc).__name__}: {str(exc)[:300]}"
        cmd = [
            *tcb, "storage", "objects", "upload", str(local), cloud_path,
            "-b", bucket,
            "--content-type", obj.get("mime") or "application/octet-stream",
            "--cache-control", obj.get("cache_control") or "max-age=3600",
            "--upsert",
        ]
        if needs_cmd:
            cmd = ["cmd", "/c", *cmd]
        uploaded = False
        attempts = 1 if direct is not None else 2
        cli_timeout = 120 if direct is not None else 90
        for attempt in range(attempts):
            try:
                proc = subprocess.run(
                    cmd, capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=cli_timeout,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            else:
                if proc.returncode == 0:
                    uploaded = True
                    break
                last_error = (proc.stderr or proc.stdout or "").strip()[-500:]
            if attempt + 1 < attempts:
                time.sleep(1)
        if uploaded:
            results.append({"key": obj["key"], "status": "uploaded",
                            "cloud_path": cloud_path, "bucket": bucket,
                            "via": "cli"})
        else:
            results.append({"key": obj["key"], "status": "failed",
                            "cloud_path": cloud_path, "error": last_error})
    return results


def lesson_name(lesson: dict) -> str:
    return str(lesson["lesson_id"]).replace(":", "_").replace("/", "_")


def upload_engine_api(session: requests.Session, api_base: str, cloud_dir: Path,
                      engine: dict) -> dict:
    """共享引擎单独上传一次（runbook 5.4）。"""
    version = engine["engine_version"]
    path = local_path_for(cloud_dir, engine["key"])
    with path.open("rb") as fh:
        resp = session.post(
            f"{api_base}/admin/engines",
            files={"engine": ("engine.js", fh, "application/javascript")},
            data={"engine_version": version},
            timeout=180,
        )
    if resp.status_code == 409:
        return {"engine_version": version, "status": "skipped",
                "reason": "engine_version_exists"}
    if not resp.ok:
        return {"engine_version": version, "status": "failed",
                "http_status": resp.status_code, "error": resp.text[:500]}
    return {"engine_version": version, "status": "uploaded"}


def api_upload(session: requests.Session, api_base: str, cloud_dir: Path,
               lesson: dict, submit_review: bool) -> dict:
    bundle_key = lesson["bundle"]
    manifest_key = lesson["manifest"]
    zip_path = local_path_for(cloud_dir, bundle_key)
    manifest_path = local_path_for(cloud_dir, manifest_key)
    filename = f"{lesson_name(lesson)}_v{lesson['version']}.zip"

    with zip_path.open("rb") as zf, manifest_path.open("rb") as mf:
        resp = session.post(
            f"{api_base}/admin/lesson-bundles",
            files={
                "bundle": (filename, zf, "application/zip"),
                "manifest": ("manifest.json", mf, "application/json"),
            },
            timeout=180,
        )
    if resp.status_code == 409:
        return {"lesson_id": lesson["lesson_id"], "version": lesson["version"],
                "status": "skipped", "reason": "lesson_version_exists"}
    if not resp.ok:
        return {"lesson_id": lesson["lesson_id"], "version": lesson["version"],
                "status": "failed", "http_status": resp.status_code,
                "error": resp.text[:500]}
    data = resp.json()
    bundle_id = data.get("bundle_id")
    out = {
        "lesson_id": lesson["lesson_id"],
        "version": lesson["version"],
        "status": data.get("status") or "uploaded",
        "bundle_id": bundle_id,
    }
    if submit_review and bundle_id:
        review = session.post(
            f"{api_base}/admin/lesson-bundles/{bundle_id}/submit-review",
            timeout=60,
        )
        out["review_status"] = (
            "submitted" if review.ok else f"failed:{review.status_code}"
        )
    return out


def presign_upload(session: requests.Session, api_base: str, cloud_dir: Path,
                   lesson: dict) -> dict:
    zip_path = local_path_for(cloud_dir, lesson["bundle"])
    filename = f"{lesson_name(lesson)}_v{lesson['version']}.zip"
    presign = session.post(
        f"{api_base}/admin/lesson-bundles/presign",
        json={
            "lesson_id": lesson["lesson_id"],
            "version": lesson["version"],
            "filename": filename,
            "size_bytes": zip_path.stat().st_size,
        },
        timeout=60,
    )
    if presign.status_code == 409:
        return {"lesson_id": lesson["lesson_id"], "version": lesson["version"],
                "status": "skipped", "reason": "lesson_version_exists"}
    if not presign.ok:
        return {"lesson_id": lesson["lesson_id"], "version": lesson["version"],
                "status": "failed", "stage": "presign",
                "http_status": presign.status_code, "error": presign.text[:500]}
    data = presign.json()
    bundle_id = data.get("bundle_id")
    upload_url = data.get("upload_url")
    if not bundle_id or not upload_url:
        return {"lesson_id": lesson["lesson_id"], "version": lesson["version"],
                "status": "failed", "stage": "presign",
                "error": "response 缺 bundle_id/upload_url"}

    with zip_path.open("rb") as fh:
        put = requests.request(
            data.get("method") or "PUT",
            upload_url,
            headers=data.get("headers") or {"Content-Type": "application/zip"},
            data=fh,
            timeout=300,
        )
    if not put.ok:
        return {"lesson_id": lesson["lesson_id"], "version": lesson["version"],
                "status": "failed", "stage": "put",
                "http_status": put.status_code, "error": put.text[:500]}

    commit = session.post(
        f"{api_base}/admin/lesson-bundles/commit",
        json={
            "bundle_id": bundle_id,
            "manifest": load_json(local_path_for(cloud_dir, lesson["manifest"])),
        },
        timeout=120,
    )
    if not commit.ok:
        return {"lesson_id": lesson["lesson_id"], "version": lesson["version"],
                "status": "failed", "stage": "commit", "bundle_id": bundle_id,
                "http_status": commit.status_code, "error": commit.text[:500]}
    body = commit.json()
    return {
        "lesson_id": lesson["lesson_id"],
        "version": lesson["version"],
        "status": body.get("status") or "uploaded",
        "bundle_id": bundle_id,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="上传课件 bundle/对象到远端或本地镜像")
    ap.add_argument("--cloud-dir", default="out/cloud")
    ap.add_argument("--backend", choices=["dir", "api", "presign", "cloudbase"],
                    default="dir")
    ap.add_argument("--dest", help="backend=dir 的目标目录（必须显式给）")
    ap.add_argument("--api-base", default=os.environ.get("API_BASE", ""))
    ap.add_argument("--token-env", default="ADMIN_TOKEN")
    ap.add_argument("--lesson-id", action="append", default=[],
                    help="只传指定 lesson_id，可重复")
    ap.add_argument("--version", type=int)
    ap.add_argument("--limit", type=int)
    ap.add_argument("--submit-review", action="store_true",
                    help="api 后端上传后调用 submit-review")
    ap.add_argument("--skip-engine", action="store_true",
                    help="api/presign 后端不单独上传共享引擎")
    ap.add_argument("--dry-run", action="store_true",
                    help="只校验并打印计划（默认行为）")
    ap.add_argument("--force", action="store_true",
                    help="dir 后端：覆盖内容不同的已有对象")
    ap.add_argument("--tcb-bin", default="tcb",
                    help="cloudbase 后端：CLI 命令，默认 tcb")
    ap.add_argument("--bucket", default="linktutor-lessons",
                    help="cloudbase 后端：存储桶 ID")
    ap.add_argument("--cloud-prefix", default="",
                    help="cloudbase 后端：云存储 key 前缀，默认空（桶根）")
    args = ap.parse_args()

    cloud_dir = Path(args.cloud_dir)
    if not cloud_dir.is_absolute():
        cloud_dir = ROOT / cloud_dir
    plan_path = cloud_dir / "upload-plan.json"
    catalog_path = cloud_dir / "catalog.json"
    for p in (plan_path, catalog_path):
        if not p.is_file():
            print(f"缺少 {p}，先运行 scripts/build_cloud_staging.py")
            return 1

    plan = load_json(plan_path)
    catalog = load_json(catalog_path)
    lessons = select_lessons(catalog, args.lesson_id, args.version, args.limit)
    if not lessons:
        print("没有匹配的 lesson")
        return 1

    errors, total = validate_plan(cloud_dir, plan)
    print(f"计划对象: {len(plan.get('objects') or [])}, 合计 {total} bytes, "
          f"lessons {len(lessons)}")
    if errors:
        for e in errors[:20]:
            print("[plan]", e)
        print(f"[fail] {len(errors)} 个对象校验失败")
        return 2

    if args.dry_run:
        for lesson in lessons:
            print(f"  - {lesson['lesson_id']} v{lesson['version']} "
                  f"assets={len(lesson.get('assets') or [])} "
                  f"engine={lesson.get('engine_version')}")
        write_json(cloud_dir / "upload-dry-run.json", {
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "backend": "dry-run",
            "objects": len(plan.get("objects") or []),
            "total_bytes": total,
            "lessons": [{"lesson_id": l["lesson_id"], "version": l["version"]}
                        for l in lessons],
        })
        print("dry-run 完成（未发网络请求）")
        return 0

    if args.backend == "dir":
        if not args.dest:
            print("backend=dir 必须给 --dest")
            return 1
        dest = Path(args.dest)
        if not dest.is_absolute():
            dest = ROOT / dest
        results = upload_dir(cloud_dir, plan, dest, args.force)
        update_catalog_upload_state(cloud_dir, plan, results, backend="dir")
        bad = [r for r in results if r["status"] in ("conflict", "checksum_mismatch")]
        write_json(cloud_dir / "upload-ledger.json", {
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "backend": "dir",
            "dest": str(dest),
            "objects": results,
        })
        counts: dict[str, int] = {}
        for r in results:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        print("结果:", counts)
        if bad:
            for r in bad[:10]:
                print("[bad]", r["key"], r["status"])
            return 3
        return 0

    if args.backend == "cloudbase":
        results = upload_cloudbase(
            cloud_dir, plan, lessons, args.tcb_bin, args.bucket,
            args.cloud_prefix, args.skip_engine,
        )
        update_catalog_upload_state(cloud_dir, plan, results, backend="cloudbase")
        write_json(cloud_dir / "upload-ledger.json", {
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "backend": "cloudbase",
            "tcb_bin": args.tcb_bin,
            "bucket": args.bucket,
            "cloud_prefix": args.cloud_prefix,
            "objects": results,
        })
        counts: dict[str, int] = {}
        for r in results:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        print("结果:", counts)
        if not results:
            print("[fail] 没有匹配的对象")
            return 1
        for r in [x for x in results if x["status"] == "failed"][:10]:
            print("[bad]", r["key"], r.get("error", ""))
        return 3 if counts.get("failed") else 0

    if not args.api_base:
        print("缺少 --api-base 或环境变量 API_BASE")
        return 1
    token = os.environ.get(args.token_env, "")
    if not token:
        print(f"缺少环境变量 {args.token_env}")
        return 1
    api_base = args.api_base.rstrip("/")
    session = requests.Session()
    session.headers["Authorization"] = f"Bearer {token}"

    results = []
    engine_results = []
    if not args.skip_engine:
        wanted = {l.get("engine_version") for l in lessons if l.get("engine_version")}
        for engine in catalog.get("engines") or []:
            if engine.get("engine_version") not in wanted:
                continue
            try:
                row = upload_engine_api(session, api_base, cloud_dir, engine)
            except requests.RequestException as exc:
                row = {"engine_version": engine.get("engine_version"),
                       "status": "failed", "error": f"{type(exc).__name__}: {exc}"}
            engine_results.append(row)
            print(f"  [engine] {row['engine_version']}: {row['status']}")

    for lesson in lessons:
        try:
            if args.backend == "api":
                row = api_upload(session, api_base, cloud_dir, lesson, args.submit_review)
            else:
                row = presign_upload(session, api_base, cloud_dir, lesson)
        except requests.RequestException as exc:
            row = {
                "lesson_id": lesson["lesson_id"],
                "version": lesson["version"],
                "status": "failed",
                "error": f"{type(exc).__name__}: {exc}",
            }
        results.append(row)
        print(f"  - {row['lesson_id']} v{row['version']}: {row['status']}")

    update_catalog_upload_state(
        cloud_dir, plan, [*results, *engine_results], backend=args.backend
    )
    write_json(cloud_dir / "upload-ledger.json", {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "backend": args.backend,
        "api_base": api_base,
        "engines": engine_results,
        "results": results,
    })
    failed = [r for r in results if r["status"] == "failed"]
    failed += [r for r in engine_results if r["status"] == "failed"]
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
