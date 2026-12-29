#!/usr/bin/env python3
"""课程认知评测 runner：对 items.jsonl 与预测结果计算 EM / F1。

预测文件格式（二选一）：
1) JSONL：每行 {"id": "...", "answer": ["A","C"]} 或 {"id":"...","answer":"A,C"}
2) JSON 对象：{"item_id": ["A","C"], "item_id2": "B"}

用法：
  python scripts/eval_curriculum_bench.py --items knowledge/bench/items.jsonl \
      --predictions preds.jsonl --report-dir docs/eval-reports
  python scripts/eval_curriculum_bench.py --items knowledge/bench/items.jsonl --random-baseline
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LABELS = ("A", "B", "C", "D")


def read_jsonl(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def normalize_answer(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        parts = re.findall(r"[A-D]", value.upper())
        return sorted(set(parts))
    if isinstance(value, (list, tuple, set)):
        out = set()
        for item in value:
            if isinstance(item, str) and len(item) == 1 and item.upper() in LABELS:
                out.add(item.upper())
        return sorted(out)
    return []


def load_predictions(path: Path) -> dict[str, list[str]]:
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return {}
    if text.startswith("{") and "\n" not in text[:200]:
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict):
            return {
                str(k): normalize_answer(v.get("answer") if isinstance(v, dict) else v)
                for k, v in data.items()
            }
    preds: dict[str, list[str]] = {}
    for row in read_jsonl(path):
        if row.get("id"):
            preds[str(row["id"])] = normalize_answer(row.get("answer") or row.get("pred"))
    return preds


def score_item(gold: list[str], pred: list[str]) -> dict[str, float]:
    g = set(gold)
    p = set(pred)
    inter = len(g & p)
    em = 1.0 if g == p else 0.0
    precision = inter / len(p) if p else 0.0
    recall = inter / len(g) if g else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    return {"em": em, "f1": f1, "precision": precision, "recall": recall}


def validate_items(items: list[dict]) -> list[dict]:
    """Benchmark 质量门禁：返回问题列表（空列表表示通过）。"""
    issues: list[dict] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            issues.append({"index": idx, "code": "item_not_object"})
            continue
        item_id = str(item.get("id") or "")
        if not item_id:
            issues.append({"index": idx, "code": "missing_id"})
        elif item_id in seen_ids:
            issues.append({"index": idx, "item_id": item_id, "code": "duplicate_id"})
        seen_ids.add(item_id)
        options = item.get("options") if isinstance(item.get("options"), dict) else {}
        if set(options) != set(LABELS):
            issues.append({"index": idx, "item_id": item_id, "code": "invalid_option_labels"})
        texts = [str(options.get(label) or "").strip() for label in LABELS]
        if any(not text for text in texts):
            issues.append({"index": idx, "item_id": item_id, "code": "empty_option"})
        if len(set(texts)) != len(texts):
            issues.append({"index": idx, "item_id": item_id, "code": "duplicate_option_text"})
        raw_answer = item.get("answer")
        if isinstance(raw_answer, str):
            raw_letters = re.findall(r"[A-Za-z]", raw_answer.upper())
        elif isinstance(raw_answer, (list, tuple, set)):
            raw_letters = [str(value).strip().upper() for value in raw_answer if isinstance(value, str) and value.strip()]
        else:
            raw_letters = []
        if any(label not in LABELS for label in raw_letters):
            issues.append({"index": idx, "item_id": item_id, "code": "answer_label_out_of_range"})
        answer = normalize_answer(raw_answer)
        if not answer or len(answer) > 3:
            issues.append({"index": idx, "item_id": item_id, "code": "invalid_answer_size"})
        if not str(item.get("question") or "").strip():
            issues.append({"index": idx, "item_id": item_id, "code": "empty_question"})
    return issues


def evaluate(items: list[dict], predictions: dict[str, list[str]]) -> dict:
    by_family: dict[str, list[dict]] = defaultdict(list)
    by_subtask: dict[str, list[dict]] = defaultdict(list)
    by_subject: dict[str, list[dict]] = defaultdict(list)
    by_grade: dict[str, list[dict]] = defaultdict(list)
    by_cardinality: dict[str, list[dict]] = defaultdict(list)
    all_scores: list[dict] = []
    missing = 0
    for item in items:
        item_id = str(item.get("id") or "")
        gold = normalize_answer(item.get("answer"))
        if item_id not in predictions:
            missing += 1
            pred: list[str] = []
        else:
            pred = predictions[item_id]
        result = score_item(gold, pred)
        meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
        subject = str(meta.get("subject") or "unknown")
        grade = str(meta.get("grade") or "unknown")
        cardinality = str(len(gold)) if gold else "0"
        row = {
            "id": item_id,
            "family": item.get("family"),
            "subtask": item.get("subtask"),
            "subject": subject,
            "grade": grade,
            "cardinality": cardinality,
            **result,
        }
        all_scores.append(row)
        by_family[str(item.get("family"))].append(row)
        by_subtask[str(item.get("subtask"))].append(row)
        by_subject[subject].append(row)
        by_grade[grade].append(row)
        by_cardinality[cardinality].append(row)

    def summarize(rows: list[dict]) -> dict:
        if not rows:
            return {"count": 0, "em": 0.0, "f1": 0.0}
        return {
            "count": len(rows),
            "em": round(sum(r["em"] for r in rows) / len(rows), 4),
            "f1": round(sum(r["f1"] for r in rows) / len(rows), 4),
        }

    families = {k: summarize(v) for k, v in sorted(by_family.items())}
    subtasks = {k: summarize(v) for k, v in sorted(by_subtask.items())}
    subjects = {k: summarize(v) for k, v in sorted(by_subject.items())}
    grades = {k: summarize(v) for k, v in sorted(by_grade.items())}
    cardinality = {k: summarize(v) for k, v in sorted(by_cardinality.items())}
    overall = summarize(all_scores)
    overall["weighted_em"] = round(
        sum(summarize(rows)["em"] * len(rows) for rows in by_family.values()) / max(1, len(all_scores)), 4
    )
    overall["weighted_f1"] = round(
        sum(summarize(rows)["f1"] * len(rows) for rows in by_family.values()) / max(1, len(all_scores)), 4
    )
    overall["missing_predictions"] = missing
    item_issues = validate_items(items)
    return {
        "items": len(items),
        "predictions": len(predictions),
        "overall": overall,
        "families": families,
        "subtasks": subtasks,
        "subjects": subjects,
        "grades": grades,
        "cardinality": cardinality,
        "validation": {"ok": not item_issues, "issues": item_issues[:20]},
    }


def random_predictions(items: list[dict], seed: int = 20261217) -> dict[str, list[str]]:
    rng = random.Random(seed)
    subsets = [
        [LABELS[i] for i in range(4) if mask & (1 << i)]
        for mask in range(1, 16)
    ]
    return {str(item["id"]): rng.choice(subsets) for item in items}


def write_report(report: dict, report_dir: Path) -> tuple[Path, Path]:
    report_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    json_path = report_dir / f"curriculum-{stamp}.json"
    md_path = report_dir / f"curriculum-{stamp}.md"
    report = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"), **report}
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = [
        "# 课程认知评测报告（curriculum bench）",
        "",
        f"- 生成时间：{report['generated_at']}",
        f"- 题目数：{report['items']} · 预测数：{report['predictions']}",
        f"- Overall EM：{report['overall']['em']} · F1：{report['overall']['f1']}",
        f"- Missing predictions：{report['overall']['missing_predictions']}",
        "",
        "## 按任务族",
        "",
        "| 任务族 | 题量 | EM | F1 |",
        "|---|---:|---:|---:|",
    ]
    for family, row in report.get("families", {}).items():
        lines.append(f"| {family} | {row['count']} | {row['em']} | {row['f1']} |")
    lines += ["", "## 按子任务", "", "| 子任务 | 题量 | EM | F1 |", "|---|---:|---:|---:|"]
    for subtask, row in report.get("subtasks", {}).items():
        lines.append(f"| {subtask} | {row['count']} | {row['em']} | {row['f1']} |")
    for title, key in (("按学科", "subjects"), ("按年级", "grades"), ("按答案数量", "cardinality")):
        rows = report.get(key) or {}
        if not rows:
            continue
        lines += ["", f"## {title}", "", "| 分组 | 题量 | EM | F1 |", "|---|---:|---:|---:|"]
        for name, row in rows.items():
            lines.append(f"| {name} | {row['count']} | {row['em']} | {row['f1']} |")
    issues = (report.get("validation") or {}).get("issues") or []
    if issues:
        lines += ["", "## Bench 校验问题", ""]
        for issue in issues[:20]:
            lines.append(f"- `{issue.get('code')}` {issue.get('item_id') or issue.get('index')}")
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return json_path, md_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="课程认知评测 runner")
    parser.add_argument("--items", type=Path, default=ROOT / "knowledge" / "bench" / "items.jsonl")
    parser.add_argument("--predictions", type=Path, default=None)
    parser.add_argument("--random-baseline", action="store_true")
    parser.add_argument("--report-dir", type=Path, default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    items = read_jsonl(args.items)
    if not items:
        print(f"[bench] no items: {args.items}", file=sys.stderr)
        return 2
    if args.random_baseline:
        predictions = random_predictions(items)
        label = "random-baseline"
    elif args.predictions:
        predictions = load_predictions(args.predictions)
        label = args.predictions.name
    else:
        print("[bench] need --predictions or --random-baseline", file=sys.stderr)
        return 2
    report = evaluate(items, predictions)
    report["label"] = label
    if args.report_dir:
        report_dir = args.report_dir if args.report_dir.is_absolute() else (ROOT / args.report_dir)
        jp, mp = write_report(report, report_dir)
        print(f"[bench] wrote {jp}")
        print(f"[bench] wrote {mp}")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(
            f"[bench] {label}: items={report['items']} overall_em={report['overall']['em']} "
            f"overall_f1={report['overall']['f1']} families={report['families']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
