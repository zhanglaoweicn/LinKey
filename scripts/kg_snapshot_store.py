#!/usr/bin/env python3
"""知识快照发布/激活/回滚存储（本地/研究版，可作为云端对象存储目录的本地模型）。

目录结构：
  <store>/index.json                         # {active_snapshot_id, snapshots:[...]}
  <store>/snapshots/<snapshot_id>/manifest.json
  <store>/snapshots/<snapshot_id>/files/...  # 与 manifest files[].path 一致

语义：
- release：从当前 knowledge/ 构建 v2 快照并落盘，新快照成为 active（保留历史）；
- activate：切换 active 到指定快照（用于回滚/灰度）；
- rollback：切回上一个发布版本（按 release 顺序）；
- load_active：返回 (manifest, files bytes) 供服务端按 manifest 下发；
- 所有写文件均原子替换；失败不破坏现有 index。
"""

from __future__ import annotations

import io
import json
import shutil
import tarfile
import time
from pathlib import Path
from typing import Any

try:
    from knowledge_snapshot_v2 import (  # type: ignore
        build_snapshot_v2_from_dir,
    )
except Exception:  # pragma: no cover - imported as package path
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from knowledge_snapshot_v2 import build_snapshot_v2_from_dir  # type: ignore


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def index_path(store_dir: Path) -> Path:
    return store_dir / "index.json"


def snapshot_dir(store_dir: Path, snapshot_id: str) -> Path:
    safe = str(snapshot_id).strip()
    if not safe or "/" in safe or "\\" in safe or ".." in safe:
        raise ValueError(f"invalid snapshot_id: {snapshot_id!r}")
    return store_dir / "snapshots" / safe


def load_index(store_dir: Path) -> dict[str, Any]:
    data = read_json(index_path(store_dir), None)
    if not isinstance(data, dict):
        return {"schema_version": 1, "active_snapshot_id": "", "snapshots": []}
    if not isinstance(data.get("snapshots"), list):
        data["snapshots"] = []
    return data


def list_snapshots(store_dir: Path) -> dict[str, Any]:
    return load_index(store_dir)


def _set_active(index: dict[str, Any], snapshot_id: str) -> None:
    index["active_snapshot_id"] = snapshot_id
    index["updated_at"] = _now()
    for row in index.get("snapshots") or []:
        if isinstance(row, dict):
            row["active"] = str(row.get("snapshot_id") or "") == snapshot_id


def write_release(
    store_dir: Path,
    manifest: dict[str, Any],
    files: dict[str, bytes],
    *,
    note: str = "",
    activate: bool = True,
) -> dict[str, Any]:
    """把已构建好的 manifest/files 写入发布存储。"""
    snapshot_id = str(manifest.get("snapshot_id") or "").strip()
    if not snapshot_id:
        raise ValueError("manifest missing snapshot_id")
    target = snapshot_dir(store_dir, snapshot_id)
    tmp = target.with_name(f".{target.name}.tmp-{int(time.time() * 1000)}")
    if tmp.exists():
        shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        (tmp / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        files_dir = tmp / "files"
        for rel, data in files.items():
            rel_str = str(rel).replace("\\", "/")
            if not rel_str or rel_str.startswith("/") or ".." in rel_str.split("/"):
                continue
            dest = files_dir / rel_str
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        tmp.rename(target)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)

    index = load_index(store_dir)
    rows = [r for r in index.get("snapshots") or [] if isinstance(r, dict)]
    rows = [r for r in rows if str(r.get("snapshot_id") or "") != snapshot_id]
    rows.append({
        "snapshot_id": snapshot_id,
        "created_at": manifest.get("created_at") or _now(),
        "released_at": _now(),
        "path": f"snapshots/{snapshot_id}",
        "counts": manifest.get("counts") or {},
        "capabilities": manifest.get("capabilities") or {},
        "note": str(note or "")[:500],
        "active": False,
    })
    # keep newest last for easy previous selection
    rows.sort(key=lambda r: str(r.get("released_at") or ""))
    index["snapshots"] = rows
    if activate or not index.get("active_snapshot_id"):
        _set_active(index, snapshot_id)
    write_json(index_path(store_dir), index)
    return {
        "ok": True,
        "snapshot_id": snapshot_id,
        "active_snapshot_id": index.get("active_snapshot_id"),
        "snapshots": len(rows),
    }


def release_from_knowledge_dir(
    knowledge_dir: Path,
    store_dir: Path,
    *,
    note: str = "",
    activate: bool = True,
) -> dict[str, Any]:
    manifest, files = build_snapshot_v2_from_dir(knowledge_dir)
    return write_release(store_dir, manifest, files, note=note, activate=activate)


