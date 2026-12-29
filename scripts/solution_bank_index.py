#!/usr/bin/env python3
"""云端已验证解题索引（只读）——从知识卡例题构建，供 /v1/solutions/* 查询。

本地客户端 ``solution_bank.lookup_solution_with_cloud`` 会依次查询：
  POST /v1/solutions/lookup          精确同题（规范化题干 hash）
  POST /v1/solutions/template-lookup 同结构题型（数字折叠签名，客户端本地重算答案）

之前只有本地联调服务 ``serve_cloud_lessons.py`` 暴露这两个接口，CloudRun 工厂
返回 404，导致客户端每次解题都白等两次网络往返且无法复用已验证解法/模板。
这里提供纯确定性的索引构建与查询，工厂启动时从全部（含 AI 修订后的）知识卡
构建并缓存；只收录通过 ``check_card_examples`` 且方程代入验证通过的例题，
不调用模型、不执行外部输入，未命中返回 not_found 由客户端回退正常解题。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any


def _question_helpers():
    from deeptutor.services.question_text import (
        canonical_question_hash,
        extract_question_text,
        question_template_key,
    )

    return canonical_question_hash, extract_question_text, question_template_key


def canonical_digest(question: str) -> str:
    canonical_question_hash, extract_question_text, _ = _question_helpers()
    return canonical_question_hash(extract_question_text(str(question or "")))


def template_key_for(question: str) -> str:
    _, extract_question_text, question_template_key = _question_helpers()
    return question_template_key(extract_question_text(str(question or "")))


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


def build_card_solutions(
    card: dict[str, Any],
    *,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Return verified solution records extracted from one card's examples."""
    from deeptutor.agents.video_lesson.content_check import (
        check_card_examples,
        verify_equation_answer,
    )

    if not isinstance(card, dict):
        return []
    cid = str(card.get("id") or "").strip()
    if not cid:
        return []
    examples = card.get("example_problems") or []
    if not isinstance(examples, list):
        return []
    stamp = float(now if now is not None else time.time())
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for example in examples:
        if not isinstance(example, dict):
            continue
        question = str(example.get("question") or "").strip()
        answer = str(example.get("answer") or "").strip()
        if not question or not answer:
            continue
        try:
            canonical_hash, extract_question_text, _ = _question_helpers()
            question_clean = extract_question_text(question)
            digest = canonical_hash(question_clean)
        except Exception:  # noqa: BLE001 — malformed question skipped
            continue
        if not digest or digest in seen:
            continue
        seen.add(digest)
        try:
            issues = check_card_examples({"example_problems": [example]})
            deterministic = verify_equation_answer(question, answer)
        except Exception:  # noqa: BLE001 — optional checker unavailable
            continue
        if deterministic is not True or issues:
            continue
        verification_evidence = str(example.get("check") or "").strip() or (
            f"代入验证通过：{answer}"
        )
        steps = [
            str(step).strip()
            for step in (example.get("steps") or [])
            if isinstance(step, str) and str(step).strip()
        ][:20]
        solution_text = _solution_text(example, answer)
        try:
            template_key = template_key_for(question)
        except Exception:  # noqa: BLE001
            template_key = ""
        out.append(
            {
                "id": f"sol_{digest[:16]}",
                "canonical_hash": digest,
                "question_text": question,
                "answer": answer,
                "answer_normalized": re.sub(r"\s+", "", answer.lower()),
                "solution_text": solution_text,
                "steps": steps,
                "kp_ids": [cid],
                "template_key": template_key,
                "subject": str(card.get("subject") or ""),
                "grade_band": str(card.get("grade") or ""),
                "verification_method": (
                    "knowledge_card_example+deterministic_equation_check"
                ),
                "verification_evidence": verification_evidence,
                "verified_by": "auto_verifier_v1",
                "status": "verified",
                "version": 1,
                "model": "",
                "source": "knowledge_card_example",
                "verified_at": stamp,
                "created_at": stamp,
                "updated_at": stamp,
                "hit_count": 0,
                "last_used_at": 0.0,
            }
        )
    return out


