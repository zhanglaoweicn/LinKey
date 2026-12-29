#!/usr/bin/env python3
"""组装免安装（绿色/便携）版，并从已装配的运行时生成第三方许可清单。

产物（默认落在仓库根 out/）：
  LinKey-<ver>-portable/                       可直接运行的便携目录
    LinKey.exe                                 Tauri 壳 release 产物
    WebView2Loader.dll                         WebView2 加载器（exe 的导入依赖）
    runtime/python|node|web/            内置运行时，用户无需自装 Python/Node
    portable.flag                              便携标记：存在则数据目录 = 本目录/data
    data/                                      用户数据（配置、知识库、向量索引）
    licenses/                                  许可原文与第三方声明
    README-PORTABLE.txt
  LinKey-<ver>-portable-win64.zip              上述目录的压缩包

目录布局与 src-tauri/src/sidecar.rs 生产模式的解析路径一一对应：
resource_dir() 在 Windows 上即 exe 所在目录，故便携目录与安装目录同构。

仅依赖标准库。用法:
  python scripts/make_portable.py [--version 0.1.0] [--no-zip] [--skip-licenses]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_TAURI = ROOT / "src-tauri"
RUNTIME = SRC_TAURI / "runtime"
RELEASE = SRC_TAURI / "target" / "release"
VENDOR = ROOT / "vendor" / "DeepTutor"
KNOWLEDGE = ROOT / "knowledge"
OUT = ROOT / "out"
CONF = SRC_TAURI / "tauri.conf.json"

PORTABLE_FLAG = "portable.flag"
README_NAME = "README-PORTABLE.txt"
LAUNCHER_NAME = "启动 LinKey.bat"

#: 随包分发的本地知识内容；knowledge/review 等构建产物不进包。
#: 与 src-tauri/src/sidecar.rs::seed_knowledge 保持同一清单。
#: 注意：knowledge/lessons（云端生成的知识点微课）不随本地包分发（2026-12-21 约定），
#: 题目/视频课件在用户本地生成，不依赖此目录。
KNOWLEDGE_ITEMS = (
    "index.json",
    "snapshot.json",
    "crosswalk.json",
    "manifest.json",
    "alignments.json",
    "k12",
    "cards",
    "kgraph",
    "taxonomy",
    "textbook",
    "interactive_figures",
)


def product_version(cli_version: str | None) -> str:
    if cli_version:
        return cli_version
    return json.loads(CONF.read_text(encoding="utf-8"))["version"]


def require_sources() -> tuple[Path, Path]:
    exe = RELEASE / "linkey-desktop.exe"
    dll = SRC_TAURI / "WebView2Loader.dll"
    missing = [p for p in [exe, dll] if not p.is_file()]
    for sub in ["python", "node", "web"]:
        if not (RUNTIME / sub).is_dir():
            missing.append(RUNTIME / sub)
    if missing:
        sys.exit(
            "[错误] 缺少打包输入: "
            + ", ".join(str(m) for m in missing)
            + "\n请先执行: python scripts/prepare_runtime.py && npm run tauri build"
        )
    return exe, dll


#: 运行时里不随包分发的目录：
#: - lama：已废弃（199MB，空白卷改用 Seedream + TELEA）；
#: - latex：TinyTeX（约 580MB），仅 Manim 数学动画使用，而动画解题入口已下线。
RUNTIME_EXCLUDE = ("lama", "latex")


def copy_runtime(dst: Path) -> None:
    print("[2/5] 复制内置运行时（python / node / web）...")
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True)
    if os.name == "nt" and shutil.which("robocopy"):
        # 运行时是 10 万+ 小文件，copytree 单线程在开着实时防护的机器上只有
        # ~100MB/min（整包 45 分钟）。robocopy 多线程能把这段压到几分钟。
        args = [
            "robocopy", str(RUNTIME), str(dst),
            "/E", "/MT:16", "/NFL", "/NDL", "/NJH", "/NJS", "/NP",
            "/XF", "opencv_videoio_ffmpeg*.dll", "/XD", *[str(RUNTIME / name) for name in RUNTIME_EXCLUDE],
        ]
        rc = subprocess.run(args).returncode
        if rc >= 8:  # robocopy: 0-7 成功，>=8 失败
            sys.exit(f"[错误] robocopy 复制运行时失败（rc={rc}）")
    else:
        shutil.copytree(
            RUNTIME,
            dst,
            symlinks=False,
            ignore=lambda folder, names: [n for n in names if (Path(folder) == RUNTIME and n in RUNTIME_EXCLUDE) or n.lower().startswith("opencv_videoio_ffmpeg")],
        )
    size = sum(f.stat().st_size for f in dst.rglob("*") if f.is_file())
    files = sum(1 for f in dst.rglob("*") if f.is_file())
    print(f"      {size / 1024 / 1024:.1f} MB / {files} 个文件 -> {dst}")


# ---------------------------------------------------------------- 许可清单

COPYLEFT_PAT = re.compile(r"AGPL|Affero|\bGPL\b|LGPL", re.I)


def read_package_metadata(site_packages: Path) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for dist_info in sorted(site_packages.glob("*.dist-info")):
        meta = dist_info / "METADATA"
        if not meta.is_file():
            continue
        name = version = lic = ""
        for line in meta.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                break  # 头字段到此结束，之后是长描述
            if line.startswith("Name: "):
                name = line[6:].strip()
            elif line.startswith("Version: "):
                version = line[9:].strip()
            elif line.startswith("License-Expression: "):
                lic = line[len("License-Expression: "):].strip()
            elif line.startswith("License: ") and not lic:
                lic = line[9:].strip()
        if not name:
            continue
        lic = lic.splitlines()[0].strip() if lic else ""
        if len(lic) > 110:
            lic = lic[:107] + "..."
        rows.append(
            {
                "name": name,
                "version": version,
                "license": lic or "(未在 METADATA 声明，见 packages/ 内原文)",
            }
        )
    return rows


def copy_package_license_texts(site_packages: Path, out_dir: Path) -> int:
    """把各包 dist-info 内随附的许可原文集中到 licenses/packages/<包名-版本>/。

    需递归：PEP 639 起许可文件多置于 `dist-info/licenses/` 子目录，
    只扫平层会漏掉大半（实测 36 份 vs 236 份）。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    copied = 0
    for dist_info in sorted(site_packages.glob("*.dist-info")):
        hits = [
            f
            for f in dist_info.rglob("*")
            if f.is_file()
            and f.name.upper().startswith(("LICENSE", "COPYING", "NOTICE", "AUTHORS"))
        ]
        if not hits:
            continue
        pkg_dir = out_dir / dist_info.name[: -len(".dist-info")]
        for f in hits:
            dest = pkg_dir / f.relative_to(dist_info)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(f, dest)
            copied += 1
    return copied


