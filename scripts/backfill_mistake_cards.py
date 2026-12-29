"""存量错题回填知识卡对齐（Phase 7 / L2）。

用法：
    python scripts/backfill_mistake_cards.py [--home <DEEPTUTOR_HOME>] [--dry-run]

对每条有题干但 card_id 为空的错题做确定性归类（零 token），写回 card_id。
未命中的保持空串（宁缺毋滥）；失败不改动记录。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

VENDOR = Path(__file__).resolve().parents[1] / "vendor" / "DeepTutor"
sys.path.insert(0, str(VENDOR))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", default=os.environ.get("DEEPTUTOR_HOME"), required=not bool(os.environ.get("DEEPTUTOR_HOME")))
    parser.add_argument("--dry-run", action="store_true", help="只统计不写回")
    args = parser.parse_args()

    from deeptutor.services.mistakes.models import Mistake
    from deeptutor.services.mistakes.store import MistakeStore, align_card_id

    store = MistakeStore(home=args.home)
    rows = store.list()
    todo = [m for m in rows if not m.card_id and (m.question_text or "").strip()]
    print(f"错题 {len(rows)} 条，待对齐 {len(todo)} 条（home={args.home}）")

    aligned = 0
    for m in todo:
        card_id = align_card_id(m)
        if not card_id:
            continue
        aligned += 1
        print(f"  {m.id[:8]} [{m.subject or '?'}] -> {card_id}  题干: {(m.question_text or '')[:40]}")
        if not args.dry_run:
            m.card_id = card_id
            store.update(m)
    print(f"完成：对齐 {aligned}/{len(todo)}" + ("（dry-run 未写回）" if args.dry_run else ""))
    _ = Mistake  # 保持模型导入引用（字段扩展校验在导入时发生）
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
