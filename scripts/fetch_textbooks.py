#!/usr/bin/env python3
"""从 TapXWorld/ChinaTextbook 下载 K12 教材 PDF 到 data/textbooks/raw/。

匹配依据：knowledge/textbook/books.yaml 的 subject/stage/grade/title；
仓库路径通过 GitHub API tree 解析（只读公开仓库）。已存在且字节数一致的 PDF 跳过。

用法：
  python scripts/fetch_textbooks.py --dry-run
  python scripts/fetch_textbooks.py
  python scripts/fetch_textbooks.py --only math_7a_rjb
"""

from __future__ import annotations

import argparse
import json
import os
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
BOOKS = ROOT / "knowledge" / "textbook" / "books.yaml"
RAW_DIR = ROOT / "data" / "textbooks" / "raw"
MANIFEST = ROOT / "data" / "textbooks" / "download_manifest.json"
TREE_CACHE = ROOT / ".tmp-ct-tree.json"
REPO = "TapXWorld/ChinaTextbook"
RAW_BASE = f"https://raw.githubusercontent.com/{REPO}/master/"


def read_yaml(path: Path) -> dict[str, Any]:
    import yaml  # type: ignore

    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def get_tree() -> list[dict[str, Any]]:
    if TREE_CACHE.is_file():
        try:
            data = json.loads(TREE_CACHE.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("tree"), list):
                return data["tree"]
        except (OSError, ValueError):
            pass
    url = f"https://api.github.com/repos/{REPO}/git/trees/master?recursive=1"
    req = urllib.request.Request(url, headers={"User-Agent": "linkey-research"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.load(r)
    TREE_CACHE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return data.get("tree") or []


def _norm(text: str) -> str:
    return "".join(str(text or "").replace("·", "").replace(" ", "").split())


_CN_NUM = {"一": "1", "二": "2", "三": "3", "四": "4", "五": "5", "1": "1", "2": "2", "3": "3", "4": "4", "5": "5"}


def _grade_variants(grade: str) -> list[str]:
    g = _norm(grade)
    if not g:
        return []
    variants = [g]
    if g.endswith("上") or g.endswith("下"):
        variants.append(g + "册")
    if g == "九年级全":
        variants.extend(["九年级全一册", "九年级全册"])
    def _num_of(raw: str) -> str:
        num = raw
        if num.startswith("第") and num.endswith("册"):
            num = num[1:-1]
        return _CN_NUM.get(num, num)

    if g.startswith("选择性必修"):
        num = g[len("选择性必修"):]
        variants.append("选择性必修" + _num_of(num))
    elif g.startswith("必修"):
        num = g[len("必修"):]
        variants.append("必修" + _num_of(num))
    return list(dict.fromkeys(variants))


def match_paths(books: list[dict[str, Any]], tree: list[dict[str, Any]]) -> dict[str, str]:
    """为每个 book_prefix 找到唯一匹配的仓库 PDF 路径（找不到留空）。

    支持分片文件（.pdf.1/.pdf.2）：返回主片 .pdf.1，下载时自动拼接。
    """
    pdf_entries: list[dict[str, Any]] = []
    for x in tree:
        if x.get("type") != "blob":
            continue
        path = str(x.get("path") or "")
        lower = path.lower()
        if lower.endswith(".pdf") or ".pdf." in lower:
            pdf_entries.append(x)
    out: dict[str, str] = {}
    for book in books:
        prefix = str(book.get("book_prefix") or "")
        subject = str(book.get("subject") or "")
        stage = str(book.get("stage") or "")
        grade = str(book.get("grade") or "")
        if subject == "math" and stage == "primary":
            base_prefix = "小学/数学/人教版/"
        elif subject == "math" and stage == "junior":
            base_prefix = "初中/数学/人教版-人民教育出版社/"
        elif subject == "math" and stage == "senior":
            base_prefix = "高中/数学/人教版（A版）"
        elif subject == "physics":
            base_prefix = "初中/物理/人教版-人民教育出版社/" if stage == "junior" else "高中/物理/人教版-人民教育出版社/"
        elif subject == "chemistry":
            base_prefix = "初中/化学/人教版-人民教育出版社/" if stage == "junior" else "高中/化学/人教版-人民教育出版社/"
        elif subject == "biology":
            base_prefix = "初中/生物学/人教版-人民教育出版社/" if stage == "junior" else "高中/生物学/人教版-人民教育出版社/"
        else:
            out[prefix] = ""
            continue
        variants = _grade_variants(grade)
        candidates: list[tuple[int, str]] = []
        for item in pdf_entries:
            path = str(item.get("path") or "")
            if not path.startswith(base_prefix):
                continue
            name = _norm(path.rsplit("/", 1)[-1])
            name = name.replace("（A版）", "").replace("（B版）", "")
            # split files: only consider .pdf.1 as entry (concat with siblings later)
            if ".pdf." in path.lower():
                if not path.lower().endswith(".pdf.1"):
                    continue
                name = name.replace(".pdf1", "")
            else:
                name = name.replace(".pdf", "")
            matched = False
            for variant in variants:
                if variant in name:
                    # avoid 必修 matching 选择性必修
                    if variant.startswith("必修") and not grade.startswith("选择性必修"):
                        stripped = name.replace("选择性必修" + variant[len("必修"):], "")
                        if variant not in stripped:
                            continue
                    matched = True
                    break
            if matched:
                candidates.append((1, path))
        candidates.sort(key=lambda x: x[1])
        out[prefix] = candidates[0][1] if candidates else ""
    return out


def _fetch_bytes(repo_path: str) -> bytes:
    url = RAW_BASE + urllib.parse.quote(repo_path)
    req = urllib.request.Request(url, headers={"User-Agent": "linkey-research"})
    with urllib.request.urlopen(req, timeout=300) as r:
        return r.read()


def download_one(repo_path: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    parts: list[str] = []
    if repo_path.lower().endswith(".pdf.1"):
        base = repo_path[: -len(".1")]
        parts = [repo_path]
        for idx in range(2, 5):
            candidate = f"{base}.{idx}"
            try:
                data = _fetch_bytes(candidate)
            except Exception:  # noqa: BLE001
                break
            parts.append(candidate)
        with tmp.open("wb") as f:
            for part in parts:
                f.write(_fetch_bytes(part))
    else:
        with tmp.open("wb") as f:
            f.write(_fetch_bytes(repo_path))
    head = tmp.open("rb").read(5)
    if head != b"%PDF-":
        tmp.unlink(missing_ok=True)
        raise ValueError(f"downloaded file is not PDF: {repo_path}")
    tmp.replace(dest)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="下载 K12 教材 PDF")
    parser.add_argument("--books", type=Path, default=BOOKS)
    parser.add_argument("--raw-dir", type=Path, default=RAW_DIR)
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    parser.add_argument("--only", action="append", default=[])
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--workers", type=int, default=1, help="并发下载数")
    args = parser.parse_args(argv)

    books = [b for b in (read_yaml(args.books).get("books") or []) if isinstance(b, dict)]
    tree = get_tree()
    matches = match_paths(books, tree)
    sizes = {
        str(x.get("path")): int(x.get("size") or 0)
        for x in tree if x.get("type") == "blob"
    }
    manifest: dict[str, Any] = {"source_repo": REPO, "updated_at": "", "books": {}}
    rows = []
    selected = []
    for book in books:
        prefix = str(book.get("book_prefix") or "")
        if args.only and prefix not in args.only and str(book.get("book_id") or "") not in args.only:
            continue
        repo_path = matches.get(prefix, "")
        dest = args.raw_dir / f"{prefix}.pdf"
        expected = sizes.get(repo_path, 0) if repo_path else 0
        if args.limit and len(selected) >= args.limit:
            break
        selected.append((book, prefix, repo_path, dest, expected))

    def _task(item):
        book, prefix, repo_path, dest, expected = item
        status = "missing_upstream"
        error = ""
        if repo_path:
            if dest.is_file() and (not expected or dest.stat().st_size == expected):
                status = "exists"
            elif args.dry_run:
                status = "would_download"
            else:
                try:
                    # clean leftovers
                    for leftover in dest.parent.glob(dest.name + ".part*"):
                        leftover.unlink(missing_ok=True)
                    download_one(repo_path, dest)
                    status = "downloaded"
                except Exception as exc:  # noqa: BLE001
                    status = f"failed:{type(exc).__name__}"
                    error = str(exc)
        row = {
            "book_id": book.get("book_id"),
            "prefix": prefix,
            "repo_path": repo_path,
            "dest": str(dest),
            "bytes": dest.stat().st_size if dest.is_file() else 0,
            "expected_bytes": expected,
            "status": status,
        }
        if error:
            row["error"] = error[:300]
            print(f"[fetch] {prefix} FAILED: {error}")
        print(f"[fetch] {prefix}: {status} {repo_path}")
        return prefix, row

    workers = max(1, int(args.workers or 1))
    if workers > 1 and not args.dry_run:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(_task, selected))
    else:
        results = [_task(item) for item in selected]
    for prefix, row in results:
        manifest["books"][prefix] = row
        rows.append((prefix, row["status"], row["repo_path"]))
    if not args.dry_run:
        manifest["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        args.manifest.parent.mkdir(parents=True, exist_ok=True)
        args.manifest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    counts: dict[str, int] = {}
    for _, status, _ in rows:
        key = status.split(":")[0]
        counts[key] = counts.get(key, 0) + 1
    print("[fetch] SUMMARY " + json.dumps({"total": len(rows), "counts": counts}, ensure_ascii=False))
    return 0 if not any(s.startswith("failed") for _, s, _ in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
