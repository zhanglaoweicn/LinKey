#!/usr/bin/env python3
"""Backfill card_version and real scene chapters into existing lesson meta.json.

Safe and idempotent: only fills fields that are missing. Chapters are derived
from the archived source/lesson-spec.json scenes plus source/voice.ts frame
counts using the same duration contract as the Remotion build (max(planned,
LEAD 10 + audio frames + TAIL 20) at 30 fps).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
LESSONS = ROOT / "knowledge" / "lessons"
CARDS = ROOT / "knowledge" / "cards"
MANIFEST = LESSONS / "manifest.json"


def load_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def card_version(subject: str, cid: str) -> str:
    path = CARDS / subject / f"{cid}.json"
    if not path.is_file():
        return "unknown"
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def voice_frames(voice_ts: Path) -> dict[str, int]:
    if not voice_ts.is_file():
        return {}
    text = voice_ts.read_text(encoding="utf-8", errors="replace").strip()
    text = re.sub(r"^export\s+const\s+VOICE\s*=\s*", "", text)
    text = text.rstrip(";").strip()
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, int] = {}
    for key, clip in data.items():
        if isinstance(clip, dict):
            try:
                out[str(key)] = max(0, int(clip.get("frames") or 0))
            except (TypeError, ValueError):
                out[str(key)] = 0
    return out


def chapters_from_source(lesson_dir: Path, existing_duration: int) -> list[dict[str, Any]]:
    spec = load_json(lesson_dir / "source" / "lesson-spec.json")
    if not isinstance(spec, dict):
        return []
    scenes = spec.get("scenes")
    if not isinstance(scenes, list) or not scenes:
        return []
    frames_by_voice = voice_frames(lesson_dir / "source" / "voice.ts")
    cursor = 0
    out: list[dict[str, Any]] = []
    for index, scene in enumerate(scenes):
        if not isinstance(scene, dict):
            continue
        try:
            planned = max(1, int(scene.get("frames") or 180))
        except (TypeError, ValueError):
            planned = 180
        voice = str(scene.get("voice") or "")
        audio = frames_by_voice.get(voice, 0)
        duration = max(planned, 10 + audio + 20) if audio else planned
        title = str(scene.get("heading") or "").strip() or f"第 {index + 1} 幕"
        out.append({
            "index": index + 1,
            "title": title[:32],
            "start_s": round(cursor / 30),
            "frame": cursor,
        })
        cursor += duration
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Backfill meta.card_version and meta.chapters")
    ap.add_argument("--force", action="store_true", help="overwrite existing chapters/card_version")
    args = ap.parse_args()
    manifest = load_json(MANIFEST, {}) or {}
    lessons = manifest.get("lessons") or {}
    touched = chapters_added = versions_added = 0
    for cid, entry in lessons.items():
        if not isinstance(entry, dict):
            continue
        subject = str(entry.get("subject") or "")
        lesson_dir = LESSONS / subject / str(cid)
        meta_path = lesson_dir / "meta.json"
        if not meta_path.is_file():
            continue
        meta = load_json(meta_path, {}) or {}
        if not isinstance(meta, dict):
            continue
        changed = False
        version = card_version(subject, str(cid))
        if version != "unknown" and (args.force or not meta.get("card_version")):
            meta["card_version"] = version
            entry["card_version"] = version
            versions_added += 1
            changed = True
        if args.force or not meta.get("chapters"):
            chapters = chapters_from_source(lesson_dir, int(meta.get("duration_s") or 0))
            if chapters:
                meta["chapters"] = chapters
                chapters_added += 1
                changed = True
        if changed:
            meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
            touched += 1
    if touched:
        MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"lessons={len(lessons)} meta_updated={touched} chapters_added={chapters_added} versions_added={versions_added}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