def fetch_node_license(out_dir: Path) -> str:
    """Use the reviewed, version-specific Node distribution license."""
    if __package__:
        from .license_guard import NODE
    else:
        from license_guard import NODE
    ver = subprocess.check_output([RUNTIME / "node/node.exe", "--version"],
                                  text=True, timeout=30).strip()
    if ver != NODE:
        raise SystemExit(f"Node {ver} 需要重新核对许可")
    return f"Node.js {ver} 许可见 LICENSE-Node.js-MIT.txt"




def _runtime_versions() -> tuple[str, str]:
    """探测内置 CPython 与 Node 的实际版本(许可清单随运行时升级自动跟上)。"""
    cpython = node = "?"
    try:
        out = subprocess.run(
            [str(RUNTIME / "python" / "python.exe"), "--version"],
            capture_output=True, text=True, timeout=30,
        ).stdout.strip()
        if out.startswith("Python "):
            cpython = out[len("Python "):]
    except Exception:
        pass
    try:
        out = subprocess.run(
            [str(RUNTIME / "node" / "node.exe"), "--version"],
            capture_output=True, text=True, timeout=30,
        ).stdout.strip()
        if out.startswith("v"):
            node = out[1:]
    except Exception:
        pass
    return cpython, node


def write_third_party_notices(
    out_dir: Path, ver: str, packages: list[dict[str, str]], notes: list[str],
    cpython_ver: str = "?", node_ver: str = "?",
) -> None:
    copyleft = [p for p in packages if COPYLEFT_PAT.search(p["license"])]
    lines: list[str] = [
        "# 第三方组件与许可声明",
        "",
        f"LinKey {ver} 发行版 · 生成日期 {date.today().isoformat()}",
        "",
        "本发行版捆绑了完整的 Python 与 Node.js 运行时，"
        "因此下列组件随分发一同提供。",
        "收集到的许可原文见本目录各组件子目录与 `LICENSE-*.txt`。",
        "",
        "## 运行时",
        "",
        "| 组件 | 版本 | 许可 |",
        "| --- | --- | --- |",
        f"| CPython (python-build-standalone) | {cpython_ver} | PSF-2.0 |",
        f"| Node.js | v{node_ver} | MIT |",
        "| Next.js (standalone 产物) | 见 runtime/web/package.json | MIT |",
        "",
    ]
    lines += [f"- {note}" for note in notes]
    lines += ["", "## 需要留意的强著佐权组件", ""]
    if copyleft:
        lines += [
            "以下组件采用 GPL 系（含 AGPL / LGPL）许可，使用与再分发前请确认符合自身合规要求：",
            "",
            "| 组件 | 版本 | 许可声明 |",
            "| --- | --- | --- |",
        ]
        lines += [f"| {p['name']} | {p['version']} | {p['license']} |" for p in copyleft]
        lines += [
            "",
            "其中 **PyMuPDF** 是 LinKey 解析 PDF 的核心依赖，采用"
            "「GNU AGPL-3.0 或 Artifex 商业许可」双授权。本分发选用 AGPL-3.0 分支：",
            "",
            "- PyMuPDF 未作任何修改，源码可从上游获取：https://github.com/pymupdf/PyMuPDF",
            "- AGPL-3.0 原文：https://www.gnu.org/licenses/agpl-3.0.txt",
            "- 若所在组织政策禁止 AGPL 组件，请勿使用本软件，或向 Artifex 购买商业许可："
            "https://artifex.com/licensing/",
            "",
        ]
    else:
        lines += ["未检测到 GPL 系组件。", ""]
    lines += ["## 全部 Python 组件", "", "| 组件 | 版本 | 许可 |", "| --- | --- | --- |"]
    lines += [f"| {p['name']} | {p['version']} | {p['license']} |" for p in packages]
    lines += [
        "",
        "---",
        "",
        "本文件由 `scripts/make_portable.py` 依据运行时内实际的包元数据自动生成，"
        "不构成法律意见；分发前请自行复核。",
        "",
    ]
    (out_dir / "THIRD-PARTY-NOTICES.md").write_text("\n".join(lines), encoding="utf-8")


