#!/usr/bin/env python3
"""AI 审核知识图谱残余项（先修边 / 隔离区 / 候选边 / 审阅证据）并做传递约简。

子命令：
  seed-edges          用配置的 LLM 批量复核 483 条 seed/unreviewed 先修边
  candidates          用配置的 LLM 批量复核隔离区 93 条与 pending 8 条候选边
  missing-evidence    为已审核但缺 evidence 的边补 review_decision 元数据（确定性）
  reduce              按“hard 仅全 hard 替代路径 / soft 任意替代路径”做传递约简

默认 dry-run；加 ``--apply`` 写回卡片/索引/overrides/candidates/quarantine，
决策账本写入 knowledge/review/ai-review-20261223.json。

用法（使用应用配置的模型）：
  cd data-home && DEEPTUTOR_HOME=... python ../scripts/ai_review_graph.py seed-edges --apply
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

KGRAPH = ROOT / "knowledge" / "kgraph"
CARDS_DIR = ROOT / "knowledge" / "cards"
INDEX_PATH = ROOT / "knowledge" / "k12" / "index.json"
QUARANTINE_PATH = ROOT / "knowledge" / "review" / "taxonomy-reference" / "overrides-candidates.json"
CANDIDATES_PATH = KGRAPH / "candidates" / "edges.jsonl"
LEDGER_PATH = ROOT / "knowledge" / "review" / "ai-review-20261223.json"
BATCH_TAG = "2026-12-23"
MODEL_PROMPT_VERSION = "ai-review-v1"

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


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    nl = _newline_for(path)
    lines = [json.dumps(row, ensure_ascii=False, sort_keys=True) for row in rows]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes((nl.join(lines) + (nl if lines else "")).encode("utf-8"))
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


def _edge_topic(edge: dict[str, Any]) -> str:
    return str(edge.get("topicId") or edge.get("source") or "").strip()


def _edge_prereq(edge: dict[str, Any]) -> str:
    return str(edge.get("prerequisiteId") or edge.get("target") or "").strip()


def _short(text: Any, limit: int = 90) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


def _node_brief(pid: str, nodes: dict[str, dict[str, Any]], cards: dict[str, dict[str, Any]]) -> str:
    node = nodes.get(pid) or {}
    card = cards.get(pid) or {}
    name = card.get("title") or node.get("name") or pid
    grade = node.get("grade") or card.get("grade") or "?"
    chapter = node.get("chapter") or card.get("chapter") or ""
    definition = _short(
        card.get("definition") or node.get("definition") or node.get("description") or "", 80
    )
    return f"{name}（{grade}｜{chapter}）" + (f"：{definition}" if definition else "")


async def _call_llm(prompt: str, *, max_tokens: int = 4000, system: str = "") -> str:
    from deeptutor.services.llm.config import get_llm_config
    from deeptutor.services.llm.factory import complete_with_config

    config = get_llm_config()
    try:
        config.reasoning_effort = "low"
    except Exception:  # noqa: BLE001
        pass
    system_prompt = system or "You are a strict K12 curriculum reviewer. Output JSON only."
    reply = await complete_with_config(
        config, prompt, system_prompt=system_prompt, max_tokens=max_tokens
    )
    if not reply.strip():
        reply = await complete_with_config(
            config, prompt, system_prompt=system_prompt, max_tokens=max_tokens * 2
        )
    return reply


def _model_name() -> str:
    from deeptutor.services.llm.config import get_llm_config

    try:
        return str(get_llm_config().model or "llm")
    except Exception:  # noqa: BLE001
        return "llm"


async def _run_batches(
    items: list[dict[str, Any]],
    build_prompt,
    *,
    batch_size: int,
    concurrency: int,
    label: str,
) -> dict[int, dict[str, Any]]:
    """并发调用 LLM，返回 {item['i']: decision}；缺项/坏 JSON 自动重试一次。"""
    batches = [items[i : i + batch_size] for i in range(0, len(items), batch_size)]
    sem = asyncio.Semaphore(max(1, concurrency))
    decisions: dict[int, dict[str, Any]] = {}
    raw_errors: list[str] = []

    async def one(batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
        prompt = build_prompt(batch)
        last_err = ""
        for attempt in range(3):
            try:
                async with sem:
                    reply = await _call_llm(prompt, max_tokens=max(3000, 200 * len(batch)))
                match = JSON_ARRAY_RE.search(reply)
                if not match:
                    raise ValueError("no JSON array in reply")
                rows = json.loads(match.group(0))
                if not isinstance(rows, list):
                    raise ValueError("reply JSON is not a list")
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
                    missing = sorted(wanted - set(got))
                    raise ValueError(f"missing decisions for {missing[:10]}")
                return [got[i] for i in sorted(wanted)]
            except Exception as exc:  # noqa: BLE001
                last_err = f"{type(exc).__name__}: {exc}"
                await asyncio.sleep(1.5 * (attempt + 1))
        raw_errors.append(f"{label} batch failed: {last_err}")
        raise RuntimeError(f"{label} batch failed after retries: {last_err}")

    results = await asyncio.gather(*(one(batch) for batch in batches))
    for rows in results:
        for row in rows:
            decisions[int(row["i"])] = row
    return decisions


# ---------- seed prerequisite edges ----------


def _seed_edges(edges: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        edge for edge in edges
        if isinstance(edge, dict)
        and str(edge.get("type") or "prerequisites_for") == "prerequisites_for"
        and str(edge.get("review") or "seed") == "seed"
    ]


def _seed_prompt(items: list[dict[str, Any]], nodes, cards) -> str:
    lines = [
        "你是严格的 K12 课程图谱审核员。下面每条给出一个知识点的“先修关系”。",
        "请逐条判断：学【主题】前是否必须先会【先修】。",
        "判 drop 的情形：先修年级晚于主题、跨学段方向倒置（如初中主题以高中知识为先修）、",
        "内容无关/只是同章并列、标签过泛或方向颠倒。",
        "保留时选择 hard（不会就学不懂）或 soft（有帮助但非硬门槛）。",
        "输出严格 JSON 数组，每项恰好含 i(题号整数), decision(\"keep\"|\"drop\"), "
        "strength(\"hard\"|\"soft\"), reason(不超过40字中文)。不要 markdown/解释。",
    ]
    for item in items:
        t, p = item["topic"], item["prereq"]
        lines.append(
            f"{item['i']}. 主题: {_node_brief(t, nodes, cards)}\n"
            f"   先修: {_node_brief(p, nodes, cards)}\n"
            f"   原备注: {_short(item.get('reason'), 60) or '无'}"
        )
    return "\n".join(lines)


def review_seed_edges(*, apply: bool, batch_size: int, concurrency: int) -> dict[str, Any]:
    nodes = {
        str(n["id"]): n
        for n in (read_json(KGRAPH / "nodes.json", []) or [])
        if isinstance(n, dict) and n.get("id")
    }
    cards, card_paths = _load_cards()
    index = read_json(INDEX_PATH, {"points": []})
    points = {
        str(p.get("id")): p
        for p in (index.get("points") or [])
        if isinstance(p, dict) and p.get("id")
    }
    edges = read_json(KGRAPH / "edges.json", []) or []
    seed = _seed_edges(edges)
    items = [
        {
            "i": idx,
            "topic": _edge_topic(edge),
            "prereq": _edge_prereq(edge),
            "reason": str(edge.get("reason") or ""),
            "edge": edge,
        }
        for idx, edge in enumerate(seed, 1)
    ]
    model = _model_name()
    if not items:
        return {"kind": "seed-edges", "model": model, "total": 0, "decisions": []}
    decisions_raw = asyncio.run(
        _run_batches(
            items,
            lambda batch: _seed_prompt(batch, nodes, cards),
            batch_size=batch_size,
            concurrency=concurrency,
            label="seed-edges",
        )
    )
    decisions: list[dict[str, Any]] = []
    for item in items:
        d = decisions_raw[item["i"]]
        decision = str(d.get("decision") or "").lower()
        if decision not in {"keep", "drop"}:
            decision = "drop"
        strength = str(d.get("strength") or "soft").lower()
        if strength not in {"hard", "soft"}:
            strength = "soft"
        decisions.append({
            "i": item["i"],
            "topic": item["topic"],
            "prerequisite": item["prereq"],
            "decision": decision,
            "strength": strength,
            "reason": _short(d.get("reason"), 60),
        })

    if apply:
        overrides = read_json(KGRAPH / "overrides.json", {})
        if not isinstance(overrides, dict):
            overrides = {}
        ov_edges = overrides.get("edges")
        if not isinstance(ov_edges, dict):
            ov_edges = {}
            overrides["edges"] = ov_edges
        changed_cards: set[str] = set()
        changed_index = False
        for row in decisions:
            topic, pre = row["topic"], row["prerequisite"]
            card = cards.get(topic)
            if not isinstance(card, dict):
                continue
            card_changed = False
            point = points.get(topic)
            if row["decision"] == "keep":
                pre_list = list(card.get("prerequisites") or [])
                if pre not in pre_list:
                    # seed edge must exist in card prerequisites; keep data authoritative
                    row["skipped"] = "prerequisite not in card"
                    continue
                edges_meta = card.get("prerequisite_edges")
                if not isinstance(edges_meta, list):
                    edges_meta = [{"id": pid} for pid in pre_list]
                    card["prerequisite_edges"] = edges_meta
                meta = next(
                    (e for e in edges_meta if isinstance(e, dict) and str(e.get("id")) == pre),
                    None,
                )
                if meta is None:
                    meta = {"id": pre}
                    edges_meta.append(meta)
                meta["strength"] = row["strength"]
                meta["review"] = "ai_reviewed"
                meta["reason"] = f"AI复核：{row['reason']}"
                ev = list(meta.get("evidence") or []) if isinstance(meta.get("evidence"), list) else []
                ev.append({
                    "source": "ai_review",
                    "batch": BATCH_TAG,
                    "model": model,
                    "rationale": row["reason"],
                })
                meta["evidence"] = ev
                card_changed = True
            elif row["decision"] == "drop":
                pre_list = list(card.get("prerequisites") or [])
                if pre in pre_list:
                    card["prerequisites"] = [p for p in pre_list if p != pre]
                    card_changed = True
                edges_meta = card.get("prerequisite_edges")
                if isinstance(edges_meta, list):
                    new_meta = [
                        e for e in edges_meta
                        if not (isinstance(e, dict) and str(e.get("id")) == pre)
                    ]
                    if new_meta != edges_meta:
                        if new_meta:
                            card["prerequisite_edges"] = new_meta
                        else:
                            card.pop("prerequisite_edges", None)
                        card_changed = True
                if point is not None:
                    p_list = [str(x) for x in (point.get("prerequisites") or []) if str(x)]
                    if pre in p_list:
                        point["prerequisites"] = [p for p in p_list if p != pre]
                        changed_index = True
                key = f"{topic}->{pre}"
                existing = ov_edges.get(key) if isinstance(ov_edges.get(key), dict) else {}
                existing.update({
                    "type": "prerequisites_for",
                    "drop": True,
                    "review": "ai_reviewed",
                    "reason": f"AI复核判删：{row['reason']}",
                    "source_method": "ai_edge_review_20261223",
                    "reviewer": f"ai:{model}",
                    "reviewed_at": BATCH_TAG,
                })
                ov_edges[key] = existing
            if card_changed:
                changed_cards.add(topic)
        for cid in sorted(changed_cards):
            write_json(card_paths[cid], cards[cid])
        if changed_index:
            write_json(INDEX_PATH, index)
        write_json(KGRAPH / "overrides.json", overrides)

    ledger = read_json(LEDGER_PATH, {"batches": []})
    if not isinstance(ledger, dict):
        ledger = {"batches": []}
    batches = ledger.get("batches") if isinstance(ledger.get("batches"), list) else []
    batches = [
        b for b in batches
        if not (isinstance(b, dict) and b.get("kind") == "seed-edges")
    ]
    batches.append({
        "kind": "seed-edges",
        "batch": BATCH_TAG,
        "model": model,
        "apply": bool(apply),
        "total": len(decisions),
        "counts": {
            "keep": sum(1 for d in decisions if d["decision"] == "keep"),
            "drop": sum(1 for d in decisions if d["decision"] == "drop"),
        },
        "decisions": decisions,
    })
    ledger["batches"] = batches
    if apply:
        write_json(LEDGER_PATH, ledger)
    return {"kind": "seed-edges", "model": model, "total": len(decisions),
            "counts": batches[-1]["counts"], "apply": bool(apply)}


# ---------- quarantine + pending candidates ----------


def _quarantine_items(quarantine: dict[str, Any], nodes, cards) -> list[dict[str, Any]]:
    edges = quarantine.get("edges") if isinstance(quarantine, dict) else {}
    items: list[dict[str, Any]] = []
    if not isinstance(edges, dict):
        return items
    for key in sorted(edges):
        value = edges[key]
        if not isinstance(value, dict) or "->" not in str(key):
            continue
        source, target = [part.strip() for part in str(key).split("->", 1)]
        ev = value.get("evidence")
        ev_text = ""
        if isinstance(ev, list) and ev:
            first = ev[0]
            if isinstance(first, dict):
                ev_text = _short(
                    first.get("upstream_reason")
                    or first.get("quote")
                    or first.get("upstream_reason")
                    or first.get("upstream_prerequisite_name")
                    or "",
                    100,
                )
        items.append({
            "kind": "quarantine",
            "id": str(key),
            "type": str(value.get("type") or "prerequisites_for"),
            "source": source,
            "target": target,
            "strength": str(value.get("strength") or "soft"),
            "confidence": value.get("confidence"),
            "reason": str(value.get("reason") or ""),
            "evidence_text": ev_text,
        })
    return items


def _pending_items(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in candidates:
        if not isinstance(row, dict) or str(row.get("status") or "") != "pending":
            continue
        ev = row.get("evidence")
        ev_text = ""
        if isinstance(ev, list) and ev and isinstance(ev[0], dict):
            ev_text = _short(ev[0].get("quote") or ev[0].get("upstream_reason") or "", 100)
        out.append({
            "kind": "candidate",
            "id": str(row.get("id") or ""),
            "type": str(row.get("type") or ""),
            "source": str(row.get("source") or ""),
            "target": str(row.get("target") or ""),
            "strength": str(row.get("strength") or "soft"),
            "confidence": row.get("confidence"),
            "reason": str(row.get("reason") or ""),
            "evidence_text": ev_text,
        })
    return out


def _candidate_prompt(items: list[dict[str, Any]], nodes, cards) -> str:
    lines = [
        "你是严格的 K12 课程知识图谱审核员。下面每条是待审核的图谱候选边：",
        "type=prerequisites_for 表示“学 source 前必须先会 target”（先修边）；",
        "relates_to 表示相关；illustrates 表示图示说明概念。",
        "请结合知识点名称/年级/教材原文证据判断关系是否成立、是否值得进入正式图谱。",
        "对 prerequisites_for 需给出 hard 或 soft；其他类型 strength 可沿用或给 hard/soft。",
        "输出严格 JSON 数组：每项含 i(题号整数), decision(\"approve\"|\"reject\"), "
        "strength(\"hard\"|\"soft\"), reason(不超过40字中文)。不要 markdown/解释。",
    ]
    for item in items:
        lines.append(
            f"{item['i']}. [{item['kind']}] {item['type']} {item['source']} -> {item['target']}\n"
            f"   source: {_node_brief(item['source'], nodes, cards)}\n"
            f"   target: {_node_brief(item['target'], nodes, cards)}\n"
            f"   置信度: {item.get('confidence')}；原备注: {_short(item.get('reason'), 60) or '无'}\n"
            f"   证据: {item.get('evidence_text') or '无'}"
        )
    return "\n".join(lines)


def _has_path(adjacency: dict[str, set[str]], start: str, goal: str) -> bool:
    if start == goal:
        return True
    seen = {start}
    queue = deque([start])
    while queue:
        cur = queue.popleft()
        for nxt in adjacency.get(cur, ()):
            if nxt == goal:
                return True
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
    return False


def _gate_candidate(
    item: dict[str, Any],
    *,
    node_by_id: dict[str, dict[str, Any]],
    existing_keys: set[tuple[str, str, str]],
    prereq_adj: dict[str, set[str]],
    is_a_adj: dict[str, set[str]],
) -> list[str]:
    import validate_kgraph  # noqa: PLC0415

    blockers: list[str] = []
    etype = str(item.get("type") or "")
    src = str(item.get("source") or "")
    dst = str(item.get("target") or "")
    if etype not in validate_kgraph.VALID_EDGE_TYPES:
        blockers.append("invalid_type")
    if not src or not dst:
        blockers.append("missing_endpoint")
    elif src == dst:
        blockers.append("self_loop")
    elif src not in node_by_id or dst not in node_by_id:
        blockers.append("unknown_endpoint")
    if etype in {"prerequisites_for", "is_a"} and item.get("strength") not in {"hard", "soft"}:
        blockers.append("invalid_strength")
    if src in node_by_id and dst in node_by_id:
        allowed = validate_kgraph.RELATION_ENDPOINT_TYPES.get(etype)
        if allowed:
            st = str((node_by_id.get(src) or {}).get("node_type") or "concept")
            tt = str((node_by_id.get(dst) or {}).get("node_type") or "concept")
            if st not in allowed[0] or tt not in allowed[1]:
                blockers.append("endpoint_type_mismatch")
        if etype == "prerequisites_for":
            topic = node_by_id.get(src) or {}
            pre = node_by_id.get(dst) or {}
            to, po = topic.get("grade_order"), pre.get("grade_order")
            if to is not None and po is not None:
                ts = topic.get("semester") if topic.get("semester") is not None else 0
                ps = pre.get("semester") if pre.get("semester") is not None else 0
                if (po, ps) > (to, ts):
                    blockers.append("grade_order")
            if _has_path(prereq_adj, dst, src):
                blockers.append("prereq_cycle")
        if etype == "is_a" and _has_path(is_a_adj, dst, src):
            blockers.append("is_a_cycle")
    if (etype, src, dst) in existing_keys:
        blockers.append("duplicate_edge")
    return blockers


def review_candidates(*, apply: bool, batch_size: int, concurrency: int) -> dict[str, Any]:
    nodes = {
        str(n["id"]): n
        for n in (read_json(KGRAPH / "nodes.json", []) or [])
        if isinstance(n, dict) and n.get("id")
    }
    cards, _ = _load_cards()
    quarantine = read_json(QUARANTINE_PATH, {"edges": {}})
    candidates = read_jsonl(CANDIDATES_PATH)
    q_items = _quarantine_items(quarantine, nodes, cards)
    p_items = _pending_items(candidates)
    all_items: list[dict[str, Any]] = []
    for item in q_items + p_items:
        all_items.append({**item, "i": len(all_items) + 1})

    model = _model_name()
    decisions: list[dict[str, Any]] = []
    if all_items:
        raw = asyncio.run(
            _run_batches(
                all_items,
                lambda batch: _candidate_prompt(batch, nodes, cards),
                batch_size=batch_size,
                concurrency=concurrency,
                label="candidates",
            )
        )
        for item in all_items:
            d = raw[item["i"]]
            decision = str(d.get("decision") or "reject").lower()
            if decision not in {"approve", "reject"}:
                decision = "reject"
            strength = str(d.get("strength") or item.get("strength") or "soft").lower()
            if strength not in {"hard", "soft"}:
                strength = "soft"
            decisions.append({
                **{k: item[k] for k in ("kind", "id", "type", "source", "target")},
                "decision": decision,
                "strength": strength,
                "reason": _short(d.get("reason"), 60),
            })

    # Deterministic gates are evaluated before writing anything.
    edges = read_json(KGRAPH / "edges.json", []) or []
    overrides = read_json(KGRAPH / "overrides.json", {})
    if not isinstance(overrides, dict):
        overrides = {}
    ov_edges = overrides.get("edges")
    if not isinstance(ov_edges, dict):
        ov_edges = {}
        overrides["edges"] = ov_edges
    existing_keys: set[tuple[str, str, str]] = set()
    prereq_adj: dict[str, set[str]] = defaultdict(set)
    is_a_adj: dict[str, set[str]] = defaultdict(set)
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        etype = str(edge.get("type") or "prerequisites_for")
        src, dst = _edge_topic(edge), _edge_prereq(edge)
        existing_keys.add((etype, src, dst))
        if etype == "prerequisites_for":
            prereq_adj[src].add(dst)
        elif etype == "is_a":
            is_a_adj[src].add(dst)
    for key, ov in ov_edges.items():
        if not isinstance(ov, dict) or ov.get("drop") or "->" not in str(key):
            continue
        src, dst = [p.strip() for p in str(key).split("->", 1)]
        etype = str(ov.get("type") or "prerequisites_for")
        existing_keys.add((etype, src, dst))
        if etype == "prerequisites_for":
            prereq_adj[src].add(dst)
        elif etype == "is_a":
            is_a_adj[src].add(dst)

    final_counts = {"approved": 0, "rejected": 0, "gate_rejected": 0}
    q_edges = quarantine.get("edges") if isinstance(quarantine, dict) else {}
    if not isinstance(q_edges, dict):
        q_edges = {}
    pending_by_id = {str(r.get("id")): r for r in candidates if isinstance(r, dict) and r.get("id")}
    for row in decisions:
        blockers = _gate_candidate(
            row,
            node_by_id=nodes,
            existing_keys=existing_keys,
            prereq_adj=prereq_adj,
            is_a_adj=is_a_adj,
        )
        if row["decision"] == "approve" and blockers:
            row["decision"] = "reject"
            row["reason"] = f"确定性校验未通过：{','.join(blockers)}；{row['reason']}"
            final_counts["gate_rejected"] += 1
        if row["decision"] == "approve":
            final_counts["approved"] += 1
        else:
            final_counts["rejected"] += 1
        if not apply:
            continue

        if row["kind"] == "quarantine":
            key = row["id"]
            original = q_edges.get(key) if isinstance(q_edges.get(key), dict) else {}
            q_edges.pop(key, None)
            if row["decision"] == "approve":
                out_key = f"{row['source']}->{row['target']}"
                entry = dict(ov_edges.get(out_key) or {})
                entry.update({
                    "type": row["type"],
                    "strength": row["strength"],
                    "review": "ai_reviewed",
                    "reason": f"AI复核通过：{row['reason']}",
                    "source_method": "taxonomy_reference_ai_review_20261223",
                    "confidence": original.get("confidence", row.get("confidence")),
                    "evidence": original.get("evidence") or [],
                    "reviewer": f"ai:{model}",
                    "reviewed_at": BATCH_TAG,
                })
                ov_edges[out_key] = entry
                existing_keys.add((row["type"], row["source"], row["target"]))
                if row["type"] == "prerequisites_for":
                    prereq_adj[row["source"]].add(row["target"])
                elif row["type"] == "is_a":
                    is_a_adj[row["source"]].add(row["target"])
        else:
            cand = pending_by_id.get(row["id"])
            if cand is None:
                continue
            cand["status"] = "approved" if row["decision"] == "approve" else "rejected"
            cand["reviewer"] = f"ai:{model}"
            cand["review_status"] = "ai_reviewed"
            cand["decision_reason"] = f"AI复核：{row['reason']}"
            cand["reviewed_at"] = BATCH_TAG
            if row["decision"] == "approve":
                out_key = f"{row['source']}->{row['target']}"
                entry = dict(ov_edges.get(out_key) or {})
                entry.update({
                    "type": row["type"],
                    "strength": row["strength"],
                    "review": "ai_reviewed",
                    "reason": f"AI复核通过：{row['reason']}",
                    "source_method": "candidate_review_ai_20261223",
                    "candidate_id": row["id"],
                    "confidence": cand.get("confidence"),
                    "evidence": cand.get("evidence") or [],
                    "reviewer": f"ai:{model}",
                    "reviewed_at": BATCH_TAG,
                })
                ov_edges[out_key] = entry
                existing_keys.add((row["type"], row["source"], row["target"]))
                if row["type"] == "prerequisites_for":
                    prereq_adj[row["source"]].add(row["target"])
                elif row["type"] == "is_a":
                    is_a_adj[row["source"]].add(row["target"])

    if apply:
        if isinstance(quarantine, dict):
            quarantine["edges"] = q_edges
            quarantine["count"] = len(q_edges)
            quarantine["last_ai_review"] = {
                "batch": BATCH_TAG,
                "model": model,
                "approved": sum(
                    1 for r in decisions if r["kind"] == "quarantine" and r["decision"] == "approve"
                ),
                "rejected": sum(
                    1 for r in decisions if r["kind"] == "quarantine" and r["decision"] == "reject"
                ),
            }
            write_json(QUARANTINE_PATH, quarantine)
        write_jsonl(CANDIDATES_PATH, candidates)
        write_json(KGRAPH / "overrides.json", overrides)

    ledger = read_json(LEDGER_PATH, {"batches": []})
    if not isinstance(ledger, dict):
        ledger = {"batches": []}
    batches = ledger.get("batches") if isinstance(ledger.get("batches"), list) else []
    batches = [
        b for b in batches
        if not (isinstance(b, dict) and b.get("kind") == "candidates")
    ]
    batches.append({
        "kind": "candidates",
        "batch": BATCH_TAG,
        "model": model,
        "apply": bool(apply),
        "total": len(decisions),
        "counts": final_counts,
        "decisions": decisions,
    })
    ledger["batches"] = batches
    if apply:
        write_json(LEDGER_PATH, ledger)
    return {"kind": "candidates", "model": model, "total": len(decisions),
            "counts": final_counts, "apply": bool(apply)}


# ---------- reviewed edges missing evidence ----------


def backfill_review_evidence(*, apply: bool) -> dict[str, Any]:
    edges = read_json(KGRAPH / "edges.json", []) or []
    cards, card_paths = _load_cards()
    overrides = read_json(KGRAPH / "overrides.json", {})
    if not isinstance(overrides, dict):
        overrides = {}
    ov_edges = overrides.get("edges")
    if not isinstance(ov_edges, dict):
        ov_edges = {}
        overrides["edges"] = ov_edges
    changed_cards: set[str] = set()
    changed_overrides = False
    patched = 0
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        review = str(edge.get("review") or "seed")
        if review not in {"ai_reviewed", "human_reviewed"} or edge.get("evidence"):
            continue
        src, dst = _edge_topic(edge), _edge_prereq(edge)
        etype = str(edge.get("type") or "prerequisites_for")
        record = {
            "source": "review_decision",
            "review": review,
            "reason": str(edge.get("reason") or "已审核边"),
            "source_method": str(edge.get("source_method") or edge.get("origin") or ""),
            "batch": BATCH_TAG,
        }
        origin = str(edge.get("origin") or "")
        applied = False
        if origin == "overrides.edges":
            key = f"{src}->{dst}"
            ov = ov_edges.get(key)
            if isinstance(ov, dict) and not ov.get("evidence"):
                ov["evidence"] = [record]
                changed_overrides = True
                applied = True
        else:
            card = cards.get(src)
            if isinstance(card, dict):
                meta = card.get("prerequisite_edges")
                if not isinstance(meta, list):
                    meta = []
                    card["prerequisite_edges"] = meta
                item = next(
                    (e for e in meta if isinstance(e, dict) and str(e.get("id")) == dst),
                    None,
                )
                if item is None:
                    item = {"id": dst, "strength": edge.get("strength") or "unreviewed",
                            "reason": edge.get("reason") or "", "review": review}
                    meta.append(item)
                if not item.get("evidence"):
                    item["evidence"] = [record]
                    changed_cards.add(src)
                    applied = True
        if applied:
            patched += 1
    if apply:
        for cid in sorted(changed_cards):
            write_json(card_paths[cid], cards[cid])
        if changed_overrides:
            write_json(KGRAPH / "overrides.json", overrides)
    return {"kind": "missing-evidence", "patched": patched, "apply": bool(apply)}


# ---------- transitive reduction ----------


def _transitive_redundant(edges: list[dict[str, Any]]) -> list[dict[str, Any]]:
    prereq = [
        e for e in edges
        if isinstance(e, dict)
        and str(e.get("type") or "prerequisites_for") == "prerequisites_for"
    ]
    adj: dict[str, list[str]] = defaultdict(list)
    strengths: dict[tuple[str, str], str] = {}
    for edge in prereq:
        t, p = _edge_topic(edge), _edge_prereq(edge)
        if t and p:
            adj[t].append(p)
            strengths[(t, p)] = str(edge.get("strength") or "unreviewed")

    def path(start: str, goal: str, skip: tuple[str, str], hard_only: bool) -> list[str] | None:
        queue = deque([(start, [start])])
        seen = {start}
        while queue:
            node, current = queue.popleft()
            for nxt in adj.get(node, ()):
                if (node, nxt) == skip:
                    continue
                if hard_only and strengths.get((node, nxt)) != "hard":
                    continue
                if nxt == goal:
                    return current + [nxt]
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append((nxt, current + [nxt]))
        return None

    out: list[dict[str, Any]] = []
    for edge in prereq:
        t, p = _edge_topic(edge), _edge_prereq(edge)
        if not t or not p or t == p:
            continue
        alt = path(t, p, (t, p), str(edge.get("strength") or "") == "hard")
        if alt:
            out.append({
                "topic": t,
                "prerequisite": p,
                "strength": edge.get("strength"),
                "review": edge.get("review"),
                "path": alt,
            })
    return out


def reduce_transitive(*, apply: bool) -> dict[str, Any]:
    cards, card_paths = _load_cards()
    index = read_json(INDEX_PATH, {"points": []})
    points = {
        str(p.get("id")): p
        for p in (index.get("points") or [])
        if isinstance(p, dict) and p.get("id")
    }
    overrides = read_json(KGRAPH / "overrides.json", {})
    if not isinstance(overrides, dict):
        overrides = {}
    ov_edges = overrides.get("edges")
    if not isinstance(ov_edges, dict):
        ov_edges = {}
        overrides["edges"] = ov_edges
    edges = read_json(KGRAPH / "edges.json", []) or []
    removed: list[dict[str, Any]] = []
    # remove one edge at a time, recomputing so reachability remains valid
    working = list(edges)
    while True:
        candidates = _transitive_redundant(working)
        if not candidates:
            break
        row = candidates[0]
        removed.append(row)
        t, p = row["topic"], row["prerequisite"]
        working = [
            e for e in working
            if not (
                isinstance(e, dict)
                and str(e.get("type") or "prerequisites_for") == "prerequisites_for"
                and _edge_topic(e) == t and _edge_prereq(e) == p
            )
        ]
    if apply and removed:
        changed_cards: set[str] = set()
        changed_index = False
        for row in removed:
            t, p = row["topic"], row["prerequisite"]
            card = cards.get(t)
            if isinstance(card, dict):
                pl = [str(x) for x in (card.get("prerequisites") or []) if str(x)]
                if p in pl:
                    card["prerequisites"] = [x for x in pl if x != p]
                    changed_cards.add(t)
                meta = card.get("prerequisite_edges")
                if isinstance(meta, list):
                    new_meta = [
                        e for e in meta
                        if not (isinstance(e, dict) and str(e.get("id")) == p)
                    ]
                    if new_meta != meta:
                        if new_meta:
                            card["prerequisite_edges"] = new_meta
                        else:
                            card.pop("prerequisite_edges", None)
                        changed_cards.add(t)
            point = points.get(t)
            if point is not None:
                pl = [str(x) for x in (point.get("prerequisites") or []) if str(x)]
                if p in pl:
                    point["prerequisites"] = [x for x in pl if x != p]
                    changed_index = True
            key = f"{t}->{p}"
            existing = ov_edges.get(key) if isinstance(ov_edges.get(key), dict) else {}
            existing.update({
                "type": "prerequisites_for",
                "drop": True,
                "review": "ai_reviewed",
                "reason": "AI/规则传递约简：可由替代路径推出（" + " -> ".join(row["path"]) + "）",
                "source_method": "transitive_reduction_20261223",
                "reviewed_at": BATCH_TAG,
            })
            ov_edges[key] = existing
        for cid in sorted(changed_cards):
            write_json(card_paths[cid], cards[cid])
        if changed_index:
            write_json(INDEX_PATH, index)
        write_json(KGRAPH / "overrides.json", overrides)
    return {"kind": "transitive-reduction", "removed": len(removed), "apply": bool(apply),
            "decisions": removed}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AI 审核知识图谱残余项")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("seed-edges", "candidates"):
        p = sub.add_parser(name)
        p.add_argument("--apply", action="store_true")
        p.add_argument("--batch-size", type=int, default=25)
        p.add_argument("--concurrency", type=int, default=4)
    for name in ("missing-evidence", "reduce"):
        p = sub.add_parser(name)
        p.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    if args.cmd == "seed-edges":
        out = review_seed_edges(
            apply=args.apply, batch_size=args.batch_size, concurrency=args.concurrency
        )
    elif args.cmd == "candidates":
        out = review_candidates(
            apply=args.apply, batch_size=args.batch_size, concurrency=args.concurrency
        )
    elif args.cmd == "missing-evidence":
        out = backfill_review_evidence(apply=args.apply)
    elif args.cmd == "reduce":
        out = reduce_transitive(apply=args.apply)
    else:
        return 2
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
