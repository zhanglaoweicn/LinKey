# -*- coding: utf-8 -*-
"""分层安装版打包（2026-12-09）：绕开 makensis 2GB 压缩上限，并让日常更新只下 58MB。

runtime 有两个变化频率完全不同的部分，混在一起打会让每次改一行文案都要用户
重下 1GB：

    基础层  python/latex/ffmpeg/node/remotion   约 2.6GB   几乎不变
    业务层  web/（前端）+ deeptutor/（内核）      约 163MB  每次发版都变

所以：

    LinKey-Setup.exe       ← 壳 + 知识库 + 业务层（内置），约 58MB
    LinKey-runtime.zip     ← 仅基础层（DEFLATE 约 1.0GB），旁载，解压用系统 tar.exe

首次安装：两个文件放同一目录运行 Setup。
增量更新：只要 Setup.exe —— 基础层原样保留，只替换业务层。
基础层指纹写进 zip 内的 base.json，客户端据此判断要不要下那 1GB。

用法：
    python scripts/make_installer.py                 # 完整产物
    python scripts/make_installer.py --skip-zip      # 只重编 NSIS（两个 zip 已在位）

产物 → out/installer/{LinKey-Setup.exe, LinKey-runtime.zip, LinKey-app.zip, layers.json}
"""
from __future__ import annotations

import argparse
import os
import shutil
import hashlib
import json
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _read_version() -> str:
    """版本号散在三个文件里，必须一致，否则会编出自相矛盾的包。

    曾经踩过：tauri.conf.json 改成 0.3.9 而 src-tauri/Cargo.toml 还是 0.3.8。
    exe 的文件属性显示 0.3.9（来自 tauri.conf.json），但 updater.rs 里用
    ``env!("CARGO_PKG_VERSION")`` 比对版本 —— 装完新版仍认为自己旧，
    于是「提示更新 → 装完还是旧版 → 再提示」无限循环。宁可编不出来，也别发出去。
    """
    import json

    found: dict[str, str] = {}
    for rel in ("package.json", "src-tauri/tauri.conf.json"):
        path = ROOT / rel
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        version = str(data.get("version") or "").strip()
        if version:
            found[rel] = version

    cargo = ROOT / "src-tauri" / "Cargo.toml"
    if cargo.is_file():
        for line in cargo.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("version ="):
                found["src-tauri/Cargo.toml"] = stripped.split("=", 1)[1].strip().strip('"')
                break

    versions = set(found.values())
    if len(versions) > 1:
        detail = "，".join(f"{k}={v}" for k, v in found.items())
        raise SystemExit(
            f"[错误] 版本号不一致：{detail}\n"
            "  三处必须同步改。漏改 Cargo.toml 会让已装用户无限提示更新。"
        )
    return versions.pop() if versions else "0.0.0"


VERSION = _read_version()
PORTABLE = ROOT / "out" / f"LinKey-{VERSION}-portable"
OUT = ROOT / "out" / "installer"
NSIS = Path(sys.argv[0]).parent  # unused, resolved in main

# 安装器品牌资源：图标必须是真 .ico（多尺寸），欢迎图 / 页眉图是 MUI2 定尺寸 BMP。
# 缺了就现场生成，免得只改了模板的人在别的机器上编出"NSIS 地球图标"的包。
INSTALLER_ICON = ROOT / "src-tauri" / "icons" / "installer.ico"
BRAND_ASSETS = ROOT / "scripts" / "installer" / "assets"
WELCOME_BMP = BRAND_ASSETS / "welcome.bmp"
HEADER_BMP = BRAND_ASSETS / "header.bmp"

# 时间戳服务：用 RFC3161，证书过期后旧签名仍然有效（/tr + /td 必须成对出现）
TIMESTAMP_URL = "http://timestamp.digicert.com"


def ensure_brand_assets() -> None:
    if INSTALLER_ICON.is_file() and WELCOME_BMP.is_file() and HEADER_BMP.is_file():
        return
    print("[0/3] 生成安装器图标 / 欢迎页 / 页眉图…")
    subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "make_installer_assets.py")], check=True
    )


def _find_signtool() -> Path | None:
    import os

    explicit = os.environ.get("LINKEY_SIGNTOOL")
    if explicit and Path(explicit).is_file():
        return Path(explicit)
    found = shutil.which("signtool")
    if found:
        return Path(found)
    kits = Path(r"C:\Program Files (x86)\Windows Kits\10\bin")
    if kits.is_dir():
        cands = sorted(kits.glob("*/x64/signtool.exe"))
        if cands:
            return cands[-1]
    return None