def write_licenses(portable: Path, ver: str) -> None:
    print("[3/5] 生成许可与第三方声明 ...")
    lic = portable / "licenses"
    if lic.exists():
        shutil.rmtree(lic)
    lic.mkdir(parents=True)
    for src, name in [
        (Path(__file__).parent / "redistribution/Apache-2.0.txt", "LICENSE-Apache-2.0.txt"),
        (VENDOR / "THIRD_PARTY_NOTICES.md", "NOTICE-upstream.md"),
        (RUNTIME / "python" / "LICENSE.txt", "LICENSE-CPython-PSF.txt"),
    ]:
        if src.is_file():
            shutil.copyfile(src, lic / name)

    if __package__:
        from .license_guard import DIGESTS, verify, redistribution_files, verify_loader
    else:
        from license_guard import DIGESTS, verify, redistribution_files, verify_loader
    verify_loader((portable / "WebView2Loader.dll").read_bytes())
    extra = lic / "redistribution"
    extra.mkdir(exist_ok=True)
    for name, data in redistribution_files(ver).items():
        (extra / name).write_bytes(data)
    for name in DIGESTS:
        shutil.copyfile(Path(__file__).parent / "license_texts" / name, lic / name)

    notes = [fetch_node_license(lic), "内置媒体工具为 FFmpeg 和 LinKey 播放器，未附带 Remotion，见 redistribution/MEDIA.md"]

    site_packages = RUNTIME / "python" / "Lib" / "site-packages"
    packages = read_package_metadata(site_packages)
    copied = copy_package_license_texts(site_packages, lic / "packages")
    notes.append(f"已汇总 {len(packages)} 个 Python 包的许可声明、{copied} 份许可原文")
    cpython_ver, node_ver = _runtime_versions()
    write_third_party_notices(lic, ver, packages, notes, cpython_ver, node_ver)
    verify(lic, ver)
    print(f"      {len(packages)} 个 Python 包, {copied} 份原文 -> {lic}")


