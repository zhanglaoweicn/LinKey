#!/usr/bin/env python3
"""修正历史视频课件片头标题的字号（2026-11-26）。

背景：片头模板原来用 `clamp(56px, 6.6vw, 92px)` 定义标题字号。窗口里的播放器
较窄时字号取下限、标题一行放得下；全屏后 vw 变大，标题会被挤成「…求 / 法」
这种孤字换行。这里把片头 h1 改成 `clamp(40px, 5.2vw, 84px)` 并允许均衡换行，
只改这一条 CSS，不动课件逻辑与画面内容。

用法：
  python scripts/fix_lesson_intro_title.py data-home            # 预演
  python scripts/fix_lesson_intro_title.py data-home --apply    # 写入（留 .bak）

幂等：已经是新字号的 lesson.html 直接跳过。
"""
from __future__ import annotations

import sys
from pathlib import Path

OLD_FONT = 'font: 600 clamp(56px, 6.6vw, 92px)/1.22 Lora, "Songti SC", serif;'
OLD_MAX = "max-width: 22em;"
NEW_FONT = 'font: 600 clamp(40px, 5.2vw, 84px)/1.22 Lora, "Songti SC", serif;'
NEW_MAX = "max-width: 100%; text-wrap: balance;"


def patch(path: Path) -> bool:
    text = path.read_text(encoding="utf-8", errors="replace")
    if OLD_FONT not in text:
        return False
    text = text.replace(OLD_FONT, NEW_FONT)
    if OLD_MAX in text:
        text = text.replace(OLD_MAX, NEW_MAX)
    backup = path.with_suffix(path.suffix + ".bak-intro")
    if not backup.exists():
        backup.write_text(path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
    path.write_text(text, encoding="utf-8")
    return True


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    root = Path(argv[1]).resolve()
    apply = "--apply" in argv[2:]
    if not root.exists():
        print(f"目录不存在：{root}")
        return 2
    changed = skipped = 0
    for path in sorted(root.rglob("lesson.html")):
        if patch(path) if apply else OLD_FONT in path.read_text(encoding="utf-8", errors="replace"):
            changed += 1
            print(("已修正" if apply else "待修正") + f"：{path}")
        else:
            skipped += 1
    verb = "已修正" if apply else "待修正"
    print(f"\n{verb} {changed} 个，跳过 {skipped} 个" + ("" if apply else "（预演，加 --apply 写入）"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
