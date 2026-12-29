#!/usr/bin/env python3
"""单幕修订工具：改一幕大纲 → 只重配这一幕旁白 → 重建微课并升版本。

适用目录：
  knowledge/lessons/<subject>/<card_id>/   （内置/云端工厂归档课）
  data-home/.../video_lesson/<turn_id>/    （生成的题目课件，有 artifacts/ 时自动识别）

用法：
  python scripts/revise_lesson_scene.py --lesson-dir knowledge/lessons/math/math-003 --show
  python scripts/revise_lesson_scene.py --lesson-dir knowledge/lessons/math/math-003 \
      --scene 2 --heading "先看符号" --kicker "关键一步"
  python scripts/revise_lesson_scene.py --lesson-dir knowledge/lessons/math/math-003 \
      --scene 2 --voiceover "新的旁白文本" --note "第2幕改写"
  python scripts/revise_lesson_scene.py --lesson-dir ... --scene 2 --heading ... --no-build

说明：
- 只改一幕时，其余幕的旁白音频直接复用 source/voice.ts 里已有 clip；
  只有旁白文本变化的幕会重新调用 TTS。
- 未改旁白时（只改 heading/kicker）完全不调用 TTS。
- 默认重建 lesson.html（需要 Node/Remotion 可运行）；`--no-build` 只更新
  source/lesson-spec.json / source/voice.ts / source/lesson-plan.json 与 meta 版本号。
- 内置课外置 scene.js 可加 `--externalize`：重建后调用 build_builtin_player.py 重编场景。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
VENDOR = ROOT / "vendor" / "DeepTutor"
if str(VENDOR) not in sys.path:
    sys.path.insert(0, str(VENDOR))


def _platform_message(message: str) -> None:
    print(message, file=sys.stderr)


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )


def _resolve_paths(lesson_dir: Path) -> tuple[Path, Path, Path]:
    """Return (source_dir, html_path, meta_path) for turn dirs or archived lessons."""
    artifacts = lesson_dir / "artifacts"
    if artifacts.is_dir():
        return (
            lesson_dir / "source",
            artifacts / "lesson.html",
            artifacts / "meta.json",
        )
    source = lesson_dir / "source"
    if (source / "lesson-spec.json").is_file():
        return source, lesson_dir / "lesson.html", lesson_dir / "meta.json"
    return lesson_dir, lesson_dir / "lesson.html", lesson_dir / "meta.json"


def _print_diagnostics(items: list[dict[str, Any]], *, prefix: str = "") -> None:
    for item in items:
        severity = str(item.get("severity") or "info")
        code = str(item.get("code") or "")
        message = str(item.get("message") or "")
        scene_index = item.get("scene_index")
        where = f" 第{scene_index}幕" if scene_index else ""
        print(f"[{prefix}{severity}] {code}{where}: {message}")


def main() -> int:
    ap = argparse.ArgumentParser(description="改一幕大纲并局部重建微课")
    ap.add_argument("--lesson-dir", required=True, help="课件目录（knowledge/lessons/<subject>/<id> 或 turn 目录）")
    ap.add_argument("--scene", help="1 起的幕序号，或 scene_id / narration id")
    ap.add_argument("--voiceover", help="新的旁白文本（会触发该幕重新配音）")
    ap.add_argument("--heading", help="新的幕标题")
    ap.add_argument("--kicker", help="新的幕小标签/用途")
    ap.add_argument("--note", default="", help="修订说明，写入 meta.revision_note")
    ap.add_argument("--language", default="", help="语言代码，默认读 meta.language（zh/en）")
    ap.add_argument("--show", action="store_true", help="只打印当前大纲与校验结果，不修改")
    ap.add_argument("--no-build", action="store_true", help="只更新 source 与 meta，不重建 lesson.html")
    ap.add_argument("--externalize", action="store_true", help="重建后重编内置课外置 scene.js")
    ap.add_argument("--force", action="store_true", help="内容门禁有 error 也继续")
    ap.add_argument("--timeout", type=int, default=600, help="构建超时秒数")
    args = ap.parse_args()

    from deeptutor.agents.video_lesson.content_check import check_content
    from deeptutor.agents.video_lesson.lesson_plan import (
        apply_scene_edit,
        describe_plan,
        plan_from_spec,
        validate_plan,
    )
    from deeptutor.agents.video_lesson.lesson_spec import normalize_lesson_spec
    from deeptutor.agents.video_lesson.narration import (
        NarrationLine,
        clips_from_voice_module,
        estimate,
        narrate,
        voice_module,
    )

    lesson_dir = Path(args.lesson_dir)
    if not lesson_dir.is_absolute():
        lesson_dir = ROOT / lesson_dir
    if not lesson_dir.is_dir():
        _platform_message(f"课件目录不存在：{lesson_dir}")
        return 2
    source_dir, html_path, meta_path = _resolve_paths(lesson_dir)
    spec_path = source_dir / "lesson-spec.json"
    if not spec_path.is_file():
        _platform_message(f"找不到 scene-spec：{spec_path}")
        return 2

    meta = _load_json(meta_path) if meta_path.is_file() else {}
    if not isinstance(meta, dict):
        meta = {}
    language = str(args.language or meta.get("language") or "zh")

    normalized = normalize_lesson_spec(_load_json(spec_path))
    if normalized.spec is None:
        _print_diagnostics(
            [item.as_dict() for item in normalized.diagnostics], prefix="error "
        )
        return 1
    spec = normalized.spec

    def build_plan(current_spec: dict[str, Any]) -> dict[str, Any]:
        plan = plan_from_spec(
            current_spec,
            language=language,
            title=str(meta.get("title") or current_spec.get("title") or ""),
            summary=str(meta.get("summary") or current_spec.get("summary") or ""),
        )
        plan["diagnostics"] = validate_plan(plan)
        return plan

    if args.show:
        plan = build_plan(spec)
        print(describe_plan(plan))
        diags = plan.get("diagnostics") or []
        if diags:
            print()
            _print_diagnostics(diags)
        return 0

    baseline_content = check_content(spec, question=str(meta.get("question") or ""))
    baseline_keys = {
        (str(item.get("code") or ""), str(item.get("message") or ""))
        for item in baseline_content
    }

    if not args.scene:
        _platform_message("缺少 --scene（1 起的序号，或 scene_id / narration id）")
        return 2
    if args.voiceover is None and args.heading is None and args.kicker is None:
        _platform_message("没有要修改的字段：请提供 --voiceover / --heading / --kicker 之一")
        return 2

    try:
        edited_raw, changes = apply_scene_edit(
            spec,
            scene=args.scene,
            voiceover=args.voiceover,
            heading=args.heading,
            kicker=args.kicker,
        )
    except ValueError as exc:
        _platform_message(str(exc))
        return 1
    if not changes:
        print(json.dumps({"ok": True, "changed": [], "message": "内容没有变化"}, ensure_ascii=False))
        return 0

    renormalized = normalize_lesson_spec(edited_raw)
    if renormalized.spec is None:
        _print_diagnostics(
            [item.as_dict() for item in renormalized.diagnostics], prefix="error "
        )
        return 1
    spec = renormalized.spec
    for diag in renormalized.diagnostics:
        if diag.severity == "error":
            _print_diagnostics([diag.as_dict()], prefix="error ")

    content_diags = check_content(spec, question=str(meta.get("question") or ""))
    content_errors = [
        item
        for item in content_diags
        if str(item.get("severity") or "error") == "error"
        and (str(item.get("code") or ""), str(item.get("message") or ""))
        not in baseline_keys
    ]
    if content_errors:
        _print_diagnostics(content_errors, prefix="gate ")
        if not args.force:
            _platform_message("本次修改引入了新的内容门禁错误（可修正文案或加 --force）")
            return 1

    plan = build_plan(spec)

    # --- 旁白音频：复用已有 clip，只重配文本变化的幕 -------------------------
    voice_path = source_dir / "voice.ts"
    clips = {}
    if voice_path.is_file():
        clips = clips_from_voice_module(voice_path.read_text(encoding="utf-8"))
    narration_map = {
        str(item.get("id")): str(item.get("text") or "")
        for item in (spec.get("narration") or [])
        if isinstance(item, dict) and str(item.get("id") or "").strip()
    }
    re_voice: list[NarrationLine] = []
    changed_voice_ids = {
        str(change.get("scene_id") or "")
        for change in changes
        if change.get("field") == "voiceover"
    }
    for sid, text in narration_map.items():
        existing = clips.get(sid)
        if sid in changed_voice_ids and (existing is None or existing.text != text):
            re_voice.append(NarrationLine(sid, text))
        elif existing is None:
            clips[sid] = estimate(text, language)
        elif existing.text != text:
            # 文本与现有音频不一致（例如历史上手动改过 spec）时也重配，
            # 避免字幕/声音对不上。
            re_voice.append(NarrationLine(sid, text))

    voiced_count = 0
    if re_voice:
        new_clips = asyncio.run(narrate(re_voice, language, {}))
        clips.update(new_clips)
        voiced_count = len(re_voice)

    from deeptutor.agents.video_lesson.beats import stamp_beats

    beat_diags = stamp_beats(spec, clips)
    for diag in beat_diags:
        item = diag.as_dict() if hasattr(diag, "as_dict") else dict(diag)
        if str(item.get("severity") or "") in {"error", "warn"}:
            _print_diagnostics([item], prefix="beat ")

    source_dir.mkdir(parents=True, exist_ok=True)
    _write_json(spec_path, spec)
    voice_path.write_text(voice_module(clips), encoding="utf-8")
    _write_json(source_dir / "lesson-plan.json", plan)

    if not args.no_build:
        from deeptutor.agents.video_lesson.capability import _chapters_from_build
        from deeptutor.agents.video_lesson.probe import probe_workdir, write_probe
        from deeptutor.agents.video_lesson.runtime import (
            build_lesson,
            prepare_workdir_spec,
            write_page,
        )
        from deeptutor.agents.video_lesson.timeline import (
            compile_lesson_timeline,
            write_timeline,
        )

        lesson = prepare_workdir_spec(source_dir, spec, voice=voice_module(clips))
        timeline = compile_lesson_timeline(spec, clips)
        write_timeline(source_dir / "lesson-timeline.json", timeline)
        timeline_errors = timeline.error_messages()
        if timeline_errors:
            _platform_message("时间轴检查未通过：" + "; ".join(timeline_errors[:3]))
            return 1
        probe = probe_workdir(source_dir, spec, timeline_errors=timeline_errors)
        write_probe(source_dir / "lesson-probe.json", probe)
        try:
            build = asyncio.run(
                build_lesson(
                    lesson, source_dir / "player.js", timeout_s=float(args.timeout)
                )
            )
        except Exception as exc:  # noqa: BLE001
            _platform_message(f"构建失败：{exc}")
            return 1
        if not build.ok:
            _platform_message(
                "构建失败：" + "; ".join((build.errors or [build.stage])[:5])
            )
            return 1
        title = str(meta.get("title") or spec.get("title") or "")
        write_page(
            source_dir / "player.js",
            html_path,
            title=title,
            language=language,
            limits=list(meta.get("model_limits") or []),
        )
        try:
            (source_dir / "player.js").unlink()
        except OSError:
            pass

        chapters = _chapters_from_build(build.scenes)
        frames = max((f.get("frame", 0) for f in (build.frames or [])), default=0) + 1
        seconds = round(frames / 30)
        plan["total_duration_s"] = float(seconds)
        plan["diagnostics"] = validate_plan(plan)
        _write_json(source_dir / "lesson-plan.json", plan)

        meta["duration_s"] = seconds
        meta["chapters"] = chapters
        meta["scene_count"] = len(chapters)
        meta["lesson_version"] = int(meta.get("lesson_version") or 1) + 1
        meta["plan_version"] = "sha256:" + hashlib.sha256(
            (source_dir / "lesson-plan.json").read_bytes()
        ).hexdigest()[:12]
        meta["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        if args.note.strip():
            meta["revision_note"] = args.note.strip()[:200]
        _write_json(meta_path, meta)

        if args.externalize:
            cid = str(meta.get("card_id") or "").strip()
            if not cid:
                _platform_message("--externalize 需要 meta.card_id")
                return 1
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts" / "build_builtin_player.py"),
                    "--ids",
                    cid,
                    "--force-scene",
                ],
                cwd=str(ROOT),
            )
            if proc.returncode != 0:
                return proc.returncode
    else:
        meta["lesson_version"] = int(meta.get("lesson_version") or 1) + 1
        meta["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        if args.note.strip():
            meta["revision_note"] = args.note.strip()[:200]
        if meta:
            _write_json(meta_path, meta)

    print(
        json.dumps(
            {
                "ok": True,
                "lesson_dir": str(lesson_dir),
                "changed": changes,
                "revoice_count": voiced_count,
                "lesson_version": int(meta.get("lesson_version") or 1),
                "plan_version": str(meta.get("plan_version") or ""),
                "built": not args.no_build,
                "plan_diagnostics": plan.get("diagnostics") or [],
            },
            ensure_ascii=False,
            indent=1,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
