#!/usr/bin/env python3
"""把一节已生成的课件打包成可上传的 bundle。

输入：knowledge/lessons/<subject>/<card_id>/
  lesson.html  自包含播放器（回退/归档）
  scene.js     外置场景（Remotion 编译产物）
  shell.json   壳数据（标题/插图/讲解边界）
  meta.json    标题/题目/学科/时长

输出：out/lesson-bundles/<lesson_id>_v<version>.zip
  manifest.json  上架元数据（含每个文件的 sha256）
  lesson.html / scene.js / shell.json / meta.json

不包含：source/（重编译用）、node_modules、engine.js（全库共享，单独上传）。

用法：
  python scripts/package_lesson_bundle.py --lesson-dir knowledge/lessons/math/math-003
  python scripts/package_lesson_bundle.py --lesson-dir ... --lesson-id math-003:standard --version 3
  python scripts/package_lesson_bundle.py --lesson-dir ... --external-only
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
import zipfile

ROOT = Path(__file__).resolve().parent.parent
SPEC_PATH = ROOT / "vendor" / "DeepTutor" / "deeptutor" / "agents" / "video_lesson" / "lesson_spec.py"
REMOTION_PKG = ROOT / "vendor" / "DeepTutor" / "deeptutor" / "agents" / "video_lesson" / "remotion" / "package.json"
ENGINE_PATH = ROOT / "knowledge" / "lessons" / "player" / "engine.js"


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_spec_version() -> str:
    try:
        text = SPEC_PATH.read_text(encoding="utf-8")
        m = re.search(r"^SPEC_VERSION\s*=\s*(\d+)", text, re.M)
        if m:
            return m.group(1)
    except OSError:
        pass
    return "2"


def main() -> int:
    p = argparse.ArgumentParser(description="打包一节课件为上传 bundle")
    p.add_argument("--lesson-dir", required=True, help="knowledge/lessons/<subject>/<card_id>")
    p.add_argument("--lesson-id", help="默认 <card_id>:standard")
    p.add_argument("--version", type=int, default=1, help="发布版本号，默认 1")
    p.add_argument("--variant", default="standard")
    p.add_argument("--difficulty", type=int, default=2)
    p.add_argument("--out-dir", default="out/lesson-bundles")
    p.add_argument("--include-html", dest="include_html", action="store_true", default=True,
                   help="包含自包含 lesson.html（默认包含，作为回退）")
    p.add_argument("--external-only", dest="include_html", action="store_false",
                   help="不包含 lesson.html，只上传外置 scene.js/shell.json")
    p.add_argument("--card-version", help="默认用知识卡文件 sha256 前 12 位")
    p.add_argument("--engine-version", help="默认用 engine.js sha256 前 8 位")
    p.add_argument("--engine-required", action="store_true", help="manifest 标记需要共享引擎")
    args = p.parse_args()

    lesson_dir = Path(args.lesson_dir)
    if not lesson_dir.is_absolute():
        lesson_dir = ROOT / lesson_dir
    if not lesson_dir.is_dir():
        print(f"课件目录不存在：{lesson_dir}", file=sys.stderr)
        return 2

    required = ["meta.json", "scene.js", "shell.json"]
    if args.include_html:
        required.append("lesson.html")
    missing = [name for name in required if not (lesson_dir / name).is_file()]
    if missing:
        print(f"缺少文件：{missing}", file=sys.stderr)
        print("先跑：python scripts/build_builtin_lessons.py --ids <card_id> --force", file=sys.stderr)
        print("再跑：python scripts/build_builtin_player.py --ids <card_id> --force-scene", file=sys.stderr)
        return 2

    meta = read_json(lesson_dir / "meta.json")
    card_id = str(meta.get("card_id") or lesson_dir.name)
    subject = str(meta.get("subject") or lesson_dir.parent.name)
    card_path = ROOT / "knowledge" / "cards" / subject / f"{card_id}.json"
    card = read_json(card_path) if card_path.is_file() else {}

    lesson_id = args.lesson_id or f"{card_id}:{args.variant}"
    card_version = args.card_version
    if not card_version:
        card_version = f"sha256:{sha256(card_path)[:12]}" if card_path.is_file() else "unknown"

    if args.engine_version:
        engine_version = args.engine_version
    elif ENGINE_PATH.is_file():
        engine_version = f"engine-{sha256(ENGINE_PATH)[:8]}"
    else:
        engine_version = "unknown"

    try:
        remotion_version = read_json(REMOTION_PKG)["dependencies"]["remotion"]
    except Exception:
        remotion_version = "unknown"
    scene_schema_version = parse_spec_version()

    identity = {
        "card_id": card_id,
        "card_version": card_version,
        "variant": args.variant,
        "engine_version": engine_version,
        "remotion_version": remotion_version,
        "scene_schema_version": scene_schema_version,
        "style": "standard",
        "language": str(meta.get("language") or "zh"),
    }
    lesson_key = "sha256:" + sha256_text(
        json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    )

    files = ["scene.js", "shell.json", "meta.json"]
    if args.include_html:
        files.insert(0, "lesson.html")
    if (lesson_dir / "interactive-figure.html").is_file():
        files.append("interactive-figure.html")

    assets = []
    for name in files:
        path = lesson_dir / name
        assets.append({
            "path": name,
            "sha256": sha256(path),
            "bytes": path.stat().st_size,
            "mime": {
                "lesson.html": "text/html",
                "scene.js": "application/javascript",
                "shell.json": "application/json",
                "meta.json": "application/json",
                "interactive-figure.html": "text/html",
            }.get(name, "application/octet-stream"),
        })

    manifest = {
        "format": "remotion-html",
        "format_version": 1,
        "lesson_id": lesson_id,
        "version": args.version,
        "lesson_key": lesson_key,
        "title": str(meta.get("title") or card.get("title") or card_id),
        "subject": subject,
        "stage": ("senior" if "必修" in str(card.get("grade") or "") else "junior"),
        "grade": str(card.get("grade") or ""),
        "chapter": str(card.get("chapter") or ""),
        "kp_ids": list(meta.get("kp_ids") or [card_id]),
        "primary_kp": str(
            meta.get("primary_kp") or (meta.get("kp_ids") or [card_id])[0] or card_id
        ),
        "card_id": card_id,
        "card_version": card_version,
        "variant": args.variant,
        "difficulty": args.difficulty,
        "content_type": str(meta.get("content_type") or "knowledge"),
        "level": str(meta.get("level") or ""),
        "purposes": list(meta.get("purposes") or []),
        "variant_of": str(meta.get("variant_of") or "") or None,
        "lesson_version": int(meta.get("lesson_version") or 1),
        "scene_count": int(meta.get("scene_count") or 0),
        "duration_s": int(meta.get("duration_s") or 0),
        "visual_needs": card.get("visual_needs") or [],
        "tags": [t for t in [card.get("title"), card.get("chapter"), card.get("grade")] if t],
        "entry": "lesson.html" if args.include_html else "scene.js",
        "player": "remotion",
        "engine_version": engine_version,
        "engine_required": bool(args.engine_required or not args.include_html),
        "remotion_version": remotion_version,
        "scene_schema_version": scene_schema_version,
        "assets": assets,
        "size_bytes": sum(a["bytes"] for a in assets),
        **(
            {"interactive_figure": meta.get("interactive_figure")}
            if isinstance(meta.get("interactive_figure"), (dict, str))
            else {}
        ),
        "ai_disclaimer": "AI 生成，仅供学习参考",
        "source": {
            "pipeline": "video_lesson",
            "packaged_by": "scripts/package_lesson_bundle.py",
        },
    }

    out_dir = Path(args.out_dir)
    if not out_dir.is_absolute():
        out_dir = ROOT / out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_id = lesson_id.replace(":", "_").replace("/", "_")
    zip_path = out_dir / f"{safe_id}_v{args.version}.zip"

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
        for name in files:
            zf.write(lesson_dir / name, arcname=name)

    manifest_path = out_dir / f"{safe_id}_v{args.version}.manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(json.dumps({
        "ok": True,
        "lesson_id": lesson_id,
        "version": args.version,
        "lesson_key": lesson_key,
        "zip": str(zip_path),
        "zip_bytes": zip_path.stat().st_size,
        "manifest": str(manifest_path),
        "assets": assets,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
