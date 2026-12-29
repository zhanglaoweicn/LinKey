"""prereq_lookup.py — 先修回溯链路的纯逻辑层（build / merge / load，零重依赖）。

数据流见 docs/plan-2026-12-20-prereq-lookup-wiring.md：
  kgraph edges(prerequisites_for) → build_lookup() → knowledge/kgraph/prereq-lookup.json
  → cloud_factory_worker 在 _public_card_view 用 merge_prereq_into_view() 合并
  → /v1/cards/match、/v1/assist/card 等端点统一携带先修链。

纪律：任何失败都 fail-open 返回空表，绝不阻断主响应；
strength=hard + review=human_reviewed 才允许改变提示策略（消费侧纪律见 agent md）。
"""
from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from pathlib import Path

LOOKUP_VERSION = 1
LOOKUP_SOURCE = "kgraph/prerequisites_for"
CAP_PER_CARD = 3


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_lookup(nodes, edges, card_ids, now: str | None = None) -> dict:
    """从 kgraph 节点/边构建 card_id → 先修链查询表；任何坏输入返回 {}（fail-open）。"""
    if not isinstance(nodes, list) or not all(isinstance(x, dict) for x in nodes):
        return {}
    if not isinstance(edges, list) or not all(isinstance(x, dict) for x in edges):
        return {}
    ids = {str(c) for c in (card_ids or set()) if c}
    node_by_id: dict[str, dict] = {}
    for n in nodes:
        nid = str(n.get("id") or "").strip()
        if nid:
            node_by_id[nid] = n
    entries: dict[str, list[dict]] = {}
    for e in edges:
        if str(e.get("type") or "") != "prerequisites_for":
            continue
        src = node_by_id.get(str(e.get("source") or "").strip())
        dst = node_by_id.get(str(e.get("target") or "").strip())
        if not src or not dst:
            continue
        src_cid = str(src.get("card_id") or "").strip()
        dst_cid = str(dst.get("card_id") or "").strip()
        if not src_cid or not dst_cid or src_cid not in ids or dst_cid not in ids:
            continue
        entries.setdefault(src_cid, []).append({
            "id": dst_cid,
            "name": str(dst.get("name") or ""),
            "strength": str(e.get("strength") or "unreviewed"),
            "review": str(e.get("review") or "seed"),
            "reason": str(e.get("reason") or ""),
            "_grade_order": dst.get("grade_order") if isinstance(dst.get("grade_order"), (int, float)) else 9999,
        })
    out_entries: dict[str, list[dict]] = {}
    for cid, lst in entries.items():
        lst.sort(key=lambda x: (
            0 if x["review"] == "human_reviewed" else 1,
            0 if x["strength"] == "hard" else 1,
            x["_grade_order"],
            x["id"],
        ))
        out_entries[cid] = [{k: v for k, v in x.items() if not k.startswith("_")}
                            for x in lst[:CAP_PER_CARD]]
    return {
        "version": LOOKUP_VERSION,
        "generated_at": now or _now_iso(),
        "source": LOOKUP_SOURCE,
        "entries": out_entries,
    }


def merge_prereq_into_view(view: dict, card_id: str, lookup: dict) -> dict:
    """把查询表条目合并进卡片视图（原地并返回）；未命中/空表保持原 view。"""
    entries = lookup.get("entries") if isinstance(lookup, dict) else None
    if isinstance(entries, dict) and card_id in entries:
        view["prerequisites"] = copy.deepcopy(entries[card_id])
    return view


def load_prereq_lookup(path) -> dict:
    """读查询表文件；缺失/坏 JSON/结构不符一律返回 {}（fail-open）。"""
    try:
        p = Path(path)
        if not p.is_file():
            return {}
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
            return {}
        return data
    except Exception:  # noqa: BLE001 — fail-open 纪律
        return {}
