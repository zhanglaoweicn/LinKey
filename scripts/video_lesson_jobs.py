#!/usr/bin/env python3
"""Read-only viewer for the video-lesson job journal (jobs.sqlite3).

The journal is written by ``deeptutor.agents.video_lesson.jobs``. This script
opens it read-only (no creation, no writes) and prints recent jobs.

Usage:
  python scripts/video_lesson_jobs.py
  python scripts/video_lesson_jobs.py --limit 50 --status failed
  python scripts/video_lesson_jobs.py --db data-home/data/user/workspace/chat/video_lesson/jobs.sqlite3
  python scripts/video_lesson_jobs.py --json
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parent.parent
CANDIDATES = (
    ROOT / "data-home" / "data" / "user" / "workspace" / "chat" / "video_lesson" / "jobs.sqlite3",
    ROOT / "out" / "LinKey-0.3.8-portable" / "data" / "user" / "workspace" / "chat" / "video_lesson" / "jobs.sqlite3",
    ROOT / "data" / "user" / "workspace" / "chat" / "video_lesson" / "jobs.sqlite3",
)
STATUSES = ("queued", "running", "done", "failed", "cancelled", "interrupted")


def _resolve_db(raw: str | None) -> Path | None:
    if raw:
        path = Path(raw).expanduser()
        return path if path.is_absolute() else (Path.cwd() / path)
    for candidate in CANDIDATES:
        if candidate.is_file():
            return candidate
    return None


def _connect(path: Path) -> sqlite3.Connection:
    uri = f"file:{path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _rows(path: Path, limit: int, status: str | None) -> list[dict]:
    conn = _connect(path)
    try:
        sql = "SELECT * FROM jobs"
        params: list[object] = []
        if status:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY updated_at DESC LIMIT ?"
        params.append(limit)
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    out: list[dict] = []
    for row in rows:
        item = dict(row)
        try:
            item["meta"] = json.loads(item.pop("meta_json") or "{}")
        except (json.JSONDecodeError, TypeError):
            item["meta"] = {}
        item["duration_s"] = item["meta"].get("duration_s")
        out.append(item)
    return out


def _when(value: float | None) -> str:
    if not value:
        return "-"
    return datetime.fromtimestamp(float(value)).strftime("%m-%d %H:%M:%S")


def _print_table(rows: list[dict]) -> None:
    if not rows:
        print("没有任务记录。")
        return
    headers = ("updated", "id", "status", "stage", "progress", "duration", "error")
    body = []
    for row in rows:
        body.append((
            _when(row.get("updated_at")),
            str(row.get("id") or ""),
            str(row.get("status") or ""),
            str(row.get("stage") or ""),
            f"{float(row.get('progress') or 0):.0%}",
            f"{row['duration_s']:.1f}s" if isinstance(row.get("duration_s"), (int, float)) else "-",
            str(row.get("error") or "")[:60],
        ))
    widths = [max(len(headers[i]), *(len(line[i]) for line in body)) for i in range(len(headers))]
    print("  ".join(headers[i].ljust(widths[i]) for i in range(len(headers))))
    print("  ".join("-" * widths[i] for i in range(len(headers))))
    for line in body:
        print("  ".join(line[i].ljust(widths[i]) for i in range(len(headers))))


def main() -> int:
    parser = argparse.ArgumentParser(description="查看视频课件任务账本（只读）")
    parser.add_argument("--db", help="jobs.sqlite3 路径；缺省按开发/便携目录自动查找")
    parser.add_argument("--limit", type=int, default=20, help="最近 N 条（默认 20）")
    parser.add_argument("--status", choices=STATUSES, help="只看某个状态")
    parser.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON")
    args = parser.parse_args()

    path = _resolve_db(args.db)
    if path is None or not path.is_file():
        print("找不到 jobs.sqlite3。已尝试：", file=sys.stderr)
        for candidate in CANDIDATES:
            print(f"  {candidate}", file=sys.stderr)
        print("用 --db 指定实际路径，或先跑一次视频课件生成。", file=sys.stderr)
        return 2

    try:
        rows = _rows(path, max(1, min(args.limit, 500)), args.status)
    except sqlite3.Error as exc:
        print(f"读取失败：{exc}", file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
    else:
        print(f"db: {path}")
        _print_table(rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
