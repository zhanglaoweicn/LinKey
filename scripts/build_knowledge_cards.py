#!/usr/bin/env python3
"""批量生成知识卡（knowledge/cards/<subject>/<id>.json）。

index.json 是目录（书名），本脚本把每条目录"扩写成一页备课笔记"。
生成走 app 现成的 LLM 配置（与 DeepTutor 共用，需设 DEEPTUTOR_HOME 指向数据目录）；
全部文字由模型按模板自写，不含教材/课标原文。

用法（.venv/Scripts/python.exe）：
  --validate                          只校验已有卡，不调模型（可离线跑）
  --ids math-009,physics-038          按索引 id 生成
  --subject math --limit 20           按学科批量生成（review==seed 且尚无卡）
  --fix [--subject chemistry]         重写复核 verdict==fail 的已有卡（注入问题清单）
  --dry-run                           只打印提示词，不调用模型
  --force                             忽略缓存重生成
  --verify                            对理科例题追加 k12 cross_check（需模型配置）

退出码：0 成功；1 参数/环境问题；2 存在校验失败。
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
INDEX_PATH = ROOT / "knowledge" / "index.json"
K12_INDEX_PATH = ROOT / "knowledge" / "k12" / "index.json"
CARDS_DIR = ROOT / "knowledge" / "cards"
STATE_PATH = CARDS_DIR / ".build-state.json"
REVIEW_STATE = ROOT / "knowledge" / "review" / ".review-state.json"
GENERATOR_VERSION = 2  # v2: 2026-12-03 增加年级范围纪律（AI 复核发现 biology-002 超纲+方法错误）

SCHEMA_VERSION = 1
JSON_FENCE = re.compile(r"```(?:json)?[ \t]*\n(.*?)\n```", re.S)

# 与 knowledge/README.md 的 visual_needs 词表保持一致
VISUAL_VOCAB = {
    "number-line", "plot", "motion-graph", "grid", "angle", "forces", "bars",
    "flow", "labeled", "chem-eq", "illustration", "cell-diagram", "formula",
    "table", "venn", "chart", "geometry-2d", "solid-3d", "molecule-3d",
    "crystal-3d", "circuit", "ray", "lens", "particle", "pedigree", "tree",
}

SUBJECT_RULES = {
    "math": "例题数值必须能由 steps 逐步推出；解方程类先移项/合并/化系数再下结论。",
    "physics": "统一 g=10N/kg（题干注明）；单位先换算成国际单位制再代入；浮力/压强类注意 ρ 是液体/气体密度而非物体密度。",
    "chemistry": "化学式与方程式书写规范；涉及质量守恒的例题需核对方程式质量比；不编造不存在的反应。",
    "biology": "以'四要素/对照实验'类结构组织；术语用教材通用表述（自写句子）；实验步骤保持因果链完整。",
    "geography": "区域与空间分布表述准确；地图/图表读数先看坐标与图例，因果链区分自然因素与人文因素。",
}

PROMPT_TEMPLATE = """你是一位资深 K12 教研老师，为初中{subject_name}知识点编写一张"备课知识卡"。

知识点信息：
- 学科: {subject}
- 年级: {grade}
- 章节: {chapter}
- 名称: {title}
- 可视化需求: {visual_needs}
- 考试权重: {exam_weight}

学科写作规则：{subject_rules}

