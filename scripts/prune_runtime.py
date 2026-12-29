#!/usr/bin/env python3
"""剥掉运行时里永不执行的部分（2026-12-09）。

目标：4.1G 的 runtime 里有一大半是装完就再没被打开过的东西。分两档，
先无损后整包，且任何一档都能回滚。

  safe   无损。
         __pycache__/*.pyc   运行时自己会重建，只是首次 import 稍慢
         tests/ test/        第三方包自带的测试用例
         *.lib *.h *.hpp     链接期与编译期产物，运行不需要
         删除 __pycache__ 前逐目录核对「同目录有同名 .py」——只发 .pyc 的
         预编译部署形态删了就是 ModuleNotFoundError，宁可跳过。

  heavy  整包删除。清单里每个包都满足两条：全树 3356 个 .py 里 0 处 import，
         且不是别的必需包的运行时依赖（.libs 目录一律不动，那是父包的 dll）。

默认把东西移到 out/.prune-trash/ 而不是物理删除，确认打包没问题后再
`--delete` 清干净，或者直接删掉那个目录回滚。

用法:
    python scripts/prune_runtime.py --dry-run     # 只报告
    python scripts/prune_runtime.py               # 移到回收目录
    python scripts/prune_runtime.py --delete      # 直接删
    python scripts/prune_runtime.py --safe-only   # 只做无损档
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / "src-tauri" / "runtime"
SITE = RUNTIME / "python" / "Lib" / "site-packages"
TRASH = ROOT / "out" / ".prune-trash"

#: 运行时全树零 import，且不承担别的包的运行时依赖。
#: 每条都写清楚「为什么可以不装」，将来有人问起不用重新查一遍。
HEAVY: list[tuple[str, str]] = [
    ("torch", "docling 的推理后端；产品 parser_engine=text_only，全树 0 import"),
    ("torchvision", "torch 的兄弟包，同上"),
    ("torchgen", "torch 的代码生成器，构建期才用"),
    ("accelerate", "transformers 的分布式封装"),
    ("kernels", "HuggingFace kernels，随 transformers 一起走"),
    ("transformers", "docling 的模型层"),
    ("tokenizers", "transformers 的分词后端"),
    ("huggingface_hub", "transformers 的模型下载器"),
    ("hf_xet", "huggingface_hub 的传输层"),
    ("docling_parse", "docling 的版面解析器"),
    ("docling_core", "docling 的数据模型"),
    ("litellm", "直连多模型时代的客户层；现已改火山 agent plan + 自研 provider"),
    ("arelle", "XBRL 财报解析，与本产品无关"),
    ("botocore", "AWS SDK；产品不落 S3"),
    ("speech_recognition", "本地语音识别；语音走豆包云 API"),
    ("faker", "测试数据生成器"),
    ("primp", "Rust HTTP 客户端，仅测试链需要"),
    ("nltk", "NLP 语料工具，docling 系残留"),
    ("av", "PyAV，docling 的音视频读取"),
    ("av.libs", "PyAV 的 FFmpeg dll；产品转码走 runtime/ffmpeg"),
    ("docling", "docling 主包；parser_engine=text_only 不调用"),
    ("docling_ibm_models", "docling 的模型封装"),
    ("litellm_cli", "litellm 命令行入口，随 litellm 一起移除"),
]

SAFE_DIR_NAMES = {"__pycache__", "tests", "test"}
SAFE_SUFFIXES = (".pyc", ".pyo", ".lib", ".h", ".hpp", ".exp", ".pdb")


def human(n: float) -> str:
    return f"{n / 1048576:.0f} MB" if n < 1073741824 else f"{n / 1073741824:.2f} GB"


def dir_size(path: Path) -> int:
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for name in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, name))
            except OSError:
                pass
    return total


def discard(path: Path, *, dry: bool, delete: bool) -> int:
    """统计并移走/删掉一个路径，返回字节数。"""
    size = dir_size(path) if path.is_dir() else path.stat().st_size
    if dry:
        return size
    if delete:
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
        return size
    dest = TRASH / path.relative_to(RUNTIME)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True) if dest.is_dir() else dest.unlink(missing_ok=True)
    shutil.move(str(path), str(dest))
    return size


def pycache_is_safe(cache_dir: Path) -> bool:
    """`__pycache__` 里的每个 .pyc 都要能在上一级找到同名 .py。

    只发 .pyc 的部署形态（有人用 compileall + 删源码）删了就再也 import
    不到——宁可整目录跳过，也不让安装版装完启动不了。
    """
    parent = cache_dir.parent
    for pyc in cache_dir.glob("*.pyc"):
        stem = pyc.name.split(".")[0]
        if not (parent / f"{stem}.py").is_file():
            return False
    return True


def prune_safe(*, dry: bool, delete: bool, log: list[str]) -> int:
    if not SITE.is_dir():
        raise SystemExit(f"找不到 site-packages：{SITE}")
    total = 0
    skipped: list[str] = []

    # topdown + 剪枝：整目录处理掉的必须从 dirnames 里摘掉，否则 walk 会
    # 走进已经被移走的 `__pycache__` 再把里面每个 .pyc 单独算一遍——
    # 预演数字会凭空多出一倍（2026-12-09 实测 1.24G vs 实际 575M）。
    for dirpath, dirnames, filenames in os.walk(SITE, topdown=True):
        current = Path(dirpath)
        for name in list(dirnames):
            if name not in SAFE_DIR_NAMES:
                continue
            path = current / name
            if name == "__pycache__" and not pycache_is_safe(path):
                skipped.append(str(path.relative_to(SITE)))
                dirnames.remove(name)
                continue
            total += discard(path, dry=dry, delete=delete)
            dirnames.remove(name)
        for fname in filenames:
            if Path(fname).suffix in SAFE_SUFFIXES:
                total += discard(current / fname, dry=dry, delete=delete)

    log.append(f"safe 档: {human(total)}")
    if skipped:
        log.append(f"  跳过 {len(skipped)} 个只含 .pyc 的 __pycache__（无 .py 源）")
        for item in skipped[:5]:
            log.append(f"    {item}")
    return total


def prune_heavy(*, dry: bool, delete: bool, keep: set[str], log: list[str]) -> int:
    total = 0
    for name, why in HEAVY:
        if name in keep:
            log.append(f"  保留 {name}（--keep 指定）")
            continue
        target = SITE / name
        if target.exists():
            size = discard(target, dry=dry, delete=delete)
            total += size
            log.append(f"  -{human(size):>9}  {name:<22} {why}")
        # 包目录删掉后 dist-info 也要清掉，否则许可清单会把未分发的组件
        # 列进 THIRD-PARTY-NOTICES，且入口点插件可能继续被加载。
        prefixes = (name.lower() + "-", name.lower().replace("-", "_") + "-")
        for meta in sorted(SITE.glob("*.dist-info")):
            if meta.name.lower().startswith(prefixes):
                total += discard(meta, dry=dry, delete=delete)
    log.append(f"heavy 档: {human(total)}")
    return total


def report_runtime_size() -> None:
    if RUNTIME.is_dir():
        print(f"runtime 当前体积: {human(dir_size(RUNTIME))}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只统计，不动任何文件")
    ap.add_argument("--delete", action="store_true", help="直接物理删除（默认移到 out/.prune-trash）")
    ap.add_argument("--safe-only", action="store_true", help="只做无损档")
    ap.add_argument("--keep", default="", help="逗号分隔，heavy 档里额外保留的包名")
    args = ap.parse_args()

    keep = {item.strip() for item in args.keep.split(",") if item.strip()}
    log: list[str] = []

    print("=" * 68)
    print("运行时剥离" + ("（预演，不改文件）" if args.dry_run else ""))
    print("=" * 68)
    report_runtime_size()

    safe_bytes = prune_safe(dry=args.dry_run, delete=args.delete, log=log)
    heavy_bytes = 0
    if not args.safe_only:
        print("\nheavy 档（整包）:")
        heavy_bytes = prune_heavy(dry=args.dry_run, delete=args.delete, keep=keep, log=log)

    print("\n--- 明细 ---")
    for line in log:
        print(line)

    total = safe_bytes + heavy_bytes
    print(f"\n合计可减: {human(total)}")
    if not args.dry_run:
        report_runtime_size()
        if not args.delete:
            print(f"已移入回收目录: {TRASH}")
            print("确认安装版能启动后，删掉该目录即可；要回滚就把它移回 runtime/。")

    print("\n下一步必须做一次导入烟测（剥离只保证静态无引用，运行期才知道）:")
    print(f'  "{RUNTIME / "python" / "python.exe"}" -c "import deeptutor.api.main"')
    return 0


if __name__ == "__main__":
    sys.exit(main())