def sign_artifact(path: Path) -> None:
    """Authenticode 签名安装包。

    没有证书时**不静默跳过**——"安装界面显示未知发布者"就是这么来的：
    VERSIONINFO 里的 CompanyName 只进文件属性，UAC 弹窗认的是签名证书的 O/CN。
    没有签名，Windows 一律显示"未知发布者"。
    """
    import os

    thumb = os.environ.get("LINKEY_CERT_THUMBPRINT")
    if not thumb:
        print(
            f"      {path.name} 未签名（LINKEY_CERT_THUMBPRINT 未设置）\n"
            "        → UAC 与「属性 → 数字签名」会显示「未知发布者」，\n"
            "          浏览器下载还可能被 SmartScreen 拦一次。方案见 docs/plan-代码签名.md"
        )
        return
    signtool = _find_signtool()
    if signtool is None:
        raise SystemExit(
            "找不到 signtool.exe：设 LINKEY_SIGNTOOL 指向它，或安装 Windows SDK 的签名工具"
        )
    subprocess.run(
        [
            str(signtool), "sign",
            "/sha1", thumb,          # 证书指纹：certmgr.msc 里那张代码签名证书
            "/fd", "sha256",         # 文件摘要算法
            "/tr", TIMESTAMP_URL, "/td", "sha256",  # RFC3161 时间戳
            str(path),
        ],
        check=True,
    )
    # /tw also reports a missing timestamp. SignTool returns nonzero for warnings.
    subprocess.run(
        [str(signtool), "verify", "/pa", "/all", "/tw", str(path)], check=True
    )
    print(f"      已签名：{path.name}")


def finalize_installer(path: Path) -> int:
    """Record the final size including the Authenticode certificate table."""
    sign_artifact(path)
    return path.stat().st_size


def find_makensis() -> Path:
    import os

    candidates = [
        # 环境变量显式指定优先（磁盘清理会动工具链——2026-11-14 tauri 缓存
        # 的 NSIS 被清掉过一次，便携副本放在 .build-cache）
        *( [Path(os.environ["DEEPTUTOR_NSIS"]) / "Bin" / "makensis.exe"]
           if os.environ.get("DEEPTUTOR_NSIS") else [] ),
        Path.home() / "AppData" / "Local" / "tauri" / "NSIS" / "Bin" / "makensis.exe",
        ROOT / ".build-cache" / "nsis-3.08" / "Bin" / "makensis.exe",
        ROOT / "src-tauri" / "target" / "release" / "nsis" / "NSIS" / "Bin" / "makensis.exe",
        # 解压目录名带下载批次（.build-cache/nsis-3/nsis-3.08/…），写死路径会随
        # 批次变化而失效，最后再按目录名兜底扫一遍。
        *sorted(ROOT.glob(".build-cache/nsis-*/**/Bin/makensis.exe")),
    ]
    for c in candidates:
        if c.exists():
            return c
    raise SystemExit(
        "makensis.exe 不存在。可从 https://github.com/tauri-apps/binary-releases/"
        "releases/download/nsis-3/nsis-3.zip 下载解压到 .build-cache/（或跑一次 tauri build）"
    )


LAYER_EXCLUDES = ("web", "python/Lib/site-packages/deeptutor")


def _in_layer(rel: str, prefixes: tuple[str, ...]) -> bool:
    return any(rel == p or rel.startswith(p + "/") for p in prefixes)


def _omit_base(rel: str) -> bool:
    return (_in_layer(rel, LAYER_EXCLUDES) or rel == "base.json"
            or "opencv_videoio_ffmpeg" in rel.lower()
            or rel.lower().endswith((".dist-info/direct_url.json", ".pdb"))
            or rel.startswith("python/Scripts/") or "/__pycache__/" in rel)


