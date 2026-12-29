#!/usr/bin/env python3
"""图谱候选审核（纯函数，供 worker 管理后台与测试复用）。

与 CLI 版 kg_candidate_review.py 的区别：
- 本模块不写文件，决策保存在 worker admin.json（可随云端对象存储持久化）；
- 提供候选状态合并与边覆盖层应用（在 public_knowledge_snapshot 构建时合并
  admin 审核通过的边，避免容器文件系统不可持久化的问题）。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

VALID_STRENGTH = {"hard", "soft"}
VALID_EDGE_TYPES = {
    "prerequisites_for", "is_a", "relates_to", "appears_in", "leads_to", "is_part_of",
    "verifies", "tests_concept", "tests_skill", "contains_visual_element",
    "refers_to", "illustrates", "requires_figure", "supports_edge",
}


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def load_candidates(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("id"):
            rows.append(row)
    return rows


def merge_candidates_with_decisions(
    candidates: list[dict[str, Any]],
    decisions: dict[str, dict[str, Any]] | None,
    *,
    status_filter: str = "",
) -> list[dict[str, Any]]:
    decisions = decisions if isinstance(decisions, dict) else {}
    out: list[dict[str, Any]] = []
    for raw in candidates:
        if not isinstance(raw, dict):
            continue
        cid = str(raw.get("id") or "")
        if not cid:
            continue
        row = dict(raw)
        decision = decisions.get(cid) if isinstance(decisions.get(cid), dict) else {}
        row["status"] = str(decision.get("status") or raw.get("status") or "pending")
        for key in ("strength", "reviewer", "decision_reason", "reviewed_at"):
            if decision.get(key) not in (None, ""):
                row[key] = decision[key]
        if status_filter and row["status"] != status_filter:
            continue
        out.append(row)
    if not status_filter:
        return out
    return out


def review_candidate(
    candidates: list[dict[str, Any]],
    decisions: dict[str, dict[str, Any]],
    edge_overrides: dict[str, dict[str, Any]],
    candidate_id: str,
    *,
    decision: str,
    strength: str = "",
    reason: str = "",
    reviewer: str = "admin",
) -> dict[str, Any]:
    """更新内存中的 decisions/edge_overrides；返回 {ok, candidate, decisions, edge_overrides}。

    decision: approve | reject
    """
    cid = str(candidate_id or "").strip()
    if decision not in {"approve", "reject"}:
        raise ValueError("decision must be approve or reject")
    row = next((c for c in candidates if str(c.get("id") or "") == cid), None)
    if row is None:
        raise KeyError(f"candidate not found: {cid}")
    edge_type = str(row.get("type") or "")
    if edge_type not in VALID_EDGE_TYPES:
        raise ValueError(f"invalid candidate edge type: {edge_type!r}")
    source = str(row.get("source") or "").strip()
    target = str(row.get("target") or "").strip()
    if not source or not target:
        raise ValueError("candidate missing source/target")
    key = f"{source}->{target}"
    now = _now()
    if decision == "approve":
        chosen = strength or str(row.get("strength") or "soft")
        if chosen not in VALID_STRENGTH:
            raise ValueError("approved edge strength must be hard|soft")
        decisions[cid] = {
            "status": "approved",
            "strength": chosen,
            "reviewer": reviewer,
            "decision_reason": reason,
            "reviewed_at": now,
        }
        override = dict(edge_overrides.get(key) or {})
        override.update({
            "type": edge_type,
            "strength": chosen,
            "review": "human_reviewed",
            "reason": reason or row.get("reason") or "",
            "source_method": "candidate_review",
            "candidate_id": cid,
            "reviewed_at": now,
        })
        if row.get("confidence") is not None:
            override["confidence"] = row["confidence"]
        if isinstance(row.get("evidence"), list) and row["evidence"]:
            override["evidence"] = row["evidence"]
        edge_overrides[key] = override
    else:
        decisions[cid] = {
            "status": "rejected",
            "reviewer": reviewer,
            "decision_reason": reason,
            "reviewed_at": now,
        }
        existing = edge_overrides.get(key)
        if isinstance(existing, dict) and existing.get("candidate_id") == cid:
            edge_overrides.pop(key, None)
    updated = dict(row)
    updated["status"] = decisions[cid]["status"]
    updated["strength"] = decisions[cid].get("strength", row.get("strength"))
    updated["reviewer"] = reviewer
    updated["decision_reason"] = reason
    updated["reviewed_at"] = now
    return {
        "ok": True,
        "candidate": updated,
        "decisions": decisions,
        "edge_overrides": edge_overrides,
    }


def candidate_stats(
    candidates: list[dict[str, Any]],
    decisions: dict[str, dict[str, Any]] | None,
) -> dict[str, Any]:
    rows = merge_candidates_with_decisions(candidates, decisions)
    out: dict[str, Any] = {"total": len(rows), "by_status": {}, "by_type": {}}
    for row in rows:
        status = str(row.get("status") or "pending")
        etype = str(row.get("type") or "")
        out["by_status"][status] = out["by_status"].get(status, 0) + 1
        out["by_type"][etype] = out["by_type"].get(etype, 0) + 1
    return out


def _edge_key(edge: dict[str, Any]) -> tuple[str, str, str, str]:
    etype = str(edge.get("type") or "prerequisites_for")
    source = str(edge.get("topicId") or edge.get("source") or "").strip()
    target = str(edge.get("prerequisiteId") or edge.get("target") or "").strip()
    return (etype, source, target, f"{source}->{target}")


def apply_edge_overrides(
    edges: list[dict[str, Any]],
    node_by_id: dict[str, dict[str, Any]],
    edge_overrides: dict[str, dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """把 admin 审核通过的边覆盖应用到节点边列表（不修改原列表）。"""
    if not isinstance(edge_overrides, dict) or not edge_overrides:
        return list(edges)
    result: list[dict[str, Any]] = [dict(e) for e in edges if isinstance(e, dict)]
    index_by_key: dict[tuple[str, str, str], int] = {}
    for idx, edge in enumerate(result):
        etype, source, target, _ = _edge_key(edge)
        if etype and source and target:
            index_by_key[(etype, source, target)] = idx
    for key, override in edge_overrides.items():
        if not isinstance(override, dict):
            continue
        if not isinstance(key, str) or "->" not in key:
            continue
        parts = [p.strip() for p in key.split("->", 1)]
        if len(parts) != 2 or not parts[0] or not parts[1]:
            continue
        source, target = parts
        etype = str(override.get("type") or "prerequisites_for")
        if etype not in VALID_EDGE_TYPES:
            continue
        if source not in node_by_id or target not in node_by_id:
            continue
        idx = index_by_key.get((etype, source, target))
        if idx is None:
            edge = {
                "id": f"edge:{etype}:{source}->{target}",
                "type": etype,
                "source": source,
                "target": target,
                "strength": "soft",
                "review": "seed",
                "reason": "",
                "origin": "admin.kg",
            }
            if etype == "prerequisites_for":
                edge["topicId"] = source
                edge["prerequisiteId"] = target
            result.append(edge)
            idx = len(result) - 1
            index_by_key[(etype, source, target)] = idx
        current = result[idx]
        for field in ("strength", "review", "reason", "evidence", "confidence", "source_method", "candidate_id", "reviewed_at"):
            if override.get(field) not in (None, ""):
                current[field] = override[field]
        current.setdefault("origin", "admin.kg")
    return result