def write_readme(portable: Path, ver: str) -> None:
    (portable / README_NAME).write_text(
        f"""LinKey {ver} 便携版（免安装）
========================================

直接双击 `LinKey.exe` 即可运行，无需安装 Python、Node.js 或任何依赖。
也可以双击 `启动 LinKey.bat`：它会先检查目录是否可写（只读 U 盘会提示先拷到电脑）
与微软 WebView2 运行时是否已安装，通过后再启动主程序。
首次启动需要 30~60 秒（内置后端与前端服务要初始化），请等待启动页结束。

LinKey 是一款面向学习场景的独立桌面应用，基于 HKUDS/DeepTutor（Apache-2.0）内核的社区发行版，
与 HKUDS / DeepTutor 官方无隶属关系；上游版权与许可声明见 licenses/。内置组件遵循各自的开源许可（详见 licenses/）。

第一次试用
----------
请由家长先进入设置，确认模型服务、费用和用量上限，再配置自己的 API Key。
先用自编题测试。若使用在线模型或 OCR 服务，题目、图片或对话可能发送给服务商。
请遮住姓名、学校、学号和人脸。关闭课件共享并不代表所有功能离线。
请勿把用过的目录、data 文件夹或设置截图发给其他人。

目录说明
--------
  LinKey.exe              主程序
  启动 LinKey.bat         启动脚本（只读盘检测 + WebView2 自检 + 启动）
  runtime/                内置的 Python 3.12、Node.js 22 运行时（请勿删除）
  knowledge/              内置知识卡、K12 索引与知识图谱（5225 张卡，随版本更新）
  data/                   你的数据：设置、API Key、上传的文档、知识库索引
  portable.flag           便携标记。存在时数据写入本目录的 data/；
                          删掉它，数据会改写到系统的 %APPDATA%\\app.linkey.desktop
  licenses/               许可原文与第三方声明（含 PyMuPDF 的 AGPL-3.0 说明）

搬到别的电脑
------------
仅限在自己的设备间迁移。配置、密钥与学习记录会随 data/ 一起搬移。
从旧版便携目录迁移：把旧目录 data/ 的内容
复制进本目录 data/ 覆盖，首次启动会自动完成数据结构迁移。

启动黑屏或报 WebView2 相关错误
------------------------------
本程序依赖微软 WebView2 运行时（Windows 11 与多数 Windows 10 已自带）。
若目标电脑缺失，从 https://developer.microsoft.com/microsoft-edge/webview2/
下载 "Evergreen Standalone Installer"（x64）装一次即可，无需重启。

合规提示
--------
内置的 PyMuPDF 采用 AGPL-3.0（或 Artifex 商业许可）双授权；
内置 FFmpeg 和 LinKey 播放器。详见 licenses/THIRD-PARTY-NOTICES.md。
自有代码按 AGPL-3.0-only 提供，DeepTutor 上游代码保留 Apache-2.0，详见 licenses/redistribution。
""",
        encoding="utf-8",
    )


