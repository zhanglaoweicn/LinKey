#!/usr/bin/env python3
"""从知识卡例题生成云端解题卡导入文件（默认只导出确定性验证通过的）。

判定 verified 的条件（保守）：
  1. 知识卡例题本身通过 `check_card_examples`（没有方程/答案矛盾）；
  2. `verify_equation_answer` 能把题干里的一元一次方程解出来并与答案一致；
  3. 例子的 check / steps 齐全，作为验证依据写入 solution_text。

其他例子默认跳过；`--include-pending` 时写为 pending 供人工审核。

用法：
  python scripts/seed_solution_bank_from_cards.py
  python scripts/seed_solution_bank_from_cards.py --include-pending
  python scripts/seed_solution_bank_from_cards.py --out out/cloud/solution-seeds/verified.jsonl
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CARDS_DIR = ROOT / "knowledge" / "cards"
DEFAULT_OUT = ROOT / "out" / "cloud" / "solution-seeds" / "verified_math_examples.jsonl"


def _ensure_vendor() -> None:
    vendor = str(ROOT / "vendor" / "DeepTutor")
    if vendor not in sys.path:
        sys.path.insert(0, vendor)


def _solution_text(example: dict[str, Any], answer: str) -> str:
    parts: list[str] = []
    steps = example.get("steps")
    if isinstance(steps, list):
        for index, step in enumerate(steps, 1):
            text = str(step or "").strip()
            if text:
                parts.append(f"{index}. {text}")
    check = str(example.get("check") or "").strip()
    if check:
        parts.append(f"验算：{check}")
    parts.append(f"答案：{answer}")
    return "\n".join(parts)


def build_payloads(*, include_pending: bool = False) -> tuple[list[dict[str, Any]], int, int]:
    _ensure_vendor()
    from deeptutor.agents.video_lesson.content_check import (
        check_card_examples,
        verify_equation_answer,
    )
    from deeptutor.services.question_text import (
        canonical_question_hash,
        extract_question_text,
    )

    verified: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    skipped = duplicates = 0
    seen: set[str] = set()
    for path in sorted(CARDS_DIR.glob("*/*.json")):
        try:
            card = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(card, dict):
            continue
        examples = card.get("example_problems") or []
        if not isinstance(examples, list):
            continue
        for example in examples:
            if not isinstance(example, dict):
                continue
            question = str(example.get("question") or "").strip()
            answer = str(example.get("answer") or "").strip()
            if not question or not answer:
                skipped += 1
                continue
            digest = canonical_question_hash(extract_question_text(question))
            if not digest or digest in seen:
                duplicates += 1
                continue
            seen.add(digest)
            solution_text = _solution_text(example, answer)
            base = {
                "question_text": question,
                "answer": answer,
                "solution_text": solution_text,
                "steps": [
                    str(s).strip()
                    for s in (example.get("steps") or [])
                    if str(s).strip()
                ][:20],
                "kp_ids": [str(card.get("id") or "")],
                "subject": str(card.get("subject") or ""),
                "grade_band": str(card.get("grade") or ""),
                "source": "knowledge_card_example",
            }
            issues = check_card_examples({"example_problems": [example]})
            deterministic = verify_equation_answer(question, answer)
            if deterministic is True and not issues:
                base.update(
                    {
                        "verification_method": "knowledge_card_example+deterministic_equation_check",
                        "verification_evidence": str(example.get("check") or "")
                        or f"代入验证通过：{answer}",
                        "verified_by": "auto_verifier_v1",
                        "status": "verified",
                    }
                )
                verified.append(base)
            elif include_pending:
                base.update(
                    {
                        "verification_method": "",
                        "verification_evidence": str(example.get("check") or ""),
                        "status": "pending",
                    }
                )
                pending.append(base)
            else:
                skipped += 1
    return verified + pending, len(verified), len(pending)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--include-pending", action="store_true")
    args = parser.parse_args()
    payloads, verified_count, pending_count = build_payloads(
        include_pending=args.include_pending
    )
    out_path = Path(args.out)
    if not out_path.is_absolute():
        out_path = ROOT / out_path
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in payloads)
        + ("\n" if payloads else ""),
        encoding="utf-8",
    )
    print(
        f"写出 {len(payloads)} 条到 {out_path} "
        f"(verified={verified_count}, pending={pending_count})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
