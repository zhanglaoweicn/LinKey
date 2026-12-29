#!/usr/bin/env python3
"""组装 Tauri 生产模式运行时到 src-tauri/runtime/，为 `npm run tauri build` 做准备。

产物结构（与 src-tauri/src/sidecar.rs 的生产模式解析路径一一对应）：
  src-tauri/runtime/python/python.exe            python-build-standalone 3.12 (install_only)
  src-tauri/runtime/python/Lib/site-packages/    DeepTutor 核心骨架 + 全部模块 wheel（v1.7.x 模块化体系）
  src-tauri/runtime/node/node.exe                Node.js 22 LTS (win-x64)
  src-tauri/runtime/web/server.js                Next.js standalone 产物
  src-tauri/runtime/ffmpeg/ffmpeg.exe            FFmpeg GPLv3+ (see redistribution/MEDIA.md)
  src-tauri/runtime/ffmpeg/ffprobe.exe           ffprobe 同包（视频转写探测用）

仅依赖标准库。可重复执行（先清理再重建）。
用法: python scripts/prepare_runtime.py [--skip-python] [--skip-node] [--skip-web] [--skip-ffmpeg] [--with-latex]

注：动画解题（math_animator）已于 2026-12-12 下线，TinyTeX（约 580MB）默认不再打包；
只有显式传 --with-latex 才会安装，用于恢复 Manim 数学动画模式。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENDOR = ROOT / "vendor" / "DeepTutor"
STANDALONE = VENDOR / "web" / ".next-deeptutor" / "standalone"
RUNTIME = ROOT / "src-tauri" / "runtime"
CACHE = ROOT / ".build-cache"
CONF = ROOT / "src-tauri" / "tauri.conf.json"

PBS_API = "https://api.github.com/repos/astral-sh/python-build-standalone/releases/latest"
NODE_DIST = "https://nodejs.org/dist/latest-v22.x/"
def http_get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "linkey-desktop-build"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read()


def download(url: str, dest: Path) -> None:
    print(f"  下载 {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "linkey-desktop-build"})
    with urllib.request.urlopen(req, timeout=600) as resp, open(dest, "wb") as f:
        shutil.copyfileobj(resp, f)


def require_baseline() -> None:
    missing = [p for p in [VENDOR / "pyproject.toml", STANDALONE / "server.js"] if not p.exists()]
    if missing:
        sys.exit(
            f"[错误] 缺少 Phase 1 基线产物: {missing}\n"
            "请先完成: git clone vendor + .venv 安装 + web 构建（见 README 开发运行一节）。\n"
            "注意前端必须构建到 .next-deeptutor，默认的 .next 不会被本脚本采用：\n"
            "  cd vendor/DeepTutor/web && DEEPTUTOR_NEXT_DIST_DIR=.next-deeptutor npm run build"
        )


def install_python_runtime(skip: bool) -> None:
    target = RUNTIME / "python"
    if skip:
        print("[跳过] python 运行时")
        return
    if target.exists():
        shutil.rmtree(target)
    print("[1/4] 下载并解压 python-build-standalone 3.12 ...")
    # GitHub 匿名 API 限额 60 次/小时——限流/离线时回退 .build-cache 本地缓存
    # （最近一次成功的 cpython 包，2026-11-15 真机连续部署时第 2 次撞上 403）。
    tgz = None
    try:
        release = json.loads(http_get(PBS_API))
        assets = [
            a for a in release.get("assets", [])
            if a["name"].startswith("cpython-3.12.")
            and a["name"].endswith("x86_64-pc-windows-msvc-install_only.tar.gz")
        ]
        if assets:
            CACHE.mkdir(exist_ok=True)
            candidate = CACHE / assets[0]["name"]
            if not candidate.exists() or candidate.stat().st_size != assets[0]["size"]:
                download(assets[0]["browser_download_url"], candidate)
            tgz = candidate
    except Exception as exc:  # noqa: BLE001 — 限流/断网回退本地
        print(f"  GitHub API 不可用（{exc}）——回退 .build-cache 本地缓存")
    if tgz is None:
        CACHE.mkdir(exist_ok=True)
        cached = [c for c in sorted(CACHE.glob("cpython-3.12.*-install_only.tar.gz"))
                  if c.stat().st_size > 0]
        if not cached:
            sys.exit("[错误] GitHub API 不可用且 .build-cache 无 cpython 缓存")
        tgz = cached[-1]
        print(f"  使用本地缓存: {tgz.name}")
    with tarfile.open(tgz, "r:gz") as tf:
        tf.extractall(RUNTIME, filter="data")  # install_only 包根目录即 python/
    if not (target / "python.exe").exists():
        sys.exit("[错误] 解压后未找到 python.exe")

    print("      安装 DeepTutor 核心骨架 + 全部模块 wheel（v1.7.x 模块化体系）...")
    env_py = str(py) if (py := target / "python.exe") else ""
    wheels = build_module_wheels()
    # 优先用 uv（快），缺失则回退到目标解释器自带 pip。
    # 模块功能开关（deeptutor.modules.catalog）在 site-packages 里按发行版元数据
    # 判定模块是否安装，因此必须装全部模块 wheel，只装核心会把 server/knowledge
    # 等一律判为未安装。
    wheel_args = [str(w) for w in sorted(wheels.glob("*.whl"))]
    try:
        subprocess.run([sys.executable, "-m", "uv", "pip", "install",
                        "--python", env_py, "--force-reinstall", *wheel_args], check=True)
    except Exception:  # noqa: BLE001 — uv 缺失时抛的是 UvNotFound，不是 CalledProcessError
        # 与 uv 路径同样带 --force-reinstall:同版本 wheel 已装过时 pip 会静默
        # 跳过,部署的就是旧代码(源码指纹戳会白算)。
        subprocess.run([env_py, "-m", "pip", "install", "--force-reinstall", *wheel_args], check=True)
    print(f"      python 运行时就绪: {target}")


def build_module_wheels() -> Path:
    """从 vendor 源码树本地构建核心 + 全部模块 wheel（上游官方脚本，不联网上传）。"""
    out = CACHE / "modules-wheels"
    # vendor 内核版本变了就重建（.build-cache 可随时整目录删除）
    core = list(out.glob("deeptutor-*.whl"))
    vendor_version = (VENDOR / "deeptutor" / "__version__.py").read_text(encoding="utf-8")
    match = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', vendor_version)
    # 源码指纹戳：vendor deeptutor 下最新 .py 的 mtime——源码改过而版本号没变
    # 也强制重建（否则改了 .py 部署的还是旧 wheel，这类坑已经踩过一次）。
    stamp = out / ".source-stamp"
    newest_mtime = 0.0
    for src in (VENDOR / "deeptutor").rglob("*.py"):
        try:
            newest_mtime = max(newest_mtime, src.stat().st_mtime)
        except OSError:
            continue
    stamp_ok = False
    if stamp.exists():
        try:
            stamp_ok = abs(float(stamp.read_text(encoding="utf-8").strip() or 0) - newest_mtime) < 1.0
        except ValueError:
            stamp_ok = False
    if match and core and stamp_ok and match.group(1) in core[0].name and len(list(out.glob("*.whl"))) >= 26:
        return out
    build_py = sys.executable
    probe = subprocess.run([build_py, "-m", "pip", "--version"],
                           capture_output=True, text=True)
    if probe.returncode:
        sys.exit("[错误] 构建模块 wheel 需要当前解释器带 pip 模块"
                 "（uv 管理的 venv 先 `uv pip install pip setuptools wheel`）")
    print("      本地构建模块 wheel（scripts/build_modules.py，首次约 1-2 分钟）...")
    subprocess.run([build_py, str(VENDOR / "scripts" / "build_modules.py"),
                    "--output", str(out.resolve())], check=True)
    stamp.write_text(str(newest_mtime), encoding="utf-8")
    return out


def install_node_runtime(skip: bool) -> None:
    target_dir = RUNTIME / "node"
    exe = target_dir / "node.exe"
    if skip:
        print("[跳过] node 运行时")
        return
    if target_dir.exists():
        shutil.rmtree(target_dir)
    print("[2/4] 下载 Node.js 22 LTS (win-x64) ...")
    shasums = http_get(NODE_DIST + "SHASUMS256.txt").decode()
    match = re.search(r"^([a-f0-9]{64})\s+((?:\S+-)?win-x64/node\.exe)$", shasums, re.M)
    if not match:
        sys.exit("[错误] SHASUMS256.txt 中未找到 win-x64/node.exe 条目")
    expected_sha, rel_path = match.groups()
    CACHE.mkdir(exist_ok=True)
    node_pkg = CACHE / rel_path.replace("/", "_")  # 如 node-v22.x.y-win-x64_node.exe
    download(NODE_DIST + rel_path, node_pkg)
    actual_sha = hashlib.sha256(node_pkg.read_bytes()).hexdigest()
    if actual_sha != expected_sha:
        sys.exit("[错误] node.exe SHA256 校验失败")
    target_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy(node_pkg, exe)
    version = subprocess.run([str(exe), "--version"], capture_output=True, text=True)
    print(f"      node 就绪: {exe} ({version.stdout.strip()})")


def install_web_runtime(skip: bool) -> None:
    target = RUNTIME / "web"
    if skip:
        print("[跳过] web 运行时")
        return
    print("[3/4] 拷贝 Next.js standalone 产物 ...")
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(STANDALONE, target, symlinks=False)
    print(f"      web 运行时就绪: {target}")



def install_lama_model(skip: bool) -> None:
    """[已废弃 2026-12-04] 空白卷本地修复不再使用 LaMa。

    LaMa ONNX 是 512×512 固定输入，整页压到 512 再放大，印刷小字全糊（真卷
    实测像素差异 34%），且效果不如 TELEA。空白卷现在走 Seedream 生成式清理
    （云端主通道），本地只保留 TELEA 兜底——不再需要 199MB 模型文件。

    保留该函数只为兼容旧命令行（--skip-lama 仍可传）。
    """
    print("[跳过] lama 模型已废弃（空白卷改用 Seedream + TELEA）")


def patch_tauri_conf() -> None:
    # windows-gnu 工具链下 NSIS 打包不会自动携带 WebView2Loader.dll，
    # 把它作为资源文件放进安装根目录（与 exe 同级）
    import shutil as _shutil
    for candidate in [ROOT / "src-tauri" / "target" / "release" / "WebView2Loader.dll",
                      ROOT / "src-tauri" / "target" / "debug" / "WebView2Loader.dll"]:
        if candidate.exists():
            _shutil.copy(candidate, ROOT / "src-tauri" / "WebView2Loader.dll")
            break
    conf = json.loads(CONF.read_text(encoding="utf-8"))
    resources = ["runtime/", "WebView2Loader.dll"]
    if conf.get("bundle", {}).get("resources") != resources:
        conf.setdefault("bundle", {})["resources"] = resources
        CONF.write_text(json.dumps(conf, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"[配置] tauri.conf.json bundle.resources -> {resources}")


def report() -> None:
    total = 0
    for sub in ["python", "node", "web", "ffmpeg"]:
        d = RUNTIME / sub
        if d.exists():
            size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
            total += size
            print(f"  {sub:<8} {size / 1024 / 1024:8.1f} MB")
    print(f"  合计     {total / 1024 / 1024:8.1f} MB  ->  {RUNTIME}")


TINYTEXX_API = "https://api.github.com/repos/rstudio/tinytex-releases/releases/latest"


def install_latex_runtime() -> None:
    """便携 TinyTeX —— manim 数学公式渲染(MathTex)依赖 latex/dvisvgm。

    从 rstudio/tinytex-releases 下载 Windows zip 包解到 runtime/latex;
    后端启动时(api/main.py)把 bin 前置进 PATH。缺失时 manim 的公式
    场景不可用(纯 Text 场景可用),数学动画模式自行报不可用。
    """
    target = RUNTIME / "latex"
    marker = target / ".tinytex-ok"
    if marker.exists():
        print("[跳过] latex 运行时(已安装)")
        return
    print("[6/6] 下载便携 TinyTeX(数学动画公式渲染依赖)...")
    release = json.loads(http_get(TINYTEXX_API))
    assets = [
        a
        for a in release.get("assets", [])
        if a["name"].startswith("TinyTeX") and a["name"].endswith(".zip")
    ]
    if not assets:
        print("      [警告] 未找到 TinyTeX zip 资产,跳过 latex 安装")
        return
    assets.sort(key=lambda a: a["size"])  # 最小的 TinyTeX-1 足够 manim 用
    asset = assets[0]
    CACHE.mkdir(exist_ok=True)
    pkg = CACHE / asset["name"]
    if not pkg.exists() or pkg.stat().st_size != asset["size"]:
        download(asset["browser_download_url"], pkg)
    tmp = CACHE / "tinytex-extract"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    with zipfile.ZipFile(pkg) as zf:
        zf.extractall(tmp)
    exes = list(tmp.rglob("latex.exe"))
    if not exes:
        shutil.rmtree(tmp, ignore_errors=True)
        print("      [警告] TinyTeX 包内未找到 latex.exe,跳过 latex 安装")
        return
    if target.exists():
        shutil.rmtree(target)
    tops = list(tmp.iterdir())
    if len(tops) == 1 and tops[0].is_dir():
        shutil.move(str(tops[0]), str(target))
    else:
        shutil.move(str(tmp), str(target))
    bins = list(target.rglob("latex.exe"))
    print(f"      latex 运行时就绪: {bins[0].parent if bins else target}")
    # dvisvgm:manim 把 MathTex 的 dvi 转矢量图用;TinyTeX-1 未含则补装
    dvisvgm = list(target.rglob("dvisvgm.exe"))
    tlmgr = list(target.rglob("tlmgr.bat"))
    if not dvisvgm and tlmgr:
        subprocess.run(
            [str(tlmgr[0]), "install", "dvisvgm"],
            capture_output=True, text=True, timeout=600,
        )
        dvisvgm = list(target.rglob("dvisvgm.exe"))
        print(f"      dvisvgm 补装: {'成功' if dvisvgm else '失败(公式场景可能受限)'}")
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("ok", encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-python", action="store_true")
    ap.add_argument("--skip-node", action="store_true")
    ap.add_argument("--skip-web", action="store_true")
    ap.add_argument("--skip-ffmpeg", action="store_true")
    ap.add_argument("--skip-lama", action="store_true", help="[已废弃] LaMa 模型不再打包")
    ap.add_argument(
        "--with-latex",
        action="store_true",
        help="安装 TinyTeX 运行时（约 580MB）；仅恢复 Manim 数学动画时需要",
    )
    args = ap.parse_args()

    require_baseline()
    CACHE.mkdir(exist_ok=True)
    RUNTIME.mkdir(exist_ok=True)
    install_python_runtime(args.skip_python)
    install_node_runtime(args.skip_node)
    install_web_runtime(args.skip_web)
    if not args.skip_ffmpeg:
        from prepare_media import prepare
        prepare(RUNTIME, VENDOR)
    # LaMa 已废弃：空白卷走 Seedream（云端主通道）+ TELEA（本地兜底），
    # 不再打包 199MB 的 lama_fp32.onnx。
    if args.with_latex:
        install_latex_runtime()
    else:
        print("[跳过] latex 运行时（math_animator 已下线；恢复时加 --with-latex）")
    patch_tauri_conf()
    print("[完成] 运行时组装结果:")
    report()


if __name__ == "__main__":
    main()
