#!/usr/bin/env python3
"""云端任务队列最小可靠实现（SQLite 本地/测试版；MySQL 语义等价）。

目标：替换 cloud_factory_worker.py 里「factory/state.json 整文件 + 单实例锁」
的队列模型，提供：
- 幂等入队（idempotency_key 唯一）
- 原子认领 + lease/心跳 + 租约过期回收（可多 worker 并发）
- 重试 / 指数退避 / 死信（dead）/ 取消 / 管理端查询
- 按 kind 独立队列 + 优先级 + 并发安全

SQLite 用 BEGIN IMMEDIATE + WAL；生产可平移到 MySQL/PostgreSQL，DDL 见
MYSQL_DDL。接口保持字典化，便于替换存储层。

用法：
  python scripts/cloud_job_queue.py --db data/cloud_jobs.sqlite3 stats
  python scripts/cloud_job_queue.py --db data/cloud_jobs.sqlite3 list --status queued
  python scripts/cloud_job_queue.py --db data/cloud_jobs.sqlite3 enqueue \
      --kind problem_lesson --target-type question --target-id hash123 \
      --idempotency-key problem:hash123:v1 --priority 2
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  target_type TEXT NOT NULL DEFAULT '',
  target_id TEXT NOT NULL DEFAULT '',
  target_version TEXT NOT NULL DEFAULT '',
  payload_json TEXT NOT NULL DEFAULT '{}',
  idempotency_key TEXT UNIQUE,
  priority INTEGER NOT NULL DEFAULT 5,
  status TEXT NOT NULL DEFAULT 'queued',
  attempts INTEGER NOT NULL DEFAULT 0,
  max_attempts INTEGER NOT NULL DEFAULT 3,
  lease_owner TEXT,
  lease_expires_at REAL,
  run_after REAL NOT NULL DEFAULT 0,
  error TEXT NOT NULL DEFAULT '',
  result_ref TEXT NOT NULL DEFAULT '',
  result_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_claim ON jobs(status, priority, created_at);
CREATE INDEX IF NOT EXISTS idx_jobs_lease ON jobs(status, lease_expires_at);
CREATE INDEX IF NOT EXISTS idx_jobs_kind ON jobs(kind, status);
"""

MYSQL_DDL = """
CREATE TABLE IF NOT EXISTS jobs (
  id VARCHAR(64) PRIMARY KEY,
  kind VARCHAR(64) NOT NULL,
  target_type VARCHAR(64) NOT NULL DEFAULT '',
  target_id VARCHAR(128) NOT NULL DEFAULT '',
  target_version VARCHAR(128) NOT NULL DEFAULT '',
  payload_json JSON NULL,
  idempotency_key VARCHAR(191) UNIQUE,
  priority INT NOT NULL DEFAULT 5,
  status VARCHAR(16) NOT NULL DEFAULT 'queued',
  attempts INT NOT NULL DEFAULT 0,
  max_attempts INT NOT NULL DEFAULT 3,
  lease_owner VARCHAR(128) NULL,
  lease_expires_at DOUBLE NULL,
  run_after DOUBLE NOT NULL DEFAULT 0,
  error TEXT NULL,
  result_ref VARCHAR(512) NOT NULL DEFAULT '',
  result_json JSON NULL,
  created_at DOUBLE NOT NULL,
  updated_at DOUBLE NOT NULL,
  INDEX idx_jobs_claim (status, priority, created_at),
  INDEX idx_jobs_lease (status, lease_expires_at),
  INDEX idx_jobs_kind (kind, status)
);
-- 认领（MySQL 8）：
-- START TRANSACTION;
-- SELECT id FROM jobs WHERE status='queued' AND run_after<=UNIX_TIMESTAMP()
--   ORDER BY priority ASC, created_at ASC LIMIT 1 FOR UPDATE SKIP LOCKED;
-- UPDATE jobs SET status='running', lease_owner=?, lease_expires_at=?,
--   attempts=attempts+1, updated_at=? WHERE id=?;
-- COMMIT;
"""

VALID_STATUS = {"queued", "running", "succeeded", "failed", "dead", "cancelled"}


def _now() -> float:
    return time.time()


def _json_loads(raw: Any, default: Any) -> Any:
    try:
        value = json.loads(str(raw or ""))
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    data["payload"] = _json_loads(data.pop("payload_json", "{}"), {})
    data["result"] = _json_loads(data.pop("result_json", "{}"), {})
    return data


