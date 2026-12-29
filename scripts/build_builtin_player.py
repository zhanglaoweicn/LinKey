#!/usr/bin/env python3
"""内置微课播放器外置打包（Phase 4b，带音频旁白）。

自包含 lesson.html（每课重复 ~0.6MB 播放器引擎）改造成外置三件套：
    knowledge/lessons/player/engine.js           共享引擎，全库一次（~0.85MB）
    knowledge/lessons/<subject>/<card>/scene.js  场景 + 旁白音频（音频为主）
    knowledge/lessons/<subject>/<card>/shell.json 壳数据（标题/讲解边界/插图）
自包含 lesson.html 保留原地：单课归档 + 编译失败课的回退。

source 归档（Lesson.tsx + voice.ts）落在每课 source/ 下，仅供重编译；
打包管线排除 source/，不进安装包。

用法：
  --ids math-003,math-011     只处理这些卡（默认 manifest 全量）
  --force-engine              引擎已存在也重编（kit/依赖升级后）
  --force-scene               场景已存在也重编
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LESSONS_DIR = ROOT / "knowledge" / "lessons"
MANIFEST_PATH = LESSONS_DIR / "manifest.json"
ENGINE_PATH = LESSONS_DIR / "player" / "engine.js"
EXTERNALIZE_MJS = (
    ROOT / "vendor" / "DeepTutor" / "deeptutor" / "agents" / "video_lesson" / "remotion" / "externalize.mjs"
)
REMOTION_RUNTIME = EXTERNALIZE_MJS.parent  # 自带 node_modules（react/remotion/esbuild）
TURNS_BASE = ROOT / "data-home" / "data" / "user" / "workspace" / "chat" / "video_lesson"


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def find_source_dir(title: str, question: str) -> Path | None:
    """按 meta 标题/题干相似度在 data-home turn 目录里找这节课的 source。"""
    best: tuple[float, Path] | None = None
    for d in sorted(TURNS_BASE.glob("turn_*/")):
        m = d / "artifacts" / "meta.json"
        if not (d / "source" / "Lesson.tsx").is_file():
            continue
        try:
            tm = load_json(m)
        except Exception:
            continue
        sim = max(
            difflib.SequenceMatcher(None, title, tm.get("title", "")).ratio(),
            difflib.SequenceMatcher(None, question[:200], str(tm.get("question", ""))[:200]).ratio(),
        )
        if best is None or sim > best[0]:
            best = (sim, d)
    return best[1] if best and best[0] >= 0.9 else None


def extract_shell_data(lesson_html_path: Path, meta: dict) -> dict:
    """从自包含 lesson.html 提取壳数据：插图 data URI + 讲解边界条目。"""
    html = lesson_html_path.read_text(encoding="utf-8")
    ill = re.search(r"window\.__LK_ILLUSTRATION__ = (null|\"data:[^\"]+\")", html)
    illustration = None
    if ill and ill.group(1) != "null":
        illustration = json.loads(ill.group(1))
    limits: list[str] = []
    lm = re.search(
        r'<div id="lk-limits"><b>[^<]*</b><ul>((?:<li>[^<]*</li>)+)</ul></div>', html
    )
    if lm:
        limits = re.findall(r"<li>([^<]*)</li>", lm.group(1))
    return {
        "title": meta.get("title", ""),
        "language": meta.get("language", "zh"),
        "limits": limits,
        "illustration": illustration,
        **(
            {"interactive_figure": meta.get("interactive_figure")}
            if isinstance(meta.get("interactive_figure"), dict)
            or isinstance(meta.get("interactive_figure"), str)
            else {}
        ),
    }


def run_node(args: list[str]) -> dict:
    proc = subprocess.run(
        ["node", str(EXTERNALIZE_MJS), *args],
        capture_output=True,
        text=True,
        timeout=600,
    )
    lines = [ln for ln in (proc.stdout or "").strip().splitlines() if ln.strip()]
    try:
        data = json.loads(lines[-1]) if lines else {}
    except json.JSONDecodeError:
        data = {}
    if not data.get("ok"):
        detail = (proc.stdout or "") + (proc.stderr or "")
        raise RuntimeError(f"externalize {' '.join(args[:2])} failed: {detail[-1200:]}")
    return data


def main() -> int:
    p = argparse.ArgumentParser(description="内置微课外置打包（Phase 4b）")
    p.add_argument("--ids", help="逗号分隔的卡 id（默认 manifest 全量）")
    p.add_argument("--force-engine", action="store_true")
    p.add_argument("--force-scene", action="store_true")
    p.add_argument("--skip-source", action="store_true", help="不归档 Lesson.tsx/voice.ts")
    args = p.parse_args()

    manifest = load_json(MANIFEST_PATH)
    lessons = manifest.get("lessons", {})
    if args.ids:
        ids = [i.strip() for i in args.ids.split(",") if i.strip()]
        missing = [i for i in ids if i not in lessons]
        if missing:
            print(f"manifest 中不存在的 id: {missing}")
            return 1
        targets = {i: lessons[i] for i in ids}
    else:
        targets = lessons

    # 1) 共享引擎
    ENGINE_PATH.parent.mkdir(parents=True, exist_ok=True)
    if ENGINE_PATH.is_file() and not args.force_engine:
        engine_bytes = ENGINE_PATH.stat().st_size
        print(f"[skip] engine.js 已存在 ({engine_bytes:,} B)")
    else:
        engine_bytes = run_node(
            ["engine", "--runtime", str(REMOTION_RUNTIME), "--out", str(ENGINE_PATH)]
        )["bytes"]
        print(f"[OK] engine.js {engine_bytes:,} B")

    # 2) 逐课场景
    ok = fallback = 0
    scene_total = 0
    for cid, entry in targets.items():
        card_dir = LESSONS_DIR / entry["subject"] / cid
        lesson_html = card_dir / "lesson.html"
        meta_path = card_dir / "meta.json"
        if not (lesson_html.is_file() and meta_path.is_file()):
            print(f"[skip] {cid} 缺 lesson.html/meta.json")
            continue
        meta = load_json(meta_path)
        scene_path = card_dir / "scene.js"

        if not args.skip_source and not (card_dir / "source" / "Lesson.tsx").is_file():
            src = find_source_dir(meta.get("title", ""), meta.get("question", ""))
            if src:
                (card_dir / "source").mkdir(exist_ok=True)
                for name in (
                    "Lesson.tsx", "voice.ts", "lesson-spec.json", "lesson-plan.json",
                    "scene_spec.tsx", "kit.tsx", "figures.tsx", "china_outline.json",
                ):
                    if (src / "source" / name).is_file():
                        shutil.copy2(src / "source" / name, card_dir / "source" / name)
                print(f"[src] {cid} <- {src.name}")
            else:
                print(f"[warn] {cid} 未找到生成源码（场景仍可编译？否——跳过）")
                fallback += 1
                continue

        if scene_path.is_file() and not args.force_scene:
            scene_bytes = scene_path.stat().st_size
            print(f"[skip] {cid} scene.js 已存在 ({scene_bytes:,} B)")
        else:
            try:
                data = run_node(
                    [
                        "scene",
                        "--runtime", str(REMOTION_RUNTIME),
                        "--lesson", str(card_dir / "source" / "Lesson.tsx"),
                        "--voice", str(card_dir / "source" / "voice.ts"),
                        "--out", str(scene_path),
                    ]
                )
                scene_bytes = data["bytes"]
            except Exception as exc:
                print(f"[fallback] {cid} 场景编译失败，保留自包含 lesson.html: {exc}")
                fallback += 1
                continue

        shell = extract_shell_data(lesson_html, meta)
        (card_dir / "shell.json").write_text(
            json.dumps(shell, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        entry["scene_bytes"] = scene_bytes
        entry["external"] = True
        scene_total += scene_bytes
        ok += 1
        print(f"[OK] {cid} scene.js {scene_bytes:,} B  "
              f"(自包含 {entry.get('bytes', 0):,} B)")

    manifest["externalized_at"] = time.strftime("%Y-%m-%d %H:%M")
    manifest["engine_bytes"] = engine_bytes
    MANIFEST_PATH.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8"
    )

    self_total = sum(int(e.get("bytes") or 0) for e in targets.values())
    print(
        f"\n完成 {ok} 课外置化，{fallback} 课回退自包含。"
        f"引擎 {engine_bytes:,} B（一次）；"
        f"场景合计 {scene_total:,} B；自包含合计 {self_total:,} B；"
        f"外置包 = {engine_bytes + scene_total:,} B"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