def activate_snapshot(store_dir: Path, snapshot_id: str) -> dict[str, Any]:
    target = snapshot_dir(store_dir, snapshot_id)
    if not (target / "manifest.json").is_file():
        raise KeyError(f"snapshot not found: {snapshot_id}")
    index = load_index(store_dir)
    if not any(
        str(r.get("snapshot_id") or "") == snapshot_id
        for r in index.get("snapshots") or [] if isinstance(r, dict)
    ):
        # Allow restoring a snapshot directory found on disk.
        manifest = read_json(target / "manifest.json", {}) or {}
        index.setdefault("snapshots", []).append({
            "snapshot_id": snapshot_id,
            "created_at": manifest.get("created_at") or _now(),
            "released_at": _now(),
            "path": f"snapshots/{snapshot_id}",
            "counts": manifest.get("counts") or {},
            "capabilities": manifest.get("capabilities") or {},
            "note": "",
            "active": False,
        })
    _set_active(index, snapshot_id)
    write_json(index_path(store_dir), index)
    return {"ok": True, "active_snapshot_id": snapshot_id}


def rollback_snapshot(store_dir: Path) -> dict[str, Any]:
    index = load_index(store_dir)
    rows = [r for r in index.get("snapshots") or [] if isinstance(r, dict)]
    active = str(index.get("active_snapshot_id") or "")
    if len(rows) < 2:
        raise ValueError("no previous snapshot to rollback")
    rows_sorted = sorted(rows, key=lambda r: str(r.get("released_at") or ""))
    ids = [str(r.get("snapshot_id") or "") for r in rows_sorted]
    if active in ids:
        pos = ids.index(active)
        previous = ids[pos - 1] if pos > 0 else ids[-1]
        if previous == active:
            raise ValueError("no previous snapshot to rollback")
    else:
        previous = ids[-1]
    result = activate_snapshot(store_dir, previous)
    result["rolled_back_from"] = active
    return result


def prune_snapshots(store_dir: Path, *, keep: int = 8, protect: tuple[str, ...] = ()) -> dict[str, Any]:
    """保留 active + 最近 keep 个快照，清理更旧目录，避免启动下载/落盘体积膨胀。"""
    index = load_index(store_dir)
    rows = [r for r in index.get("snapshots") or [] if isinstance(r, dict)]
    active = str(index.get("active_snapshot_id") or "").strip()
    keep_n = max(1, int(keep or 1))
    ordered = sorted(rows, key=lambda r: str(r.get("released_at") or r.get("created_at") or ""))
    keep_ids: set[str] = {x for x in protect if x}
    if active:
        keep_ids.add(active)
    for row in ordered[-keep_n:]:
        sid = str(row.get("snapshot_id") or "").strip()
        if sid:
            keep_ids.add(sid)
    kept: list[dict[str, Any]] = []
    removed: list[str] = []
    for row in ordered:
        sid = str(row.get("snapshot_id") or "").strip()
        if not sid:
            continue
        if sid in keep_ids:
            kept.append(row)
            continue
        target = snapshot_dir(store_dir, sid)
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        removed.append(sid)
    index["snapshots"] = kept
    if removed:
        write_json(index_path(store_dir), index)
    return {
        "ok": True,
        "kept": len(kept),
        "removed": removed,
        "active_snapshot_id": active,
    }


def export_tar(store_dir: Path) -> bytes:
    """把发布存储打包为 tar.gz（用于对象存储持久化/迁移）。"""
    if not store_dir.is_dir():
        raise FileNotFoundError(store_dir)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for path in sorted(store_dir.rglob("*")):
            rel = path.relative_to(store_dir).as_posix()
            if any(part.startswith(".") or part.endswith(".tmp") for part in rel.split("/")):
                continue
            if path.is_file():
                tf.add(path, arcname=rel, recursive=False)
    return buf.getvalue()


def import_tar(store_dir: Path, data: bytes) -> None:
    """安全解包 tar.gz 到发布存储；只接受 index.json / snapshots/ 下普通文件。"""
    if not data:
        raise ValueError("empty store archive")
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        members = []
        for member in tf.getmembers():
            name = member.name.replace("\\", "/").lstrip("./")
            if not name or name.startswith("/") or ".." in name.split("/"):
                continue
            if not (name == "index.json" or name.startswith("snapshots/")):
                continue
            if not member.isfile():
                continue
            members.append((member, name))
        store_dir.mkdir(parents=True, exist_ok=True)
        for member, name in members:
            src = tf.extractfile(member)
            if src is None:
                continue
            dest = store_dir / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".tmp")
            tmp.write_bytes(src.read())
            tmp.replace(dest)


def load_active(store_dir: Path) -> tuple[dict[str, Any], dict[str, bytes]] | None:
    index = load_index(store_dir)
    active = str(index.get("active_snapshot_id") or "").strip()
    if not active:
        return None
    target = snapshot_dir(store_dir, active)
    manifest = read_json(target / "manifest.json", None)
    if not isinstance(manifest, dict):
        return None
    files: dict[str, bytes] = {}
    for entry in manifest.get("files") or []:
        if not isinstance(entry, dict):
            continue
        rel = str(entry.get("path") or "").replace("\\", "/")
        if not rel or ".." in rel.split("/") or rel.startswith("/"):
            continue
        path = target / "files" / rel
        if path.is_file():
            files[rel] = path.read_bytes()
    return manifest, files