class JobQueue:
    def __init__(self, db_path: str | Path, *, busy_timeout: float = 10.0):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # Per-thread connections keyed by thread ident. Dead request threads
        # are pruned on the next connection use and close() closes all, so
        # handles neither leak in ThreadingHTTPServer nor block temp cleanup.
        self._conns: dict[int, tuple[threading.Thread, sqlite3.Connection]] = {}
        self._conns_lock = threading.Lock()
        self.busy_timeout = busy_timeout
        self._ensure_schema()

    def _conn(self) -> sqlite3.Connection:
        cur = threading.current_thread()
        ident = cur.ident or 0
        with self._conns_lock:
            entry = self._conns.get(ident)
            if entry is not None and entry[0] is cur:
                return entry[1]
            if entry is not None:
                # Ident reuse after the previous thread exited.
                try:
                    entry[1].close()
                except Exception:
                    pass
                self._conns.pop(ident, None)
            for tid, (thread, old_conn) in list(self._conns.items()):
                if tid == ident:
                    continue
                if not thread.is_alive():
                    try:
                        old_conn.close()
                    except Exception:
                        pass
                    self._conns.pop(tid, None)
            conn = sqlite3.connect(
                str(self.db_path), timeout=self.busy_timeout, check_same_thread=False
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(f"PRAGMA busy_timeout={int(self.busy_timeout * 1000)}")
            self._conns[ident] = (cur, conn)
            return conn

    def checkpoint(self) -> None:
        """把 WAL 合并回主库（便于上传/备份 SQLite 文件）。"""
        try:
            conn = self._conn()
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception:  # noqa: BLE001
            pass

    def backup_to(self, dest: str | Path) -> Path:
        """Write a consistent SQLite snapshot using the online backup API."""
        dest_path = Path(dest)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest_path.with_name(dest_path.name + ".tmp")
        tmp.unlink(missing_ok=True)
        src = self._conn()
        dst = sqlite3.connect(str(tmp))
        try:
            src.backup(dst)
        finally:
            dst.close()
        os.replace(tmp, dest_path)
        return dest_path

    def close(self) -> None:
        with self._conns_lock:
            conns = [conn for _thread, conn in self._conns.values()]
            self._conns.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass

    def _ensure_schema(self) -> None:
        conn = self._conn()
        conn.executescript(SQLITE_SCHEMA)
        conn.commit()

    def enqueue(
        self,
        kind: str,
        *,
        target_type: str = "",
        target_id: str = "",
        target_version: str = "",
        payload: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        priority: int = 5,
        max_attempts: int = 3,
        run_after: float | None = None,
    ) -> tuple[dict[str, Any], bool]:
        kind = str(kind or "").strip()
        if not kind:
            raise ValueError("kind required")
        key = str(idempotency_key or "").strip() or None
        now = _now()
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if key:
                existing = conn.execute(
                    "SELECT * FROM jobs WHERE idempotency_key = ?", (key,)
                ).fetchone()
                if existing is not None:
                    conn.commit()
                    return _row_to_dict(existing) or {}, False
            job_id = "job_" + uuid.uuid4().hex[:16]
            conn.execute(
                """
                INSERT INTO jobs (
                  id, kind, target_type, target_id, target_version, payload_json,
                  idempotency_key, priority, status, attempts, max_attempts,
                  run_after, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', 0, ?, ?, ?, ?)
                """,
                (
                    job_id, kind, str(target_type or ""), str(target_id or ""),
                    str(target_version or ""),
                    json.dumps(payload or {}, ensure_ascii=False, sort_keys=True),
                    key, int(priority), max(1, int(max_attempts)),
                    float(run_after if run_after is not None else now), now, now,
                ),
            )
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            conn.commit()
            return _row_to_dict(row) or {}, True
        except Exception:
            conn.rollback()
            raise

    def reclaim_expired(self, *, now: float | None = None) -> dict[str, int]:
        """把租约过期的 running 任务回收为 queued 或 dead。"""
        now = _now() if now is None else float(now)
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT id, attempts, max_attempts FROM jobs "
                "WHERE status = 'running' AND lease_expires_at IS NOT NULL AND lease_expires_at < ?",
                (now,),
            ).fetchall()
            requeued = 0
            dead = 0
            for row in rows:
                if int(row["attempts"]) >= int(row["max_attempts"]):
                    conn.execute(
                        "UPDATE jobs SET status='dead', lease_owner=NULL, lease_expires_at=NULL, "
                        "error=CASE WHEN error='' THEN 'lease_expired' ELSE error END, updated_at=? "
                        "WHERE id=?",
                        (now, row["id"]),
                    )
                    dead += 1
                else:
                    conn.execute(
                        "UPDATE jobs SET status='queued', lease_owner=NULL, lease_expires_at=NULL, "
                        "updated_at=? WHERE id=?",
                        (now, row["id"]),
                    )
                    requeued += 1
            conn.commit()
            return {"requeued": requeued, "dead": dead}
        except Exception:
            conn.rollback()
            raise

    def claim(
        self,
        worker_id: str,
        *,
        kinds: list[str] | None = None,
        lease_seconds: float = 300.0,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """原子认领一个 queued 任务；无任务返回 None。"""
        now = _now() if now is None else float(now)
        worker_id = str(worker_id or "").strip() or "worker"
        self.reclaim_expired(now=now)
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            params: list[Any] = [now]
            where = "status = 'queued' AND run_after <= ?"
            if kinds:
                placeholders = ",".join("?" for _ in kinds)
                where += f" AND kind IN ({placeholders})"
                params.extend(kinds)
            row = conn.execute(
                f"SELECT * FROM jobs WHERE {where} ORDER BY priority ASC, created_at ASC LIMIT 1",
                params,
            ).fetchone()
            if row is None:
                conn.commit()
                return None
            lease_expires = now + max(0.05, float(lease_seconds))
            conn.execute(
                """
                UPDATE jobs SET status='running', lease_owner=?, lease_expires_at=?,
                  attempts=attempts+1, updated_at=?
                WHERE id=? AND status='queued'
                """,
                (worker_id, lease_expires, now, row["id"]),
            )
            claimed = conn.execute("SELECT * FROM jobs WHERE id = ?", (row["id"],)).fetchone()
            conn.commit()
            return _row_to_dict(claimed)
        except Exception:
            conn.rollback()
            raise

    def heartbeat(self, job_id: str, worker_id: str, *, extend_seconds: float = 300.0) -> bool:
        now = _now()
        conn = self._conn()
        with conn:
            cur = conn.execute(
                "UPDATE jobs SET lease_expires_at=?, updated_at=? "
                "WHERE id=? AND status='running' AND lease_owner=?",
                (now + max(0.05, float(extend_seconds)), now, job_id, worker_id),
            )
            return cur.rowcount > 0

    def complete(
        self,
        job_id: str,
        worker_id: str | None = None,
        *,
        result_ref: str = "",
        result: dict[str, Any] | None = None,
    ) -> bool:
        now = _now()
        conn = self._conn()
        with conn:
            if worker_id:
                cur = conn.execute(
                    "UPDATE jobs SET status='succeeded', lease_owner=NULL, lease_expires_at=NULL, "
                    "result_ref=?, result_json=?, error='', updated_at=? "
                    "WHERE id=? AND status='running' AND lease_owner=?",
                    (result_ref, json.dumps(result or {}, ensure_ascii=False), now, job_id, worker_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE jobs SET status='succeeded', lease_owner=NULL, lease_expires_at=NULL, "
                    "result_ref=?, result_json=?, error='', updated_at=? "
                    "WHERE id=? AND status IN ('queued','running')",
                    (result_ref, json.dumps(result or {}, ensure_ascii=False), now, job_id),
                )
            return cur.rowcount > 0

    def fail(
        self,
        job_id: str,
        worker_id: str | None,
        error: str,
        *,
        retryable: bool = True,
        base_backoff: float = 5.0,
        max_backoff: float = 3600.0,
    ) -> dict[str, Any] | None:
        now = _now()
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                conn.commit()
                return None
            # Only a currently running job owned by this worker may fail;
            # otherwise a late failure could resurrect a cancelled/succeeded row.
            if row["status"] != "running":
                conn.commit()
                return _row_to_dict(row)
            if not worker_id or row["lease_owner"] != worker_id:
                conn.commit()
                return _row_to_dict(row)
            attempts = int(row["attempts"])
            max_attempts = int(row["max_attempts"])
            if not retryable or attempts >= max_attempts:
                conn.execute(
                    "UPDATE jobs SET status='dead', lease_owner=NULL, lease_expires_at=NULL, "
                    "error=?, updated_at=? WHERE id=?",
                    (str(error or "")[:2000], now, job_id),
                )
            else:
                backoff = min(max_backoff, base_backoff * (2 ** max(0, attempts - 1)))
                conn.execute(
                    "UPDATE jobs SET status='queued', lease_owner=NULL, lease_expires_at=NULL, "
                    "error=?, run_after=?, updated_at=? WHERE id=?",
                    (str(error or "")[:2000], now + backoff, now, job_id),
                )
            updated = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            conn.commit()
            return _row_to_dict(updated)
        except Exception:
            conn.rollback()
            raise

    def cancel(self, job_id: str) -> bool:
        now = _now()
        conn = self._conn()
        with conn:
            cur = conn.execute(
                "UPDATE jobs SET status='cancelled', lease_owner=NULL, lease_expires_at=NULL, "
                "updated_at=? WHERE id=? AND status IN ('queued','running')",
                (now, job_id),
            )
            return cur.rowcount > 0

    def retry_dead(self, job_id: str, *, priority: int | None = None) -> bool:
        now = _now()
        conn = self._conn()
        with conn:
            cur = conn.execute(
                "UPDATE jobs SET status='queued', attempts=0, error='', run_after=?, "
                "lease_owner=NULL, lease_expires_at=NULL, updated_at=?, "
                "priority=COALESCE(?, priority) WHERE id=? AND status='dead'",
                (now, now, priority, job_id),
            )
            return cur.rowcount > 0

    def get(self, job_id: str) -> dict[str, Any] | None:
        row = self._conn().execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return _row_to_dict(row)

    def get_by_idempotency(self, key: str) -> dict[str, Any] | None:
        row = self._conn().execute(
            "SELECT * FROM jobs WHERE idempotency_key=?", (key,)
        ).fetchone()
        return _row_to_dict(row)

    def list_jobs(
        self,
        *,
        status: str = "",
        kind: str = "",
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self._conn().execute(
            f"SELECT * FROM jobs {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (*params, max(1, int(limit)), max(0, int(offset))),
        ).fetchall()
        return [row for row in (_row_to_dict(r) for r in rows) if row]

    def stats(self) -> dict[str, Any]:
        rows = self._conn().execute(
            "SELECT status, kind, COUNT(*) AS n FROM jobs GROUP BY status, kind"
        ).fetchall()
        by_status: dict[str, int] = {}
        by_kind: dict[str, int] = {}
        total = 0
        for row in rows:
            count = int(row["n"])
            total += count
            by_status[row["status"]] = by_status.get(row["status"], 0) + count
            by_kind[row["kind"]] = by_kind.get(row["kind"], 0) + count
        return {"total": total, "by_status": by_status, "by_kind": by_kind}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="云端任务队列（SQLite 本地/测试版）")
    parser.add_argument("--db", type=Path, default=Path("data/cloud_jobs.sqlite3"))
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("stats")
    p_list = sub.add_parser("list")
    p_list.add_argument("--status", default="")
    p_list.add_argument("--kind", default="")
    p_list.add_argument("--limit", type=int, default=50)
    p_list.add_argument("--json", action="store_true")

    p_enq = sub.add_parser("enqueue")
    p_enq.add_argument("--kind", required=True)
    p_enq.add_argument("--target-type", default="")
    p_enq.add_argument("--target-id", default="")
    p_enq.add_argument("--target-version", default="")
    p_enq.add_argument("--idempotency-key", default="")
    p_enq.add_argument("--priority", type=int, default=5)
    p_enq.add_argument("--payload-json", default="{}")
    p_enq.add_argument("--json", action="store_true")

    p_retry = sub.add_parser("retry-dead")
    p_retry.add_argument("job_id")

    args = parser.parse_args(argv)
    queue = JobQueue(args.db)

    if args.cmd == "stats":
        print(json.dumps(queue.stats(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "list":
        rows = queue.list_jobs(status=args.status, kind=args.kind, limit=args.limit)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            for row in rows:
                print(
                    f"{row['id']} [{row['status']}] {row['kind']} "
                    f"target={row.get('target_type')}:{row.get('target_id')} "
                    f"attempts={row['attempts']}/{row['max_attempts']} priority={row['priority']}"
                )
            if not rows:
                print("[jobs] no jobs")
        return 0
    if args.cmd == "enqueue":
        payload = json.loads(args.payload_json or "{}")
        job, created = queue.enqueue(
            args.kind,
            target_type=args.target_type,
            target_id=args.target_id,
            target_version=args.target_version,
            payload=payload if isinstance(payload, dict) else {},
            idempotency_key=args.idempotency_key or None,
            priority=args.priority,
        )
        print(json.dumps({"created": created, "job": job}, ensure_ascii=False, indent=2)
              if args.json else
              f"[jobs] {'created' if created else 'existing'} {job['id']} {job['kind']} {job['status']}")
        return 0
    if args.cmd == "retry-dead":
        ok = queue.retry_dead(args.job_id)
        print(f"[jobs] retry {args.job_id}: {'ok' if ok else 'not-dead-or-missing'}")
        return 0 if ok else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
