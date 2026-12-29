#!/usr/bin/env python3
"""知识快照 v2：manifest + 文件级 sha256 + gzip 增量同步。

设计目标：
- 云端口径与旧版 /v1/knowledge-snapshot 全量接口兼容：snapshot_id 尽量复用
  v1 payload 的 snapshot_id；旧客户端继续走全量，新客户端按 manifest 增量下载；
- 文件集合覆盖：k12/index.json、cards/<subject>.json、kgraph/nodes.json、
  kgraph/edges.json、kgraph/aliases.json、taxonomy/topics.json、crosswalk.json、
  textbook/structure.json、textbook/mappings.json；
- 所有文件以确定性 JSON 字节存储（ensure_ascii=False, indent=2, 末尾换行），
  manifest 记录 sha256 / bytes / gzip_bytes；snapshot_id 由文件哈希稳定推导。
"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 2
#: 当前桌面端 0.3.19 已完整支持 v2 增量快照（sha256 校验/原子切换/回滚），
#: 不要把最低版本写成未来版本（否则客户端版本门禁会把当前发行版挡在门外）。
MIN_CLIENT_VERSION = "0.3.19"
_SUBJECT_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def canonical_bytes(data: Any) -> bytes:
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _gzip_bytes(data: bytes) -> bytes:
    return gzip.compress(data, compresslevel=6, mtime=0)


def _file_entry(path: str, data: bytes, *, include_gzip: bool = True) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "path": path,
        "sha256": sha256_bytes(data),
        "bytes": len(data),
    }
    if include_gzip:
        entry["gzip_bytes"] = len(_gzip_bytes(data))
    return entry


def _add_file(files: dict[str, bytes], path: str, data: Any) -> None:
    if isinstance(data, (bytes, bytearray)):
        files[path] = bytes(data)
    else:
        files[path] = canonical_bytes(data)


def _snapshot_id_for_files(entries: list[dict[str, Any]]) -> str:
    canonical = "\n".join(f"{e['path']}:{e['sha256']}" for e in entries)
    return "ks_" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def snapshot_payload_id(payload: dict[str, Any], *, knowledge_dir: Path | None = None) -> str:
    """Stable snapshot id: mix v1 payload hash with every optional v2 file hash.

    The v2 manifest reuses this id for backward compatibility with v1 clients,
    so all files packaged by build_snapshot_v2_from_payload must contribute to
    it; otherwise edits to extra_nodes/aliases/books keep the id stable and
    clients skip the sync (or read a stale v2 cache).
    """
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    extra = ""
    if knowledge_dir is not None:
        for label, rel in (
            ("textbook_structure", "textbook/structure.json"),
            ("textbook_mappings", "textbook/mappings.json"),
            ("textbook_evidence", "textbook/evidence_index.json"),
            ("textbook_books", "textbook/books.json"),
            ("kgraph_aliases", "kgraph/aliases.json"),
            ("kgraph_extra_nodes", "kgraph/extra_nodes.json"),
            ("kgraph_extra_edges", "kgraph/extra_edges.json"),
        ):
            path = Path(knowledge_dir) / rel
            if path.is_file():
                try:
                    extra += f"|{label}:" + sha256_bytes(path.read_bytes())
                except OSError:
                    pass
    return "ks_" + hashlib.sha256((canonical + extra).encode("utf-8")).hexdigest()[:16]


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _compute_crosswalk(knowledge_dir: Path) -> dict[str, Any]:
    groups: dict[str, list[str]] = {}
    k12_root = knowledge_dir / "k12"
    for idx_path in sorted(k12_root.glob("*/index.json")):
        data = _read_json(idx_path, {})
        for point in (data.get("points") if isinstance(data, dict) else None) or []:
            if not isinstance(point, dict):
                continue
            old_id = str(point.get("old_card") or "").strip()
            new_id = str(point.get("id") or "").strip()
            if not old_id or old_id in {"—", "-"} or not new_id:
                continue
            bucket = groups.setdefault(old_id, [])
            if new_id not in bucket:
                bucket.append(new_id)
    return {
        "version": 1,
        "groups": [
            {"old_id": old_id, "new_ids": new_ids}
            for old_id, new_ids in sorted(groups.items())
        ],
    }


def build_snapshot_v2_from_payload(
    payload: dict[str, Any],
    *,
    knowledge_dir: Path | None = None,
    min_client_version: str = MIN_CLIENT_VERSION,
    capabilities: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """从一个 v1 snapshot payload（cards/k12_index/kgraph/taxonomy/crosswalk）构建 v2。"""
    files: dict[str, bytes] = {}

    k12_index = payload.get("k12_index")
    if isinstance(k12_index, dict):
        _add_file(files, "k12/index.json", k12_index)

    cards = payload.get("cards")
    if isinstance(cards, list):
        by_subject: dict[str, list[dict[str, Any]]] = {}
        for card in cards:
            if not isinstance(card, dict):
                continue
            subject = str(card.get("subject") or "other").strip()
            if not _SUBJECT_RE.match(subject):
                subject = "other"
            by_subject.setdefault(subject, []).append(card)
        index_rows = []
        for subject in sorted(by_subject):
            rows = sorted(
                by_subject[subject], key=lambda c: str(c.get("id") or "")
            )
            _add_file(files, f"cards/{subject}.json", rows)
            index_rows.append({"subject": subject, "count": len(rows)})
        _add_file(files, "cards/index.json", {
            "subjects": index_rows,
            "total": sum(row["count"] for row in index_rows),
        })

    kgraph = payload.get("kgraph")
    if isinstance(kgraph, dict):
        if isinstance(kgraph.get("nodes"), list):
            _add_file(files, "kgraph/nodes.json", kgraph["nodes"])
        if isinstance(kgraph.get("edges"), list):
            _add_file(files, "kgraph/edges.json", kgraph["edges"])

    taxonomy = payload.get("taxonomy")
    if isinstance(taxonomy, dict):
        _add_file(files, "taxonomy/topics.json", taxonomy)

    crosswalk = payload.get("crosswalk")
    if not isinstance(crosswalk, dict):
        crosswalk = _compute_crosswalk(knowledge_dir) if knowledge_dir else {"version": 1, "groups": []}
    _add_file(files, "crosswalk.json", crosswalk)

    # 可选增量文件：来自 knowledge_dir（若提供）
    if knowledge_dir is not None:
        optional = (
            ("kgraph/aliases.json", knowledge_dir / "kgraph" / "aliases.json"),
            ("textbook/structure.json", knowledge_dir / "textbook" / "structure.json"),
            ("textbook/mappings.json", knowledge_dir / "textbook" / "mappings.json"),
            ("textbook/evidence_index.json", knowledge_dir / "textbook" / "evidence_index.json"),
            ("kgraph/extra_nodes.json", knowledge_dir / "kgraph" / "extra_nodes.json"),
            ("kgraph/extra_edges.json", knowledge_dir / "kgraph" / "extra_edges.json"),
            ("textbook/books.json", knowledge_dir / "textbook" / "books.json"),
        )
        for rel, path in optional:
            if path.is_file():
                try:
                    files[rel] = path.read_bytes()
                except OSError:
                    pass

    if "textbook/structure.json" in files:
        try:
            files["textbook/structure.json"] = canonical_bytes(
                json.loads(files["textbook/structure.json"].decode("utf-8"))
            )
        except (ValueError, UnicodeDecodeError):
            pass

    entries = [
        _file_entry(path, files[path])
        for path in sorted(files)
    ]
    manifest_files = {e["path"]: e for e in entries}
    del manifest_files

    snapshot_id = str(payload.get("snapshot_id") or "").strip()
    if not snapshot_id:
        snapshot_id = _snapshot_id_for_files(entries)

    caps = {
        "kgraph_v2": True,
        "textbook_evidence": (
            "textbook/structure.json" in files or "textbook/mappings.json" in files
        ),
        "textbook_crosswalk": "textbook/mappings.json" in files,
        "textbook_quotes": "textbook/evidence_index.json" in files,
        "mcp_ready": True,
        "curriculum_bench": False,
    }
    if capabilities:
        caps.update(capabilities)

    counts = payload.get("counts")
    if not isinstance(counts, dict):
        counts = {}
    counts = {
        **counts,
        "files": len(entries),
        "snapshot_bytes": sum(e["bytes"] for e in entries),
    }

    group_version = "grp_" + hashlib.sha256(
        "\n".join(f"{e['path']}:{e['sha256']}" for e in entries).encode("utf-8")
    ).hexdigest()[:12]
    manifest: dict[str, Any] = {
        "ok": True,
        "schema_version": SCHEMA_VERSION,
        "snapshot_id": snapshot_id,
        "created_at": str(payload.get("created_at") or _now_iso()),
        "min_client_version": min_client_version,
        "counts": counts,
        "capabilities": caps,
        "files": entries,
        "groups": {
            "base": {
                "version": group_version,
                "files": entries,
            }
        },
    }
    return manifest, files


def build_snapshot_v2_from_dir(
    knowledge_dir: Path,
    *,
    cards: list[dict[str, Any]] | None = None,
    min_client_version: str = MIN_CLIENT_VERSION,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """直接从本地 knowledge/ 目录构建 v2 快照（脚本/本地服务用）。"""
    if cards is None:
        cards = []
        cards_root = knowledge_dir / "cards"
        if cards_root.is_dir():
            for path in sorted(cards_root.glob("*/*.json")):
                data = _read_json(path, None)
                if isinstance(data, dict):
                    cards.append(data)
    k12_index = _read_json(knowledge_dir / "k12" / "index.json", {})
    nodes = _read_json(knowledge_dir / "kgraph" / "nodes.json", [])
    edges = _read_json(knowledge_dir / "kgraph" / "edges.json", [])
    taxonomy = _read_json(knowledge_dir / "taxonomy" / "topics.json", {"version": 1, "topics": []})
    if not isinstance(taxonomy, dict) or not isinstance(taxonomy.get("topics"), list):
        taxonomy = {"version": 1, "topics": []}
    payload = {
        "schema_version": 1,
        "cards": cards,
        "k12_index": k12_index if isinstance(k12_index, dict) else {"points": []},
        "kgraph": {"nodes": nodes if isinstance(nodes, list) else [], "edges": edges if isinstance(edges, list) else []},
        "taxonomy": taxonomy,
        "crosswalk": _compute_crosswalk(knowledge_dir),
    }
    return build_snapshot_v2_from_payload(
        payload,
        knowledge_dir=knowledge_dir,
        min_client_version=min_client_version,
    )


def file_bytes(files: dict[str, bytes], path: str, *, gzip_requested: bool = False) -> tuple[bytes, str, str]:
    """返回 (body, content_type, content_encoding)；不做路径穿越，只接受 manifest 内路径。"""
    if path not in files:
        raise KeyError(path)
    raw = files[path]
    if gzip_requested:
        return _gzip_bytes(raw), "application/json", "gzip"
    return raw, "application/json; charset=utf-8", "identity"