def build_solution_index(
    cards: list[dict[str, Any]],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Return ``{by_hash, by_template, by_card, count}`` from verified card examples."""
    stamp = float(now if now is not None else time.time())
    by_card: dict[str, list[dict[str, Any]]] = {}
    for card in cards:
        if not isinstance(card, dict):
            continue
        cid = str(card.get("id") or "").strip()
        if not cid:
            continue
        records = build_card_solutions(card, now=stamp)
        if records:
            by_card[cid] = records
    return index_from_card_records(by_card, now=stamp)


def update_card_solutions(
    index: dict[str, Any],
    card: dict[str, Any],
    *,
    now: float | None = None,
) -> None:
    """Incrementally refresh one card's records inside an existing index."""
    cid = str((card or {}).get("id") or "").strip()
    if not cid:
        return
    records = build_card_solutions(card, now=now)
    by_card = index.setdefault("by_card", {})
    if records:
        by_card[cid] = records
    else:
        by_card.pop(cid, None)
    rebuilt = index_from_card_records(by_card, now=now)
    index["by_hash"] = rebuilt["by_hash"]
    index["by_template"] = rebuilt["by_template"]
    index["count"] = rebuilt["count"]


def index_from_card_records(
    by_card: dict[str, list[dict[str, Any]]],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    stamp = float(now if now is not None else time.time())
    by_hash: dict[str, dict[str, Any]] = {}
    by_template: dict[str, list[dict[str, Any]]] = {}
    for records in by_card.values():
        for raw in records:
            if not isinstance(raw, dict):
                continue
            digest = str(raw.get("canonical_hash") or "").strip()
            if not digest or digest in by_hash:
                continue
            record = dict(raw)
            record.setdefault(
                "answer_normalized", re.sub(r"\s+", "", str(record.get("answer") or "").lower())
            )
            record.setdefault("created_at", stamp)
            record.setdefault("updated_at", stamp)
            record.setdefault("verified_at", stamp)
            record.setdefault("hit_count", 0)
            record.setdefault("last_used_at", 0.0)
            record.setdefault("steps", [])
            record.setdefault("kp_ids", [])
            by_hash[digest] = record
            template_key = str(record.get("template_key") or "").strip()
            if template_key:
                by_template.setdefault(template_key, []).append(record)
    for rows in by_template.values():
        rows.sort(key=lambda r: (-float(r.get("hit_count") or 0), r.get("id") or ""))
    return {
        "by_hash": by_hash,
        "by_template": by_template,
        "by_card": by_card,
        "count": len(by_hash),
    }


def load_seed_solutions(paths: list[Path]) -> list[dict[str, Any]]:
    """Read extra verified solution rows from JSONL seed files (optional)."""
    rows: list[dict[str, Any]] = []
    for path in paths:
        try:
            text = Path(path).read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if (
                isinstance(item, dict)
                and str(item.get("status") or "").strip().lower() == "verified"
                and str(item.get("question_text") or "").strip()
                and str(item.get("answer") or "").strip()
                and str(item.get("solution_text") or "").strip()
            ):
                rows.append(item)
    return rows


def index_from_records(records: list[dict[str, Any]], *, now: float | None = None) -> dict[str, Any]:
    stamp = float(now if now is not None else time.time())
    by_hash: dict[str, dict[str, Any]] = {}
    by_template: dict[str, list[dict[str, Any]]] = {}
    by_card: dict[str, list[dict[str, Any]]] = {}
    for raw in records:
        if not isinstance(raw, dict):
            continue
        question = str(raw.get("question_text") or "").strip()
        answer = str(raw.get("answer") or "").strip()
        solution_text = str(raw.get("solution_text") or "").strip()
        if not question or not answer or not solution_text:
            continue
        try:
            digest = str(raw.get("canonical_hash") or "").strip() or canonical_digest(question)
            template_key = str(raw.get("template_key") or "").strip() or template_key_for(question)
        except Exception:  # noqa: BLE001
            continue
        if not digest or digest in by_hash:
            continue
        steps = raw.get("steps")
        if not isinstance(steps, list):
            steps = []
        kp_ids = raw.get("kp_ids")
        if not isinstance(kp_ids, list):
            kp_ids = []
        record = {
            "id": str(raw.get("id") or f"sol_{digest[:16]}"),
            "canonical_hash": digest,
            "question_text": question,
            "answer": answer,
            "answer_normalized": str(
                raw.get("answer_normalized") or re.sub(r"\s+", "", answer.lower())
            ),
            "solution_text": solution_text,
            "steps": [str(x) for x in steps if isinstance(x, str)][:20],
            "kp_ids": [str(x) for x in kp_ids if str(x).strip()][:20],
            "template_key": template_key,
            "subject": str(raw.get("subject") or ""),
            "grade_band": str(raw.get("grade_band") or ""),
            "verification_method": str(raw.get("verification_method") or ""),
            "verification_evidence": str(raw.get("verification_evidence") or ""),
            "verified_by": str(raw.get("verified_by") or ""),
            "status": "verified",
            "version": int(raw.get("version") or 1),
            "model": str(raw.get("model") or ""),
            "source": str(raw.get("source") or "platform"),
            "verified_at": float(raw.get("verified_at") or stamp),
            "created_at": float(raw.get("created_at") or stamp),
            "updated_at": float(raw.get("updated_at") or stamp),
            "hit_count": int(raw.get("hit_count") or 0),
            "last_used_at": float(raw.get("last_used_at") or 0.0),
        }
        by_hash[digest] = record
        if template_key:
            by_template.setdefault(template_key, []).append(record)
        for cid in record["kp_ids"]:
            by_card.setdefault(cid, []).append(record)
    for rows in by_template.values():
        rows.sort(key=lambda r: (-float(r.get("hit_count") or 0), r.get("id") or ""))
    return {
        "by_hash": by_hash,
        "by_template": by_template,
        "by_card": by_card,
        "count": len(by_hash),
    }


def lookup_solution(
    index: dict[str, Any],
    question_text: str,
    *,
    expected_hash: str = "",
) -> dict[str, Any]:
    question = str(question_text or "").strip()
    if not question:
        raise ValueError("question_text 必填")
    try:
        digest = canonical_digest(question)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"题目无法规范化：{exc}") from exc
    expected = str(expected_hash or "").strip()
    if expected and expected != digest:
        raise ValueError("canonical_hash 与题干不一致")
    record = (index.get("by_hash") or {}).get(digest)
    if record is None:
        return {"hit": False, "reason": "not_found", "canonical_hash": digest}
    record["hit_count"] = int(record.get("hit_count") or 0) + 1
    record["last_used_at"] = time.time()
    return {"hit": True, "match": "exact", "solution": record}


def lookup_template(
    index: dict[str, Any],
    question_text: str,
    *,
    expected_key: str = "",
    limit: int = 5,
) -> dict[str, Any]:
    question = str(question_text or "").strip()
    if not question:
        raise ValueError("question_text 必填")
    try:
        key = template_key_for(question)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"题目无法规范化：{exc}") from exc
    expected = str(expected_key or "").strip()
    if expected and expected != key:
        raise ValueError("template_key 与题干不一致")
    rows = list((index.get("by_template") or {}).get(key) or [])
    capped = max(1, min(int(limit or 5), 20))
    if not rows:
        return {
            "hit": False,
            "reason": "not_found",
            "template_key": key,
            "templates": [],
        }
    for row in rows[:capped]:
        row["hit_count"] = int(row.get("hit_count") or 0) + 1
        row["last_used_at"] = time.time()
    return {
        "hit": True,
        "match": "template",
        "template_key": key,
        "templates": rows[:capped],
    }


__all__ = [
    "build_card_solutions",
    "build_solution_index",
    "canonical_digest",
    "index_from_card_records",
    "index_from_records",
    "load_seed_solutions",
    "lookup_solution",
    "lookup_template",
    "template_key_for",
    "update_card_solutions",
]
