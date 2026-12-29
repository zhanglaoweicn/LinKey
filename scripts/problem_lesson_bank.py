#!/usr/bin/env python3
"""Shared validation/review helpers for the user-contributed problem lesson bank.

Used by both the local FastAPI service (``serve_cloud_lessons.py``) and the
CloudBase worker HTTP server (``cloud_factory_worker.py``). Pure functions only:
no storage/network dependencies, so both backends can reuse identical rules.

Security note: user clients upload generated HTML that the player later loads.
We never trust client-side hashes or metadata blindly:
* lesson_html is size/format checked and may not pull external scripts;
* question_hash is recomputed from the canonicalized question;
* the student client still re-validates the exact question + figure hash before
  playing a cloud match.

Single source of truth: this module is THE server-side authority. The vendored
client SDK (``vendor/DeepTutor/deeptutor/services/problem_lesson_bank.py``)
must stay rule-compatible with it; shared rules are locked by
``scripts/test_problem_lesson_bank_consistency.py``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
VENDOR = ROOT / "vendor" / "DeepTutor"

MAX_LESSON_HTML_BYTES = 12 * 1024 * 1024
MIN_LESSON_HTML_BYTES = 64
MIN_QUESTION_CHARS = 4
#: Review actions accepted by the admin endpoints.
REVIEW_ACTIONS = {"approve", "reject", "revoke"}
#: Catalog states for problem lessons.
REVIEW_PENDING = "pending"
REVIEW_APPROVED = "approved"
REVIEW_REJECTED = "rejected"
REVIEW_REVOKED = "revoked"


class ProblemLessonError(ValueError):
    """Typed validation/auth error; ``status`` maps to the HTTP response code."""

    def __init__(self, message: str, *, status: int = 400, code: str = "invalid") -> None:
        super().__init__(message)
        self.status = int(status)
        self.code = str(code or "invalid")


def _load_question_text_module() -> Any:
    vendor = str(VENDOR)
    if vendor not in sys.path:
        sys.path.insert(0, vendor)
    from deeptutor.services import question_text as qt

    return qt


def extract_question_text(question: Any) -> str:
    text = str(question or "")
    try:
        return str(_load_question_text_module().extract_question_text(text) or "")
    except Exception:
        marker = text.rfind("题目：")
        return text[marker + len("题目："):].strip() if marker >= 0 else text.strip()


MAX_QUESTION_CHARS = 3000


def canonical_question_hash(question: Any) -> str:
    text = extract_question_text(question)[:MAX_QUESTION_CHARS]
    if not text.strip():
        return ""
    try:
        return str(_load_question_text_module().canonical_question_hash(text) or "")
    except Exception:
        normalized = re.sub(r"\s+", "", text.strip().lower())
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:32]


def question_template_key(question: Any) -> str:
    text = extract_question_text(question)[:MAX_QUESTION_CHARS]
    if not text.strip():
        return ""
    try:
        return str(_load_question_text_module().question_template_key(text) or "")
    except Exception:
        normalized = re.sub(r"\s+", "", text.strip().lower())
        return re.sub(r"\d+(?:\.\d+)?", "#", normalized)


def _bound_str(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _bounded_str_list(value: Any, *, max_items: int, limit: int) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value[:max_items]:
        text = _bound_str(item, limit)
        if text:
            out.append(text)
    return out


def _clean_int(value: Any, default: int = 0, *, minimum: int = 0) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, number)


def sanitize_meta(meta: Any) -> dict[str, Any]:
    """Keep only known lesson metadata fields with bounded sizes."""
    if not isinstance(meta, dict):
        return {}
    out: dict[str, Any] = {}
    for key, limit in (
        ("title", 160),
        ("question", 3000),
        ("subject", 40),
        ("grade", 80),
        ("chapter", 120),
        ("language", 16),
        ("summary", 600),
        ("question_type", 60),
        ("teaching_strategy", 120),
        ("image_mode", 60),
        ("textbook_edition", 80),
        ("level", 40),
        ("primary_kp", 80),
        ("variant_of", 120),
        ("plan_version", 200),
        ("card_id", 80),
        ("card_version", 120),
        ("lesson_mode", 60),
        ("kb_fingerprint", 200),
        ("question_hash", 64),
        ("figure_hash", 64),
        ("template_key", 400),
        ("content_type", 40),
        ("source", 80),
        ("ai_disclaimer", 120),
    ):
        if key in meta and meta.get(key) is not None:
            text = _bound_str(meta.get(key), limit)
            if text:
                out[key] = text
    for key in ("duration_s", "lesson_version", "scene_count"):
        if key in meta and meta.get(key) is not None:
            out[key] = _clean_int(meta.get(key), 0)
    if isinstance(meta.get("purposes"), list):
        out["purposes"] = _bounded_str_list(
            meta.get("purposes"), max_items=6, limit=40
        )
    if isinstance(meta.get("kp_ids"), list):
        out["kp_ids"] = _bounded_str_list(
            meta.get("kp_ids"), max_items=8, limit=80
        )
    if isinstance(meta.get("model_limits"), list):
        out["model_limits"] = _bounded_str_list(
            meta.get("model_limits"), max_items=3, limit=120
        )
    # chapters drive the player chapter list; keep small and typed.
    chapters = meta.get("chapters")
    if isinstance(chapters, list):
        clean_chapters: list[dict[str, Any]] = []
        for index, item in enumerate(chapters[:16], 1):
            if not isinstance(item, dict):
                continue
            title = _bound_str(item.get("title") or item.get("heading"), 32)
            clean_chapters.append({
                "index": _clean_int(item.get("index"), index, minimum=1),
                "title": title or f"第 {index} 幕",
                "start_s": _clean_int(item.get("start_s"), 0),
                "frame": _clean_int(item.get("frame"), 0),
            })
        if clean_chapters:
            out["chapters"] = clean_chapters
    citations = meta.get("citations")
    if isinstance(citations, list):
        clean_citations: list[dict[str, str]] = []
        for item in citations[:8]:
            if not isinstance(item, dict):
                continue
            clean_citations.append({
                "source_id": _bound_str(item.get("source_id"), 16),
                "kb_name": _bound_str(item.get("kb_name"), 120),
                "title": _bound_str(item.get("title"), 160),
                "locator": _bound_str(item.get("locator"), 200),
                "snippet": _bound_str(item.get("snippet"), 300),
            })
        if clean_citations:
            out["citations"] = clean_citations
    return out


_EXTERNAL_SCRIPT_RE = re.compile(
    r"<script\b[^>]*\bsrc\s*=\s*[\"']\s*(?:https?:)?//", re.IGNORECASE
)
_EXTERNAL_IMPORT_RE = re.compile(r"\bimport\s*\(\s*[\"']\s*(?:https?:)?//", re.IGNORECASE)


def validate_lesson_html(html: str) -> None:
    if not isinstance(html, str):
        raise ProblemLessonError("lesson_html 必须是文本")
    body = html.encode("utf-8")
    if len(body) < MIN_LESSON_HTML_BYTES:
        raise ProblemLessonError("lesson_html 过小，不是有效课件")
    if len(body) > MAX_LESSON_HTML_BYTES:
        raise ProblemLessonError("lesson_html 超过大小限制", status=413, code="too-large")
    low = html[:4096].lower()
    if "<html" not in low and "<!doctype" not in low:
        raise ProblemLessonError("lesson_html 不是 HTML 页面")
    if not re.search(r"""id\s*=\s*["']player["']""", html):
        raise ProblemLessonError("lesson_html 缺少播放器挂载点")
    if _EXTERNAL_SCRIPT_RE.search(html) or _EXTERNAL_IMPORT_RE.search(html):
        raise ProblemLessonError("lesson_html 不允许加载外部脚本")


def parse_problem_contribution(payload: Any) -> dict[str, Any]:
    """Validate an uploaded problem lesson payload and derive canonical fields."""
    if not isinstance(payload, dict):
        raise ProblemLessonError("请求体必须是 JSON 对象")
    meta = sanitize_meta(payload.get("meta"))
    if not meta:
        raise ProblemLessonError("meta 必填")
    raw_html_b64 = payload.get("lesson_html")
    if not isinstance(raw_html_b64, str) or not raw_html_b64.strip():
        raise ProblemLessonError("lesson_html(base64) 必填")
    b64_text = "".join(raw_html_b64.split())
    if len(b64_text) > (MAX_LESSON_HTML_BYTES // 3 + 16) * 4:
        raise ProblemLessonError("lesson_html 超过大小限制", status=413, code="too-large")
    try:
        html_bytes = base64.b64decode(b64_text, validate=True)
    except Exception as exc:  # noqa: BLE001
        raise ProblemLessonError(f"lesson_html base64 非法: {exc}")
    try:
        html = html_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProblemLessonError(f"lesson_html 不是合法 UTF-8: {exc}")
    validate_lesson_html(html)

    question = str(meta.get("question") or payload.get("question_text") or "").strip()
    if len(question) < MIN_QUESTION_CHARS:
        raise ProblemLessonError("question 不能为空或过短")
    question = question[:3000]
    digest = canonical_question_hash(question)
    if not digest:
        raise ProblemLessonError("题目无法规范化")
    supplied_hash = str(
        payload.get("question_hash") or meta.get("question_hash") or ""
    ).strip()
    if supplied_hash and supplied_hash != digest:
        raise ProblemLessonError(
            "question_hash 与题干不一致", status=409, code="hash-mismatch"
        )
    figure_hash = str(
        payload.get("figure_hash") or meta.get("figure_hash") or ""
    ).strip()[:64]
    if figure_hash and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", figure_hash):
        raise ProblemLessonError("figure_hash 格式非法")
    tpl_key = question_template_key(question)[:400]

    meta["question"] = question
    meta["content_type"] = "problem"
    meta["question_hash"] = digest
    meta["template_key"] = tpl_key
    if figure_hash:
        meta["figure_hash"] = figure_hash
    else:
        meta.pop("figure_hash", None)
    title = str(meta.get("title") or "题目讲解").strip()[:160] or "题目讲解"
    meta["title"] = title
    meta_json = json.dumps(meta, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    meta_bytes = meta_json.encode("utf-8")
    lesson_key = "sha256:" + hashlib.sha256(
        html_bytes + b"\0" + meta_bytes
    ).hexdigest()[:12]
    lesson_id = f"problem:{digest}"
    return {
        "lesson_id": lesson_id,
        "lesson_key": lesson_key,
        "meta": meta,
        "meta_bytes": meta_bytes,
        "html": html,
        "html_bytes": html_bytes,
        "html_sha256": hashlib.sha256(html_bytes).hexdigest(),
        "meta_sha256": hashlib.sha256(meta_bytes).hexdigest(),
        "question": question,
        "question_hash": digest,
        "figure_hash": figure_hash,
        "template_key": tpl_key,
        "title": title,
        "subject": str(meta.get("subject") or ""),
        "grade": str(meta.get("grade") or ""),
        "chapter": str(meta.get("chapter") or ""),
        "duration_s": _clean_int(meta.get("duration_s"), 0),
        "scene_count": _clean_int(meta.get("scene_count"), 0),
        "lesson_version": _clean_int(meta.get("lesson_version"), 1, minimum=1),
        "kp_ids": list(meta.get("kp_ids") or []),
        "primary_kp": str(meta.get("primary_kp") or ""),
        "card_id": str(meta.get("card_id") or ""),
        "level": str(meta.get("level") or ""),
        "purposes": list(meta.get("purposes") or []),
        "variant_of": str(meta.get("variant_of") or ""),
    }


def storage_key_dir(lesson_key: str) -> str:
    raw = str(lesson_key or "").replace("sha256:", "").replace(":", "_")
    clean = re.sub(r"[^A-Za-z0-9_-]", "", raw)
    return (clean or "lesson")[:16]


def build_manifest(parsed: dict[str, Any], *, version: int, prefix: str,
                   assets: list[dict[str, Any]]) -> dict[str, Any]:
    meta = parsed["meta"]
    manifest = {
        "format": "remotion-html-selfcontained",
        "format_version": 1,
        "lesson_id": parsed["lesson_id"],
        "version": int(version),
        "lesson_key": parsed["lesson_key"],
        "title": parsed["title"],
        "subject": parsed["subject"],
        "grade": parsed["grade"],
        "chapter": parsed["chapter"],
        "kp_ids": parsed["kp_ids"],
        "primary_kp": parsed["primary_kp"],
        "card_id": parsed["card_id"],
        "content_type": "problem",
        "level": parsed["level"],
        "purposes": parsed["purposes"],
        "variant_of": parsed["variant_of"] or None,
        "lesson_version": parsed["lesson_version"],
        "scene_count": parsed["scene_count"],
        "duration_s": parsed["duration_s"],
        "question_hash": parsed["question_hash"],
        "figure_hash": parsed["figure_hash"],
        "template_key": parsed["template_key"],
        "question": parsed["question"][:3000],
        "summary": str(meta.get("summary") or ""),
        "chapters": list(meta.get("chapters") or []),
        "entry": "lesson.html",
        "player": "remotion",
        "engine_required": False,
        "assets": [
            {
                "path": item.get("path"),
                "sha256": item.get("sha256"),
                "bytes": item.get("bytes"),
                "mime": item.get("mime"),
            }
            for item in assets
        ],
        "size_bytes": sum(int(item.get("bytes") or 0) for item in assets),
        "ai_disclaimer": "AI 生成，仅供学习参考",
        "source": {
            "pipeline": "video_lesson",
            "contributed_by": "user_upload",
        },
    }
    return manifest


def review_gate(entry: dict[str, Any]) -> tuple[bool, str]:
    """Deterministic pre-publish gate for an uploaded problem lesson."""
    if not isinstance(entry, dict):
        return False, "invalid-entry"
    if str(entry.get("content_type") or "") != "problem":
        return False, "not-problem"
    question = str(entry.get("question") or "").strip()
    if len(question) < MIN_QUESTION_CHARS:
        return False, "missing-question"
    digest = canonical_question_hash(question)
    if not digest or str(entry.get("question_hash") or "") != digest:
        return False, "question-hash-mismatch"
    if str(entry.get("lesson_id") or "") != f"problem:{digest}":
        return False, "lesson-id-mismatch"
    if not str(entry.get("title") or "").strip():
        return False, "missing-title"
    if int(entry.get("duration_s") or 0) <= 0:
        return False, "missing-duration"
    if int(entry.get("scene_count") or 0) <= 0:
        return False, "missing-scenes"
    assets = entry.get("assets")
    if not isinstance(assets, list) or not assets:
        return False, "missing-assets"
    paths = {str(a.get("path") or "") for a in assets if isinstance(a, dict)}
    if "lesson.html" not in paths or "meta.json" not in paths:
        return False, "missing-core-assets"
    return True, "ok"


def now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def review_update(entry: dict[str, Any], action: str, *, note: str = "",
                  method: str = "manual") -> dict[str, Any]:
    action = str(action or "").strip().lower()
    if action not in REVIEW_ACTIONS:
        raise ProblemLessonError("action 必须是 approve/reject/revoke")
    now = now_text()
    entry["review_note"] = str(note or "")[:500]
    entry["reviewed_at"] = now
    entry["reviewed_by"] = str(method or "manual")[:80]
    entry["updated_at"] = now
    if action == "approve":
        entry["review_status"] = REVIEW_APPROVED
        entry["status"] = "published"
        entry["published"] = True
        entry["published_at"] = now
    elif action == "reject":
        entry["review_status"] = REVIEW_REJECTED
        entry["status"] = "rejected"
        entry["published"] = False
    else:  # revoke
        entry["review_status"] = REVIEW_REVOKED
        entry["status"] = "revoked"
        entry["published"] = False
    return entry


def public_problem_payload(entry: dict[str, Any], *, player_path: str) -> dict[str, Any]:
    """Response shape for /v1/problem-lessons/resolve (no storage signature)."""
    lesson = {
        key: entry.get(key)
        for key in (
            "lesson_id",
            "version",
            "lesson_key",
            "title",
            "subject",
            "grade",
            "chapter",
            "kp_ids",
            "card_id",
            "content_type",
            "level",
            "purposes",
            "primary_kp",
            "variant_of",
            "lesson_version",
            "scene_count",
            "duration_s",
            "question_hash",
            "figure_hash",
            "template_key",
            "question",
            "status",
            "published",
            "source",
            "review_status",
        )
        if entry.get(key) is not None
    }
    meta = {
        "duration_s": int(entry.get("duration_s") or 0),
        "content_type": "problem",
        "level": str(entry.get("level") or ""),
        "purposes": list(entry.get("purposes") or []),
        "kp_ids": list(entry.get("kp_ids") or []),
        "primary_kp": str(entry.get("primary_kp") or ""),
        "variant_of": str(entry.get("variant_of") or ""),
        "lesson_version": int(entry.get("lesson_version") or 1),
        "scene_count": int(entry.get("scene_count") or 0),
        "question": str(entry.get("question") or ""),
        "question_hash": str(entry.get("question_hash") or ""),
        "figure_hash": str(entry.get("figure_hash") or ""),
        "title": str(entry.get("title") or ""),
        "subject": str(entry.get("subject") or ""),
        "grade": str(entry.get("grade") or ""),
        "chapters": list(entry.get("chapters") or []),
        "summary": str(entry.get("summary") or ""),
    }
    return {
        "lesson_id": entry.get("lesson_id"),
        "version": entry.get("version"),
        "lesson_key": entry.get("lesson_key"),
        "title": entry.get("title"),
        "subject": entry.get("subject"),
        "duration_s": int(entry.get("duration_s") or 0),
        "content_type": "problem",
        "question_hash": entry.get("question_hash"),
        "figure_hash": entry.get("figure_hash") or "",
        "player_path": player_path,
        "lesson": lesson,
        "meta": meta,
    }
