#!/usr/bin/env python3
"""知识卡 AI 教研复核（scripts/review_knowledge_cards.py）。

对 knowledge/cards/ 下的卡逐张做两层复核：
1. **确定性层**：复用 build_knowledge_cards.validate_card 做 schema 校验（零成本）；
2. **模型层**：让模型当"教研审核员"——重算例题、核对定义与步骤、查超纲、
   评估常见错法是否真实典型，输出 verdict（pass/warn/fail）+ 问题清单。

产出（只写报告，不回写卡片——避免与批量生成并发冲突）：
  knowledge/review/report-<ts>.json   逐卡明细
  knowledge/review/summary-<ts>.md    人看的复核简报：先看 fail，再看 warn

用法（与生成器同一环境：便携版 python + DEEPTUTOR_HOME）：
  --subject math --limit 20           按学科批量复核
  --ids math-009,physics-038          按卡 id 复核
  --dry-run                           只打印复核提示词
  --force                             忽略缓存重新复核

退出码：0 全过；1 环境问题；2 存在 fail 级问题。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from build_knowledge_cards import (  # noqa: E402
    CARDS_DIR,
    INDEX_PATH,
    JSON_FENCE,
    extract_json,
    load_json,
    validate_card,
)

REVIEW_DIR = ROOT / "knowledge" / "review"
STATE_PATH = REVIEW_DIR / ".review-state.json"

SUBJECT_NAME = {
    "math": "数学", "physics": "物理",
    "chemistry": "化学", "biology": "生物",
    "geography": "地理",
}

REVIEW_PROMPT = """你是一位严格但讲道理的 K12 {subject_name}教研审核员。下面是一张给初中/高中学生用的"备课知识卡"，请逐项审核。

知识点档案：{grade} · {chapter} · {title}（考试权重 {exam_weight}/3）

【卡片内容】
```json
{card_json}
```

审核清单（逐项过）：
1. **科学性**：definition 与 key_points 有没有事实错误、表述歧义或过时说法？
2. **例题自洽**：把每道例题的 question 独立重算一遍，answer 能否由 steps 推出？check 的验算是否成立？数值/单位有没有错？（这是重点，必须动手算）
3. **超纲检查**：内容是否超出"{grade}"的教学范围？用了该年级还没学的概念/方法吗？
4. **错法真实性**：common_mistakes 里的错法是学生真的会犯的吗？还是编造的伪错法？
5. **提示阶梯**：hints_ladder 第 3 条是否泄漏了例题答案？是否真的逐级递进？
6. **前置合理**：prerequisites 是不是真的"不会它就学不懂本卡"的直接前置？