def write_launcher(portable: Path) -> None:
    """写「启动 LinKey.bat」：只读盘拦截 + WebView2 自检，再拉起主程序。

    G8 矩阵的两行依赖它：只读 U 盘要「提示复制到电脑再运行」而不是崩，
    干净 Win10 要能自检 WebView2。脚本本身不要求管理员权限。

    以 cp936(GBK) 写出：cmd.exe 按 OEM 代码页解析 .bat，UTF-8 会让中文提示变乱码。
    """
    bat = f"""@echo off
setlocal
cd /d "%~dp0"

rem ── 1. 只读介质检测：便携版要往本目录 data\\ 写数据 ──
echo.>"%~dp0.lt-write-test" 2>nul
if errorlevel 1 (
  echo.
  echo   [LinKey] 当前目录不可写（U 盘只读或权限不足）。
  echo   请把整个文件夹复制到电脑硬盘后再运行，不要直接在只读 U 盘上启动。
  echo.
  pause
  exit /b 1
)
del /f /q "%~dp0.lt-write-test" >nul 2>&1

rem ── 2. WebView2 运行时自检 ──
set "WVKEY=HKLM\\SOFTWARE\\WOW6432Node\\Microsoft\\EdgeUpdate\\Clients\\{{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}}"
set "WVKEY64=HKLM\\SOFTWARE\\Microsoft\\EdgeUpdate\\Clients\\{{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}}"
set "WVKEYCU=HKCU\\SOFTWARE\\Microsoft\\EdgeUpdate\\Clients\\{{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}}"
set "WV="
for %%K in ("%WVKEY%" "%WVKEY64%" "%WVKEYCU%") do (
  if not defined WV (
    for /f "tokens=2,*" %%A in ('reg query %%K /v pv 2^>nul ^| find "pv"') do set "WV=%%B"
  )
)
if not defined WV (
  echo.
  echo   [LinKey] 未检测到微软 WebView2 运行时，界面无法显示。
  if exist "%~dp0tools\\MicrosoftEdgeWebView2RuntimeInstallerX64.exe" (
    echo   正在静默安装随包附带的 WebView2 运行时，请稍候...
    "%~dp0tools\\MicrosoftEdgeWebView2RuntimeInstallerX64.exe" /silent /install
    echo   安装结束后请重新双击本脚本。
  ) else (
    echo   请先安装 WebView2 运行时（Windows 11 与多数 Windows 10 已自带）：
    echo   https://developer.microsoft.com/microsoft-edge/webview2/
    echo   下载 "Evergreen Standalone Installer"（x64）安装一次即可，无需重启。
    start "" "https://developer.microsoft.com/microsoft-edge/webview2/"
  )
  echo.
  pause
  exit /b 1
)

rem ── 3. 启动主程序 ──
start "" "%~dp0LinKey.exe"
endlocal
"""
    (portable / LAUNCHER_NAME).write_bytes(bat.encode("cp936", errors="replace"))


def copy_knowledge(dest: Path) -> None:
    """把知识卡、K12 索引、图谱与教材索引拷到便携根目录 knowledge/。

    不随包分发 knowledge/lessons（知识点微课/云端课件只在云端或用户本地生成），
    与 sidecar.rs 的播种清单保持一致。
    """
    if not KNOWLEDGE.is_dir():
        sys.exit(f"[错误] 缺少知识库目录 {KNOWLEDGE}")
    cards = KNOWLEDGE / "cards"
    # 只数真正的卡：.build-state.json 等点文件是生成器的构建产物，不进包也不计数。
    card_files = [
        p for p in cards.rglob("*.json") if not p.name.startswith(".")
    ] if cards.is_dir() else []
    if not card_files:
        sys.exit(f"[错误] {cards} 下没有知识卡（.json），拒绝打一个空知识库的包")
    target = dest / "knowledge"
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    for name in KNOWLEDGE_ITEMS:
        src = KNOWLEDGE / name
        if not src.exists():
            continue
        if src.is_dir():
            # 构建产物不进包：cards 下的点文件（.build-state.json）等。
            ignore = shutil.ignore_patterns(".*", "__pycache__", "*.pyc")
            shutil.copytree(src, target / name, symlinks=False, ignore=ignore)
        else:
            shutil.copy2(src, target / name)

    size = sum(f.stat().st_size for f in target.rglob("*") if f.is_file())
    print(
        f"      知识库就绪: {len(card_files)} 张卡"
        f" / {size / 1024 / 1024:.1f} MB -> {target}"
    )


# ---------------------------------------------------------------- 打包


def check_distribution_tree(src: Path) -> None:
    """Reject used profiles and non-release material before creating either package."""
    allowed = {"runtime", "knowledge", "licenses", "data", "LinKey.exe",
               "WebView2Loader.dll", PORTABLE_FLAG, README_NAME, LAUNCHER_NAME}
    for item in src.iterdir():
        if item.name not in allowed:
            raise SystemExit(f"禁止打包非发行文件：{item.name}")
    data = src / "data"
    if data.exists() and (not data.is_dir() or any(data.iterdir())):
        raise SystemExit("禁止打包已使用的 data 目录，请从干净目录构建")
    knowledge = src / "knowledge"
    if knowledge.is_dir():
        for item in knowledge.iterdir():
            if item.name not in KNOWLEDGE_ITEMS:
                raise SystemExit(f"禁止打包未列入清单的知识内容：{item.name}")
    for item in src.rglob("*"):
        if item.is_symlink() or getattr(item, "is_junction", lambda: False)():
            raise SystemExit(f"禁止打包链接：{item.relative_to(src)}")
        name = item.name.casefold()
        if (name in {".env", "profiles.json", "cloud_lessons_api.txt", "id_rsa"}
                or name.startswith(".env.") and name not in {".env.example", ".env.sample"}
                or name.endswith((".sqlite", ".sqlite3", ".db", ".pfx", ".p12", ".key"))):
            raise SystemExit(f"禁止打包本地配置或数据库：{item.relative_to(src)}")


