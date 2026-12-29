#!/usr/bin/env python3
"""把本地 lesson-bundles 整理成“对象存储”形态，并产出可执行的上传计划。

输出（默认 out/cloud/，key 与 PRD 7.2 一致）：
  catalog.json
  upload-plan.json                     # 每个对象一行：key/本地文件/大小/sha256/mime
  lessons/<safe_id>/v<version>/bundle.zip
  lessons/<safe_id>/v<version>/<key_dir>/manifest.json
  lessons/<safe_id>/v<version>/<key_dir>/scene.js
  lessons/<safe_id>/v<version>/<key_dir>/shell.json
  lessons/<safe_id>/v<version>/<key_dir>/meta.json
  engine/<engine_version>/engine.js

说明：
- 这是本地 staging，不是真正的远端 bucket；
- 每个 asset 都从 zip 解出并重新校验 sha256，防止 zip/manifest 不一致；
- catalog 字段与将来 DB/API 兼容；默认 status=draft、published=false；
- upload-plan.json 可直接被上传脚本/同步工具消费；
- 团队拿到对象存储（COS/OSS/S3/MinIO）后，按 key 原样同步即可。

用法：
  python scripts/build_cloud_staging.py
  python scripts/build_cloud_staging.py --base-url https://cdn.example.com --out out/cloud
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import time
import zipfile

ROOT = Path(__file__).resolve().parent.parent

# 私有桶 + 内容不可变：长缓存；manifest 由 API/短缓存分发，不在这里控制。
CACHE_IMMUTABLE = "public, max-age=31536000, immutable"
CACHE_MANIFEST = "public, max-age=60"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def safe_id(lesson_id: str) -> str:
    return lesson_id.replace(":", "_").replace("/", "_")


def key_dir(lesson_key: str) -> str:
    """lesson_key 目录名：sha256:... → sha256-...（对象存储/URL 友好）。"""
    return (lesson_key or "unknown").replace(":", "-").replace("/", "-")


def make_entry(key: str, local_path: Path, *, mime: str, cache: str,
               lesson_id: str = "", version: int | None = None) -> dict:
    return {
        "key": key,
        "local_path": str(local_path.relative_to(ROOT)).replace("\\", "/"),
        "bytes": local_path.stat().st_size,
        "sha256": sha256_file(local_path),
        "mime": mime,
        "cache_control": cache,
        "visibility": "private",
        "lesson_id": lesson_id,
        "version": version,
    }


def verify_zip(manifest: dict, zip_path: Path) -> None:
    """校验 zip 内每个 asset 与 manifest 的 sha256/大小一致。"""
    lessons_assets = {a["path"]: a for a in manifest.get("assets") or []}
    with zipfile.ZipFile(zip_path) as zf:
        names = set(zf.namelist())
        missing = [p for p in lessons_assets if p not in names]
        if missing:
            raise SystemExit(f"[fail] zip 缺 asset: {zip_path} -> {missing}")
        for path, asset in lessons_assets.items():
            data = zf.read(path)
            if len(data) != int(asset["bytes"]):
                raise SystemExit(
                    f"[fail] 大小不一致: {zip_path}:{path} "
                    f"{len(data)} != {asset['bytes']}"
                )
            digest = sha256_bytes(data)
            if digest != asset["sha256"]:
                raise SystemExit(
                    f"[fail] sha256 不一致: {zip_path}:{path} "
                    f"{digest} != {asset['sha256']}"
                )


def extract_assets(manifest: dict, zip_path: Path, target_dir: Path) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        for asset in manifest.get("assets") or []:
            out = target_dir / asset["path"]
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(zf.read(asset["path"]))


def main() -> int:
    ap = argparse.ArgumentParser(description="构建本地对象存储 staging + catalog + 上传计划")
    ap.add_argument("--bundles", default="out/lesson-bundles")
    ap.add_argument("--out", default="out/cloud")
    ap.add_argument("--engine", default="knowledge/lessons/player/engine.js")
    ap.add_argument("--base-url", default="", help="CDN/对象存储域名；可留空由团队填")
    ap.add_argument("--gateway-url", default="",
                    help="CloudBase API 网关域名（签名 URL 的 host）")
    ap.add_argument("--no-prune", dest="prune", action="store_false", default=True,
                    help="保留 lessons/engine 下不在本次计划中的旧文件（默认清理）")
    args = ap.parse_args()

    bundles_dir = Path(args.bundles)
    if not bundles_dir.is_absolute():
        bundles_dir = ROOT / bundles_dir
    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = ROOT / out_dir
    engine_path = Path(args.engine)
    if not engine_path.is_absolute():
        engine_path = ROOT / engine_path

    manifests = sorted(bundles_dir.glob("*.manifest.json"))
    if not manifests:
        print(f"没有找到 manifest：{bundles_dir}")
        return 1

    lessons: list[dict] = []
    plan: list[dict] = []
    engines: dict[str, Path] = {}
    prior_lessons: dict[tuple[str, int, str], dict] = {}
    prior_engines: dict[str, dict] = {}
    catalog_path = out_dir / "catalog.json"
    if catalog_path.is_file():
        try:
            prior = json.loads(catalog_path.read_text(encoding="utf-8"))
            if isinstance(prior, dict):
                for row in prior.get("lessons") or []:
                    if isinstance(row, dict):
                        prior_lessons[(
                            str(row.get("lesson_id") or ""),
                            int(row.get("version") or 0),
                            str(row.get("lesson_key") or ""),
                        )] = row
                for row in prior.get("engines") or []:
                    if isinstance(row, dict):
                        prior_engines[str(row.get("engine_version") or "")] = row
        except (OSError, ValueError):
            pass

    for manifest_path in manifests:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        zip_path = manifest_path.with_name(
            manifest_path.name.replace(".manifest.json", ".zip")
        )
        if not zip_path.is_file():
            print(f"[skip] 缺 zip: {zip_path}")
            continue
        lesson_id = str(manifest.get("lesson_id") or "")
        version = int(manifest.get("version") or 1)
        lesson_key = str(manifest.get("lesson_key") or "")
        if not lesson_id or not lesson_key:
            print(f"[skip] manifest 缺 lesson_id/lesson_key: {manifest_path}")
            continue

        # 先验完整，再落盘；坏包不进入 staging。
        verify_zip(manifest, zip_path)

        sid = safe_id(lesson_id)
        prefix = f"lessons/{sid}/v{version}"
        keyed_prefix = f"{prefix}/{key_dir(lesson_key)}"
        target_dir = out_dir / keyed_prefix
        extract_assets(manifest, zip_path, target_dir)

        # 归档 zip 也保留一份，便于离线下载/回滚。
        zip_target = out_dir / prefix / "bundle.zip"
        zip_target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(zip_path, zip_target)

        manifest_target = target_dir / "manifest.json"
        manifest_target.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        engine_version = str(manifest.get("engine_version") or "unknown")
        if engine_version != "unknown":
            engines[engine_version] = engine_path

        assets = []
        for asset in manifest.get("assets") or []:
            local = target_dir / asset["path"]
            entry = make_entry(
                f"{keyed_prefix}/{asset['path']}", local,
                mime=asset.get("mime") or "application/octet-stream",
                cache=CACHE_IMMUTABLE, lesson_id=lesson_id, version=version,
            )
            assets.append({
                "path": asset["path"],
                "key": entry["key"],
                "sha256": entry["sha256"],
                "bytes": entry["bytes"],
                "mime": entry["mime"],
            })
            plan.append(entry)

        manifest_entry = make_entry(
            f"{keyed_prefix}/manifest.json", manifest_target,
            mime="application/json", cache=CACHE_MANIFEST,
            lesson_id=lesson_id, version=version,
        )
        plan.append(manifest_entry)

        zip_entry = make_entry(
            f"{prefix}/bundle.zip", zip_target,
            mime="application/zip", cache=CACHE_IMMUTABLE,
            lesson_id=lesson_id, version=version,
        )
        plan.append(zip_entry)

        prev_lesson = prior_lessons.get((lesson_id, version, lesson_key), {})
        preserved_status = str(prev_lesson.get("status") or "draft")
        preserved_published = bool(prev_lesson.get("published"))
        preserved_uploaded = bool(prev_lesson.get("uploaded"))
        if prev_lesson and prev_lesson.get("lesson_key") != lesson_key:
            preserved_status, preserved_published, preserved_uploaded = "draft", False, False
        lessons.append({
            "lesson_id": lesson_id,
            "version": version,
            "lesson_key": lesson_key,
            "title": manifest.get("title"),
            "subject": manifest.get("subject"),
            "stage": manifest.get("stage"),
            "grade": manifest.get("grade"),
            "chapter": manifest.get("chapter"),
            "kp_ids": manifest.get("kp_ids") or [],
            "card_id": manifest.get("card_id"),
            "card_version": manifest.get("card_version"),
            "variant": manifest.get("variant"),
            "content_type": manifest.get("content_type") or "knowledge",
            "level": manifest.get("level") or "",
            "purposes": manifest.get("purposes") or [],
            "primary_kp": manifest.get("primary_kp") or manifest.get("card_id"),
            "variant_of": manifest.get("variant_of"),
            "lesson_version": manifest.get("lesson_version") or version,
            "scene_count": manifest.get("scene_count") or 0,
            "duration_s": manifest.get("duration_s"),
            **(
                {"interactive_figure": manifest.get("interactive_figure")}
                if manifest.get("interactive_figure") not in (None, "", {})
                else {}
            ),
            "format": manifest.get("format"),
            "entry": manifest.get("entry") or "scene.js",
            "engine_version": engine_version,
            "engine_required": bool(manifest.get("engine_required")),
            "storage_prefix": f"{keyed_prefix}/",
            "manifest": manifest_entry["key"],
            "assets": assets,
            "bundle": zip_entry["key"],
            "bundle_bytes": zip_entry["bytes"],
            "bundle_sha256": zip_entry["sha256"],
            "status": preserved_status,
            "published": preserved_published,
            "uploaded": preserved_uploaded,
            **({"uploaded_at": prev_lesson.get("uploaded_at")} if prev_lesson.get("uploaded_at") else {}),
            "source": "local_staging",
        })

    engine_infos = []
    for engine_version, path in sorted(engines.items()):
        if not path.is_file():
            print(f"[warn] engine 不存在: {path}")
            continue
        target = out_dir / "engine" / engine_version / "engine.js"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        entry = make_entry(
            f"engine/{engine_version}/engine.js", target,
            mime="application/javascript", cache=CACHE_IMMUTABLE,
        )
        plan.append(entry)
        prev_engine = prior_engines.get(engine_version, {})
        engine_infos.append({
            "engine_version": engine_version,
            "key": entry["key"],
            "sha256": entry["sha256"],
            "bytes": entry["bytes"],
            "uploaded": bool(
                prev_engine.get("uploaded")
                and prev_engine.get("sha256") == entry["sha256"]
            ),
        })

    out_dir.mkdir(parents=True, exist_ok=True)
    generated_at = time.strftime("%Y-%m-%d %H:%M:%S")
    catalog = {
        "schema_version": 2,
        "generated_at": generated_at,
        "note": "本地对象存储 staging；新课件默认 draft/未发布，上传成功后由 upload_lesson_bundles.py 更新 uploaded/published/status",
        "base_url": args.base_url,
        "gateway_url": args.gateway_url,
        "engines": engine_infos,
        "lessons": lessons,
    }
    (out_dir / "catalog.json").write_text(
        json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    total_bytes = sum(item["bytes"] for item in plan)
    (out_dir / "upload-plan.json").write_text(
        json.dumps({
            "schema_version": 1,
            "generated_at": generated_at,
            "base_url": args.base_url,
            "objects": plan,
            "total_bytes": total_bytes,
        }, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    pruned = 0
    if args.prune:
        expected = {item["key"] for item in plan}
        for sub in ("lessons", "engine"):
            base = out_dir / sub
            if not base.is_dir():
                continue
            for path in base.rglob("*"):
                if path.is_file():
                    key = path.relative_to(out_dir).as_posix()
                    if key not in expected:
                        path.unlink()
                        pruned += 1
            # 自底向上删空目录
            for path in sorted(base.rglob("*"), key=lambda p: len(p.parts), reverse=True):
                if path.is_dir() and not any(path.iterdir()):
                    path.rmdir()

    (out_dir / "README.md").write_text(
        "# 云端 staging\n\n"
        "这是本地对象存储形态，不是远端 bucket。key 与 PRD 7.2 一致。\n\n"
        "```\n"
        "catalog.json\n"
        "upload-plan.json\n"
        "lessons/<safe_id>/v<version>/bundle.zip\n"
        "lessons/<safe_id>/v<version>/<lesson_key>/{manifest.json,scene.js,shell.json,meta.json[,interactive-figure.html]}\n"
        "engine/<engine_version>/engine.js\n"
        "```\n\n"
        "团队拿到对象存储后，按 upload-plan.json 的 key 原样同步；"
        "catalog 的 base_url 填 CDN/存储域名即可。\n",
        encoding="utf-8",
    )

    print(f"catalog: {out_dir / 'catalog.json'}")
    print(f"upload-plan: {out_dir / 'upload-plan.json'} ({len(plan)} objects, {total_bytes} bytes)")
    print(f"lessons: {len(lessons)}")
    print(f"engines: {len(engine_infos)}")
    if args.prune:
        print(f"pruned: {pruned} 个不在计划中的旧文件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
