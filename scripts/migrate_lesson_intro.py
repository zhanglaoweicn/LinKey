#!/usr/bin/env python3
"""为已生成的视频课件补「片头标题卡」（2026-11-17）。

背景：video_lesson 的宿主页（runtime.PAGE）最初只渲染播放器，第一帧是白屏，
学生不知道这段讲什么。新生成的课件已带 #lk-intro 片头；本脚本把同一片头
注入到历史 lesson.html（幂等：已有 #lk-intro 的跳过）。

用法：python scripts/migrate_lesson_intro.py <data_dir>
     （data_dir = 便携版/安装版的 data 目录，脚本会递归找 lesson.html）
"""
from __future__ import annotations

import html
import re
import sys
from pathlib import Path

MARKER = 'id="lk-intro"'

STYLE = """<style>
/* 片头标题卡（历史课件补丁） */
#lk-intro {
  position: absolute; top: 0; left: 50%; transform: translateX(-50%);
  width: 100%; max-width: 1280px; aspect-ratio: 16 / 9; z-index: 10;
  display: flex; flex-direction: column; justify-content: center; align-items: center;
  padding: 0 72px; text-align: center; background: #fdfcf9; pointer-events: none;
  transition: opacity .45s ease; border-bottom: 1px solid #e6decc;
}
#lk-intro.is-hidden { opacity: 0; visibility: hidden }
/* 标题锚在卡片正中；kicker / 播放提示绝对定位挂在上下，不参与居中计算 */
#lk-intro .lk-kicker {
  position: absolute; top: 30%; left: 50%; transform: translateX(-50%);
  font: 500 16px/1.4 Geist, system-ui, sans-serif; letter-spacing: .18em;
  color: #b0501e; text-transform: uppercase; white-space: nowrap;
}
#lk-intro h1 {
  margin: 0; font: 600 clamp(40px, 5.2vw, 84px)/1.22 Lora, "Songti SC", serif;
  color: #2b2622; max-width: 100%; text-wrap: balance;
}
#lk-intro .lk-hint {
  position: absolute; top: 64%; left: 50%; transform: translateX(-50%);
  font: 400 16px/1.5 Geist, system-ui, sans-serif; color: #8a857e;
  display: inline-flex; align-items: center; gap: 9px; white-space: nowrap;
}
#lk-intro .lk-play {
  width: 38px; height: 38px; border-radius: 50%;
  border: 1.5px solid #b0501e; color: #b0501e; display: inline-grid; place-items: center;
}
</style>
"""

SCRIPT = """<script>
(function () {
  var intro = document.getElementById('lk-intro');
  if (!intro) return;
  if (location.search.indexOf('frame=') >= 0 || location.search.indexOf('intro=0') >= 0) {
    intro.remove();
    return;
  }
  var hide = function () {
    intro.classList.add('is-hidden');
    window.removeEventListener('pointerdown', hide);
    window.removeEventListener('keydown', hide);
  };
  window.addEventListener('pointerdown', hide);
  window.addEventListener('keydown', hide);
})();
</script>
"""


STYLE_BLOCK = re.compile(r"<style>\s*/\* 片头标题卡（历史课件补丁） \*/.*?</style>", re.S)


def patch_page(path: Path) -> bool:
    text = path.read_text(encoding="utf-8")
    if MARKER in text:
        # 已注入过：只刷新样式块（片头文案/字号迭代时保持历史课件同步）
        new_text, n = STYLE_BLOCK.subn(STYLE, text, count=1)
        if n and new_text != text:
            path.write_text(new_text, encoding="utf-8")
            return True
        return False
    m = re.search(r"<title>(.*?)</title>", text, re.S)
    title = html.unescape(m.group(1)).strip() if m else ""
    is_zh = 'lang="zh' in text or not title
    display = title or ("视频讲解" if is_zh else "Video lesson")
    kicker = "错题讲解 · LinKey" if is_zh else "Video lesson · LinKey"
    hint = "点击画面开始播放" if is_zh else "Click to start"
    overlay = (
        f'\n<div {MARKER} role="note" aria-label="{html.escape(display)}">'
        f'<div class="lk-kicker">{kicker}</div>'
        f"<h1>{html.escape(display)}</h1>"
        f'<div class="lk-hint"><span class="lk-play">▶</span>{hint}</div>'
        "</div>\n"
    )
    if "</head>" in text:
        text = text.replace("</head>", STYLE + "</head>", 1)
    if '<div id="player"></div>' in text:
        text = text.replace('<div id="player"></div>', '<div id="player"></div>' + overlay, 1)
    else:
        return False
    if "</body>" in text:
        text = text.replace("</body>", SCRIPT + "</body>", 1)
    path.write_text(text, encoding="utf-8")
    return True


def main() -> None:
    if len(sys.argv) < 2:
        print(__doc__)
        raise SystemExit(2)
    root = Path(sys.argv[1])
    pages = sorted(root.rglob("lesson.html"))
    patched = sum(1 for p in pages if patch_page(p))
    print(f"found {len(pages)} lesson pages, patched {patched}")


if __name__ == "__main__":
    main()