输出严格是一个 JSON 对象（用 ```json 围栏包裹）：
{{
  "verdict": "pass" | "warn" | "fail",
  "issues": [{{"field": "definition|key_points|teaching_steps|common_mistakes|hints_ladder|example_problems|prerequisites|other", "severity": "high|mid|low", "desc": "具体问题（含重算依据）"}}],
  "recalc": "例题重算结论（每题一行：题号→你算的答案→与卡面是否一致）",
  "summary": "一句话总评"
}}

判级标准：有事实错误或例题算错 = fail；表述可改进/次要疑点 = warn；都过硬 = pass。
只输出 JSON。"""


def load_state() -> dict[str, Any]:
    if STATE_PATH.exists():
        return load_json(STATE_PATH)
    return {}


def save_state(state: dict[str, Any]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(
        json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8"
    )


def card_fingerprint(card: dict[str, Any]) -> str:
    raw = json.dumps(card, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def build_review_prompt(card: dict[str, Any], point: dict[str, Any],
                        prereq_map: dict[str, str] | None = None) -> str:
    prereq_section = ""
    if prereq_map:
        listed = "、".join(f"{k}（{v}）" for k, v in prereq_map.items()) or "无"
        prereq_section = f"\n【前置知识点名称映射（prerequisites 的 id 对应）】\n{listed}\n"
    return REVIEW_PROMPT.format(
        subject_name=SUBJECT_NAME.get(card["subject"], card["subject"]),
        grade=point["grade"],
        chapter=point["chapter"],
        title=point["title"],
        exam_weight=point.get("exam_weight", 2),
        card_json=json.dumps(card, ensure_ascii=False, indent=1),
    ) + prereq_section


async def review_one(card: dict[str, Any], point: dict[str, Any],
                     schema_issues: list[str],
                     prereq_map: dict[str, str] | None = None) -> dict[str, Any]:
    """模型层复核。schema 层已单独给出，模型层专注内容。"""
    from deeptutor.services.llm.config import get_llm_config
    from deeptutor.services.llm.factory import complete_with_config

    config = get_llm_config()
    config.reasoning_effort = "low"
    prompt = build_review_prompt(card, point, prereq_map)
    system = "You are a meticulous K12 curriculum reviewer. Always respond in JSON."
    reply = await complete_with_config(config, prompt, system_prompt=system, max_tokens=8000)
    if not reply.strip():
        reply = await complete_with_config(config, prompt, system_prompt=system, max_tokens=16000)
    result = extract_json(reply)
    if result is None or "verdict" not in result:
        raise ValueError("复核输出不是合法 JSON 或缺 verdict")
    result["schema_issues"] = schema_issues
    return result


def pick_targets(args: argparse.Namespace) -> list[tuple[Path, dict[str, Any], dict[str, Any]]]:
    """返回 [(卡路径, 卡, 索引条目)]。"""
    index = load_json(INDEX_PATH)
    points = {p["id"]: p for p in index["points"]}
    paths: list[Path]
    if args.ids:
        ids = [i.strip() for i in args.ids.split(",") if i.strip()]
        paths = [CARDS_DIR / p["subject"] / f"{p['id']}.json" for p in (points[i] for i in ids)]
    elif args.subject:
        paths = sorted((CARDS_DIR / args.subject).glob("*.json"))
    else:
        paths = sorted(CARDS_DIR.glob("*/*.json"))
    if args.limit:
        paths = paths[: args.limit]
    out = []
    for path in paths:
        card = load_json(path)
        point = points.get(card.get("id") or path.stem)
        if point is None:
            continue
        out.append((path, card, point))
    return out


async def run(args: argparse.Namespace) -> int:
    targets = pick_targets(args)
    if not targets:
        print("没有可复核的卡")
        return 0
    if args.dry_run:
        print(build_review_prompt(targets[0][1], targets[0][2]))
        return 0

    state = load_state()
    _index_points = load_json(INDEX_PATH)["points"]
    known_ids = {p["id"] for p in _index_points}
    points = {p["id"]: p for p in _index_points}
    results: list[dict[str, Any]] = []
    counts = {"pass": 0, "warn": 0, "fail": 0}
    ok = failed = skipped = 0
    # 并发档（2026-12-04）：LLM 复核是纯 IO 等待，asyncio 单线程下对 state 的
    # 读写天然无竞态；信号量限流防 429。状态逐卡落盘，中断可断点续跑。
    sem = asyncio.Semaphore(max(1, args.concurrency))

    async def review_card(path: Path, card: dict[str, Any], point: dict[str, Any]):
        fp = card_fingerprint(card)
        rec = state.get(card["id"], {})
        if not args.force and rec.get("fp") == fp and rec.get("result"):
            return "skip", card, fp, rec["result"]  # 命中断点缓存
        async with sem:
            schema_issues = validate_card(card, point, known_ids)
            # 给复核员前置 id→名称映射，消除"无法核验前置"的噪音 warn
            prereq_map = {
                pid: (points.get(pid, {}).get("title") or pid)
                for pid in (card.get("prerequisites") or [])
            }
            result = await review_one(card, point, schema_issues, prereq_map)
        return "ok", card, fp, result

    async def review_or_fail(path: Path, card: dict[str, Any], point: dict[str, Any]):
        try:
            return await review_card(path, card, point)
        except Exception as exc:  # noqa: BLE001 — 单卡复核失败不阻塞批次
            return "error", card, None, exc

    for coro in asyncio.as_completed([review_or_fail(p, c, pt) for p, c, pt in targets]):
        status, card, fp, payload = await coro
        if status == "error":
            failed += 1
            print(f"[ERR] {card['id']}: {payload}", flush=True)
            continue
        result = payload
        if status == "skip":
            skipped += 1
        else:
            ok += 1
            state[card["id"]] = {"fp": fp, "ts": time.strftime("%Y-%m-%d %H:%M"), "result": result}
            save_state(state)
        verdict = str(result.get("verdict") or "fail")
        counts[verdict if verdict in counts else "fail"] += 1
        results.append({"id": card["id"], "title": card.get("title"), **result})
        mark = {"pass": " OK ", "warn": "WARN", "fail": "FAIL"}.get(verdict, "FAIL")
        print(f"[{mark}] {card['id']} {card.get('title', '')[:30]}", flush=True)

    # 报告落盘
    ts = time.strftime("%Y%m%d-%H%M")
    REVIEW_DIR.mkdir(parents=True, exist_ok=True)
    report_path = REVIEW_DIR / f"report-{ts}.json"
    report_path.write_text(
        json.dumps({"generated_at": ts, "counts": counts, "results": results},
                   ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    summary_path = REVIEW_DIR / f"summary-{ts}.md"
    summary_path.write_text(render_summary(ts, counts, results), encoding="utf-8")

    print(f"\n复核 {ok} / 跳过 {skipped} / 出错 {failed}")
    print(f"判定: pass {counts['pass']} / warn {counts['warn']} / fail {counts['fail']}")
    print(f"报告: {report_path.relative_to(ROOT)}")
    print(f"简报: {summary_path.relative_to(ROOT)}")
    return 2 if counts["fail"] else 0


def render_summary(ts: str, counts: dict[str, int], results: list[dict[str, Any]]) -> str:
    """人看的简报：fail 在最前（权重高的排更前），warn 次之。"""
    weight = {p["id"]: p.get("exam_weight", 2) for p in load_json(INDEX_PATH)["points"]}
    lines = [
        f"# 知识卡 AI 复核简报（{ts}）",
        "",
        f"- 总计 {len(results)} 张：**pass {counts['pass']}** / warn {counts['warn']} / **fail {counts['fail']}**",
        "- 用法：先处理 fail（事实错误/例题算错），再扫 warn；pass 无需人看。",
        "",
    ]
    for verdict, label in (("fail", "❌ 必须处理"), ("warn", "⚠️ 建议复核")):
        group = sorted(
            (r for r in results if r.get("verdict") == verdict),
            key=lambda r: (-weight.get(r["id"], 0), r["id"]),
        )
        if not group:
            continue
        lines += [f"## {label}（{len(group)} 张）", ""]
        for r in group:
            lines.append(f"### {r['id']} {r.get('title', '')}（权重 {weight.get(r['id'], '?')}）")
            lines.append(f"- 总评：{r.get('summary', '')}")
            for i in r.get("issues") or []:
                lines.append(f"- [{i.get('severity', '?')}] {i.get('field', '?')}：{i.get('desc', '')}")
            if r.get("recalc"):
                lines.append(f"- 重算：{r['recalc']}")
            if r.get("schema_issues"):
                lines.append(f"- schema：{r['schema_issues']}")
            lines.append("")
    passed = [r["id"] for r in results if r.get("verdict") == "pass"]
    if passed:
        lines += [f"## ✅ pass（{len(passed)} 张）", "", "、".join(sorted(passed))]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="知识卡 AI 教研复核")
    parser.add_argument("--ids", help="逗号分隔的卡 id")
    parser.add_argument("--subject", help="按学科（math/physics/chemistry/biology）")
    parser.add_argument("--limit", type=int, help="本次最多复核多少张")
    parser.add_argument("--dry-run", action="store_true", help="只打印复核提示词")
    parser.add_argument("--force", action="store_true", help="忽略缓存重新复核")
    parser.add_argument("--concurrency", type=int, default=1, help="并发复核路数（LLM IO 等待型，3 路约 3 倍速）")
    args = parser.parse_args()
    try:
        code = asyncio.run(run(args))
    except ImportError as exc:
        print(f"缺少 deeptutor 运行环境（用便携版 python + DEEPTUTOR_HOME）：{exc}")
        code = 1
    sys.exit(code)


if __name__ == "__main__":
    main()