def zip_tree(src: Path, zip_path: Path) -> tuple[int, int]:
    check_distribution_tree(src)
    print(f"[5/5] 压缩为 {zip_path.name} ...")
    if zip_path.exists():
        zip_path.unlink()
    n = 0
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for f in sorted(src.rglob("*")):
            if not f.is_file():
                continue
            zf.write(f, f.relative_to(src.parent))
            n += 1
            if n % 2000 == 0:
                print(f"      已写入 {n} 个文件 ...")
    return n, zip_path.stat().st_size


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", help="覆盖版本号（默认取 tauri.conf.json）")
    ap.add_argument("--no-zip", action="store_true", help="只生成目录，不压缩")
    ap.add_argument("--skip-licenses", action="store_true", help="跳过许可清单生成")
    ap.add_argument(
        "--dest",
        help="输出目录（默认 out/LinKey-<版本>-portable）。"
        "候选包请指向新目录，避免覆盖正在使用的便携环境",
    )
    ap.add_argument(
        "--zip-to",
        help="zip 落盘目录（默认与便携目录同级）。"
        "磁盘紧张时指向另一块盘，避免与便携目录抢空间",
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="目标便携目录已存在且 data/ 非空时仍整目录重建(将清空用户数据)",
    )
    args = ap.parse_args()

    ver = product_version(args.version)
    exe, dll = require_sources()

    portable = Path(args.dest).resolve() if args.dest else OUT / f"LinKey-{ver}-portable"
    portable.parent.mkdir(parents=True, exist_ok=True)
    print(f"[1/5] 创建便携目录 {portable}")
    if portable.exists():
        # 便携目录既可能是产物也可能是正在使用的环境(data/ 里有真实会话档案)。
        # data/ 非空时拒绝整目录重建,给用户数据和运行中的 LinKey.exe 一道防线。
        data_dir = portable / "data"
        if data_dir.is_dir() and any(data_dir.iterdir()) and not args.force:
            sys.exit(
                f"[错误] {portable} 已存在且 data/ 非空(可能含用户数据或在用环境)。\n"
                "同版本重建会连用户数据一起清除。确认请加 --force 重跑;"
                "日常刷新运行时建议改用 robocopy /MIR 只同步 runtime/(见 handoff)。"
            )
        shutil.rmtree(portable)
    portable.mkdir(parents=True)
    shutil.copyfile(exe, portable / "LinKey.exe")
    shutil.copyfile(dll, portable / "WebView2Loader.dll")

    copy_runtime(portable / "runtime")
    copy_knowledge(portable)

    # 便携标记与数据目录：存在 portable.flag 时 sidecar 把 DEEPTUTOR_HOME 指到 data/
    (portable / PORTABLE_FLAG).write_text(
        "便携模式标记。存在时，用户数据写入本目录的 data/ 子目录。\n", encoding="utf-8"
    )
    (portable / "data").mkdir(exist_ok=True)

    if args.skip_licenses:
        print("[3/5] [跳过] 许可清单")
    else:
        write_licenses(portable, ver)
    write_readme(portable, ver)
    write_launcher(portable)

    size = sum(f.stat().st_size for f in portable.rglob("*") if f.is_file())
    files = sum(1 for f in portable.rglob("*") if f.is_file())
    print(f"[4/5] 便携目录就绪: {size / 1024 / 1024:.1f} MB / {files} 个文件")
    print(f"      {portable}")

    if args.no_zip:
        check_distribution_tree(portable)
        print("[5/5] [跳过] 压缩")
    else:
        zip_dir = Path(args.zip_to).resolve() if args.zip_to else portable.parent
        zip_dir.mkdir(parents=True, exist_ok=True)
        zip_path = zip_dir / f"{portable.name}-win64.zip"
        n, zsize = zip_tree(portable, zip_path)
        print(f"      {n} 个文件 -> {zsize / 1024 / 1024:.1f} MB")
        print(f"      {zip_path}")


if __name__ == "__main__":
    main()