def base_fingerprint(src: Path) -> str:
    """基础层内容指纹：只对 (相对路径, 文件大小) 排序后哈希。

    不读文件内容——2.6G 全量 sha256 要几分钟。路径+大小足以捕捉增删文件
    和替换文件，捕捉不到"大小恰好相同的内容变更"（升级三方包时极少发生）。
    这个指纹写进 zip 内的 base.json，客户端拿它跟清单比对，决定要不要重下基础层。
    """
    h = hashlib.sha256()
    for p in sorted(src.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(src).as_posix()
        if _omit_base(rel):
            continue
        h.update(f"{rel}|{p.stat().st_size}\n".encode())
    return h.hexdigest()[:12]


def build_runtime_zip(src: Path, dst: Path, compression: str = "deflate") -> None:
    """runtime 的**基础层** → zip：python/latex/ffmpeg/node/remotion，排除 web 与 deeptutor。

    这两个被排除的目录属于业务层，每次发版都变，单独打 LinKey-app.zip。
    叠成一层的话，一个常量显示改动也要用户重下 1GB。
    """
    if dst.exists():
        dst.unlink()
    layer = base_fingerprint(src)
    store = compression == "store"
    method = zipfile.ZIP_STORED if store else zipfile.ZIP_DEFLATED
    n = 0
    with zipfile.ZipFile(
        dst, "w", allowZip64=True, compression=method, compresslevel=None if store else 9
    ) as zf:
        for p in src.rglob("*"):
            if not p.is_file():
                continue
            rel = p.relative_to(src).as_posix()
            if _omit_base(rel):
                continue
            zf.write(p, rel)
            n += 1
        # 指纹随包下发：客户端比对清单里的 layer，判断基础层是否过期。
        zf.writestr("base.json", json.dumps({"layer": layer}, ensure_ascii=False))
    # 同步落到磁盘，本地开发/便携目录也要能读到自己的层号。
    (src / "base.json").write_text(
        json.dumps({"layer": layer}, ensure_ascii=False), encoding="utf-8"
    )
    print(
        f"runtime.zip（基础层 {layer}）完成：{dst}（{n} 个文件，"
        f"{dst.stat().st_size / 1e9:.2f} GB，{compression}）"
    )
    return layer


def build_app_zip(src: Path, dst: Path, layer: str | None = None) -> int:
    """runtime 的**业务层** → zip：web/ 与 deeptutor/，解压目标与基础层相同（$INSTDIR\\runtime）。

    zip 内路径保持相对 runtime 的原始布局，所以客户端对这个包只需解压到
    runtime 根，覆盖同名文件即可——不需要知道里面有什么。

    ``layer`` 会写成包内的 base.json。客户端 ``local_layer()`` 读
    ``runtime/base.json`` 判断基础层是否过期；这个文件原本只由基础层解压产生，
    但增量更新不解基础层，一旦用户目录里丢了它就只剩「每次都认为基础层过期」
    这一种结果——那意味着每次更新都白白重下 1GB。业务层顺手带一份最稳。
    """
    if dst.exists():
        dst.unlink()
    n = 0
    with zipfile.ZipFile(
        dst, "w", allowZip64=True, compression=zipfile.ZIP_DEFLATED, compresslevel=9
    ) as zf:
        for pref in LAYER_EXCLUDES:
            root = src / pref
            if not root.exists():
                raise SystemExit(f"业务层缺失：{root}")
            for p in root.rglob("*"):
                if p.is_file():
                    rel = p.relative_to(src).as_posix()
                    if rel.startswith("web/") and rel.endswith((".js", ".json", ".map")):
                        if __package__:
                            from .release_guard import web_bytes
                        else:
                            from release_guard import web_bytes
                        zf.writestr(rel, web_bytes(rel, p.read_bytes()))
                    else:
                        zf.write(p, rel)
                    n += 1
        if layer and layer != "unknown":
            zf.writestr("base.json", json.dumps({"layer": layer}, ensure_ascii=False))
            n += 1
    print(f"app.zip（业务层）完成：{dst}（{n} 个文件，{dst.stat().st_size / 1e6:.0f} MB）")
    return n


def _resolve_layer(src: Path, zip_path: Path) -> str:
    """层号：本地 base.json 优先，没有就从基础层 zip 里读回来。

    曾经踩过：robocopy /MIR 从源头镜像 runtime 时会删掉目标里多出来的文件，
    base.json 因此消失，层号退化成 "unknown"，latest.json 于是指向
    LinKey-runtime-unknown.zip —— 用户点更新永远 404，且没人会想到去查层号。
    """
    local = src / "base.json"
    if local.is_file():
        try:
            return json.loads(local.read_text(encoding="utf-8"))["layer"]
        except (ValueError, KeyError):
            pass
    if zip_path.is_file():
        with zipfile.ZipFile(zip_path) as zf:
            try:
                return json.loads(zf.read("base.json").decode("utf-8"))["layer"]
            except (KeyError, ValueError):
                pass
    return "unknown"


def build_legacy_cleanup(out_dir: Path) -> Path:
    source = ROOT / "scripts" / "installer"
    hashes = source / "legacy-media.sha256"
    # ZIP layer 046d42fe53d8; also verified against the 0.3.100 installer.
    if hashlib.sha256(hashes.read_bytes().replace(b"\r\n", b"\n")).hexdigest() != (
        "8e7e0f8b1e15c485d49f96ae16712d1a9db44942ee16fd0b40d2d85185f74e7e"
    ):
        raise SystemExit("Unreviewed legacy file list")
    csc = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    out = out_dir / "LinKeyLegacyMedia.exe"
    subprocess.run([csc, "/nologo", "/target:exe", "/platform:x64", "/optimize+",
                    f"/resource:{hashes},legacy", f"/out:{out}", source / "LegacyMedia.cs"],
                   check=True)
    return out


def write_nsi(
    shell_exe: Path,
    version: str,
    knowledge: Path,
    out_dir: Path,
    app_zip: Path,
    *,
    embed_runtime: bool,
    out_file: str,
    runtime_zip: Path | None = None,
) -> Path:
    """渲染 NSIS 模板。embed_runtime=True 出完整包（内嵌运行时），False 出更新包。

    两者必须是不同的 gen.nsi 文件名：同一目录下连续编译两份时，共用一个中间
    文件会让后一次渲染覆盖前一次，最终编出两个一模一样的包。
    """
    nsi_path = ROOT / "scripts" / "installer" / "linkey-installer.nsi"
    readme = ROOT / "scripts" / "installer" / "README-INSTALLED.txt"
    if embed_runtime:
        import urllib.request
        offline = out_dir / "MicrosoftEdgeWebView2RuntimeInstallerX64.exe"
        if not offline.exists():
            with urllib.request.urlopen("https://msedge.sf.dl.delivery.mp.microsoft.com/filestreamingservice/files/dce095bb-66f3-4fd6-b0f0-fe4592ee7bc4/MicrosoftEdgeWebView2RuntimeInstallerX64.exe", timeout=180) as response:
                payload = response.read()
            if hashlib.sha256(payload).hexdigest() != "3676000d661ef2532b384d985c4e508862f3f7c0426a9e7c66895c28d9f0c8ac":
                raise SystemExit("Unexpected Microsoft WebView2 offline installer")
            offline.write_bytes(payload)
        if hashlib.sha256(offline.read_bytes()).hexdigest() != "3676000d661ef2532b384d985c4e508862f3f7c0426a9e7c66895c28d9f0c8ac":
            raise SystemExit("Unverified WebView2 installer")
    build_legacy_cleanup(out_dir)
    tpl = nsi_path.read_text(encoding="utf-8")
    with zipfile.ZipFile(app_zip) as layer_zip:
        if "python/Lib/site-packages/deeptutor/__init__.pyc" in layer_zip.namelist():
            tpl = tpl.replace(r"deeptutor\__init__.py" + '"', r"deeptutor\__init__.pyc" + '"')
    out = (tpl
           .replace("{{SHELL_EXE}}", str(shell_exe))
           .replace("{{SHELL_DIR}}", str(shell_exe.parent))
           .replace("{{KNOWLEDGE_DIR}}", str(knowledge))
           .replace("{{README}}", str(readme))
           .replace("{{APP_ZIP}}", str(app_zip))
           .replace("{{OUT_DIR}}", str(out_dir))
           .replace("{{OUT_FILE}}", out_file)
           .replace("{{INSTALLER_ICON}}", str(INSTALLER_ICON))
           .replace("{{WELCOME_BMP}}", str(WELCOME_BMP))
           .replace("{{HEADER_BMP}}", str(HEADER_BMP))
           .replace("{{VERSION}}", version)
           .replace("{{EMBED_DEFINE}}",
                    "!define EMBED_RUNTIME" if embed_runtime
                    else "; 更新包：不内嵌运行时")
           .replace("{{RUNTIME_ZIP}}", str(runtime_zip) if runtime_zip else ""))
    # 写到产物目录，不落在源码树里：gen.nsi 只是本次编译的中间件，
    # 留在 scripts/installer 会残留旧模板（渲染失败时 makensis 还会拿旧的编）。
    suffix = "full" if embed_runtime else "update"
    rendered = out_dir / f"linkey-installer.gen-{suffix}.nsi"
    # Unicode 模式的 makensis 要求 UTF-8 带 BOM（不带 BOM 报 Bad text encoding）
    rendered.write_text(out, encoding="utf-8-sig")
    return rendered


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-zip", action="store_true", help="跳过 runtime.zip 重打包（已在位时用）")
    ap.add_argument(
        "--skip-base",
        action="store_true",
        help="只重打业务层 app.zip，沿用现有 LinKey-runtime.zip（内核改动时用，省 8 分钟）",
    )
    ap.add_argument(
        "--compress",
        choices=("deflate", "store"),
        default="deflate",
        help="runtime.zip 的压缩方式（默认 deflate；store 仅供排查解压问题）",
    )
    ap.add_argument("--skip-compile", action="store_true", help="只打 runtime.zip，不编 NSIS")
    ap.add_argument(
        "--full-only",
        action="store_true",
        help="只编完整包 LinKey-Setup.exe（内嵌运行时，约 1.0GB）",
    )
    ap.add_argument(
        "--update-only",
        action="store_true",
        help="只编更新包 LinKey-Update.exe（仅业务层，约 66MB）",
    )
    ap.add_argument(
        "--layered-setup",
        action="store_true",
        help="Setup 不内嵌 runtime（约 66MB），需与 LinKey-runtime-*.zip 同目录运行",
    )
    ap.add_argument(
        "--source",
        type=Path,
        help=f"便携目录（默认 {PORTABLE}）。候选包请指向 make_portable --dest 的产物",
    )
    ap.add_argument(
        "--out",
        type=Path,
        help=f"产物目录（默认 {OUT}）。磁盘紧张时指向另一块盘，"
        "runtime.zip 与 Setup.exe 都落在这里",
    )
    args = ap.parse_args()

    # 发布门禁：路由索引必须与当前 router 源码指纹一致（避免启动静默回退 eager）。
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from publish_release import check_router_index

    check_router_index()

    portable = args.source.resolve() if args.source else PORTABLE
    if __package__:
        from .make_portable import check_distribution_tree
    else:
        from make_portable import check_distribution_tree
    check_distribution_tree(portable)
    if __package__:
        from .license_guard import verify as verify_licenses
    else:
        from license_guard import verify as verify_licenses
    verify_licenses(portable / "licenses", VERSION)
    shell_exe = portable / "LinKey.exe"
    runtime = portable / "runtime"
    # A previously staged runtime can pass the source-tree router check yet
    # omit modules imported lazily when a learner requests an exercise.
    study_root = runtime / "python/Lib/site-packages/deeptutor/services"
    for module in ("teaching_context", "material_links", "student_kb", "tutor_study/textbook", "llm/stream_timeout"):
        path = study_root / module
        if not path.with_suffix(".py").is_file() and not any(path.parent.glob(path.name + "*.pyd")):
            raise SystemExit(f"学习功能依赖缺失：{module}，请重新同步运行目录")
    if not shell_exe.exists():
        raise SystemExit(f"壳程序不存在：{shell_exe}")
    if not (runtime / "python").exists():
        raise SystemExit(f"runtime 不完整：{runtime}")
    if not [f for f in (portable / "knowledge" / "cards").rglob("*.json") if not f.name.startswith(".")]:
        raise SystemExit(
            f"知识库不完整：{portable / 'knowledge' / 'cards'}\n"
            "请先用 make_portable.py 重新组装（安装版会把它装到 $INSTDIR\\knowledge，"
            "首启由壳层播种到 %APPDATA%\\app.linkey.desktop\\knowledge）。"
        )

    from release_guard import check_file, check_zip, copy_public_knowledge
    import tempfile

    version = VERSION

    out_dir = args.out.resolve() if args.out else OUT
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / "LinKey-runtime.zip"
    app_zip = out_dir / "LinKey-app.zip"
    if args.skip_zip:
        print("[1/3][2/3] 跳过两个 zip（--skip-zip）")
        layer = _resolve_layer(runtime, zip_path)
    else:
        if args.skip_base:
            if not zip_path.is_file():
                raise SystemExit(f"--skip-base 但基础层包不存在：{zip_path}")
            print("[1/3] 沿用现有 runtime.zip（--skip-base）")
            layer = _resolve_layer(runtime, zip_path)
        else:
            print(f"[1/3] 打包 runtime.zip 基础层（{args.compress}，约 5-8 分钟）…")
            layer = build_runtime_zip(runtime, zip_path, compression=args.compress)
        # 业务层每次都要重打：内核（deeptutor）改了却沿用旧 app.zip，
        # 用户装完还是旧代码，是最难察觉的一类发布事故。
        print("[2/3] 打包 app.zip 业务层…")
        build_app_zip(runtime, app_zip, layer=layer)
    # Also scan reused ZIPs. A clean source tree says nothing about cached archives.
    for archive in (app_zip, zip_path):
        if archive.exists():
            check_zip(archive, archive == zip_path)
    for asset in (shell_exe, portable / "WebView2Loader.dll",
                  ROOT / "scripts/installer/README-INSTALLED.txt"):
        check_file(asset.name, asset.read_bytes())
    for asset in (portable / "licenses").rglob("*"):
        if asset.is_file():
            check_file(asset.name, asset.read_bytes(), dependency=True)

    # 顺手把层号补回磁盘，避免下一次又退化成 unknown。
    if layer != "unknown":
        try:
            (runtime / "base.json").write_text(
                json.dumps({"layer": layer}, ensure_ascii=False), encoding="utf-8"
            )
        except OSError:
            pass

    # 发布脚本读这份清单决定 latest.json 的 layers 字段，不必重复解析 zip。
    meta = {
        "version": version,
        "layer": layer,
        "base_zip": zip_path.name,
        "base_size": zip_path.stat().st_size if zip_path.is_file() else 0,
        "app_zip": app_zip.name,
        "app_size": app_zip.stat().st_size if app_zip.is_file() else 0,
    }

    if not args.skip_compile:
        if args.full_only and args.update_only:
            raise SystemExit("--full-only 与 --update-only 不能同时指定")
        if not args.update_only and not args.layered_setup and not zip_path.is_file():
            raise SystemExit(
                f"完整包需要内嵌运行时，但 {zip_path} 不存在。\n"
                "去掉 --skip-zip 重跑，或改用 --update-only / --layered-setup。"
            )
        probe = out_dir / "LinKeyWebViewCheck.exe"
        source = ROOT / "scripts" / "installer" / "webview_probe.c"
        if shutil.which("cl"):
            command = ["cl", "/nologo", "/O1", "/MT", str(source), "ole32.lib", "/Fe:" + str(probe)]
        elif shutil.which("gcc"):
            command = ["gcc", "-m64", "-Os", "-static", "-s", str(source), "-lole32", "-o", str(probe)]
        else:
            raise SystemExit("WebView2 probe requires x64 MSVC or MinGW GCC")
        subprocess.run(command, check=True, cwd=out_dir)
        makensis = find_makensis()
        ensure_brand_assets()

        # 先编更新包：它只有 66MB，脚本写错能在一分钟内暴露，
        # 不用等 1GB 那个包编完才发现标签/宏用错。
        targets = []
        if not args.full_only:
            targets.append(("LinKey-Update.exe", False))
        if not args.update_only:
            targets.append(("LinKey-Setup.exe", not args.layered_setup))

        with tempfile.TemporaryDirectory(prefix="linkey-knowledge-") as tmp:
            knowledge = Path(tmp)
            copy_public_knowledge(portable / "knowledge", knowledge)
            for out_file, embed in targets:
                if embed:
                    label = "完整包（内嵌运行时，约 1.0GB）"
                elif out_file == "LinKey-Setup.exe":
                    label = "分层安装包（不含运行时，需同目录 LinKey-runtime-*.zip）"
                else:
                    label = "更新包（仅业务层）"
                print(f"[3/3] 编译{label} → {out_file} …")
                nsi = write_nsi(
                    shell_exe, version, knowledge, out_dir, app_zip,
                    embed_runtime=embed, out_file=out_file, runtime_zip=zip_path,
                )
                subprocess.run([str(makensis), "/V2", str(nsi)], check=True, cwd=str(out_dir))
                produced = out_dir / out_file
                if not produced.is_file():
                    raise SystemExit(f"makensis 未产出 {produced}")
                size_key = "update_size" if out_file == "LinKey-Update.exe" else "full_size"
                meta[size_key] = finalize_installer(produced)
                print(f"      {out_file}: {produced.stat().st_size / 1e6:.0f} MB")

    meta["sha256"] = {}
    for name, field in (("LinKey-Setup.exe","full_size"), ("LinKey-Update.exe","update_size"),
                        ("LinKey-runtime.zip","base_size"), ("LinKey-app.zip","app_size")):
        if meta.get(field):
            with (out_dir / name).open("rb") as handle:
                meta["sha256"][name] = hashlib.file_digest(handle, "sha256").hexdigest()
    (out_dir / "layers.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"       层号 {layer}，业务层 {meta['app_size'] / 1e6:.0f} MB")
    if not args.skip_compile:
        print(f"产物目录：{out_dir}")


if __name__ == "__main__":
    main()