硬性要求：
1. 全部文字自写，绝不引用教材/课标原文语句；例题自编，不用教材原题；
2. 输出严格是一个 JSON 对象（用 ```json 围栏包裹），字段与约束：
   - title: 必须以"{title}"开头，可在其后追加"：副标题"（副标题点明本课核心方法）；
   - definition: ≤120字，一句话讲透；
   - key_points: 2~5条，每条≤60字；
   - prerequisites: 从这些真实存在的索引 id 中选直接前置（可为空数组）: {candidate_prereqs}
   - teaching_steps: 3~8步，每步 {{"step","detail","visual"}}，detail≤160字；visual 只能取: {visual_vocab}
   - common_mistakes: 1~3条，每条 {{"wrong","why","fix"}}，wrong 必须是学生真实错法；
   - hints_ladder: 恰好3条提示（方向→方法→关键步），最后一条也不出现最终答案；
   - example_problems: 1~3题，每题 {{"question","answer","steps","check","variants"}}；
     steps 是数组；check 写验算/量纲核对；variants 是变式题（题干+括号内答案）；
   - visual_needs: 必须至少包含索引条目的 {visual_needs_req}，可按内容补充；
   - source: 自写依据标注，格式"自写讲义；依据<课标条目名>、<教材册次目录>"；
3.理科数值必须自洽：answer 必须能由 steps 推出，并给 check；
4. prerequisites 宁缺毋滥，只填"不会它就学不懂本卡"的直接前置，且只能用上面给出的候选 id；
5. **年级范围纪律**：内容严格限定在「{grade}」的教学范围——不得引入本年级之后才学的概念/方法
   （宁浅勿超，拓展内容宁可不写）；例题用到的每种方法都必须是本年级已学的；
   方法表述要科学准确（如取样方法须与调查对象的活动能力匹配，不可一概而论）。

只输出 JSON，不要输出其他解释。"""


def load_json(path: Path) -> Any:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def point_hash(point: dict[str, Any]) -> str:
    raw = json.dumps(point, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


FIX_SUFFIX = """

【上一版审核发现的问题（本版必须逐条修正，其余写作要求不变；修正后自查一遍再输出）】
{issues}
"""


def load_review_issues(point_id: str) -> str | None:
    """从复核状态里取该卡的 high/mid 级问题清单（fail 卡专用），无则 None。"""
    try:
        rec = load_json(REVIEW_STATE).get(point_id) or {}
        result = rec.get("result") or {}
        if result.get("verdict") != "fail":
            return None
        parts: list[str] = []
        for i in result.get("issues") or []:
            if i.get("severity") in ("high", "mid"):
                parts.append(
                    f"- [{i.get('severity', '')}/{i.get('field', '')}] {i.get('desc', '')}"
                )
        recalc = str(result.get("recalc") or "")[:600]
        if recalc:
            parts.append(f"- 审核员重算依据（据此核对卡面数值）: {recalc}")
        return "\n".join(parts) or None
    except Exception:  # noqa: BLE001 — 复核状态缺失不阻塞生成
        return None


def load_state() -> dict[str, Any]:
    if STATE_PATH.exists():
        return load_json(STATE_PATH)
    return {}


def save_state(state: dict[str, Any]) -> None:
    STATE_PATH.write_text(
        json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8"
    )


def build_prompt(point: dict[str, Any], index_points: dict[str, dict[str, Any]]) -> str:
    subject = point["subject"]
    # 教材顺序即学习顺序：前置只能出现在当前知识点之前
    ordered = [p["id"] for p in index_points.values() if p["subject"] == subject]
    before = ordered[: ordered.index(point["id"])]
    candidates = before[-80:]  # 控制提示词长度
    return PROMPT_TEMPLATE.format(
        subject_name={
            "math": "数学", "physics": "物理",
            "chemistry": "化学", "biology": "生物",
            "geography": "地理",
        }.get(subject, subject),
        subject=subject,
        grade=point["grade"],
        chapter=point["chapter"],
        title=point["title"],
        visual_needs=", ".join(point.get("visual_needs", [])) or "无",
        exam_weight=point.get("exam_weight", 2),
        subject_rules=SUBJECT_RULES.get(subject, "无"),
        candidate_prereqs=", ".join(candidates[:200]) or "无",
        visual_vocab=", ".join(sorted(VISUAL_VOCAB)),
        visual_needs_req=", ".join(point.get("visual_needs", [])) or "无",
    )


def extract_json(reply: str) -> dict[str, Any] | None:
    fence = JSON_FENCE.search(reply)
    text = fence.group(1) if fence else reply
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                try:
                    data = json.loads(text[start : i + 1])
                    return data if isinstance(data, dict) else None
                except json.JSONDecodeError:
                    return None
    return None


def validate_card(card: dict[str, Any], point: dict[str, Any],
                  known_ids: set[str]) -> list[str]:
    errors: list[str] = []
    warn: list[str] = []

    def need(cond: bool, msg: str) -> None:
        if not cond:
            errors.append(msg)

    need(card.get("schema_version") in (1, 2, 3), "schema_version 必须为 1、2 或 3")
    for key in ("id", "subject", "grade", "chapter"):
        need(card.get(key) == point.get(key), f"{key} 与索引不一致: {card.get(key)!r}")
    # title 允许在索引标题后追加副标题（"索引标题：副标题"）
    title = card.get("title", "")
    need(isinstance(title, str) and title.startswith(point.get("title", "")),
         f"title 未以索引标题开头: {title!r}")
    need(isinstance(card.get("definition"), str) and card["definition"].strip(),
         "definition 缺失")
    if isinstance(card.get("definition"), str) and len(card["definition"]) > 140:
        warn.append("definition 超过 120 字预算")
    kp = card.get("key_points")
    need(isinstance(kp, list) and 2 <= len(kp) <= 5, "key_points 需 2~5 条")

    prereq = card.get("prerequisites")
    need(isinstance(prereq, list), "prerequisites 需为数组")
    for pid in prereq or []:
        need(pid in known_ids, f"prerequisites 里的 {pid} 不在索引中")
        need(pid != point["id"], "prerequisites 不能包含自身")

    steps = card.get("teaching_steps")
    need(isinstance(steps, list) and 3 <= len(steps) <= 8, "teaching_steps 需 3~8 步")
    for i, s in enumerate(steps or []):
        need(isinstance(s, dict) and s.get("step") and s.get("detail"),
             f"teaching_steps[{i}] 缺 step/detail")
        v = s.get("visual")
        if v is not None:
            need(v in VISUAL_VOCAB, f"teaching_steps[{i}].visual 非法: {v}")

    mistakes = card.get("common_mistakes")
    need(isinstance(mistakes, list) and len(mistakes) >= 1, "common_mistakes 至少 1 条")
    for i, m in enumerate(mistakes or []):
        need(isinstance(m, dict) and m.get("wrong") and m.get("why") and m.get("fix"),
             f"common_mistakes[{i}] 缺 wrong/why/fix")

    hints = card.get("hints_ladder")
    need(isinstance(hints, list) and len(hints) == 3, "hints_ladder 必须恰好 3 条")

    examples = card.get("example_problems")
    need(isinstance(examples, list) and 1 <= len(examples) <= 3,
         "example_problems 需 1~3 题")
    for i, ex in enumerate(examples or []):
        need(isinstance(ex, dict) and ex.get("question") and ex.get("answer"),
             f"example_problems[{i}] 缺 question/answer")
        need(isinstance(ex.get("steps"), list) and len(ex["steps"]) >= 1,
             f"example_problems[{i}].steps 需非空数组")
        need(bool(ex.get("check")), f"example_problems[{i}] 缺 check")

    vn = card.get("visual_needs")
    need(isinstance(vn, list) and vn, "visual_needs 缺失")
    for v in vn or []:
        need(v in VISUAL_VOCAB, f"visual_needs 非法: {v}")
    missing = set(point.get("visual_needs", [])) - set(vn or [])
    need(not missing, f"visual_needs 缺索引要求的: {sorted(missing)}")

    need(isinstance(card.get("source"), str) and card.get("source"),
         "source 缺失")
    need(card.get("review") in ("seed", "reviewed", "deprecated"),
         "review 取值非法")
    need(isinstance(card.get("meta"), dict), "meta 缺失")

    if card.get("schema_version") == 3:
        try:
            from knowledge_contract import validate_card_v3
        except Exception:  # noqa: BLE001 — 作为模块被外部加载时的路径兜底
            import sys as _sys
            _sys.path.insert(0, str(Path(__file__).resolve().parent))
            from knowledge_contract import validate_card_v3
        errors.extend(validate_card_v3(card, known_ids=known_ids))

    return errors + [f"警告: {w}" for w in warn]


def card_path(point: dict[str, Any]) -> Path:
    return CARDS_DIR / point["subject"] / f"{point['id']}.json"


async def generate_one(point: dict[str, Any], prompt: str, verify: bool,
                       fix_issues: str | None = None) -> dict[str, Any]:
    from deeptutor.services.llm.config import get_llm_config
    from deeptutor.services.llm.factory import complete_with_config

    if fix_issues:
        prompt = prompt + FIX_SUFFIX.format(issues=fix_issues)
    config = get_llm_config()
    # 卡是结构化写作：默认思考档会把 max_tokens 烧光（finish_reason=length、正文为空），
    # 压到 low 并放大输出上限（2026-12-03 实测，deepseek-v4.1-flash）
    config.reasoning_effort = "low"
    reply = await complete_with_config(
        config, prompt, system_prompt="You are a helpful assistant.", max_tokens=16000
    )
    if not reply.strip():
        reply = await complete_with_config(
            config, prompt, system_prompt="You are a helpful assistant.", max_tokens=32000
        )
    if not reply.strip():
        raise ValueError("模型返回空回复（思考耗尽 max_tokens；检查 reasoning_effort/max_tokens）")
    card = extract_json(reply)
    if card is None:
        raise ValueError("模型输出不是合法 JSON")
    # 身份字段以索引为准强制注入，不依赖模型（防串号/漏字段）
    for key in ("id", "subject", "grade", "chapter"):
        card[key] = point[key]
    card["schema_version"] = SCHEMA_VERSION
    card.setdefault("review", "seed")
    model_name = getattr(config, "model", "unknown")
    card.setdefault("meta", {})
    card["meta"] = {
        "generated_by": f"llm:{model_name}",
        "generated_at": time.strftime("%Y-%m-%d"),
        "generator_version": GENERATOR_VERSION,
        **({"fix_for_review": time.strftime("%Y-%m-%d %H:%M")} if fix_issues else {}),
    }
    if verify and point["subject"] in ("math", "physics", "chemistry"):
        try:
            from deeptutor.capabilities.k12_tutor.verification import cross_check

            for ex in card.get("example_problems", []):
                steps_text = "\n".join(ex.get("steps", []))
                result = await cross_check(ex["question"], f"{steps_text}\n答案: {ex['answer']}")
                verdict = result.get("verdict") or result.get("status") or "unknown"
                if verdict not in ("pass", "ok", "correct"):
                    card.setdefault("meta", {})["verification"] = {
                        "id": point["id"], "verdict": verdict,
                        "note": "需人工复核",
                    }
                    break
        except Exception as exc:  # 校验失败不阻塞生成，标记人工复核
            card.setdefault("meta", {})["verification"] = {"error": str(exc)[:200]}
    return card


async def run(args: argparse.Namespace) -> int:
    index = load_json(INDEX_PATH)
    points_list: list[dict[str, Any]] = index["points"]
    points = {p["id"]: p for p in points_list}
    if (args.validate or args.ids) and K12_INDEX_PATH.is_file():
        k12 = load_json(K12_INDEX_PATH)
        for p in k12.get("points") or []:
            if isinstance(p, dict) and p.get("id"):
                points[str(p["id"])] = p
    known_ids = set(points)

    if args.validate:
        cards = sorted(CARDS_DIR.glob("*/*.json"))
        if not cards:
            print("尚无卡片可校验")
            return 0
        failed = 0
        for path in cards:
            card = load_json(path)
            pid = card.get("id") or path.stem
            point = points.get(pid)
            if point is None:
                print(f"[FAIL] {pid}: 索引中无此 id")
                failed += 1
                continue
            problems = validate_card(card, point, known_ids)
            if problems:
                failed += 1
                print(f"[FAIL] {pid}")
                for p in problems:
                    print(f"       - {p}")
            else:
                print(f"[ OK ] {pid} {point['title']}")
        print(f"\n{len(cards) - failed}/{len(cards)} 通过")
        return 1 if failed else 0

    if args.ids:
        targets = [points[i] for i in args.ids.split(",") if i.strip()]
        missing = [i for i in args.ids.split(",") if i.strip() not in points]
        if missing:
            print(f"索引中不存在的 id: {missing}")
            return 1
    elif args.fix:
        # --fix：复核简报里 verdict==fail 的已有卡，带着问题清单重写
        reviews = load_json(REVIEW_STATE) if REVIEW_STATE.exists() else {}
        targets = [
            points[cid]
            for cid, rec in sorted(reviews.items())
            if cid in points
            and (rec.get("result") or {}).get("verdict") == "fail"
            and (CARDS_DIR / points[cid]["subject"] / f"{cid}.json").exists()
        ]
        if args.subject:
            targets = [t for t in targets if t["subject"] == args.subject]
        print(f"--fix：待修正 fail 卡 {len(targets)} 张")
        if not targets:
            return 0
    else:
        pool = [p for p in points_list if p["subject"] == (args.subject or p["subject"])]
        pool = [p for p in pool if p.get("review") == "seed"]
        targets = pool[: args.limit] if args.limit else pool

    if not targets:
        print("没有待生成的知识点")
        return 0

    state = load_state()
    dry = args.dry_run
    if dry:
        print(build_prompt(targets[0], points))
        return 0

    ok = failed = skipped = 0
    concurrency = max(1, int(getattr(args, "concurrency", 1) or 1))
    sem = asyncio.Semaphore(concurrency)
    state_lock = asyncio.Lock()
    print_lock = asyncio.Lock()

    async def _one(point: dict[str, Any]) -> None:
        nonlocal ok, failed, skipped
        path = card_path(point)
        ph = point_hash(point)
        rec = state.get(point["id"], {})
        # 已有卡一律跳过（含手工样卡）——除非 --force；--fix 是定向重写，同样放行
        if not (args.force or args.fix) and path.exists():
            async with state_lock:
                skipped += 1
            return
        if not (args.force or args.fix) and rec.get("point_hash") == ph:
            async with state_lock:
                skipped += 1
            return
        prompt = build_prompt(point, points)
        fix_issues = load_review_issues(point["id"]) if args.fix else None
        try:
            async with sem:  # 并发档位只约束模型调用段（校验/落盘毫秒级，不占档）
                card = await generate_one(point, prompt, verify=args.verify,
                                          fix_issues=fix_issues)
            problems = validate_card(card, point, known_ids)
            hard = [p for p in problems if not p.startswith("警告")]
            if hard:
                async with print_lock:
                    failed += 1
                    print(f"[FAIL] {point['id']} 校验未过: {hard[:3]}")
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            # 原子落盘（tmp + replace）：并发/强杀进程都不会留下半张卡
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(card, ensure_ascii=False, indent=1), encoding="utf-8"
            )
            tmp.replace(path)
            async with state_lock:
                state[point["id"]] = {
                    "point_hash": ph,
                    "card": str(path.relative_to(ROOT)),
                    "ts": time.strftime("%Y-%m-%d %H:%M"),
                }
                save_state(state)
                ok += 1
            print(f"[ OK ] {point['id']} {point['title']}")
        except Exception as exc:
            async with print_lock:
                failed += 1
                print(f"[ERR] {point['id']}: {exc}")

    if concurrency > 1:
        await asyncio.gather(*[_one(p) for p in targets])
    else:
        for point in targets:
            await _one(point)
    print(f"\n生成 {ok} / 失败 {failed} / 跳过 {skipped}")
    return 1 if failed else 0


def main() -> None:
    parser = argparse.ArgumentParser(description="知识卡批量生成器")
    parser.add_argument("--validate", action="store_true", help="只校验已有卡")
    parser.add_argument("--ids", help="逗号分隔的索引 id")
    parser.add_argument("--subject", help="按学科批量（math/physics/chemistry/biology）")
    parser.add_argument("--limit", type=int, help="本次最多生成多少张")
    parser.add_argument("--dry-run", action="store_true", help="只打印提示词")
    parser.add_argument("--force", action="store_true", help="忽略缓存重生成")
    parser.add_argument("--fix", action="store_true",
                        help="重写复核 verdict==fail 的已有卡（提示词注入问题清单）")
    parser.add_argument("--verify", action="store_true", help="理科例题走 k12 cross_check")
    parser.add_argument("--concurrency", type=int, default=1,
                        help="并发生成路数（默认 1 串行；3 路约提速 3 倍，注意 API 配额）")
    args = parser.parse_args()

    if args.validate:
        code = asyncio.run(run(args))
    else:
        try:
            code = asyncio.run(run(args))
        except ImportError as exc:
            print(f"缺少 deeptutor 运行环境（请用 .venv 内的 python，并设置 DEEPTUTOR_HOME）：{exc}")
            code = 1
    sys.exit(code)


if __name__ == "__main__":
    main()
