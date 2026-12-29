# -*- coding: utf-8 -*-
"""安装器品牌资源生成（2026-12-10）：图标 / 欢迎页 / 页眉图。

为什么要有这个脚本：NSIS 的默认图标是 `Contrib\\Graphics\\Icons\\modern-install.ico`
（蓝黄地球 + 盾牌，带 "NSIS" 字样）。不显式指定 MUI_ICON，用户下载到的
LinKey-Setup.exe 就会显示那个小人书图标，跟应用图标完全不是一回事——看起来
像拿别人的安装包改了个名字，信任度直接打折。

产物：
    src-tauri/icons/installer.ico      安装器 exe / 向导窗口 / 卸载器图标（16–256 多尺寸）
    scripts/installer/assets/welcome.bmp  欢迎页与完成页侧栏（164×314，24 位）
    scripts/installer/assets/header.bmp   各向导页页眉图（150×57，24 位）

素材取自 src-tauri/icons/icon.png（512，深海军蓝圆角底 + 蓝色缎带）。
MUI2 对位图有硬性尺寸要求，改尺寸会花屏，别动 BMP 的宽高。

用法：python scripts/make_installer_assets.py
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent.parent
SRC_ICON = ROOT / "src-tauri" / "icons" / "icon.png"
ICON_OUT = ROOT / "src-tauri" / "icons" / "installer.ico"
ASSET_DIR = ROOT / "scripts" / "installer" / "assets"

BG_TOP = (7, 11, 51)      # #070B33
BG_BOTTOM = (16, 26, 82)  # #101A52
ACCENT = (46, 123, 255)   # #2E7BFF
TEXT_DIM = (157, 176, 230)

FONT_BOLD = "C:/Windows/Fonts/segoeuib.ttf"
FONT_CN = "C:/Windows/Fonts/msyh.ttc"


def _font(path: str, size: int) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(path, size)
    except OSError:  # 换机器时字体不在，退回默认位图字体（难看但不炸）
        return ImageFont.load_default()


def _gradient(size: tuple[int, int]) -> Image.Image:
    w, h = size
    img = Image.new("RGB", size)
    draw = ImageDraw.Draw(img)
    for y in range(h):
        t = y / max(h - 1, 1)
        draw.line(
            [(0, y), (w, y)],
            fill=tuple(int(a + (b - a) * t) for a, b in zip(BG_TOP, BG_BOTTOM)),
        )
    return img


def _glow(size: tuple[int, int], center: tuple[int, int], radius: int) -> Image.Image:
    """logo 背后的一团蓝色辉光——纯色底会显得很"安装器默认皮肤"。"""
    layer = Image.new("L", size, 0)
    draw = ImageDraw.Draw(layer)
    steps = 26
    for i in range(steps, 0, -1):
        r = int(radius * i / steps)
        alpha = int(46 * (1 - i / steps) ** 1.6)
        draw.ellipse(
            [center[0] - r, center[1] - r, center[0] + r, center[1] + r], fill=alpha
        )
    layer = layer.filter(ImageFilter.GaussianBlur(radius // 6))
    glow = Image.new("RGB", size, ACCENT)
    return glow, layer


ICON_BG = (6, 9, 58)  # icon.png 的圆角底色 #06093A


def _logo(size: int) -> Image.Image:
    """仅取缎带本身，抠掉 icon.png 的深色圆角底。

    直接把整张 512 贴上来的话，深底色块和渐变背景之间会有一道可见的方框边——
    这里按"与底色差多少"生成 alpha，缎带留下、底变透明。
    """
    src = Image.open(SRC_ICON).convert("RGB")
    diff = ImageChops.difference(src, Image.new("RGB", src.size, ICON_BG)).convert("L")
    alpha = diff.point(lambda v: 0 if v < 26 else min(255, (v - 26) * 4))
    rgba = src.convert("RGBA")
    rgba.putalpha(alpha)
    return rgba.resize((size, size), Image.LANCZOS)


def build_ico() -> None:
    """多尺寸 ICO：16/20/24/32/40/48/64/96/128/256。

    小尺寸（16/24）不做锐化，缎带在这种尺寸下本来就糊，加锐化只会长出黑边。
    """
    src = Image.open(SRC_ICON).convert("RGBA")
    sizes = [(16, 16), (20, 20), (24, 24), (32, 32), (40, 40),
             (48, 48), (64, 64), (96, 96), (128, 128), (256, 256)]
    src.save(ICON_OUT, format="ICO", sizes=sizes, bitmap_format="bmp")
    print(f"图标：{ICON_OUT}（{ICON_OUT.stat().st_size // 1024} KB，{len(sizes)} 个尺寸）")


def build_welcome() -> None:
    """164×314 —— MUI_WELCOMEFINISHPAGE_BITMAP 的固定尺寸。"""
    w, h = 164, 314
    img = _gradient((w, h)).convert("RGB")
    glow, mask = _glow((w, h), (w // 2, 92), 96)
    img = Image.composite(glow, img, mask)

    logo = _logo(88)
    img.paste(logo, ((w - 88) // 2, 46), logo)

    draw = ImageDraw.Draw(img)
    title_font = _font(FONT_BOLD, 25)
    sub_font = _font(FONT_CN, 11)
    tiny_font = _font(FONT_CN, 10)

    title = "LinKey"
    tw = draw.textlength(title, font=title_font)
    draw.text(((w - tw) / 2, 156), title, font=title_font, fill=(255, 255, 255))

    sub = "桌面辅导学习智能体"
    sw = draw.textlength(sub, font=sub_font)
    draw.text(((w - sw) / 2, 192), sub, font=sub_font, fill=TEXT_DIM)

    draw.line([(w / 2 - 20, 216), (w / 2 + 20, 216)], fill=ACCENT, width=2)

    foot = "安装向导"
    fw = draw.textlength(foot, font=tiny_font)
    draw.text(((w - fw) / 2, 282), foot, font=tiny_font, fill=(110, 126, 184))

    out = ASSET_DIR / "welcome.bmp"
    img.save(out, format="BMP")
    print(f"欢迎页：{out}（{w}×{h}）")


def build_header() -> None:
    """150×57 —— MUI_HEADERIMAGE_BITMAP（默认显示在页眉左侧图标位）。"""
    w, h = 150, 57
    img = _gradient((w, h)).convert("RGB")
    glow, mask = _glow((w, h), (28, h // 2), 40)
    img = Image.composite(glow, img, mask)

    logo = _logo(34)
    img.paste(logo, (11, 11), logo)

    draw = ImageDraw.Draw(img)
    font = _font(FONT_BOLD, 17)
    draw.text((52, 19), "LinKey", font=font, fill=(255, 255, 255))

    out = ASSET_DIR / "header.bmp"
    img.save(out, format="BMP")
    print(f"页眉图：{out}（{w}×{h}）")


def main() -> None:
    if not SRC_ICON.is_file():
        raise SystemExit(f"缺少源图标：{SRC_ICON}")
    ASSET_DIR.mkdir(parents=True, exist_ok=True)
    build_ico()
    build_welcome()
    build_header()


if __name__ == "__main__":
    main()
