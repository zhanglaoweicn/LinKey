#!/usr/bin/env python3
"""汇总本地讲解反馈，供种子期每周抽检。

数据来源：`data/feedback/feedback.jsonl`（讲得对 / 讲错了 / 没看懂）。
只读本地文件，不上传。

用法：
  python scripts/feedback_report.py --path out/LinkTutor-0.1.0-portable/data/feedback/feedback.jsonl
  python scripts/feedback_report.py --last-days 7 --samples 20
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path


def _parse_ts(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--path",
        type=Path,
        default=Path("out/LinkTutor-0.1.0-portable/data/feedback/feedback.jsonl"),
    )
    ap.add_argument("--last-days", type=int, default=0, help="只统计最近 N 天，0=全部")
    ap.add_argument("--samples", type=int, default=20)
    ap.add_argument("--json-out", type=Path, default=None)
    args = ap.parse_args()

    if not args.path.is_file():
        print(f"没有反馈文件：{args.path}")
        return 0

    cutoff = None
    if args.last_days > 0:
        cutoff = datetime.now(timezone.utc) - timedelta(days=args.last_days)

    rows: list[dict] = []
    for line in args.path.read_text(encoding="utf-8").splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        ts = _parse_ts(str(item.get("created_at") or ""))
        if cutoff and ts and ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if cutoff and (ts is None or ts < cutoff):
            continue
        rows.append(item)

    by_verdict = Counter(str(r.get("verdict") or "?") for r in rows)
    by_capability = Counter(str(r.get("capability") or "chat") for r in rows)
    by_day = Counter((r.get("created_at") or "")[:10] for r in rows)

    print(f"反馈总数：{len(rows)}")
    print(f"讲得对 / 讲错了 / 没看懂：{by_verdict.get('correct', 0)} / {by_verdict.get('wrong', 0)} / {by_verdict.get('confused', 0)}")
    print(f"按能力：{dict(by_capability)}")
    if by_day:
        print("按日期：")
        for day in sorted(by_day):
            print(f"  {day or '未知'}  {by_day[day]}")

    bad = [r for r in rows if r.get("verdict") in {"wrong", "confused"}]
    print(f"\n负向反馈样本（最近 {min(args.samples, len(bad))} 条）：")
    for item in bad[-args.samples :]:
        print("-" * 70)
        print(f"{item.get('created_at', '')}  {item.get('verdict')}  {item.get('capability') or 'chat'}")
        print(f"题：{str(item.get('question') or '')[:180]}")
        print(f"讲：{str(item.get('answer') or '')[:220]}")

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(
            json.dumps(
                {
                    "total": len(rows),
                    "by_verdict": dict(by_verdict),
                    "by_capability": dict(by_capability),
                    "by_day": dict(by_day),
                    "negative_samples": bad[-args.samples :],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        print(f"\n报告：{args.json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
