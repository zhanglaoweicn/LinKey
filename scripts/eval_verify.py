#!/usr/bin/env python3
"""LinkTutor 解法验证金标准回归（种子期 20 题版）。

对本地 `/api/homework/verify-solution` 逐题跑一遍，输出：
  - 原解法判定准确率（solution_correct 是否等于人工标注）
  - 独立答案匹配率
  - “自信答错”数量（原解错误，却给高/中置信且未判错）
  - 需人工复核比例、平均耗时、模型分布

用法：
  python scripts/eval_verify.py \
      --cases docs/gold-standard/seed-20.json \
      --out docs/eval-reports/seed-20-baseline.json

  --base-url  后端地址，默认 http://127.0.0.1:64241
  --limit     只跑前 N 题
  --delay     每题间隔秒数，默认 0
  --strict    有任何判定错误/自信答错时退出码 1
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path


def _norm(text: str) -> str:
    raw = str(text or "").lower()
    raw = raw.replace("$", "").replace("\\(", "").replace("\\)", "")
    raw = raw.replace("−", "-").replace("–", "-").replace("—", "-")
    raw = raw.replace("⊥", "⊥").replace("→", "=").replace("⇌", "=")
    raw = raw.replace("₂", "2").replace("₃", "3").replace("₄", "4")
    raw = raw.replace("²", "2").replace("³", "3")
    # 常见单位写法：只影响答案匹配，不改产品判定。
    raw = raw.replace("g/cm3", "克/立方厘米").replace("g/cm³", "克/立方厘米")
    raw = raw.replace("kg/m3", "千克/立方米").replace("kg/m³", "千克/立方米")
    raw = raw.replace("km/h", "千米/小时").replace("m/s", "米/秒")
    raw = raw.replace("cm3", "立方厘米").replace("cm2", "平方厘米")
    raw = raw.replace("（", "(").replace("）", ")").replace("，", ",")
    raw = raw.replace("。", ".").replace("；", ";").replace("：", ":")
    raw = re.sub(r"\\[a-zA-Z]+", "", raw)
    raw = re.sub(r"[\s,，。；;：:!?！？()（）\[\]【】{}]+", "", raw)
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
    # 单位/写法不同（60km/h vs 60千米/小时）：数字齐全也算命中。
    exp_nums = _numbers(exp)
    ref_nums = set(_numbers(ref))
    return bool(exp_nums) and all(n in ref_nums for n in exp_nums)


def _post(base_url: str, payload: dict, timeout: float) -> dict:
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/homework/verify-solution",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fmt_bool(value) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    return "null"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cases", type=Path, default=Path("docs/gold-standard/seed-20.json"))
    ap.add_argument("--base-url", default="http://127.0.0.1:64241")
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--timeout", type=float, default=240.0)
    ap.add_argument("--delay", type=float, default=0.0)
    ap.add_argument("--strict", action="store_true")
    args = ap.parse_args()

    cases = json.loads(args.cases.read_text(encoding="utf-8"))
    if args.limit > 0:
        cases = cases[: args.limit]
    if not cases:
        print("没有用例。", file=sys.stderr)
        return 2

    results: list[dict] = []
    verdict_hits = 0
    answer_checked = 0
    answer_hits = 0
    confidently_wrong: list[str] = []
    missed_errors: list[str] = []
    false_alarms: list[str] = []
    latencies: list[float] = []
    conf_counter: Counter[str] = Counter()
    model_counter: Counter[str] = Counter()

    print(f"金标准回归：{len(cases)} 题 → {args.base_url}")
    print("-" * 78)
    for idx, case in enumerate(cases, 1):
        cid = str(case.get("id") or f"case-{idx}")
        expected_correct = case.get("expected_correct")
        payload = {
            "question_text": str(case.get("question") or ""),
            "solution_text": str(case.get("solution") or ""),
            "subject": str(case.get("subject") or ""),
            "grade_band": str(case.get("grade_band") or ""),
        }
        started = time.time()
        try:
            data = _post(args.base_url, payload, args.timeout)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            elapsed = time.time() - started
            latencies.append(elapsed)
            results.append(
                {
                    "id": cid,
                    "error": str(exc),
                    "latency_s": round(elapsed, 2),
                    "expected_correct": expected_correct,
                }
            )
            print(f"[ERR ] {cid:<28} {exc} ({elapsed:.1f}s)")
            continue
        elapsed = time.time() - started
        latencies.append(elapsed)

        predicted = data.get("solution_correct")
        confidence = str(data.get("confidence") or "unknown")
        conf_counter[confidence] += 1
        for model in data.get("models") or []:
            model_counter[str(model)] += 1

        verdict_ok = (
            expected_correct is not None and predicted is not None
            and bool(predicted) == bool(expected_correct)
        )
        if verdict_ok:
            verdict_hits += 1

        answer_ok = None
        expected_answer = str(case.get("expected_answer") or "")
        if expected_answer:
            answer_checked += 1
            answer_ok = _answer_matches(expected_answer, str(data.get("reference_answer") or ""))
            if answer_ok:
                answer_hits += 1

        if expected_correct is False and predicted is not False:
            missed_errors.append(cid)
            if confidence in {"high", "medium"}:
                confidently_wrong.append(cid)
        if expected_correct is True and predicted is False:
            false_alarms.append(cid)

        mark = "OK  " if verdict_ok else "FAIL"
        answer_mark = "-" if answer_ok is None else ("ok" if answer_ok else "miss")
        print(
            f"[{mark}] {cid:<28} verdict={_fmt_bool(predicted):<5} "
            f"conf={confidence:<6} answer={answer_mark:<4} {elapsed:5.1f}s"
        )
        results.append(
            {
                "id": cid,
                "subject": case.get("subject"),
                "tags": case.get("tags"),
                "expected_correct": expected_correct,
                "expected_answer": expected_answer,
                "solution_correct": predicted,
                "verdict_ok": verdict_ok,
                "answer_ok": answer_ok,
                "confidence": confidence,
                "needs_review": data.get("needs_review"),
                "reference_answer": data.get("reference_answer"),
                "models": data.get("models"),
                "message": data.get("message"),
                "latency_s": round(elapsed, 2),
            }
        )
        if args.delay > 0 and idx < len(cases):
            time.sleep(args.delay)

    total = len(cases)
    summary = {
        "total": total,
        "completed": len(latencies),
        "verdict_correct": verdict_hits,
        "verdict_accuracy": round(verdict_hits / total, 3) if total else 0,
        "answer_checked": answer_checked,
        "answer_correct": answer_hits,
        "answer_accuracy": round(answer_hits / answer_checked, 3) if answer_checked else None,
        "missed_errors": missed_errors,
        "confidently_wrong": confidently_wrong,
        "false_alarms": false_alarms,
        "needs_review_count": sum(1 for r in results if r.get("needs_review")),
        "avg_latency_s": round(sum(latencies) / len(latencies), 2) if latencies else None,
        "confidence": dict(conf_counter),
        "models": dict(model_counter),
    }

    print("-" * 78)
    print(
        f"判定准确率 {verdict_hits}/{total} "
        f"({summary['verdict_accuracy'] * 100:.1f}%) · "
        f"答案匹配 {answer_hits}/{answer_checked}"
        + (f" ({summary['answer_accuracy'] * 100:.1f}%)" if summary["answer_accuracy"] is not None else "")
    )
    print(
        f"自信答错 {len(confidently_wrong)} · 漏判错 {len(missed_errors)} · "
        f"误报错 {len(false_alarms)} · 需复核 {summary['needs_review_count']}/{total} · "
        f"平均 {summary['avg_latency_s']}s"
    )
    print(f"置信分布 {dict(conf_counter)} · 模型 {dict(model_counter)}")
    if missed_errors:
        print(f"漏判错：{', '.join(missed_errors)}")
    if false_alarms:
        print(f"误报错：{', '.join(false_alarms)}")

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "base_url": args.base_url,
        "cases_file": str(args.cases),
        "summary": summary,
        "results": results,
    }
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"报告：{args.out}")

    if args.strict and (verdict_hits != total or confidently_wrong):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
