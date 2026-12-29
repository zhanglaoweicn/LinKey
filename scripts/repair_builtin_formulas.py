#!/usr/bin/env python3
"""Convert legacy LaTeX formula blocks in built-in lessons to plain math.

The Remotion Formula renderer supports plain text with ``^``/``_`` scripts,
not LaTeX. Older generated lessons sometimes contain ``\\times``, ``\\text{}``
or ``\\sqrt{}`` in formula blocks, which display literally to learners. This
script rewrites only formula blocks in archived ``source/lesson-spec.json``
files; recompile affected scenes afterwards with::

    python scripts/build_builtin_player.py --ids <ids> --force-scene

Usage:
    python scripts/repair_builtin_formulas.py --dry-run
    python scripts/repair_builtin_formulas.py --write
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LESSONS_DIR = ROOT / "knowledge" / "lessons"

_COMMAND_MAP = {
    r"\rightleftharpoons": "⇌",
    r"\Leftrightarrow": "⇔",
    r"\Rightarrow": "⇒",
    r"\rightarrow": "→",
    r"\leftrightarrow": "↔",
    r"\times": "×",
    r"\cdot": "·",
    r"\approx": "≈",
    r"\neq": "≠",
    r"\pm": "±",
    r"\parallel": "∥",
    r"\sim": "~",
    r"\to": "→",
    r"\div": "÷",
    r"\uparrow": "↑",
    r"\downarrow": "↓",
    r"\cdots": "…",
    r"\quad": "  ",
    r"\,": "",
    r"\;": "",
    r"\:": "",
    r"\!": "",
    r"\ ": " ",
}
_SUPERS = str.maketrans("0123456789n", "⁰¹²³⁴⁵⁶⁷⁸⁹ⁿ")
_TEXT_RE = re.compile(r"\\text\{([^{}]*)\}")
_XARROW_RE = re.compile(r"\\xrightarrow\{([^{}]*)\}")
_SQRT_RE = re.compile(r"\\sqrt(?:\[([^\]]+)\])?\{([^{}]*)\}")


def latex_to_plain(text: str) -> str:
    """Convert common school-math LaTeX to the renderer's plain notation."""
    out = str(text or "")
    out = _TEXT_RE.sub(r"\1", out)
    while _XARROW_RE.search(out):
        out = _XARROW_RE.sub(lambda m: f"→({m.group(1)})", out, count=1)

    def _sqrt(match: re.Match[str]) -> str:
        index, body = match.group(1), match.group(2)
        if not index:
            return f"√({body})"
        if index == "3":
            return f"∛({body})"
        if len(index) == 1 and index.isalnum():
            return f"{index.translate(_SUPERS)}√({body})"
        return f"√[{index}]({body})"

    while _SQRT_RE.search(out):
        out = _SQRT_RE.sub(_sqrt, out, count=1)
    for command in sorted(_COMMAND_MAP, key=len, reverse=True):
        out = out.replace(command, _COMMAND_MAP[command])
    return re.sub(r"[ \t]{2,}", " ", out).strip()


def repair_lesson_spec(path: Path) -> list[tuple[str, str, str]]:
    """Return ``(scene_path, before, after)`` changes for one lesson-spec file."""
    data = json.loads(path.read_text(encoding="utf-8"))
    changes: list[tuple[str, str, str]] = []
    for scene_index, scene in enumerate(data.get("scenes") or []):
        if not isinstance(scene, dict):
            continue
        for block_index, block in enumerate(scene.get("blocks") or []):
            if not isinstance(block, dict) or str(block.get("type") or "").lower() != "formula":
                continue
            before = str(block.get("latex") or "")
            if "\\" not in before:
                continue
            after = latex_to_plain(before)
            if after and after != before and "\\" not in after:
                block["latex"] = after
                changes.append(
                    (f"scenes[{scene_index}].blocks[{block_index}]", before, after)
                )
    if changes:
        path.write_text(
            json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
        )
    return changes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="rewrite lesson-spec.json")
    parser.add_argument("--dry-run", action="store_true", help="print changes only")
    args = parser.parse_args()
    if not args.write and not args.dry_run:
        args.dry_run = True

    changed_ids: list[str] = []
    skipped: list[tuple[str, str]] = []
    for path in sorted(LESSONS_DIR.glob("*/*/source/lesson-spec.json")):
        card_id = path.parents[1].name
        # Parse before writing only in write mode; dry-run works on a copy.
        data = json.loads(path.read_text(encoding="utf-8"))
        temp_changes: list[tuple[str, str, str]] = []
        for scene_index, scene in enumerate(data.get("scenes") or []):
            if not isinstance(scene, dict):
                continue
            for block_index, block in enumerate(scene.get("blocks") or []):
                if not isinstance(block, dict) or str(block.get("type") or "").lower() != "formula":
                    continue
                before = str(block.get("latex") or "")
                if "\\" not in before:
                    continue
                after = latex_to_plain(before)
                if after and after != before and "\\" not in after:
                    temp_changes.append(
                        (f"scenes[{scene_index}].blocks[{block_index}]", before, after)
                    )
                else:
                    skipped.append((card_id, before))
        if not temp_changes:
            continue
        changed_ids.append(card_id)
        if args.dry_run:
            print(f"[{card_id}]")
            for location, before, after in temp_changes:
                print(f"  {location}: {before!r} -> {after!r}")
        else:
            data_path = path
            changed = repair_lesson_spec(data_path)
            if changed != temp_changes:
                print(f"[warn] {card_id} changed between scan and write")
    if skipped:
        print("\n未能自动转换（保留原样，需人工核对）:")
        for card_id, before in skipped:
            print(f"  {card_id}: {before!r}")
    if args.write and changed_ids:
        print("\n需重编译场景的 ids:")
        print(",".join(changed_ids))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
