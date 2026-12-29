#!/usr/bin/env python3
"""Knowledge asset contract helpers for LinkTutor.

This is the local, backward-compatible counterpart of the os-taxonomy
authoring contract: card v3 fields, scoped alignment checks, deterministic
digests, and the manifest/checksum rules used by the knowledge pipeline.

Design rules:
- v1/v2 cards remain valid; v3 adds structured mastery/diagnostic fields.
- Stable IDs are issued once and then preserved; they are never derived from
  edited prose or re-ordered positions on every validation.
- Alignment records are checked against the canonical index while the split is
  being piloted, so the pilot cannot silently drift from the existing fields.
- No wall-clock timestamps enter semantic digests; generated artifacts are
  deterministically serialized.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Iterable

KNOWLEDGE_TYPES = {
    "conceptual",
    "procedural",
    "representational",
    "language",
    "meta",
}
ERROR_KINDS = {
    "misconception",
    "myth",
    "developmental",
    "interference",
    "performance",
}
REVIEW_STATUSES = {"seed", "reviewed", "revoked"}
CONFIDENCE_LEVELS = {"high", "medium", "low"}
VALID_PREREQ_STRENGTHS = {"hard", "soft", "unreviewed"}
ALIGNMENT_SCOPES = {"textbook_edition", "textbook_section"}

_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{2,80}$")
_SOURCE_ID_RE = re.compile(r"^(?:src|ev)_[A-Za-z0-9_-]{2,80}$")
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")


def stable_item_id(prefix: str, card_id: str, index: int) -> str:
    """Deterministic ID for a newly introduced structured child item."""
    safe_card = _SAFE_ID_RE.sub("-", str(card_id or "card")).strip("-") or "card"
    return f"{prefix}_{safe_card}_{index:02d}"


def canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def normalize_lf(data: bytes) -> bytes:
    """Hash text artifacts independently of Windows/Linux checkout line endings."""
    return data.replace(b"\r\n", b"\n")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(normalize_lf(path.read_bytes()))


def cards_corpus_stats(cards_dir: Path) -> dict[str, Any]:
    """Stable digest over every card file (relative path + file SHA-256)."""
    files = sorted(
        path for path in cards_dir.rglob("*.json")
        if path.is_file()
        and not any(part.startswith(".") for part in path.relative_to(cards_dir).parts)
    )
    total_bytes = 0
    rows: list[str] = []
    for path in files:
        raw = normalize_lf(path.read_bytes())
        total_bytes += len(raw)
        rel = path.relative_to(cards_dir).as_posix()
        rows.append(f"{rel}\0{sha256_bytes(raw)}\n")
    return {
        "files": len(files),
        "bytes": total_bytes,
        "sha256": sha256_bytes("".join(rows).encode("utf-8")),
    }


def _non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _validate_string_list(
    value: Any, field: str, errors: list[str], *, max_items: int = 8, max_len: int = 400
) -> None:
    if not isinstance(value, list) or not value:
        errors.append(f"{field} 需为非空数组")
        return
    if len(value) > max_items:
        errors.append(f"{field} 最多 {max_items} 条")
    for index, item in enumerate(value):
        if not _non_empty_str(item):
            errors.append(f"{field}[{index}] 需为非空字符串")
        elif len(item) > max_len:
            errors.append(f"{field}[{index}] 超过 {max_len} 字符")


def _validate_child_ids(
    items: Any, field: str, errors: list[str], *, require: bool = True
) -> None:
    if not isinstance(items, list):
        return
    seen: set[str] = set()
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        item_id = item.get("id")
        if not _non_empty_str(item_id):
            if require:
                errors.append(f"{field}[{index}].id 缺失")
            continue
        if not _ID_RE.match(str(item_id)):
            errors.append(f"{field}[{index}].id 格式非法: {item_id!r}")
        if item_id in seen:
            errors.append(f"{field}[{index}].id 重复: {item_id!r}")
        seen.add(item_id)


def validate_card_v3(
    card: dict[str, Any],
    *,
    known_ids: set[str] | None = None,
    prereq_ids: set[str] | None = None,
) -> list[str]:
    """Validate the optional v3 layer on a knowledge card.

    v1/v2 cards skip this check. v3 cards must keep the legacy fields (checked
    by build_knowledge_cards.validate_card) and add the structured fields.
    """
    if not isinstance(card, dict):
        return ["card 必须是对象"]
    if int(card.get("schema_version") or 1) < 3:
        return []

    errors: list[str] = []
    known = set(known_ids or ())
    prereqs = set(prereq_ids or ())
    if not prereqs:
        for pid in card.get("prerequisites") or []:
            if isinstance(pid, str):
                prereqs.add(pid)

    knowledge_type = card.get("knowledge_type")
    if knowledge_type not in KNOWLEDGE_TYPES:
        errors.append(
            f"knowledge_type 非法: {knowledge_type!r}（允许 {sorted(KNOWLEDGE_TYPES)}）"
        )

    mastery_evidence = card.get("mastery_evidence")
    _validate_string_list(mastery_evidence, "mastery_evidence", errors, max_items=5, max_len=300)

    aliases = card.get("aliases")
    if aliases is not None:
        _validate_string_list(aliases, "aliases", errors, max_items=20, max_len=60)

    diagnostic = card.get("diagnostic")
    if not isinstance(diagnostic, dict):
        errors.append("diagnostic 需为对象")
    else:
        prompt = diagnostic.get("prompt")
        if not _non_empty_str(prompt):
            errors.append("diagnostic.prompt 缺失")
        elif len(str(prompt)) > 1200:
            errors.append("diagnostic.prompt 超过 1200 字符")

        levels = diagnostic.get("response_levels")
        if not isinstance(levels, dict):
            errors.append("diagnostic.response_levels 需为对象")
        else:
            for key in ("gap", "partial", "full"):
                if not _non_empty_str(levels.get(key)):
                    errors.append(f"diagnostic.response_levels.{key} 缺失")
                elif len(str(levels.get(key))) > 800:
                    errors.append(f"diagnostic.response_levels.{key} 超过 800 字符")

        patterns = diagnostic.get("error_patterns")
        if not isinstance(patterns, list) or not patterns:
            errors.append("diagnostic.error_patterns 需为非空数组")
        else:
            if len(patterns) > 8:
                errors.append("diagnostic.error_patterns 最多 8 条")
            seen_pattern_ids: set[str] = set()
            for index, pattern in enumerate(patterns):
                where = f"diagnostic.error_patterns[{index}]"
                if not isinstance(pattern, dict):
                    errors.append(f"{where} 需为对象")
                    continue
                pid = pattern.get("id")
                if not _non_empty_str(pid):
                    errors.append(f"{where}.id 缺失")
                else:
                    if not _ID_RE.match(str(pid)):
                        errors.append(f"{where}.id 格式非法: {pid!r}")
                    if pid in seen_pattern_ids:
                        errors.append(f"{where}.id 重复: {pid!r}")
                    seen_pattern_ids.add(str(pid))
                for key in ("pattern", "revealed_by", "next_move"):
                    if not _non_empty_str(pattern.get(key)):
                        errors.append(f"{where}.{key} 缺失")
                if pattern.get("kind") not in ERROR_KINDS:
                    errors.append(
                        f"{where}.kind 非法: {pattern.get('kind')!r}"
                    )
                reteach = pattern.get("reteach_prerequisite_id")
                if reteach is not None:
                    if not _non_empty_str(reteach):
                        errors.append(f"{where}.reteach_prerequisite_id 需为 null 或 id")
                    elif known and str(reteach) not in known:
                        errors.append(f"{where}.reteach_prerequisite_id 不存在: {reteach}")
                    elif prereqs and str(reteach) not in prereqs:
                        errors.append(
                            f"{where}.reteach_prerequisite_id 不是本卡先修: {reteach}"
                        )

        probe_deeper = diagnostic.get("probe_deeper")
        if probe_deeper is not None:
            _validate_string_list(probe_deeper, "diagnostic.probe_deeper", errors, max_items=6, max_len=300)
        poe = diagnostic.get("poe_task")
        if poe is not None and not _non_empty_str(poe):
            errors.append("diagnostic.poe_task 需为 null 或非空字符串")

    # Stable IDs on authored sub-items, so edits do not break mistake/lesson links.
    _validate_child_ids(card.get("teaching_steps"), "teaching_steps", errors)
    _validate_child_ids(card.get("common_mistakes"), "common_mistakes", errors)
    _validate_child_ids(card.get("example_problems"), "example_problems", errors)

    prereq_edges = card.get("prerequisite_edges")
    if prereq_edges is not None:
        if not isinstance(prereq_edges, list):
            errors.append("prerequisite_edges 需为数组")
        else:
            edge_ids: list[str] = []
            for index, edge in enumerate(prereq_edges):
                where = f"prerequisite_edges[{index}]"
                if not isinstance(edge, dict):
                    errors.append(f"{where} 需为对象")
                    continue
                eid = edge.get("id")
                if not _non_empty_str(eid):
                    errors.append(f"{where}.id 缺失")
                else:
                    edge_ids.append(str(eid))
                    if known and str(eid) not in known:
                        errors.append(f"{where}.id 不存在: {eid}")
                if edge.get("strength") not in VALID_PREREQ_STRENGTHS:
                    errors.append(
                        f"{where}.strength 非法: {edge.get('strength')!r}"
                    )
                if not _non_empty_str(edge.get("reason")):
                    errors.append(f"{where}.reason 缺失")
            raw_prereqs = [str(p) for p in (card.get("prerequisites") or []) if isinstance(p, str)]
            if edge_ids and set(edge_ids) != set(raw_prereqs):
                errors.append(
                    "prerequisite_edges 与 prerequisites 的 id 集合不一致"
                )

    sources = card.get("sources")
    if sources is not None:
        if not isinstance(sources, list):
            errors.append("sources 需为数组")
        else:
            seen_sources: set[str] = set()
            for index, source in enumerate(sources):
                where = f"sources[{index}]"
                if not isinstance(source, dict):
                    errors.append(f"{where} 需为对象")
                    continue
                sid = source.get("id")
                if not _non_empty_str(sid) or not _SOURCE_ID_RE.match(str(sid)):
                    errors.append(f"{where}.id 非法: {sid!r}")
                elif sid in seen_sources:
                    errors.append(f"{where}.id 重复: {sid!r}")
                else:
                    seen_sources.add(str(sid))
                for key in ("claim", "source"):
                    if not _non_empty_str(source.get(key)):
                        errors.append(f"{where}.{key} 缺失")
                url = source.get("url")
                if url is not None:
                    if not _non_empty_str(url) or not re.match(r"^https?://", str(url)):
                        errors.append(f"{where}.url 需为 http(s) URL")

    review_meta = card.get("review_meta")
    if review_meta is not None:
        if not isinstance(review_meta, dict):
            errors.append("review_meta 需为对象")
        else:
            if review_meta.get("status") not in REVIEW_STATUSES:
                errors.append(f"review_meta.status 非法: {review_meta.get('status')!r}")
            if review_meta.get("confidence") not in CONFIDENCE_LEVELS:
                errors.append(
                    f"review_meta.confidence 非法: {review_meta.get('confidence')!r}"
                )

    return errors


def validate_alignments(
    document: Any,
    points_by_id: dict[str, dict[str, Any]],
) -> list[str]:
    """Validate the scoped alignment pilot against the canonical index."""
    errors: list[str] = []
    if not isinstance(document, dict):
        return ["alignments 文档需为对象"]
    if document.get("schemaVersion") != 1:
        errors.append("alignments.schemaVersion 必须为 1")
    if not _non_empty_str(document.get("version")):
        errors.append("alignments.version 缺失")
    rows = document.get("alignments")
    if not isinstance(rows, list):
        return errors + ["alignments.alignments 需为数组"]

    seen: set[tuple[Any, ...]] = set()
    for index, row in enumerate(rows):
        where = f"alignments[{index}]"
        if not isinstance(row, dict):
            errors.append(f"{where} 需为对象")
            continue
        point_id = row.get("pointId")
        if not _non_empty_str(point_id):
            errors.append(f"{where}.pointId 缺失")
            continue
        point = points_by_id.get(str(point_id))
        if point is None:
            errors.append(f"{where}.pointId 不存在: {point_id}")
            continue
        scope = row.get("scope")
        if scope not in ALIGNMENT_SCOPES:
            errors.append(f"{where}.scope 非法: {scope!r}")
        if scope == "textbook_section":
            for key in ("bookId", "bookLabel", "textbook", "subject", "stage", "grade", "chapter", "sectionId", "section"):
                if not _non_empty_str(row.get(key)):
                    errors.append(f"{where}.{key} 缺失")
            if row.get("subject") and row.get("subject") != point.get("subject"):
                errors.append(
                    f"{where}.subject 与 index 不一致: {row.get('subject')!r} != {point.get('subject')!r}"
                )
            section_id = str(row.get("sectionId") or "")
            book_id = str(row.get("bookId") or "")
            if book_id and section_id and not section_id.startswith(f"{book_id}:"):
                errors.append(f"{where}.sectionId 与 bookId 不匹配: {section_id!r}")
            pages = row.get("pages")
            if not (isinstance(pages, list) and len(pages) == 2 and all(isinstance(x, int) for x in pages)):
                errors.append(f"{where}.pages 需为两个整数")
            identity = (row.get("pointId"), scope, book_id, section_id)
            if identity in seen:
                errors.append(f"{where} 上下文重复: {identity!r}")
            seen.add(identity)
            continue
        for key in ("bookId", "bookLabel", "textbook", "grade", "chapter"):
            if not _non_empty_str(row.get(key)):
                errors.append(f"{where}.{key} 缺失")
        identity = (
            row.get("pointId"),
            scope,
            row.get("bookId"),
            row.get("grade"),
        )
        if identity in seen:
            errors.append(f"{where} 上下文重复: {identity!r}")
        seen.add(identity)
        # While the pilot is derived from the index, compatibility must be exact.
        for align_key, index_key in (
            ("subject", "subject"),
            ("bookId", "book_id"),
            ("bookLabel", "book_label"),
            ("textbook", "textbook"),
            ("grade", "grade"),
            ("chapter", "chapter"),
            ("section", "section"),
            ("stage", "stage"),
        ):
            expected = point.get(index_key)
            actual = row.get(align_key)
            if expected in (None, "") and actual in (None, ""):
                continue
            if str(expected or "") != str(actual or ""):
                errors.append(
                    f"{where}.{align_key} 与 index.{index_key} 不一致: {actual!r} != {expected!r}"
                )
    return errors


def validate_manifest(
    manifest: Any,
    root: Path,
    *,
    alignments_document: Any | None = None,
    cards_dir: Path | None = None,
) -> list[str]:
    """Fail closed when generated manifest metadata or file checksums are stale."""
    errors: list[str] = []
    if not isinstance(manifest, dict):
        return ["manifest 需为对象"]
    if manifest.get("schema_version") != 1:
        errors.append("manifest.schema_version 必须为 1")
    files = manifest.get("files")
    if not isinstance(files, dict):
        return errors + ["manifest.files 缺失"]
    for rel, meta in files.items():
        if not isinstance(meta, dict):
            errors.append(f"manifest.files[{rel!r}] 需为对象")
            continue
        target = root / str(rel)
        if not target.is_file():
            errors.append(f"manifest 文件不存在: {rel}")
            continue
        raw = normalize_lf(target.read_bytes())
        if meta.get("bytes") != len(raw):
            errors.append(f"manifest 字节数过期: {rel}")
        if meta.get("sha256") != sha256_bytes(raw):
            errors.append(f"manifest 校验和过期: {rel}")
    if cards_dir is not None and isinstance(manifest.get("cards"), dict):
        actual = cards_corpus_stats(cards_dir)
        declared = manifest["cards"]
        for key in ("files", "bytes", "sha256"):
            if declared.get(key) != actual.get(key):
                errors.append(f"manifest cards.{key} 过期")
    if alignments_document is not None:
        expected = (manifest.get("counts") or {}).get("alignments")
        if expected != len(alignments_document.get("alignments") or []):
            errors.append("manifest alignments 数量过期")
    return errors


def validate_prerequisite_edges(
    cards: Iterable[dict[str, Any]],
    edges: list[dict[str, Any]],
    known_ids: set[str],
) -> list[str]:
    """Check v3 reteach references against actual graph prerequisite edges."""
    errors: list[str] = []
    prereq_by_topic: dict[str, set[str]] = {}
    for edge in edges:
        if str(edge.get("type") or "prerequisites_for") != "prerequisites_for":
            continue
        source = str(edge.get("topicId") or edge.get("source") or "")
        target = str(edge.get("prerequisiteId") or edge.get("target") or "")
        if source and target:
            prereq_by_topic.setdefault(source, set()).add(target)
    for card in cards:
        if int(card.get("schema_version") or 1) < 3:
            continue
        diagnostic = card.get("diagnostic") or {}
        patterns = diagnostic.get("error_patterns") if isinstance(diagnostic, dict) else []
        if not isinstance(patterns, list):
            continue
        card_id = str(card.get("id") or "")
        allowed = prereq_by_topic.get(card_id, set())
        for index, pattern in enumerate(patterns):
            if not isinstance(pattern, dict):
                continue
            reteach = pattern.get("reteach_prerequisite_id")
            if reteach is None:
                continue
            if str(reteach) not in known_ids:
                errors.append(f"{card_id}: error_patterns[{index}] reteach 节点不存在")
            elif allowed and str(reteach) not in allowed:
                errors.append(
                    f"{card_id}: error_patterns[{index}] reteach 不是图中的先修边: {reteach}"
                )
    return errors
