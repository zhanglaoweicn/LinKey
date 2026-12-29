#!/usr/bin/env python3
"""LinkTutor 对话解题（deep_solve）质量评测 — 学科 × 学段。

对 `docs/gold-standard/solve-v1.json` 逐题调用本地 `deeptutor run deep_solve`，
抽取首行 `**答案：…**` 与 expected_answer 归一化比对，并统计：
  - 各学科 / 学段的答案正确率
  - 答案格式合规率（首行是否给 `**答案：…**`）
  - expected_method_markers 命中率（例如小学竖式题是否讲了个位/十位/进位）
  - 平均耗时

用法：
  python scripts/eval_solve.py --out docs/eval-reports/solve-v1-on.json
  python scripts/eval_solve.py --flag 0 --out docs/eval-reports/solve-v1-off.json

默认使用仓库内置 runtime Python 与 `data-home`；可用 --python/--vendor/--home 覆盖。
`--flag 0|1` 设置 LINKEY_ENABLE_SUBJECT_PLAYBOOKS，用于开/关对照。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _norm(text: str) -> str:
    raw = str(text or "").lower()
    raw = raw.replace("$", "").replace("\\(", "").replace("\\)", "")
    raw = raw.replace("−", "-").replace("–", "-").replace("—", "-")
    raw = raw.replace("²", "2").replace("³", "3")
    raw = raw.replace("×", "x").replace("·", "*").replace("\\times", "x")
    raw = raw.replace("（", "(").replace("）", ")").replace("，", ",")
    raw = raw.replace("。", ".").replace("；", ";").replace("：", ":")
    raw = re.sub(r"\\[a-zA-Z]+", "", raw)
    raw = raw.replace("{", "").replace("}", "").replace("^", "")
    raw = re.sub(r"[\s,，。；;：:!?！？、()（）\[\]【】{}*\"'“”‘’]+", "", raw)
    return raw


def _numbers(text: str) -> list[str]:
    return re.findall(r"-?\d+(?:\.\d+)?", _norm(text))


def _answer_matches(expected: str, got: str) -> bool:
    exp = _norm(expected)
    ref = _norm(got)
    if not exp or not ref:
        return False
    if exp in ref or ref in exp:
        return True
    exp_nums = _numbers(exp)
    ref_nums = set(_numbers(ref))
    return bool(exp_nums) and all(n in ref_nums for n in exp_nums)


def _extract_answer(text: str) -> str:
    """First `**答案：…**` (or plain 答案：…) line, tolerant of markdown."""
    for line in str(text or "").splitlines():
        stripped = line.strip().strip("*").strip()
        match = re.search(r"答案\s*[:：]\s*(.+)", stripped)
        if match:
            answer = match.group(1).strip()
            answer = re.sub(r"^\*+|\*+$", "", answer).strip()
            return answer
    return ""


def _parse_cli_json(stdout: str) -> str:
    """Reassemble the assistant answer from `deeptutor run --format json` NDJSON."""
    outputs: list[str] = []
    chunk_bufs: dict[str, str] = {}
    chunk_order: list[str] = []
    legacy: list[str] = []
    for line in str(stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict) or item.get("type") != "content":
            continue
        text = str(item.get("content") or "")
        if not text:
            continue
        meta = item.get("metadata") or {}
        kind = str(meta.get("trace_kind") or "")
        if kind == "llm_output":
            outputs.append(text)
        elif kind == "llm_chunk":
            call_id = str(meta.get("call_id") or "")
            if call_id not in chunk_bufs:
                chunk_bufs[call_id] = ""
                chunk_order.append(call_id)
            chunk_bufs[call_id] += text
        else:
            legacy.append(text)
    if outputs:
        return outputs[-1]
    if chunk_order:
        return chunk_bufs[chunk_order[-1]]
    return "".join(legacy)


def _run_one(
    *, python: str, vendor: Path, home: Path, case: dict, timeout: float, extra_env: dict[str, str]
) -> tuple[str, str, float]:
    config = {
        "k12_tutor": True,
        "subject": str(case.get("subject") or ""),
        "grade_band": str(case.get("grade_band") or ""),
    }
    env = os.environ.copy()
    env["PYTHONPATH"] = str(vendor) + os.pathsep + env.get("PYTHONPATH", "")
    env["DEEPTUTOR_HOME"] = str(home)
    env.update(extra_env)
    cmd = [
        python,
        "-m",
        "deeptutor_cli",
        "run",
        "deep_solve",
        str(case.get("question") or ""),
        "--language",
        "zh",
        "--config-json",
        json.dumps(config, ensure_ascii=False),
        "--format",
        "json",
    ]
    started = time.time()
    proc = subprocess.run(
        cmd,
        cwd=str(vendor),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    elapsed = time.time() - started
    answer_text = _parse_cli_json(proc.stdout)
    if not answer_text and proc.stderr.strip():
        answer_text = proc.stderr.strip()
    return answer_text, proc.stdout + "\n" + proc.stderr, elapsed


def _ratio(hit: int, total: int) -> float:
    return round(hit / total, 4) if total else 0.0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cases", type=Path, default=ROOT / "docs/gold-standard/solve-v1.json")
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--python", default=str(ROOT / "src-tauri/runtime/python/python.exe"))
    ap.add_argument("--vendor", type=Path, default=ROOT / "vendor/DeepTutor")
    ap.add_argument("--home", type=Path, default=ROOT / "data-home")
    ap.add_argument("--flag", choices=("0", "1"), default=None,
                    help="Set LINKEY_ENABLE_SUBJECT_PLAYBOOKS for this run")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--timeout", type=float, default=240.0)
    ap.add_argument("--delay", type=float, default=0.0)
    args = ap.parse_args()

    cases = json.loads(args.cases.read_text(encoding="utf-8"))
    if args.limit > 0:
        cases = cases[: args.limit]
    if not cases:
        print("没有用例。", file=sys.stderr)
        return 2
    extra_env: dict[str, str] = {}
    if args.flag is not None:
        extra_env["LINKEY_ENABLE_SUBJECT_PLAYBOOKS"] = "1" if args.flag == "1" else "0"

    results: list[dict] = []
    by_subject: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "correct": 0, "marker": 0})
    by_band: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "correct": 0, "marker": 0})
    latencies: list[float] = []
    format_ok = 0
    correct = 0
    marker_hits = 0

    print(f"解题评测：{len(cases)} 题，flag={args.flag or 'default'} → {args.home}")
    print("-" * 78)
    for idx, case in enumerate(cases, 1):
        cid = str(case.get("id") or f"case-{idx}")
        subject = str(case.get("subject") or "")
        band = str(case.get("grade_band") or "")
        started = time.time()
        error = ""
        try:
            answer_text, raw, elapsed = _run_one(
                python=args.python,
                vendor=args.vendor,
                home=args.home,
                case=case,
                timeout=args.timeout,
                extra_env=extra_env,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            answer_text, raw, elapsed = "", str(exc), time.time() - started
            error = str(exc)
        latencies.append(elapsed)
        expected = str(case.get("expected_answer") or "")
        acceptable = [
            str(item)
            for item in (case.get("acceptable_answers") or [])
            if str(item).strip()
        ]
        got = _extract_answer(answer_text)
        ok_format = bool(got)
        hit = bool(got) and any(
            _answer_matches(candidate, got)
            for candidate in [expected, *acceptable]
            if candidate
        )
        markers = [str(m) for m in (case.get("expected_method_markers") or []) if str(m).strip()]
        marker_hit = bool(markers) and any(
            m.lower() in answer_text.lower() for m in markers
        )
        if ok_format:
            format_ok += 1
        if hit:
            correct += 1
        if marker_hit:
            marker_hits += 1
        for bucket in (by_subject[subject], by_band[band]):
            bucket["total"] += 1
            bucket["correct"] += int(hit)
            bucket["marker"] += int(marker_hit)
        status = "OK" if hit else ("FMT" if not ok_format else "WRONG")
        print(
            f"[{idx:02d}/{len(cases)}] {cid:<22} {status:<5} {elapsed:5.1f}s  answer={got or '-'}",
            flush=True,
        )
        results.append(
            {
                "id": cid,
                "subject": subject,
                "grade_band": band,
                "question": str(case.get("question") or ""),
                "expected_answer": expected,
                "extracted_answer": got,
                "correct": hit,
                "format_ok": ok_format,
                "expected_method_markers": markers,
                "marker_hit": marker_hit,
                "latency_s": round(elapsed, 2),
                "error": error,
                "raw_chars": len(raw),
            }
        )
        if args.delay > 0:
            time.sleep(args.delay)

    summary = {
        "total": len(results),
        "correct": correct,
        "accuracy": _ratio(correct, len(results)),
        "format_ok": format_ok,
        "format_rate": _ratio(format_ok, len(results)),
        "marker_hits": marker_hits,
        "marker_rate": _ratio(marker_hits, len(results)),
        "avg_latency_s": round(sum(latencies) / max(len(latencies), 1), 2),
        "by_subject": {
            key: {
                "total": v["total"],
                "correct": v["correct"],
                "accuracy": _ratio(v["correct"], v["total"]),
                "marker_hits": v["marker"],
            }
            for key, v in sorted(by_subject.items())
        },
        "by_grade_band": {
            key: {
                "total": v["total"],
                "correct": v["correct"],
                "accuracy": _ratio(v["correct"], v["total"]),
                "marker_hits": v["marker"],
            }
            for key, v in sorted(by_band.items())
        },
    }
    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "cases_file": str(args.cases),
        "flag": args.flag,
        "python": args.python,
        "home": str(args.home),
        "summary": summary,
        "results": results,
    }
    print("-" * 78)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"report -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
