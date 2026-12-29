#!/usr/bin/env python3
"""为 K12 新版 KP 索引生成知识卡（复用 build_knowledge_cards 的生成/校验逻辑）。

输入：knowledge/k12/math_g7/index.json（或其他 K12 索引）
输出：knowledge/cards/math/<kp_id>.json

特点：
- 不修改旧的 knowledge/index.json / 旧 601 卡；
- 新卡 review=seed，meta.draft=true，明确“未教研审”；
- 只允许把同章前面的 KP 或显式 prerequisites 作为先修候选，减少乱指。

用法：
  python scripts/build_k12_cards.py --dry-run
  python scripts/build_k12_cards.py --limit 1
  python scripts/build_k12_cards.py --ids math-j3-c01-kp01,math-j3-c01-kp02
  python scripts/build_k12_cards.py --limit 5 --p0-only
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "vendor" / "DeepTutor"))

# 必须在 import deeptutor 之前设置
os.environ.setdefault("DEEPTUTOR_HOME", str(ROOT / "data-home"))

from build_knowledge_cards import build_prompt, generate_one, validate_card  # noqa: E402

CARDS_DIR = ROOT / "knowledge" / "cards"
DEFAULT_INDEX = ROOT / "knowledge" / "k12" / "math_g7" / "index.json"


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def prompt_points(point: dict, points: list[dict]) -> dict[str, dict]:
    """只给同章前面的 KP + 显式先修，降低模型乱指先修。"""
    allowed = set(point.get("prerequisites") or [])
    for p in points:
        if p["id"] == point["id"]:
            break
        if p.get("chapter") == point.get("chapter"):
            allowed.add(p["id"])
    allowed.add(point["id"])
    return {p["id"]: p for p in points if p["id"] in allowed}


async def run(args: argparse.Namespace) -> int:
    index_path = Path(args.index)
    if not index_path.is_absolute():
        index_path = ROOT / index_path
    index = load_json(index_path)
    points: list[dict] = index["points"]
    by_id = {p["id"]: p for p in points}
    known_ids = set(by_id)

    if args.ids:
        targets = []
        for raw in args.ids.split(","):
            pid = raw.strip()
            if not pid:
                continue
            if pid not in by_id:
                print(f"索引中不存在: {pid}")
                return 1
            targets.append(by_id[pid])
    else:
        pool = [p for p in points if not args.p0_only or p.get("exam_weight") == 3]
        targets = pool[: args.limit] if args.limit else pool

    if not targets:
        print("没有目标 KP")
        return 0

    if args.dry_run:
        p = targets[0]
        print(build_prompt(p, prompt_points(p, points)))
        return 0

    state_path = index_path.parent / ".cards-state.json"
    state = load_json(state_path) if state_path.exists() else {}
    ok = failed = skipped = 0

    for p in targets:
        out = CARDS_DIR / p["subject"] / f"{p['id']}.json"
        if out.exists() and not args.force:
            print(f"[skip] {p['id']} 已有卡")
            skipped += 1
            continue
        prompt = build_prompt(p, prompt_points(p, points))
        try:
            card = await generate_one(p, prompt, verify=args.verify)
            problems = validate_card(card, p, known_ids)
            hard = [x for x in problems if not x.startswith("警告")]
            if hard:
                print(f"[FAIL] {p['id']}: {hard[:3]}")
                failed += 1
                continue
            card.setdefault("meta", {})
            card["meta"].update({
                "draft": True,
                "unreviewed": True,
                "source_index": str(index_path.relative_to(ROOT)).replace("\\", "/"),
                "generated_at": time.strftime("%Y-%m-%d %H:%M"),
            })
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(card, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(out)
            state[p["id"]] = {
                "card": str(out.relative_to(ROOT)).replace("\\", "/"),
                "ts": time.strftime("%Y-%m-%d %H:%M"),
            }
            state_path.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"[ OK ] {p['id']} {p['title']}")
            ok += 1
        except Exception as exc:  # noqa: BLE001
            print(f"[ERR] {p['id']}: {exc}")
            failed += 1

    print(f"\n生成 {ok} / 失败 {failed} / 跳过 {skipped}")
    return 1 if failed else 0


def main() -> int:
    ap = argparse.ArgumentParser(description="K12 新版知识卡生成")
    ap.add_argument("--index", default=str(DEFAULT_INDEX.relative_to(ROOT)))
    ap.add_argument("--ids", help="逗号分隔的 KP id")
    ap.add_argument("--limit", type=int, default=1, help="最多生成几张，默认 1")
    ap.add_argument("--p0-only", action="store_true", help="只生成 exam_weight=3 的 P0")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--verify", action="store_true", help="对例题做 cross_check（更慢）")
    args = ap.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
