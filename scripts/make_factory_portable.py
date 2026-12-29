#!/usr/bin/env python3
"""从已组装好的便携版生成“出厂干净包”：保留程序/运行时/知识库/许可，data 置空。

用途：发货或放 U 盘前，把开发机上的会话、错题、API Key、日志全部甩掉，
只留下可启动的空程序。不会修改源目录，写到新目录。

用法：
  python scripts/make_factory_portable.py \
      --source out/LinKey-0.3.7-portable \
      --dest   out/candidate/LinKey-0.3.7-factory

  --dry-run   只打印将复制的内容，不写盘
  --force     目标已存在且非空时清空重建（危险）
  --zip       额外打一个 zip（大文件，耗时）

说明：make_portable.py --dest 已能直接产出干净包；本脚本用于“手上只有一个
在用的便携目录”时剥离用户数据（它只读源目录，不删改源目录）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import zipfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONF = ROOT / "src-tauri" / "tauri.conf.json"

#: 允许复制到出厂包的根目录项；data/mistakes/practice/logs 一律不带。
ROOT_FILES = {"portable.flag", "README-PORTABLE.txt", "LinKey.exe", "WebView2Loader.dll",
             "启动 LinKey.bat"}
ROOT_DIRS = {"runtime", "licenses", "tools", "knowledge"}


def _human(n: int) -> str:
    return f"{n / 1024 / 1024:.1f} MB"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _version() -> str:
    try:
        return json.loads(CONF.read_text(encoding="utf-8"))["version"]
    except Exception:
        return "0.0.0"


def collect(source: Path) -> tuple[list[Path], list[Path]]:
    files: list[Path] = []
    dirs: list[Path] = []
    for item in sorted(source.iterdir()):
        if item.name in ROOT_FILES and item.is_file():
            files.append(item)
        elif item.name in ROOT_DIRS and item.is_dir():
            dirs.append(item)
    return files, dirs


def tree_size(paths: list[Path]) -> tuple[int, int]:
    total = count = 0
    for path in paths:
        if path.is_file():
            total += path.stat().st_size
            count += 1
            continue
        for f in path.rglob("*"):
            if f.is_file():
                total += f.stat().st_size
                count += 1
    return total, count


def build(source: Path, dest: Path, *, force: bool, dry_run: bool, zip_it: bool) -> None:
    if not source.is_dir():
        raise SystemExit(f"[错误] 源便携目录不存在：{source}")
    if not (source / "portable.flag").is_file():
        raise SystemExit(f"[错误] 源目录没有 portable.flag，不像是便携版：{source}")
    source = source.resolve()
    dest = dest.resolve()
    if source == dest or source in dest.parents:
        raise SystemExit("[错误] 目标不能等于/位于源目录内部")

    files, dirs = collect(source)
    if not (source / "LinKey.exe").is_file() or not (source / "runtime").is_dir():
        raise SystemExit("[错误] 源目录不完整（缺 LinKey.exe 或 runtime/）")
    cards = source / "knowledge" / "cards"
    if not [f for f in cards.rglob("*.json") if not f.name.startswith(".")]:
        raise SystemExit(f"[错误] 源目录没有知识卡：{cards}（先用 make_portable 组装）")

    total, count = tree_size(files + dirs)
    print(f"[1/3] 源：{source}")
    print(f"      将复制 {count} 个文件，约 {_human(total)}")
    for p in files:
        print(f"      + {p.name}")
    for p in dirs:
        print(f"      + {p.name}/")

    if dry_run:
        print("[dry-run] 未写盘。")
        return

    if dest.exists():
        if any(dest.iterdir()) and not force:
            raise SystemExit(
                f"[错误] 目标已存在且非空：{dest}\n"
                "确认要清空重建请加 --force（会删除目标目录内所有内容）。"
            )
        shutil.rmtree(dest)
    dest.mkdir(parents=True)

    print("[2/3] 复制程序、运行时与知识库 ...")
    for item in files:
        shutil.copy2(item, dest / item.name)
    for item in dirs:
        shutil.copytree(item, dest / item.name, symlinks=False)

    # 只创建空 data；首次启动由应用自己初始化设置/档案。
    (dest / "data").mkdir(exist_ok=True)
    (dest / "portable.flag").write_text(
        "便携模式标记。存在时，用户数据写入本目录的 data/ 子目录。\n", encoding="utf-8"
    )
    readme = source / "README-PORTABLE.txt"
    if readme.is_file():
        shutil.copy2(readme, dest / "README-PORTABLE.txt")

    # 出厂自检：data 必须为空，根目录不能夹带日志，知识库必须在。
    leaked = [p.name for p in (dest / "data").rglob("*") if p.is_file()]
    if leaked:
        raise SystemExit(f"[错误] data/ 不为空：{leaked[:5]}")
    logs = [p.name for p in dest.glob("*.log")]
    if logs:
        raise SystemExit(f"[错误] 根目录夹带日志：{logs}")
    for required in ("LinKey.exe", "README-PORTABLE.txt"):
        if not (dest / required).is_file():
            raise SystemExit(f"[错误] 出厂包缺少 {required}")
    card_count = len([f for f in (dest / "knowledge" / "cards").rglob("*.json") if not f.name.startswith(".")])
    if card_count == 0:
        raise SystemExit("[错误] 出厂包缺少知识卡")

    ver = _version()
    file_count = sum(1 for p in dest.rglob("*") if p.is_file())
    runtime_bytes = sum(p.stat().st_size for p in (dest / "runtime").rglob("*") if p.is_file())
    (dest / "BUILD-INFO.txt").write_text(
        "\n".join(
            [
                f"LinKey {ver} 出厂母盘",
                f"生成日期: {date.today().isoformat()}",
                f"文件数: {file_count}",
                f"知识卡: {card_count}",
                f"runtime 字节: {runtime_bytes}",
                f"LinKey.exe SHA256: {_sha256(dest / 'LinKey.exe')}",
                f"WebView2Loader.dll SHA256: {_sha256(dest / 'WebView2Loader.dll')}",
                "",
            ]
        ),
        encoding="utf-8",
        newline="\r\n",
    )

    print(f"[3/3] 出厂自检通过：data/ 为空，{card_count} 张知识卡在位。")
    if zip_it:
        zip_path = dest.parent / f"{dest.name}.zip"
        print(f"      压缩 {zip_path.name} ...")
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for f in dest.rglob("*"):
                if f.is_file():
                    zf.write(f, f.relative_to(dest.parent))
        print(f"      {zip_path}（{_human(zip_path.stat().st_size)}）")
    print(f"完成：{dest}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--source", required=True, type=Path)
    ap.add_argument("--dest", required=True, type=Path)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--zip", action="store_true")
    args = ap.parse_args()
    build(args.source, args.dest, force=args.force, dry_run=args.dry_run, zip_it=args.zip)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
