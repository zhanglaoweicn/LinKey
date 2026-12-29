#!/usr/bin/env python3
"""AI 补齐知识卡/索引残余项（教材 evidence 审核、重复例题改写、索引元数据）。

子命令：
  metadata            确定性补齐索引 definition_hint / exam_weight / source
  duplicates          用配置的 LLM 改写 6 组跨卡重复例题中的一条
  evidence            AI 审核低阈值 evidence 候选并写回卡片（可分批缓存续跑）

用法（使用应用配置的模型）：
  cd data-home && DEEPTUTOR_HOME=... python ../scripts/ai_enrich_knowledge.py metadata --apply
  cd data-home && DEEPTUTOR_HOME=... python ../scripts/ai_enrich_knowledge.py duplicates --apply
  cd data-home && DEEPTUTOR_HOME=... python ../scripts/ai_enrich_knowledge.py evidence --apply --max-cards 300
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
INDEX_PATH = ROOT / "knowledge" / "k12" / "index.json"
CARDS_DIR = ROOT / "knowledge" / "cards"
KGRAPH_DIR = ROOT / "knowledge" / "kgraph"
EVIDENCE_REPORT = ROOT / "work" / "ev_all_20261223.jsonl"
EVIDENCE_CACHE = ROOT / "work" / "ai_evidence_decisions.json"
DUPLICATE_LEDGER = ROOT / "knowledge" / "review" / "ai-duplicate-examples-20261223.json"
BATCH_TAG = "2026-12-23"

JSON_OBJ_RE = re.compile(r"\{[\s\S]*\}")
JSON_ARRAY_RE = re.compile(r"\[[\s\S]*\]")


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _newline_for(path: Path) -> str:
    try:
        raw = path.read_bytes()
    except OSError:
        return "\n"
    return "\r\n" if b"\r\n" in raw else "\n"


def write_json(path: Path, data: Any) -> None:
    nl = _newline_for(path)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if nl != "\n":
        text = text.replace("\n", nl)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(text.encode("utf-8"))
    tmp.replace(path)


def _load_cards() -> tuple[dict[str, dict[str, Any]], dict[str, Path]]:
    cards: dict[str, dict[str, Any]] = {}
    paths: dict[str, Path] = {}
    for path in sorted(CARDS_DIR.glob("*/*.json")):
        card = read_json(path)
        if isinstance(card, dict) and card.get("id"):
            cid = str(card["id"])
            cards[cid] = card
            paths[cid] = path
    return cards, paths


def _short(text: Any, limit: int = 120) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


def _llm_config():
    """Prefer the configured direct DeepSeek profile (fast); fall back to active LLM."""
    from deeptutor.services.llm.config import LLMConfig, get_llm_config

    try:
        from deeptutor.runtime.home import get_runtime_home

        catalog_path = get_runtime_home() / "data" / "user" / "settings" / "model_catalog.json"
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        profiles = ((catalog.get("services") or {}).get("llm") or {}).get("profiles") or []
        for profile in profiles:
            if not isinstance(profile, dict):
                continue
            base_url = str(profile.get("base_url") or "")
            if "deepseek.com" not in base_url:
                continue
            for model in profile.get("models") or []:
                if isinstance(model, dict) and "deepseek" in str(model.get("model") or "").lower():
                    return LLMConfig(
                        model=str(model["model"]),
                        api_key=profile.get("api_key"),
                        base_url=base_url,
                        binding=str(profile.get("binding") or "openai"),
                        provider_name="deepseek",
                        provider_mode="standard",
                    )
    except Exception:  # noqa: BLE001
        pass
    return get_llm_config()


async def _call_llm(prompt: str, *, max_tokens: int = 3000, system: str = "") -> str:
    from deeptutor.services.llm.factory import complete_with_config

    config = _llm_config()
    try:
        config.reasoning_effort = "low"
    except Exception:  # noqa: BLE001
        pass
    system_prompt = system or "You are a strict K12 curriculum editor. Output JSON only."
    reply = await complete_with_config(
        config, prompt, system_prompt=system_prompt, max_tokens=max_tokens
    )
    if not reply.strip():
        reply = await complete_with_config(
            config, prompt, system_prompt=system_prompt, max_tokens=max_tokens * 2
        )
    return reply


def _model_name() -> str:
    try:
        return str(_llm_config().model or "llm")
    except Exception:  # noqa: BLE001
        return "llm"


# ---------- metadata ----------


def fill_metadata(*, apply: bool) -> dict[str, Any]:
    index = read_json(INDEX_PATH, {"points": []})
    points = [p for p in (index.get("points") or []) if isinstance(p, dict)]
    cards, _ = _load_cards()
    nodes = {
        str(n["id"]): n
        for n in (read_json(KGRAPH_DIR / "nodes.json", []) or [])
        if isinstance(n, dict) and n.get("id")
    }
    counts = {"definition_hint": 0, "exam_weight": 0, "source": 0}
    for point in points:
        pid = str(point.get("id") or "")
        card = cards.get(pid) or {}
        if not str(point.get("definition_hint") or "").strip():
            definition = str(card.get("definition") or "").strip()
            if definition:
                point["definition_hint"] = definition
                counts["definition_hint"] += 1
        if point.get("exam_weight") is None:
            weight = (nodes.get(pid) or {}).get("exam_weight")
            if weight is None:
                weight = 2
            point["exam_weight"] = weight
            counts["exam_weight"] += 1
        if not str(point.get("source") or "").strip():
            source = (
                str((nodes.get(pid) or {}).get("source") or "").strip()
                or str(card.get("source") or "").strip()
                or "自写讲义"
            )
            point["source"] = source
            counts["source"] += 1
    changed = sum(counts.values()) > 0
    if apply and changed:
        write_json(INDEX_PATH, index)
    return {"kind": "metadata", "apply": bool(apply), "counts": counts, "changed": changed}


# ---------- duplicate examples ----------


def _duplicate_tasks(cards: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for cid in sorted(cards):
        card = cards[cid]
        for idx, ex in enumerate(card.get("example_problems") or []):
            if isinstance(ex, dict):
                q = str(ex.get("question") or "").strip()
                if q:
                    groups[q].append((cid, idx))
    tasks: list[dict[str, Any]] = []
    for q, members in sorted(groups.items()):
        if len(members) < 2:
            continue
        # 改写字典序靠后的那张卡（通常是后导入的 sxp 卡）
        cid, idx = sorted(members)[-1]
        tasks.append({"card_id": cid, "index": idx, "duplicate_question": q})
    return tasks


def _dup_prompt(task: dict[str, Any], card: dict[str, Any]) -> str:
    old = (card.get("example_problems") or [])[task["index"]]
    steps = [
        f"{s.get('step')}: {s.get('detail')}"
        for s in (card.get("teaching_steps") or [])[:6]
        if isinstance(s, dict)
    ]
    return (
        "你是 K12 教研编辑。下面一张知识卡的一个例题与另一张卡完全重复，请改写成一个新的等价例题。\n"
        "要求：\n"
        "1. 必须严格符合本卡标题/定义/要点/讲解步骤与年级范围；\n"
        "2. 题目情境或数值与原题不同，但解题方法相同，难度相当；\n"
        "3. answer 能由 steps 逐步推导，check 的验算成立；\n"
        "4. variants 给 2 条同类变式（含答案）；\n"
        "5. 只输出 JSON 对象：{\"question\":\"...\",\"answer\":\"...\",\"steps\":[\"...\"],\"check\":\"...\",\"variants\":[\"...\"]}，不要解释。\n\n"
        f"卡标题：{card.get('title')}\n"
        f"年级：{card.get('grade')}；章节：{card.get('chapter')}\n"
        f"定义：{card.get('definition')}\n"
        f"要点：{'；'.join(str(x) for x in (card.get('key_points') or [])[:4])}\n"
        f"讲解步骤：\n- " + "\n- ".join(steps) + "\n\n"
        f"原重复例题（仅用于避免重复，不要照抄）：\n{json.dumps(old, ensure_ascii=False)}\n"
    )


async def _rewrite_duplicates(*, apply: bool, concurrency: int = 4) -> dict[str, Any]:
    cards, paths = _load_cards()
    tasks = _duplicate_tasks(cards)
    model = _model_name()
    sem = asyncio.Semaphore(max(1, concurrency))
    results: list[dict[str, Any]] = []

    async def one(task: dict[str, Any]) -> dict[str, Any]:
        card = cards[task["card_id"]]
        prompt = _dup_prompt(task, card)
        last_err = ""
        async with sem:
            for attempt in range(3):
                try:
                    reply = await _call_llm(prompt, max_tokens=2500)
                    match = JSON_OBJ_RE.search(reply)
                    if not match:
                        raise ValueError("no JSON object")
                    data = json.loads(match.group(0))
                    for key in ("question", "answer", "check"):
                        if not str(data.get(key) or "").strip():
                            raise ValueError(f"missing {key}")
                    steps = data.get("steps")
                    if not isinstance(steps, list) or not steps:
                        raise ValueError("missing steps")
                    if str(data["question"]).strip() == task["duplicate_question"]:
                        raise ValueError("question unchanged")
                    variants = data.get("variants")
                    if isinstance(variants, str):
                        variants = [variants]
                    if not isinstance(variants, list):
                        variants = []
                    return {
                        "card_id": task["card_id"],
                        "index": task["index"],
                        "question": str(data["question"]).strip(),
                        "answer": str(data["answer"]).strip(),
                        "steps": [str(x).strip() for x in steps if str(x).strip()],
                        "check": str(data["check"]).strip(),
                        "variants": [str(x).strip() for x in variants if str(x).strip()],
                    }
                except Exception as exc:  # noqa: BLE001
                    last_err = f"{type(exc).__name__}: {exc}"
                    await asyncio.sleep(1.5 * (attempt + 1))
        raise RuntimeError(f"duplicate rewrite failed for {task['card_id']}: {last_err}")

    results = await asyncio.gather(*(one(t) for t in tasks))
    changed_cards: set[str] = set()
    if apply:
        for row in results:
            card = cards[row["card_id"]]
            ex_list = card.get("example_problems") or []
            old = ex_list[row["index"]]
            new_ex = dict(old)
            new_ex.update({
                "question": row["question"],
                "answer": row["answer"],
                "steps": row["steps"],
                "check": row["check"],
                "variants": row["variants"],
            })
            ex_list[row["index"]] = new_ex
            changed_cards.add(row["card_id"])
        for cid in sorted(changed_cards):
            write_json(paths[cid], cards[cid])
        write_json(DUPLICATE_LEDGER, {
            "batch": BATCH_TAG,
            "model": model,
            "apply": True,
            "results": results,
        })
    return {"kind": "duplicates", "model": model, "total": len(results),
            "apply": bool(apply), "results": results}


# ---------- evidence AI review ----------


def _load_candidate_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not EVIDENCE_REPORT.is_file():
        return rows
    for line in EVIDENCE_REPORT.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("card_id"):
            rows.append(data)
    return rows


def _evidence_prompt(items: list[dict[str, Any]]) -> str:
    lines = [
        "你是 K12 教材引文审核员。下面每张知识卡给出定义/要点表述，以及 1~2 条候选教材引文。",
        "请判断每条引文是否确实支持该卡对应字段的表述（同一知识事实/方法/例证才算支持；",
        "仅词面相似、主题沾边、截断乱码或无关内容都不算）。",
        "输出严格 JSON 数组，每项含 i(题号整数), accept(被接受引文序号数组，可为空 []), "
        "reason(不超过30字中文)。不要 markdown/解释。",
    ]
    for item in items:
        lines.append(f"{item['i']}. 知识卡《{item['title']}》（{item['subject']}·{item['grade']}）")
        for n, cand in enumerate(item["candidates"], 1):
            lines.append(
                f"   [{n}] 字段 {cand['field']}：{cand['claim']}\n"
                f"       引文：{cand['quote']}"
            )
    return "\n".join(lines)


async def _verify_evidence_batch(
    batch: list[dict[str, Any]],
    sem: asyncio.Semaphore,
) -> dict[str, dict[str, Any]]:
    prompt = _evidence_prompt(batch)
    last_err = ""
    async with sem:
        for attempt in range(4):
            try:
                reply = await _call_llm(prompt, max_tokens=max(3000, 200 * len(batch)))
                match = JSON_ARRAY_RE.search(reply)
                if not match:
                    raise ValueError("no JSON array")
                rows = json.loads(match.group(0))
                if not isinstance(rows, list):
                    raise ValueError("not a list")
                wanted = {int(item["i"]) for item in batch}
                got: dict[int, dict[str, Any]] = {}
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    try:
                        idx = int(row.get("i"))
                    except (TypeError, ValueError):
                        continue
                    if idx in wanted:
                        got[idx] = row
                if set(got) != wanted:
                    raise ValueError(f"missing {sorted(wanted - set(got))}")
                by_i = {int(item["i"]): item for item in batch}
                return {str(by_i[idx]["card_id"]): got[idx] for idx in sorted(wanted)}
            except Exception as exc:  # noqa: BLE001
                last_err = f"{type(exc).__name__}: {exc}"
                await asyncio.sleep(1.5 * (attempt + 1))
    print(f"[evidence] batch failed ({len(batch)} cards): {last_err}", file=sys.stderr, flush=True)
    return {}


async def enrich_evidence(*, apply: bool, max_cards: int, batch_size: int, concurrency: int) -> dict[str, Any]:
    cards, paths = _load_cards()
    rows = _load_candidate_rows()
    cache: dict[str, dict[str, Any]] = read_json(EVIDENCE_CACHE, {}) or {}
    if not isinstance(cache, dict):
        cache = {}
    model = _model_name()
    items: list[dict[str, Any]] = []
    for row in rows:
        cid = str(row["card_id"])
        card = cards.get(cid)
        if not isinstance(card, dict) or card.get("evidence"):
            continue
        if cid in cache:
            continue
        cands = sorted(
            [e for e in (row.get("evidence_added") or []) if isinstance(e, dict)],
            key=lambda e: float(e.get("score") or 0),
            reverse=True,
        )[:2]
        if not cands:
            continue
        filtered = []
        for cand in cands:
            field = str(cand.get("field") or "")
            if field == "definition":
                claim = str(card.get("definition") or "")
            elif field.startswith("key_points["):
                try:
                    idx = int(field.split("[", 1)[1].split("]", 1)[0])
                    kp = card.get("key_points") or []
                    claim = str(kp[idx]) if 0 <= idx < len(kp) else ""
                except ValueError:
                    claim = ""
            else:
                claim = ""
            if not claim:
                continue
            filtered.append({
                "field": field,
                "claim": _short(claim, 120),
                "quote": _short(cand.get("quote"), 180),
                "row": cand,
            })
        if not filtered:
            continue
        items.append({
            "i": len(items) + 1,
            "card_id": cid,
            "title": _short(card.get("title"), 50),
            "subject": card.get("subject") or "",
            "grade": card.get("grade") or "",
            "candidates": filtered,
        })
    if max_cards > 0:
        items = items[:max_cards]
    if not items:
        return {"kind": "evidence", "model": model, "processed": 0, "accepted_cards": 0,
                "cached": len(cache), "apply": bool(apply)}

    batches = [items[i : i + batch_size] for i in range(0, len(items), batch_size)]
    sem = asyncio.Semaphore(max(1, concurrency))
    done = 0
    accepted_cards = 0
    changed_cards: set[str] = set()
    for coro in asyncio.as_completed([_verify_evidence_batch(b, sem) for b in batches]):
        result = await coro
        for cid, decision in result.items():
            cache[cid] = decision
            item = next(x for x in items if x["card_id"] == cid)
            accepted_indices = decision.get("accept")
            if not isinstance(accepted_indices, list):
                accepted_indices = []
            chosen = []
            for idx in accepted_indices:
                try:
                    pos = int(idx)
                except (TypeError, ValueError):
                    continue
                if 1 <= pos <= len(item["candidates"]):
                    chosen.append(item["candidates"][pos - 1]["row"])
            if chosen:
                accepted_cards += 1
                if apply:
                    card = cards[cid]
                    existing = list(card.get("evidence") or [])
                    existing_keys = {
                        (str(e.get("field") or ""), str(e.get("book_id") or ""),
                         str(e.get("section_id") or ""), str(e.get("quote") or ""))
                        for e in existing if isinstance(e, dict)
                    }
                    for row in chosen:
                        key = (
                            str(row.get("field") or ""), str(row.get("book_id") or ""),
                            str(row.get("section_id") or ""), str(row.get("quote") or ""),
                        )
                        if key in existing_keys:
                            continue
                        existing_keys.add(key)
                        entry = {
                            k: row.get(k)
                            for k in ("field", "book_id", "section_id", "page", "quote",
                                      "anchor_type", "alignment", "score")
                        }
                        entry.update({
                            "review": "ai_reviewed",
                            "review_model": model,
                            "review_batch": BATCH_TAG,
                        })
                        existing.append(entry)
                    card["evidence"] = existing
                    changed_cards.add(cid)
        done += len(result)
        # incremental cache save every batch so long runs can resume
        write_json(EVIDENCE_CACHE, cache)
        if apply and changed_cards:
            for cid in sorted(changed_cards):
                write_json(paths[cid], cards[cid])
            changed_cards.clear()

    return {"kind": "evidence", "model": model, "processed": done,
            "accepted_cards": accepted_cards, "cached": len(cache),
            "apply": bool(apply)}


def mapping_evidence(*, apply: bool) -> dict[str, Any]:
    """为有教材映射但仍无 evidence 的卡补 section 级出处（不编造引文）。"""
    ev = read_json(ROOT / "knowledge" / "textbook" / "evidence_index.json", {})
    items = ev.get("items") if isinstance(ev, dict) else {}
    items = items if isinstance(items, dict) else {}
    cards, paths = _load_cards()
    changed_cards: set[str] = set()
    covered = 0
    for cid, card in cards.items():
        if card.get("evidence"):
            continue
        refs = items.get(cid)
        if not isinstance(refs, list) or not refs:
            continue
        ref = max(
            (r for r in refs if isinstance(r, dict)),
            key=lambda r: float(r.get("score") or 0),
        )
        page = None
        pages = ref.get("pages")
        if isinstance(pages, list) and pages:
            page = pages[0]
        entry = {
            "field": "textbook_mapping",
            "book_id": ref.get("book_id") or "",
            "section_id": ref.get("section_id") or "",
            "page": page,
            "book_title": ref.get("book_title") or "",
            "chapter_title": ref.get("chapter_title") or "",
            "section_title": ref.get("section_title") or "",
            "quote": "",
            "anchor_type": "textbook_section_mapping",
            "alignment": "section_mapping",
            "score": ref.get("score"),
            "review": "mapped",
        }
        covered += 1
        if apply:
            card["evidence"] = [entry]
            changed_cards.add(cid)
    if apply:
        for cid in sorted(changed_cards):
            write_json(paths[cid], cards[cid])
    return {"kind": "mapping-evidence", "added": covered, "apply": bool(apply)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AI 补齐知识卡/索引残余项")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("metadata")
    p.add_argument("--apply", action="store_true")
    p = sub.add_parser("duplicates")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--concurrency", type=int, default=4)
    p = sub.add_parser("evidence")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--max-cards", type=int, default=0)
    p.add_argument("--batch-size", type=int, default=12)
    p.add_argument("--concurrency", type=int, default=4)
    p = sub.add_parser("mapping-evidence")
    p.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    if args.cmd == "metadata":
        out = fill_metadata(apply=args.apply)
    elif args.cmd == "duplicates":
        out = asyncio.run(_rewrite_duplicates(apply=args.apply, concurrency=args.concurrency))
    elif args.cmd == "evidence":
        out = asyncio.run(enrich_evidence(
            apply=args.apply, max_cards=args.max_cards,
            batch_size=args.batch_size, concurrency=args.concurrency,
        ))
    elif args.cmd == "mapping-evidence":
        out = mapping_evidence(apply=args.apply)
    else:
        return 2
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
