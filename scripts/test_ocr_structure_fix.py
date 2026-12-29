#!/usr/bin/env python3
"""Standalone tests for OCR textbook markdown structure repair."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import ocr_structure_fix as fix  # noqa: E402


def test_outline_page_and_two_digit_math_sections() -> None:
    md = """<!-- page: 5 -->
# 第十八章 平行四边形
18.1 平行四边形
41
18.2特殊的平行四边形
52
# 第十九章 一次函数
19.1 函数
71

<!-- page: 6 -->
平行四边形
本章引入文字。

<!-- page: 7 -->
18.1 平行四边形
正文A
18.1.1 性质
正文B
18.2特殊的平行四边形
正文C

<!-- page: 8 -->
19.1 函数
正文D
"""
    out, stats = fix.fix_markdown(md, book_title="数学")
    assert 5 in stats["toc_pages"], stats
    assert "18.1 平行四边形\n41" not in out
    assert "# 第十八章 平行四边形" in out
    assert "## 18.1 平行四边形" in out
    assert "### 18.1.1 性质" in out
    assert "## 18.2特殊的平行四边形" in out
    assert "# 第十九章 一次函数" in out
    assert "## 19.1 函数" in out
    # outline headings must not remain on the skipped page
    toc_chunk = out.split("<!-- page: 6 -->")[0]
    assert "## 18.1" not in toc_chunk


def test_split_heading_and_noise_heading() -> None:
    md = """<!-- page: 1 -->
# 第八单元 金属和金属材料…………
## 课题1 金属材料
## 课题2 金属的化学性质
## 课题3 金属资源的利用和保护

<!-- page: 2 -->
课题1
金属材料
正文一
实验活动4
金属的物理性质
正文二
2.5个月
"""
    out, stats = fix.fix_markdown(md, book_title="化学")
    assert stats["merged_headings"] == 2, stats
    assert "## 课题1 金属材料" in out
    assert "## 实验活动4 金属的物理性质" in out
    assert "## 2.5个月" not in out
    assert "# 第八单元 金属和金属材料" in out
    # unit-opener section list should be removed (only chapter heading remains)
    head = out.split("<!-- page: 2 -->")[0]
    assert "## 课题2" not in head


def main() -> int:
    tests = [test_outline_page_and_two_digit_math_sections, test_split_heading_and_noise_heading]
    failed = 0
    for test in tests:
        try:
            test()
            print(f"PASS {test.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {test.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
