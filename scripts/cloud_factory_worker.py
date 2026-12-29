#!/usr/bin/env python3
"""CloudBase 云端微课工厂工人（7×24 队列执行器）。

在 CloudBase 云托管容器里运行：
  1. 启动时用 CloudBase API Key 登录 tcb CLI；
  2. 把 DeepTutor 模型配置写成 CloudBase 内置模型 `hy4-flash`（OpenAI 兼容网关）；
  3. 从 CloudBase 存储的 factory/state.json 恢复任务状态，从 knowledge/k12 与
     knowledge/cards 推导待生成知识点（卡片版本变化会自动重建）；
  4. 直接调用 VideoLessonCapability 生成微课（不拉起 FastAPI/WS 服务）；
  5. 外置 scene.js、打包 bundle、上传 CloudBase 私有桶；
  6. 合并更新 factory/catalog.json 与 factory/state.json，清理本地临时产物。

环境变量：
  TCB_ENV_ID / TCB_API_KEY        CloudBase 环境 ID 与 API Key（必需）
  CLOUDBASE_MODEL                默认 hy4-flash
  CLOUDBASE_GATEWAY_URL          默认 https://<env>.api.tcloudbasegateway.com
  CLOUDBASE_BASE_URL             默认 https://<env>.storage.tcloudbase.com
  CLOUDBASE_BUCKET               默认 linktutor-lessons
  CLOUDFACTORY_PREFIX            默认 factory
  CLOUDFACTORY_PUBLISH           1 时新课件自动发布（默认 1=自动发布；设 0 可关闭）
  CLOUDFACTORY_AUTO_REVIEW       1 时后台自动用 AI 审核全部知识卡（默认 1）
  CLOUDFACTORY_AUTO_GENERATE_ALL 1 时全量自动生成知识卡/微课（忽略导入点位的 auto_generate=false；默认 1）
  CLOUDFACTORY_CARD_JOB_WORKERS  知识卡生成并发 worker 数（默认 2）
  CLOUDFACTORY_CARD_MAX_ATTEMPTS 单张知识卡自动生成/复核重试次数（默认 3）
  CLOUDFACTORY_CARD_QUEUE_BATCH  每轮自动补投递的缺卡/驳回卡数量（默认 5000=一次全量入队，批量写一次 admin.json）
  CLOUDFACTORY_REVIEW_CONCURRENCY AI 审核并发数（默认 2）
  CLOUDFACTORY_MAX_PER_DAY       每天最多完成几节，0=不限（默认 0）
  CLOUDFACTORY_MAX_ATTEMPTS      单节最大失败次数（默认 3）
  CLOUDFACTORY_USE_DB_QUEUE      1 时使用 DB 任务队列（JobQueue）认领任务；0=旧 state 循环（默认 1）
  CLOUDFACTORY_STRICT_AUTH       1 时后台/写接口严格鉴权，外部只读内容接口按配置（默认 1）
  CLOUDFACTORY_ALLOW_UPLOAD_TOKEN 1 时允许非管理员用上传令牌提交题目课件（默认 0=仅管理员可写；
                                  /v1/jobs 与后台接口仍只认管理员令牌）
  CLOUDFACTORY_CONTENT_API_TOKEN 可选：设置后所有 /v1/* 与 MCP 读取需要 Bearer/X-API-Key
  CLOUDFACTORY_MCP_ENABLED       1 时开放只读 MCP JSON-RPC 接口 /mcp（默认 1）
  TEXTBOOK_LESSON_GATE_ENABLED   1 时微课生成后执行教材紧扣度审核（默认 1）
  TEXTBOOK_LESSON_GATE_STRICT    1 时教材贴合度低/AI 审核失败阻断自动发布（默认 1）
  TEXTBOOK_QUOTE_MIN_COVERAGE    教材原文核心词最低覆盖率阈值（默认 0.06）
  TEXTBOOK_LESSON_REQUIRE_EVIDENCE 1 时无教材证据的知识点也阻断自动发布（默认 0=标记 no_evidence 但允许）
  CLOUD_JOB_DB                   任务队列 SQLite/本地路径（默认 <home>/jobs.sqlite3）
  CLOUDFACTORY_IDLE_SLEEP        空闲轮询秒数（默认 60）
  CLOUDFACTORY_IDS               可选：逗号分隔，只处理这些知识点（冒烟测试）
  CLOUDFACTORY_TIMEOUT           单节生成上限秒数（默认 900）
  DEEPTUTOR_HOME                 默认 <root>/cloud-home

本地/测试用法：
  python scripts/cloud_factory_worker.py --dry-run
  python scripts/cloud_factory_worker.py --once --ids physics-068 --skip-upload
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import difflib
import hashlib
import hmac
import html
import gzip
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(
    os.environ.get("CLOUD_FACTORY_ROOT") or Path(__file__).resolve().parent.parent
).resolve()
VENDOR = ROOT / "vendor" / "DeepTutor"
SCRIPTS = ROOT / "scripts"
KNOWLEDGE = ROOT / "knowledge"
CARDS = KNOWLEDGE / "cards"
LESSONS = KNOWLEDGE / "lessons"
K12_INDEX = KNOWLEDGE / "k12" / "index.json"
MATH_G7_INDEX = KNOWLEDGE / "k12" / "math_g7" / "index.json"
PREREQ_LOOKUP = KNOWLEDGE / "kgraph" / "prereq-lookup.json"
MANIFEST = LESSONS / "manifest.json"
REMOTION_RUNTIME = (
    VENDOR / "deeptutor" / "agents" / "video_lesson" / "remotion"
)
ENGINE_PATH = LESSONS / "player" / "engine.js"
OUT = ROOT / "out"

for _p in (VENDOR, SCRIPTS):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from cloud_job_queue import JobQueue  # noqa: E402
from cloudbase_storage import CloudBaseDirectStorage  # noqa: E402
from cloud_textbook_pipeline import CloudTextbookPipeline  # noqa: E402
import kg_review_ops  # noqa: E402
import kg_snapshot_store  # noqa: E402
import prereq_lookup as _prereq_lookup  # noqa: E402 — 先修回溯链（scripts/prereq_lookup.py）
from knowledge_snapshot_v2 import (  # noqa: E402
    build_snapshot_v2_from_payload,
    file_bytes as snapshot_v2_file_bytes,
    snapshot_payload_id,
)
from problem_lesson_bank import (  # noqa: E402
    ProblemLessonError,
    build_manifest,
    canonical_question_hash,
    extract_question_text,
    now_text,
    parse_problem_contribution,
    public_problem_payload,
    review_gate,
    review_update,
    storage_key_dir,
)

CLOUD_SHELL_PAGE = """<!doctype html>
<html lang="{lang}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
* {{ box-sizing: border-box }}
html, body {{ margin: 0; background: #fdfcf9 }}
#player {{ width: 100%; max-width: 1280px; margin: 0 auto }}
#lk-intro {{
  position: absolute; top: 0; left: 50%; transform: translateX(-50%);
  width: 100%; max-width: 1280px; aspect-ratio: 16 / 9; z-index: 10;
  display: flex; flex-direction: column; justify-content: center; align-items: center;
  padding: 0 72px; text-align: center; background: #fdfcf9; pointer-events: none;
  transition: opacity .45s ease; border-bottom: 1px solid #e6decc;
}}
#lk-intro.is-hidden {{ opacity: 0; visibility: hidden }}
#lk-intro .lk-kicker {{
  position: absolute; top: 30%; left: 50%; transform: translateX(-50%);
  font: 500 16px/1.4 Geist, system-ui, sans-serif; letter-spacing: .18em;
  color: #b0501e; text-transform: uppercase; white-space: nowrap;
}}
#lk-intro h1 {{
  margin: 0; font: 600 clamp(40px, 5.2vw, 84px)/1.22 Lora, "Songti SC", serif;
  color: #2b2622; max-width: 100%; text-wrap: balance;
}}
#lk-intro .lk-hint {{
  position: absolute; top: 64%; left: 50%; transform: translateX(-50%);
  font: 400 16px/1.5 Geist, system-ui, sans-serif; color: #8a857e;
  display: inline-flex; align-items: center; gap: 9px; white-space: nowrap;
}}
#lk-intro .lk-play {{
  width: 38px; height: 38px; border-radius: 50%;
  border: 1.5px solid #b0501e; color: #b0501e; display: inline-grid; place-items: center;
}}
#lk-limits {{
  max-width: 1280px; margin: 10px auto 28px; padding: 0 10px;
  font: 400 13px/1.7 Geist, system-ui, sans-serif; color: #8a857e;
  display: flex; flex-wrap: wrap; gap: 4px 10px; align-items: baseline;
}}
#lk-limits b {{ font-weight: 600; color: #6f6a63 }}
#lk-limits ul {{ margin: 0; padding: 0; list-style: none; display: flex; flex-wrap: wrap; gap: 4px 10px }}
#lk-limits li::before {{ content: "·"; margin-right: 6px; color: #b0501e }}
</style>
</head>
<body>
<div id="player"></div>
<div id="lk-intro" role="note" aria-label="{title}">
  <div class="lk-kicker">{kicker}</div>
  <h1>{title}</h1>
  <div class="lk-hint"><span class="lk-play">▶</span>{hint}</div>
</div>
{limits_html}
<script>
(function () {{
  var intro = document.getElementById('lk-intro');
  if (!intro) return;
  if (location.search.indexOf('frame=') >= 0 || location.search.indexOf('intro=0') >= 0) {{
    intro.remove();
    return;
  }}
  var hide = function () {{
    intro.classList.add('is-hidden');
    window.removeEventListener('pointerdown', hide);
    window.removeEventListener('keydown', hide);
  }};
  window.addEventListener('pointerdown', hide);
  window.addEventListener('keydown', hide);
}})();
</script>
<script>window.__LK_ILLUSTRATION__ = {illustration_src};</script>
<script src="{engine_url}"></script>
<script src="{scene_url}"></script>
</body>
</html>
"""

_STATUS_LOCK = threading.Lock()
_STATUS: dict[str, Any] = {
    "state": "starting",
    "pid": os.getpid(),
    "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    "updated_ts": time.time(),
    "current": [],
    "last_error": "",
    "done_today": 0,
    "pending": 0,
    "done_cards": 0,
    "total_cards": 0,
    "review_state": "idle",
    "review_current": [],
    "review_pending": 0,
    "review_approved": 0,
    "review_rejected": 0,
    "published": 0,
}


_GZIP_CACHE: dict[bytes, bytes] = {}
_GZIP_CACHE_LOCK = threading.Lock()


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)


def set_status(**fields: Any) -> None:
    with _STATUS_LOCK:
        _STATUS.update(fields)
        _STATUS["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _STATUS["updated_ts"] = time.time()


def status_snapshot() -> dict[str, Any]:
    with _STATUS_LOCK:
        return dict(_STATUS)


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Unique temp file: concurrent worker/HTTP saves must not clobber a shared
    # "<name>.tmp" and make os.replace fail or publish a truncated file.
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def const_eq(a: Any, b: Any) -> bool:
    """Constant-time comparison safe for non-ASCII strings (compare_digest
    raises TypeError on str with non-ASCII code points)."""
    left = str(a or "").encode("utf-8", "surrogatepass")
    right = str(b or "").encode("utf-8", "surrogatepass")
    return hmac.compare_digest(left, right)


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


class Config:
    def __init__(self, args: argparse.Namespace) -> None:
        self.env_id = os.environ.get("TCB_ENV_ID", "env-d2g836paydfc54e3f").strip()
        self.region = os.environ.get("TCB_REGION", "ap-shanghai").strip() or "ap-shanghai"
        self.api_key = os.environ.get("TCB_API_KEY", "").strip()
        self.direct_storage = env_bool("CLOUDBASE_DIRECT_STORAGE", True)
        self.model = os.environ.get("CLOUDBASE_MODEL", "hy4-flash").strip() or "hy4-flash"
        self.gateway_url = (
            os.environ.get("CLOUDBASE_GATEWAY_URL", "").strip()
            or f"https://{self.env_id}.api.tcloudbasegateway.com"
        ).rstrip("/")
        self.storage_base_url = (
            os.environ.get("CLOUDBASE_BASE_URL", "").strip()
            or f"https://{self.env_id}.storage.tcloudbase.com"
        ).rstrip("/")
        self.bucket = os.environ.get("CLOUDBASE_BUCKET", "linktutor-lessons").strip()
        self.prefix = os.environ.get("CLOUDFACTORY_PREFIX", "factory").strip().strip("/")
        self.home = Path(
            os.environ.get("DEEPTUTOR_HOME") or ROOT / "cloud-home"
        ).expanduser().resolve()
        self.publish = env_bool("CLOUDFACTORY_PUBLISH", True)
        self.auto_review = env_bool("CLOUDFACTORY_AUTO_REVIEW", True)
        self.auto_generate_all = env_bool("CLOUDFACTORY_AUTO_GENERATE_ALL", True)
        self.card_job_workers = max(
            1, int(os.environ.get("CLOUDFACTORY_CARD_JOB_WORKERS", "2") or 2)
        )
        self.card_max_attempts = max(
            1, int(os.environ.get("CLOUDFACTORY_CARD_MAX_ATTEMPTS", "3") or 3)
        )
        self.card_queue_batch = max(
            1, int(os.environ.get("CLOUDFACTORY_CARD_QUEUE_BATCH", "5000") or 5000)
        )
        self.strict_auth = env_bool("CLOUDFACTORY_STRICT_AUTH", True)
        self.allow_upload_token = env_bool("CLOUDFACTORY_ALLOW_UPLOAD_TOKEN", False)
        self.content_api_token = os.environ.get("CLOUDFACTORY_CONTENT_API_TOKEN", "").strip()
        self.expert_api_token = os.environ.get("CLOUDFACTORY_EXPERT_API_TOKEN", "").strip()
        self.mcp_enabled = env_bool("CLOUDFACTORY_MCP_ENABLED", True)
        self.mcp_require_auth = env_bool("CLOUDFACTORY_MCP_REQUIRE_AUTH", True)
        self.rate_limit_rpm = max(10, int(os.environ.get("CLOUDFACTORY_RATE_LIMIT_RPM", "300") or 300))
        self.problem_auto_review = env_bool("CLOUDFACTORY_PROBLEM_AUTO_REVIEW", True)
        self.upload_token = (
            os.environ.get("CLOUD_PROBLEM_UPLOAD_TOKEN", "").strip()
            or os.environ.get("FACTORY_UPLOAD_TOKEN", "").strip()
        )
        self.review_concurrency = max(
            1, int(os.environ.get("CLOUDFACTORY_REVIEW_CONCURRENCY", "2") or 2)
        )
        self.sign_ttl = max(60, int(os.environ.get("CLOUDFACTORY_SIGN_TTL", "600") or 600))
        self.max_per_day = int(os.environ.get("CLOUDFACTORY_MAX_PER_DAY", "0") or 0)
        self.max_attempts = int(os.environ.get("CLOUDFACTORY_MAX_ATTEMPTS", "3") or 3)
        self.idle_sleep = int(os.environ.get("CLOUDFACTORY_IDLE_SLEEP", "60") or 60)
        self.ids = [
            x.strip()
            for x in os.environ.get("CLOUDFACTORY_IDS", "").split(",")
            if x.strip()
        ]
        if args.ids:
            self.ids = [x.strip() for x in args.ids.split(",") if x.strip()]
        self.timeout = float(
            args.timeout
            or os.environ.get("CLOUDFACTORY_TIMEOUT", "900")
            or 900
        )
        self.skip_upload = bool(args.skip_upload)
        self.force = bool(args.force)
        self.tcb_bin = shutil.which("tcb") or shutil.which("tcb.cmd") or "tcb"
        self.admin_token = (
            os.environ.get("FACTORY_ADMIN_TOKEN", "").strip()
            or os.environ.get("ADMIN_TOKEN", "").strip()
        )
        self.state_key = f"{self.prefix}/state.json" if self.prefix else "state.json"
        self.catalog_key = (
            f"{self.prefix}/catalog.json" if self.prefix else "catalog.json"
        )
        self.admin_key = f"{self.prefix}/admin.json" if self.prefix else "admin.json"
        self.state_path = self.home / "factory_state.json"
        self.catalog_path = self.home / "factory_catalog.json"
        self.admin_path = self.home / "factory_admin.json"
        self.job_db = Path(
            os.environ.get("CLOUD_JOB_DB", "").strip() or (self.home / "jobs.sqlite3")
        )
        self.use_db_queue = env_bool("CLOUDFACTORY_USE_DB_QUEUE", True)
        self.textbook_jobs = env_bool("CLOUDFACTORY_TEXTBOOK_JOBS", True)
        self.textbook_threads = max(1, int(os.environ.get("CLOUDFACTORY_TEXTBOOK_THREADS", "1") or 1))
        self.snapshot_store = Path(
            os.environ.get("CLOUD_SNAPSHOT_STORE", "").strip()
            or (self.home / "snapshot-store")
        )
        self.snapshot_store_key = (
            f"{self.prefix}/snapshots/store.tar.gz" if self.prefix else "snapshots/store.tar.gz"
        )
        self.job_db_key = f"{self.prefix}/jobs.sqlite3" if self.prefix else "jobs.sqlite3"
        self.job_persist_interval = max(
            0.5, float(os.environ.get("CLOUDFACTORY_JOB_PERSIST_INTERVAL", "2") or 2)
        )
        self.auto_snapshot_release = env_bool("CLOUDFACTORY_AUTO_SNAPSHOT_RELEASE", True)
        self.snapshot_release_debounce = max(
            0.05, float(os.environ.get("CLOUDFACTORY_SNAPSHOT_RELEASE_DEBOUNCE", "120") or 120)
        )
        self.snapshot_keep = max(
            1, int(os.environ.get("CLOUDFACTORY_SNAPSHOT_KEEP", "8") or 8)
        )
        self.textbook_gate_enabled = env_bool("TEXTBOOK_LESSON_GATE_ENABLED", True)
        self.textbook_gate_strict = env_bool("TEXTBOOK_LESSON_GATE_STRICT", True)
        self.textbook_require_evidence = env_bool("TEXTBOOK_LESSON_REQUIRE_EVIDENCE", False)
        self.public_base_url = (
            os.environ.get("CLOUDFACTORY_PUBLIC_BASE_URL", "").strip()
            or "https://linkey-cloud-factory-366349-14-1258703484.sh.run.tcloudbase.com"
        ).rstrip("/")


class CloudStorage:
    """CloudBase storage wrapper: direct HTTP first, `tcb` CLI fallback."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._sign_lock = threading.Lock()
        self._sign_cache: dict[str, tuple[str, float]] = {}
        self._direct_warned = 0
        self._cli_logged_in = False
        self._direct: CloudBaseDirectStorage | None = None
        if getattr(cfg, "direct_storage", True) and cfg.api_key:
            try:
                self._direct = CloudBaseDirectStorage(
                    env_id=cfg.env_id,
                    api_key=cfg.api_key,
                    bucket=cfg.bucket,
                    gateway_url=cfg.gateway_url,
                    region=getattr(cfg, "region", "ap-shanghai"),
                )
            except Exception as exc:  # noqa: BLE001
                log(f"[storage] direct client init failed, fallback to CLI: {type(exc).__name__}: {exc}")
                self._direct = None

    def _run(self, args: list[str], *, timeout: int = 180) -> subprocess.CompletedProcess:
        cmd = [self.cfg.tcb_bin, *args]
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )

    def _warn_direct(self, action: str, exc: Exception) -> None:
        self._direct_warned += 1
        if self._direct_warned <= 3:
            detail = str(exc).replace(self.cfg.api_key, "***")[:300]
            log(f"[storage] direct {action} failed, fallback to CLI: {type(exc).__name__}: {detail}")

    def _ensure_cli_login(self) -> bool:
        if self._cli_logged_in:
            return True
        if self._cli_login():
            self._cli_logged_in = True
            return True
        return False

    def _cli_login(self) -> bool:
        if not self.cfg.api_key:
            log("[storage] TCB_API_KEY 未设置，跳过 tcb 登录")
            return False
        try:
            r = self._run(
                ["login", "--cloudbase-api-key", self.cfg.api_key, "-e", self.cfg.env_id],
                timeout=120,
            )
        except Exception as exc:  # noqa: BLE001
            log(f"[storage] tcb login 异常: {exc}")
            return False
        if r.returncode != 0:
            detail = ((r.stderr or "") + (r.stdout or ""))[-500:].replace(self.cfg.api_key, "***")
            log(f"[storage] tcb login 失败 rc={r.returncode}: {detail}")
            return False
        log(f"[storage] tcb 已登录 env={self.cfg.env_id}")
        return True

    def login(self) -> bool:
        if self._direct is not None:
            try:
                self._direct._fetch_access_token()
                log(f"[storage] direct HTTP ready env={self.cfg.env_id}")
                return True
            except Exception as exc:  # noqa: BLE001
                self._warn_direct("login", exc)
                self._direct = None
        return self._cli_login()

    def _cli_download(self, key: str, dest: Path) -> bool:
        self._ensure_cli_login()
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f"{dest.name}.download.{os.getpid()}.{threading.get_ident()}")
        tmp.unlink(missing_ok=True)
        try:
            r = self._run(
                ["storage", "objects", "download", key, str(tmp), "-b", self.cfg.bucket],
                timeout=180,
            )
        except Exception:  # noqa: BLE001
            tmp.unlink(missing_ok=True)
            return False
        if r.returncode != 0 or not tmp.is_file():
            tmp.unlink(missing_ok=True)
            return False
        os.replace(tmp, dest)
        return True

    def download(self, key: str, dest: Path) -> bool:
        if self._direct is not None:
            try:
                return self._direct.download(key, Path(dest))
            except Exception as exc:  # noqa: BLE001
                self._warn_direct("download", exc)
        return self._cli_download(key, dest)

    def _cli_upload(
        self,
        src: Path,
        key: str,
        *,
        content_type: str = "application/octet-stream",
        cache_control: str | None = None,
    ) -> None:
        if not src.is_file():
            raise FileNotFoundError(src)
        self._ensure_cli_login()
        args = [
            "storage", "objects", "upload", str(src), key,
            "-b", self.cfg.bucket, "--upsert", "--content-type", content_type,
        ]
        if cache_control:
            args += ["--cache-control", cache_control]
        r = self._run(args, timeout=600)
        if r.returncode != 0:
            detail = ((r.stderr or "") + (r.stdout or ""))[-800:].replace(self.cfg.api_key, "***")
            raise RuntimeError(f"upload {key} failed rc={r.returncode}: {detail}")

    def upload(
        self,
        src: Path,
        key: str,
        *,
        content_type: str = "application/octet-stream",
        cache_control: str | None = None,
    ) -> None:
        if not src.is_file():
            raise FileNotFoundError(src)
        if self._direct is not None:
            try:
                self._direct.upload(
                    Path(src), key, content_type=content_type, cache_control=cache_control
                )
                return
            except Exception as exc:  # noqa: BLE001
                self._warn_direct("upload", exc)
        self._cli_upload(src, key, content_type=content_type, cache_control=cache_control)

    def _cli_sign_into(
        self,
        keys: list[str],
        *,
        expires: int,
        result: dict[str, str],
        now: float,
    ) -> None:
        self._ensure_cli_login()
        for i in range(0, len(keys), 20):
            chunk = keys[i : i + 20]
            r = self._run(
                [
                    "storage", "objects", "sign", *chunk,
                    "-b", self.cfg.bucket, "--expires-in", str(expires), "--json",
                ],
                timeout=120,
            )
            raw = r.stdout or ""
            start = raw.find("{")
            if r.returncode != 0 or start < 0:
                detail = ((r.stderr or "") + raw)[-500:].replace(self.cfg.api_key, "***")
                raise RuntimeError(f"sign failed rc={r.returncode}: {detail}")
            try:
                items = json.loads(raw[start:]).get("data") or []
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"sign returned invalid JSON: {exc}")
            for item in items:
                key = item.get("path")
                url = item.get("fullSignedURL")
                if not url and item.get("signedURL"):
                    url = self.cfg.gateway_url.rstrip("/") + item["signedURL"]
                if key and url and not item.get("error"):
                    result[str(key)] = str(url)
                    with self._sign_lock:
                        self._sign_cache[str(key)] = (str(url), now + expires - 30)

    def sign(self, keys: list[str], ttl: int | None = None) -> dict[str, str]:
        """Return signed download URLs for storage keys (private bucket)."""
        keys = [str(k) for k in dict.fromkeys(keys) if k]
        if not keys:
            return {}
        expires = int(ttl or self.cfg.sign_ttl)
        now = time.time()
        with self._sign_lock:
            result = {
                k: v[0] for k, v in self._sign_cache.items()
                if v[1] - now > 60 and k in keys
            }
        todo = [k for k in keys if k not in result]
        if todo and self._direct is not None:
            try:
                signed = self._direct.sign(todo, expires_in=expires)
                for key, url in signed.items():
                    if key in todo and url:
                        result[key] = url
                        with self._sign_lock:
                            self._sign_cache[key] = (url, now + expires - 30)
            except Exception as exc:  # noqa: BLE001
                self._warn_direct("sign", exc)
        missing = [k for k in keys if k not in result]
        if missing:
            self._cli_sign_into(missing, expires=expires, result=result, now=now)
        missing = [k for k in keys if k not in result]
        if missing:
            raise RuntimeError(f"sign missing keys: {missing[:3]}")
        return result

def bootstrap_runtime(cfg: Config) -> None:
    """Write model catalog/agents.yaml and load DeepTutor settings."""
    os.environ["DEEPTUTOR_HOME"] = str(cfg.home)
    os.environ["DEEPTUTOR_REMOTION_RUNTIME"] = str(REMOTION_RUNTIME)
    os.environ.setdefault("DEEPTUTOR_VIDEO_SCENE_SPEC", "1")
    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    settings_dir = cfg.home / "data" / "user" / "settings"
    settings_dir.mkdir(parents=True, exist_ok=True)
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

    # agents.yaml (prompt/agent budgets) is not auto-created by the JSON settings bootstrap.
    if not (settings_dir / "agents.yaml").is_file():
        for candidate in (
            ROOT / "settings" / "agents.yaml",
            ROOT / "data-home" / "data" / "user" / "settings" / "agents.yaml",
        ):
            if candidate.is_file():
                shutil.copy2(candidate, settings_dir / "agents.yaml")
                break

    gateway = cfg.gateway_url.rstrip("/")
    base_url = f"{gateway}/v1/ai/cloudbase"
    profile_id = "llm-profile-cloudbase"
    model_id = "llm-model-hy4-flash"
    catalog = {
        "version": 1,
        "connections": [],
        "services": {
            "llm": {
                "active_profile_id": profile_id,
                "active_model_id": model_id,
                "profiles": [
                    {
                        "id": profile_id,
                        "name": "CloudBase hy4-flash",
                        "binding": "custom",
                        "base_url": base_url,
                        "api_key": cfg.api_key,
                        "api_version": "",
                        "extra_headers": {},
                        "wire_api": "auto",
                        "api_format": "auto",
                        "models": [
                            {
                                "id": model_id,
                                "model": cfg.model,
                                "name": cfg.model,
                                "display_name": cfg.model,
                                "reasoning_effort": "low",
                                "capabilities": {
                                    "vision": True,
                                    "reasoning": True,
                                    "tools": True,
                                    "json_output": True,
                                },
                            }
                        ],
                    }
                ],
                "fallbacks": [],
            },
            "task": {
                "mode": "reference",
                "selection": {"profile_id": profile_id, "model_id": model_id},
                "active_profile_id": None,
                "active_model_id": None,
                "profiles": [],
            },
            "tts": {
                "active_profile_id": None,
                "active_model_id": None,
                "profiles": [],
            },
        },
    }
    write_json(settings_dir / "model_catalog.json", catalog)

    from deeptutor.services.config import (
        ensure_runtime_settings_files,
        export_runtime_settings_to_env,
    )

    ensure_runtime_settings_files()
    try:
        export_runtime_settings_to_env(overwrite=True)
    except Exception as exc:  # noqa: BLE001
        log(f"[bootstrap] export_runtime_settings_to_env failed: {exc}")


def empty_admin_state() -> dict[str, Any]:
    return {
        "version": 1,
        "updated_at": "",
        "kps": {},
        "cards": {},
        "card_jobs": {},
        "kg": {"decisions": {}, "edge_overrides": {}},
    }


def card_version_for(card: dict[str, Any]) -> str:
    path = CARDS / str(card.get("subject") or "") / f"{card.get('id')}.json"
    if not path.is_file():
        return "unknown"
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def card_version_for_data(card: dict[str, Any]) -> str:
    raw = json.dumps(card, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def load_base_knowledge() -> tuple[
    dict[str, dict[str, Any]], list[str], dict[str, dict[str, Any]], dict[str, str]
]:
    """从镜像内的 k12 索引 + cards 文件加载基线知识点/知识卡。"""
    index = read_json(K12_INDEX, {}) or {}
    points = index.get("points") or []
    priorities: dict[str, str] = {}
    g7 = read_json(MATH_G7_INDEX, {}) or {}
    for p in g7.get("points") or []:
        if p.get("id"):
            priorities[str(p["id"])] = str(p.get("priority") or "")
    kps: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    cards: dict[str, dict[str, Any]] = {}
    versions: dict[str, str] = {}
    for p in points:
        pid = str(p.get("id") or "").strip()
        subject = str(p.get("subject") or "").strip()
        if not pid or pid in kps:
            continue
        point = copy.deepcopy(p)
        point.setdefault("id", pid)
        point.setdefault("subject", subject)
        point["priority"] = priorities.get(pid, str(point.get("priority") or ""))
        kps[pid] = point
        order.append(pid)
        path = CARDS / subject / f"{pid}.json"
        if path.is_file():
            card = read_json(path)
            if isinstance(card, dict):
                card.setdefault("id", pid)
                card.setdefault("subject", subject)
                cards[pid] = card
                versions[pid] = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    return kps, order, cards, versions


def load_cards() -> list[dict[str, Any]]:
    """兼容旧入口：仅返回镜像内基线知识卡。"""
    _, order, cards, _ = load_base_knowledge()
    return [cards[pid] for pid in order if pid in cards]


def _card_priority_rank(card: dict[str, Any]) -> int:
    return {"P0": 0, "P1": 1, "P2": 2}.get(str(card.get("priority") or ""), 9)


class Worker:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.job_queue = JobQueue(cfg.job_db)
        self.storage = CloudStorage(cfg)
        self.state: dict[str, Any] = {"version": 1, "lessons": {}}
        self.catalog: dict[str, Any] = {
            "schema_version": 2,
            "lessons": [],
            "engines": [],
        }
        self.admin: dict[str, Any] = empty_admin_state()
        self.knowledge_lock = threading.RLock()
        self.catalog_lock = threading.RLock()
        self._admin_save_lock = threading.RLock()
        self._state_save_lock = threading.RLock()
        self._knowledge_revision = 0
        self.job_persist_lock = threading.Lock()
        self._job_persist_event = threading.Event()
        self._job_persist_stop = threading.Event()
        self._job_persist_thread_started = False
        self.ready = False
        self._public_cache: dict[Any, bytes] = {}
        self._public_cache_lock = threading.Lock()
        self._graph_summary_cache: tuple[Any, dict[str, Any]] | None = None
        self.card_job_queue: queue.Queue[str] = queue.Queue()
        self._card_job_thread_started = False
        self._review_thread_started = False
        self._asset_cache: dict[str, Any] = {}
        self._asset_cache_lock = threading.Lock()
        self._player_html_cache: dict[str, str] = {}
        self._player_html_lock = threading.Lock()
        self._snapshot_cache: tuple[str, dict[str, Any]] | None = None
        self._snapshot_release_lock = threading.Lock()
        self._snapshot_release_event = threading.Event()
        self._snapshot_release_stop = threading.Event()
        self._snapshot_release_thread_started = False
        self._textbook_evidence_cache: tuple[Any, dict[str, Any]] | None = None
        self._textbook_structure_cache: tuple[Any, dict[str, Any]] | None = None
        self._lesson_audits: dict[str, dict[str, Any]] = {}
        self._base_kps, self._base_order, self._base_cards, self._base_versions = (
            load_base_knowledge()
        )
        seeded_reviews = read_json(
            KNOWLEDGE / "review" / ".review-state.json", {}
        ) or {}
        self._seed_review_cache: dict[str, Any] = (
            seeded_reviews if isinstance(seeded_reviews, dict) else {}
        )
        self.kps_by_id: dict[str, dict[str, Any]] = {}
        self.kps_order: list[str] = []
        self.cards_by_id: dict[str, dict[str, Any]] = {}
        self.card_versions: dict[str, str] = {}
        self.cards: list[dict[str, Any]] = []
        self._match_cards: list[dict[str, Any]] = []
        self.prereq_lookup: dict[str, Any] = {}
        self._solutions_lock = threading.RLock()
        self._solutions_index: dict[str, Any] | None = None
        self._solution_card_versions: dict[str, str] = {}
        self.reload_knowledge()

    def reload_knowledge(self) -> None:
        """合并镜像内的基线知识库与云端管理覆盖层（新增知识点/卡片/编辑）。"""
        with self.knowledge_lock:
            kps = {pid: copy.deepcopy(v) for pid, v in self._base_kps.items()}
            order = list(self._base_order)
            cards = {pid: copy.deepcopy(v) for pid, v in self._base_cards.items()}
            versions = dict(self._base_versions)
            admin = self.admin if isinstance(self.admin, dict) else {}
            for pid, kp in (admin.get("kps") or {}).items():
                if not isinstance(kp, dict):
                    continue
                pid = str(pid)
                merged = {**kps.get(pid, {}), **copy.deepcopy(kp)}
                merged["id"] = pid
                kps[pid] = merged
                if pid not in order:
                    order.append(pid)
            for cid, entry in (admin.get("cards") or {}).items():
                if not isinstance(entry, dict):
                    continue
                cid = str(cid)
                card = entry.get("card")
                if isinstance(card, dict):
                    c = copy.deepcopy(card)
                    c.setdefault("id", cid)
                    c.setdefault("subject", str((kps.get(cid) or {}).get("subject") or ""))
                    cards[cid] = c
                    versions[cid] = str(entry.get("card_version") or card_version_for_data(c))
            self.kps_by_id = kps
            self.kps_order = order
            self.cards_by_id = cards
            self.card_versions = versions
            self.cards = [cards[pid] for pid in order if pid in cards]
            # 先修回溯链查询表（fail-open：缺文件/坏 JSON 得空表，不阻断）
            self.prereq_lookup = _prereq_lookup.load_prereq_lookup(PREREQ_LOOKUP)
            # 稳定列表供确定性匹配用（不每次请求 deepcopy 全部卡片）。
            self._match_cards = self.cards
            # Monotonic revision invalidates the snapshot cache even when two
            # edits happen inside the same wall-clock second.
            self._knowledge_revision += 1
            self._snapshot_cache = None
        if self._solutions_index is not None:
            self._refresh_solution_index_cards()
        self._invalidate_public_cache()

    def _textbook_evidence_data(self) -> dict[str, Any]:
        """加载教材证据索引（按 mtime 缓存，缺失时安全返回空）。"""
        path = KNOWLEDGE / "textbook" / "evidence_index.json"
        try:
            stat = path.stat()
            key: Any = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            return {}
        cache = getattr(self, "_textbook_evidence_cache", None)
        if isinstance(cache, tuple) and len(cache) == 2 and cache[0] == key:
            return cache[1]
        data = read_json(path, {}) or {}
        if not isinstance(data, dict):
            data = {}
        self._textbook_evidence_cache = (key, data)
        return data

    @staticmethod
    def _clean_textbook_refs(refs: Any, *, max_refs: int = 2, max_quote: int = 260) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if not isinstance(refs, list):
            return out
        for raw in refs[:max_refs]:
            if not isinstance(raw, dict):
                continue
            quote = str(raw.get("quote") or raw.get("excerpt") or "").strip()
            if len(quote) > max_quote:
                quote = quote[:max_quote].rstrip() + "…"
            pages = raw.get("pages") if isinstance(raw.get("pages"), list) else []
            row = {
                k: v for k, v in {
                    "book_id": str(raw.get("book_id") or ""),
                    "book_title": str(raw.get("book_title") or ""),
                    "chapter_title": str(raw.get("chapter_title") or ""),
                    "section_id": str(raw.get("section_id") or ""),
                    "section_title": str(raw.get("section_title") or ""),
                    "pages": pages[:4],
                    "score": raw.get("score"),
                    "quote": quote,
                }.items() if v not in ("", None, [])
            }
            if row.get("section_id") or row.get("book_id"):
                out.append(row)
        return out

    def textbook_refs_for(self, kp_or_card: dict[str, Any]) -> list[dict[str, Any]]:
        """返回知识点/知识卡对应的教材证据引用（结构化+原文摘录）。"""
        data = self._textbook_evidence_data()
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, dict):
            return []
        oid = str(kp_or_card.get("id") or "").strip()
        row = items.get(oid) if oid else None
        if row is None:
            # 兼容旧卡片：按卡片标题/章节做一次轻量查找（由索引生成）
            title = str(kp_or_card.get("title") or "").strip()
            by_title = data.get("by_title") if isinstance(data, dict) else None
            if title and isinstance(by_title, dict):
                row = by_title.get(title)
        refs = row.get("refs") if isinstance(row, dict) else row
        return self._clean_textbook_refs(refs)

    def _textbook_prompt_block(self, kp_or_card: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        refs = self.textbook_refs_for(kp_or_card)
        if not refs:
            return "", []
        lines = [
            "【教材依据（来自已解析的人教版教材，必须优先采用以下出处与原文口径；不要编造页码）】"
        ]
        for ref in refs:
            label = "·".join(
                part for part in (
                    str(ref.get("book_title") or ""),
                    str(ref.get("chapter_title") or ""),
                    str(ref.get("section_title") or ""),
                ) if part
            )
            pages = ref.get("pages") or []
            if pages:
                label += f"（p.{pages[0]}）"
            if label:
                lines.append(f"- 出处：{label}")
            quote = str(ref.get("quote") or "").strip()
            if quote:
                lines.append(f"  原文摘录：{quote}")
        return "\n".join(lines), refs

    def _invalidate_public_cache(self) -> None:
        with self._public_cache_lock:
            self._public_cache.clear()

    def cached_public_json_bytes(self, key: Any, builder: Any) -> bytes:
        with self._public_cache_lock:
            hit = self._public_cache.get(key)
            if hit is not None:
                return hit
        payload = builder()
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        with self._public_cache_lock:
            if len(self._public_cache) >= 64:
                self._public_cache.clear()
            self._public_cache[key] = body
        return body

    def save_admin(self, *, upload: bool = True) -> None:
        with self._admin_save_lock:
            self.admin["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self._invalidate_public_cache()
            self.cfg.admin_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{self.cfg.admin_path.name}.",
                suffix=".tmp",
                dir=str(self.cfg.admin_path.parent),
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(
                        json.dumps(self.admin, ensure_ascii=False, separators=(",", ":"))
                    )
                os.replace(tmp_name, self.cfg.admin_path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            if self.cfg.skip_upload or not upload:
                return
            self.storage.upload(
                self.cfg.admin_path,
                self.cfg.admin_key,
                content_type="application/json",
                cache_control="no-cache",
            )

    def audit_event(
        self,
        action: str,
        *,
        method: str = "",
        path: str = "",
        ip: str = "",
        target: str = "",
        ok: bool = True,
        detail: str = "",
        upload: bool = True,
    ) -> None:
        """记录管理端安全审计（保留最近 200 条，随 admin.json 持久化）。"""
        with self.knowledge_lock:
            audit = self.admin.setdefault("audit", [])
            if not isinstance(audit, list):
                audit = []
                self.admin["audit"] = audit
            audit.append({
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "action": str(action)[:64],
                "method": str(method)[:8],
                "path": str(path)[:160],
                "target": str(target)[:160],
                "ip": str(ip)[:64],
                "ok": bool(ok),
                "detail": str(detail)[:200],
            })
            if len(audit) > 200:
                del audit[:-200]
            try:
                self.save_admin(upload=upload)
            except Exception as exc:  # noqa: BLE001
                log(f"[audit] save failed: {type(exc).__name__}: {exc}")

    def _persist_job_queue_now(self) -> None:
        if self.cfg.skip_upload:
            return
        with self.job_persist_lock:
            tmp = self.cfg.home / f"jobs.sqlite3.upload.{os.getpid()}.{threading.get_ident()}"
            try:
                # Online backup gives a consistent image even while WAL writes
                # are active; copying the live .sqlite3 file can lose commits.
                self.job_queue.backup_to(tmp)
                self.storage.upload(
                    tmp, self.cfg.job_db_key,
                    content_type="application/octet-stream",
                    cache_control="no-cache",
                )
            except Exception as exc:  # noqa: BLE001
                log(f"[jobs] persist failed: {exc}")
            finally:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass

    def _job_persist_loop(self) -> None:
        interval = max(0.5, float(getattr(self.cfg, "job_persist_interval", 2.0) or 2.0))
        while not self._job_persist_stop.is_set():
            if not self._job_persist_event.wait(interval):
                continue
            # 合并连续变更：短时间内的多批任务只上传一次 SQLite。
            self._job_persist_stop.wait(min(interval, 2.0))
            self._job_persist_event.clear()
            self._persist_job_queue_now()

    def _textbook_job_changed(self) -> None:
        self._persist_job_queue()
        self._schedule_snapshot_release("textbook-job")

    def _persist_job_queue(self, *, wait: bool = False) -> None:
        if self.cfg.skip_upload:
            return
        if wait:
            self._persist_job_queue_now()
            return
        if not self._job_persist_thread_started:
            self._job_persist_thread_started = True
            threading.Thread(
                target=self._job_persist_loop, daemon=True, name="jobs-persist"
            ).start()
        self._job_persist_event.set()

    # ---------- state / catalog ----------
    def init_cloud_state(self) -> None:
        home = self.cfg.home
        fetched: dict[str, str] = {}
        downloads: dict[str, tuple[str, Path]] = {}
        if not self.cfg.skip_upload:
            downloads = {
                "jobs": (self.cfg.job_db_key, home / "jobs.download.sqlite3"),
                "state": (self.cfg.state_key, home / "factory_state.remote.json"),
                "catalog": (self.cfg.catalog_key, home / "factory_catalog.remote.json"),
                "admin": (self.cfg.admin_key, home / "factory_admin.remote.json"),
                "manifests": ("textbook/manifests.json", home / "textbook_manifests.download.json"),
                "structure": ("textbook/structure.json", home / "textbook_structure.download.json"),
                "snapshot_store": (self.cfg.snapshot_store_key, home / "snapshot-store.tar.gz"),
            }
            from concurrent.futures import ThreadPoolExecutor

            def _fetch(item: tuple[str, tuple[str, Path]]) -> tuple[str, str]:
                name, (key, dest) = item
                try:
                    return name, "ok" if self.storage.download(key, dest) else "missing"
                except Exception as exc:  # noqa: BLE001
                    log(f"[init] download {key} failed: {type(exc).__name__}: {exc}")
                    return name, "error"

            with ThreadPoolExecutor(max_workers=min(4, len(downloads))) as pool:
                for name, status in pool.map(_fetch, downloads.items()):
                    fetched[name] = status
            log(
                f"[init] parallel restore ok={sum(1 for v in fetched.values() if v == 'ok')}"
                f" missing={sum(1 for v in fetched.values() if v == 'missing')}"
                f" error={sum(1 for v in fetched.values() if v == 'error')}/{len(downloads)}"
            )
            # A transient network/auth failure must never be treated as "object
            # absent": the seed fallback would overwrite the real remote state.
            failed_critical = [
                name for name in ("jobs", "state", "catalog", "admin")
                if fetched.get(name) == "error"
            ]
            if failed_critical:
                raise RuntimeError(
                    f"云端状态恢复失败，拒绝用空状态覆盖远端：{','.join(failed_critical)}"
                )

            if fetched.get("jobs") == "ok":
                try:
                    tmp_jobs = downloads["jobs"][1]
                    self.job_queue.close()
                    for suffix in ("", "-wal", "-shm"):
                        Path(str(self.cfg.job_db) + suffix).unlink(missing_ok=True)
                    self.cfg.job_db.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(tmp_jobs, self.cfg.job_db)
                    self.job_queue = JobQueue(self.cfg.job_db)
                    log("[jobs] 已从云端恢复任务队列 DB")
                except Exception as exc:  # noqa: BLE001
                    log(f"[jobs] 恢复任务队列 DB 失败：{exc}")

        seed_state = read_json(ROOT / "seed" / "state.json", {}) or {}
        seed_catalog = read_json(ROOT / "seed" / "catalog.json", {}) or {}
        state = copy.deepcopy(seed_state)
        state.setdefault("version", 1)
        state.setdefault("lessons", {})

        state_restored = fetched.get("state") == "ok"
        if state_restored:
            remote = read_json(downloads["state"][1], {}) or {}
            for cid, row in (remote.get("lessons") or {}).items():
                if isinstance(row, dict):
                    state["lessons"][cid] = row
            state["updated_at"] = remote.get("updated_at") or state.get("updated_at")
            log(f"[state] 已从云端恢复状态：{len(state['lessons'])} 条")
        else:
            log("[state] 云端无 factory/state.json，使用镜像内种子状态")

        changed = False
        for row in state["lessons"].values():
            if isinstance(row, dict) and row.get("status") == "running":
                row["status"] = "failed"
                row["error"] = "interrupted by container restart"
                row["next_retry_at"] = 0
                changed = True
        self.state = state

        catalog = copy.deepcopy(seed_catalog)
        if not isinstance(catalog, dict):
            catalog = {"schema_version": 2, "lessons": [], "engines": []}
        if fetched.get("catalog") == "ok":
            remote_cat = read_json(downloads["catalog"][1], {}) or {}
            if isinstance(remote_cat.get("lessons"), list):
                have = {l.get("lesson_id") for l in remote_cat["lessons"]}
                for lesson in catalog.get("lessons") or []:
                    if lesson.get("lesson_id") not in have:
                        remote_cat["lessons"].append(lesson)
                if not remote_cat.get("engines") and catalog.get("engines"):
                    remote_cat["engines"] = catalog["engines"]
                catalog = remote_cat
                log(f"[catalog] 已从云端恢复目录：{len(catalog.get('lessons') or [])} 节")
        else:
            log(
                f"[catalog] 云端无 factory/catalog.json，使用镜像内种子目录"
                f"（{len(catalog.get('lessons') or [])} 节）"
            )
            self.storage.upload(
                ROOT / "seed" / "catalog.json",
                self.cfg.catalog_key,
                content_type="application/json",
            )
        self.catalog = catalog

        if fetched.get("admin") == "ok":
            loaded_admin = read_json(downloads["admin"][1], {}) or {}
            if isinstance(loaded_admin, dict):
                admin = empty_admin_state()
                admin.update(loaded_admin)
                for key in ("kps", "cards", "card_jobs"):
                    if not isinstance(admin.get(key), dict):
                        admin[key] = {}
                kg_state = admin.get("kg") if isinstance(admin.get("kg"), dict) else {}
                if not isinstance(kg_state.get("decisions"), dict):
                    kg_state["decisions"] = {}
                if not isinstance(kg_state.get("edge_overrides"), dict):
                    kg_state["edge_overrides"] = {}
                admin["kg"] = kg_state
                stripped = 0
                for cid, entry in (admin.get("cards") or {}).items():
                    if not isinstance(entry, dict):
                        continue
                    base_card = self._base_cards.get(str(cid))
                    if base_card is not None and isinstance(entry.get("card"), dict):
                        if entry.get("card") == base_card:
                            entry.pop("card", None)
                            stripped += 1
                self.admin = admin
                log(
                    f"[admin] 已从云端恢复管理状态：新增 KP {len(admin['kps'])} / 卡片覆盖 {len(admin['cards'])}"
                    + (f" / 清理基线卡副本 {stripped}" if stripped else "")
                )
                if stripped:
                    self.save_admin()
            else:
                self.admin = empty_admin_state()
        else:
            self.admin = empty_admin_state()
            self.save_admin()
        self.reload_knowledge()

        if not self.cfg.skip_upload:
            if fetched.get("manifests") == "ok":
                try:
                    shutil.copy2(
                        downloads["manifests"][1], home / "textbook_manifests.json"
                    )
                    log("[textbook] 已恢复教材清单")
                except Exception as exc:  # noqa: BLE001
                    log(f"[textbook] 恢复教材清单失败：{exc}")
            if fetched.get("structure") == "ok":
                try:
                    dst = KNOWLEDGE / "textbook" / "structure.json"
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(downloads["structure"][1], dst)
                    log("[textbook] 已恢复教材结构 structure.json")
                except Exception as exc:  # noqa: BLE001
                    log(f"[textbook] 恢复教材结构失败：{exc}")
            if fetched.get("snapshot_store") == "ok":
                try:
                    kg_snapshot_store.import_tar(
                        self.cfg.snapshot_store,
                        downloads["snapshot_store"][1].read_bytes(),
                    )
                    log("[snapshot-store] 已从云端恢复快照发布存储")
                except Exception as exc:  # noqa: BLE001
                    log(f"[snapshot-store] 恢复失败（继续使用本地动态快照）：{exc}")
        if changed or not state_restored:
            self.save_state()

    def save_state(self) -> None:
        with self._state_save_lock:
            self.state["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            write_json(self.cfg.state_path, self.state)
            self._invalidate_public_cache()
            if self.cfg.skip_upload:
                return
            self.storage.upload(
                self.cfg.state_path,
                self.cfg.state_key,
                content_type="application/json",
                cache_control="no-cache",
            )

    def save_catalog(self) -> None:
        with self.catalog_lock:
            self.catalog["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            write_json(self.cfg.catalog_path, self.catalog)
            self._invalidate_public_cache()
            if self.cfg.skip_upload:
                return
            self.storage.upload(
                self.cfg.catalog_path,
                self.cfg.catalog_key,
                content_type="application/json",
                cache_control="no-cache",
            )

    # ---------- scheduling ----------
    def _done_today(self) -> int:
        today = time.strftime("%Y-%m-%d")
        count = 0
        for row in (self.state.get("lessons") or {}).values():
            if (
                isinstance(row, dict)
                and row.get("status") == "done"
                and str(row.get("updated_at") or "").startswith(today)
            ):
                count += 1
        return count

    def _done_cards(self) -> int:
        lessons = self.state.get("lessons") or {}
        return sum(
            1
            for card in self.cards
            if str((lessons.get(str(card.get("id") or "")) or {}).get("status") or "") == "done"
        )

    # ---------- admin / knowledge management ----------
    def _card_review_entry(self, cid: str) -> dict[str, Any]:
        entry = (self.admin.get("cards") or {}).get(cid)
        return entry if isinstance(entry, dict) else {}

    @staticmethod
    def _review_source(entry: dict[str, Any]) -> str:
        source = str(entry.get("review_source") or "").strip()
        if source:
            return source
        if isinstance(entry.get("ai_review"), dict) and entry.get("ai_review"):
            return "ai"
        if entry.get("reviewed_at"):
            return "manual"
        return ""

    def _is_review_current(self, cid: str, entry: dict[str, Any] | None = None) -> bool:
        """审核结论是否对当前卡片版本仍然有效（人工复核与 AI 复核同等有效）。"""
        entry = entry if isinstance(entry, dict) else self._card_review_entry(cid)
        status = str(entry.get("review_status") or "").strip()
        if status not in ("approved", "rejected"):
            return False
        cv = self.card_versions.get(cid, "")
        ai = entry.get("ai_review") if isinstance(entry.get("ai_review"), dict) else {}
        reviewed_cv = str(entry.get("card_version") or ai.get("card_version") or "")
        # 卡片内容/版本变化后，旧审核结论自动失效，等待重新审核。
        if cv and reviewed_cv and reviewed_cv != cv:
            return False
        return bool(self._review_source(entry))

    def _card_review_status(self, cid: str) -> str:
        if cid not in self.cards_by_id:
            return "missing"
        entry = self._card_review_entry(cid)
        status = str(entry.get("review_status") or "").strip()
        if status in ("approved", "rejected"):
            return status if self._is_review_current(cid, entry) else "pending"
        if status:
            return status
        return "pending"

    def _card_job(self, cid: str) -> dict[str, Any]:
        job = (self.admin.get("card_jobs") or {}).get(cid)
        return dict(job) if isinstance(job, dict) else {}

    def _kp_auto_generate(self, pid: str) -> bool:
        """是否允许自动为该知识点生成知识卡/微课。

        CLOUDFACTORY_AUTO_GENERATE_ALL=1（默认）时全量知识点自动生成，
        不再受导入点位 `auto_generate=false` 限制；设 0 可恢复按需分批模式。
        """
        if getattr(self.cfg, "auto_generate_all", True):
            return True
        kp = self.kps_by_id.get(pid) or {}
        if kp.get("auto_generate") is True:
            return True
        if kp.get("auto_generate") is False:
            return False
        meta = kp.get("meta") if isinstance(kp.get("meta"), dict) else {}
        return meta.get("auto_generate") is not False

    def _graph_summary(self) -> dict[str, Any]:
        kg_dir = KNOWLEDGE / "kgraph"
        try:
            stamp = (
                (kg_dir / "nodes.json").stat().st_mtime_ns,
                (kg_dir / "edges.json").stat().st_mtime_ns,
                (kg_dir / "extra_nodes.json").stat().st_mtime_ns,
                (kg_dir / "candidates" / "edges.jsonl").stat().st_mtime_ns,
                str(self.admin.get("updated_at") or ""),
            )
        except OSError:
            stamp = None
        cached = getattr(self, "_graph_summary_cache", None)
        if isinstance(cached, tuple) and cached[0] == stamp and stamp is not None:
            return copy.deepcopy(cached[1])
        nodes = read_json(KNOWLEDGE / "kgraph" / "nodes.json", [])
        edges = read_json(KNOWLEDGE / "kgraph" / "edges.json", [])
        extra_nodes = read_json(KNOWLEDGE / "kgraph" / "extra_nodes.json", [])
        node_list = nodes if isinstance(nodes, list) else []
        edge_list = edges if isinstance(edges, list) else []
        extra_list = extra_nodes if isinstance(extra_nodes, list) else []
        candidates = kg_review_ops.load_candidates(self._kg_candidates_file())
        cstats = kg_review_ops.candidate_stats(
            candidates, self._kg_admin_state().get("decisions")
        )
        by_status = cstats.get("by_status") if isinstance(cstats.get("by_status"), dict) else {}
        result = {
            "nodes": len(node_list),
            "extra_nodes": len(extra_list),
            "edges": len(edge_list),
            "reviewed_edges": sum(
                1 for e in edge_list
                if isinstance(e, dict) and str(e.get("review") or "") in {"ai_reviewed", "human_reviewed"}
            ),
            "candidates_total": int(cstats.get("total") or 0),
            "candidates_pending": int(by_status.get("pending") or 0),
        }
        if stamp is not None:
            self._graph_summary_cache = (stamp, copy.deepcopy(result))
        return result

    def overview(self) -> dict[str, Any]:
        with self.knowledge_lock:
            review_counts = {"pending": 0, "approved": 0, "rejected": 0, "missing": 0}
            for pid in self.kps_order:
                st = self._card_review_status(pid)
                review_counts[st] = review_counts.get(st, 0) + 1
            jobs = self.admin.get("card_jobs") or {}
            job_counts: dict[str, int] = {}
            for job in jobs.values():
                if isinstance(job, dict):
                    st = str(job.get("status") or "unknown")
                    job_counts[st] = job_counts.get(st, 0) + 1
            lessons = self.catalog.get("lessons") or []
            video_stats = self._video_stats(
                [l for l in lessons if isinstance(l, dict)],
                self.state.get("lessons") or {},
                list(status_snapshot().get("current") or []),
            )
            knowledge_lessons = [
                l for l in lessons
                if isinstance(l, dict)
                and str(l.get("content_type") or "knowledge") != "problem"
                and not l.get("deleted")
            ]
            published = sum(1 for l in knowledge_lessons if l.get("published"))
            uploaded = sum(1 for l in knowledge_lessons if l.get("uploaded"))
            state_rows = self.state.get("lessons") or {}
            status = status_snapshot()
        graph = self._graph_summary()
        graph["base_kps"] = len(self.kps_order)
        return {
            "status": status,
            "counts": {
                "kps": len(self.kps_order),
                "cards": len(self.cards_by_id),
                "graph": graph,
                "review": review_counts,
                "card_jobs": job_counts,
                # 兼容旧字段：lessons/published/draft/uploaded 统计知识点微课。
                "lessons": len(knowledge_lessons),
                "published": published,
                "draft": max(0, len(knowledge_lessons) - published),
                "uploaded": uploaded,
                "knowledge_lessons": len(knowledge_lessons),
                "problem_lessons": video_stats.get("problem", 0),
                "video": video_stats,
                "lessons_done": sum(
                    1 for v in state_rows.values()
                    if isinstance(v, dict) and v.get("status") == "done"
                ),
                "lessons_failed": sum(
                    1 for v in state_rows.values()
                    if isinstance(v, dict) and v.get("status") in ("failed", "dead")
                ),
            },
            "admin": {
                "new_kps": len(self.admin.get("kps") or {}),
                "card_overrides": sum(
                    1 for v in (self.admin.get("cards") or {}).values()
                    if isinstance(v, dict) and isinstance(v.get("card"), dict)
                ),
            },
        }

    def list_kps(
        self,
        *,
        q: str = "",
        subject: str = "",
        status: str = "",
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        ql = q.strip().lower()
        rows: list[dict[str, Any]] = []
        with self.knowledge_lock:
            for pid in self.kps_order:
                kp = self.kps_by_id.get(pid)
                if not kp:
                    continue
                subj = str(kp.get("subject") or "")
                if subject and subj != subject:
                    continue
                card = self.cards_by_id.get(pid)
                review_status = self._card_review_status(pid)
                if status:
                    if status == "with_card" and card is None:
                        continue
                    elif status == "no_card" and card is not None:
                        continue
                    elif status in ("pending", "approved", "rejected", "missing") and review_status != status:
                        continue
                if ql:
                    hay = " ".join(
                        str(kp.get(k) or "")
                        for k in ("id", "title", "grade", "chapter", "definition_hint")
                    ).lower()
                    if ql not in hay:
                        continue
                job = self._card_job(pid)
                rows.append(
                    {
                        "id": pid,
                        "subject": subj,
                        "stage": kp.get("stage", ""),
                        "grade": kp.get("grade", ""),
                        "chapter": kp.get("chapter", ""),
                        "title": kp.get("title", ""),
                        "definition_hint": kp.get("definition_hint", ""),
                        "priority": kp.get("priority", ""),
                        "exam_weight": kp.get("exam_weight", ""),
                        "source": kp.get("source", ""),
                        "review": kp.get("review", "seed"),
                        "auto_generate": self._kp_auto_generate(pid),
                        "has_card": card is not None,
                        "card_review": review_status,
                        "review_source": str(self._card_review_entry(pid).get("review_source") or ("ai" if self._card_review_entry(pid).get("ai_review") else "")),
                        "ai_verdict": str((self._card_review_entry(pid).get("ai_review") or {}).get("verdict") or ""),
                        "card_version": self.card_versions.get(pid, ""),
                        "job_status": job.get("status", ""),
                        "job_error": job.get("error", ""),
                        "override": pid in (self.admin.get("kps") or {}),
                    }
                )
        total = len(rows)
        return {
            "total": total,
            "offset": offset,
            "limit": limit,
            "items": rows[offset : offset + limit],
        }

    def save_kp(self, cid: str | None, payload: dict[str, Any]) -> dict[str, Any]:
        with self.knowledge_lock:
            pid = str(cid or payload.get("id") or "").strip()
            if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,80}$", pid):
                raise ValueError("知识点 ID 不合法（只能字母/数字/下划线/连字符，2-81 位）")
            existing = self.kps_by_id.get(pid)
            if cid is None and existing is not None:
                raise ValueError(f"知识点 ID 已存在：{pid}")
            if cid is not None and existing is None:
                raise ValueError(f"知识点不存在：{pid}")
            base = copy.deepcopy(existing) if existing else {}
            for key in ("subject", "stage", "grade", "chapter", "title", "definition_hint",
                        "priority", "source"):
                if key in payload and payload.get(key) is not None:
                    base[key] = str(payload.get(key) or "").strip()
            if "exam_weight" in payload:
                try:
                    base["exam_weight"] = int(payload.get("exam_weight") or 2)
                except Exception:
                    raise ValueError("exam_weight 必须是数字")
            if "prerequisites" in payload:
                prereq = payload.get("prerequisites") or []
                if isinstance(prereq, str):
                    prereq = [x.strip() for x in prereq.replace("，", ",").split(",") if x.strip()]
                if not isinstance(prereq, list):
                    raise ValueError("prerequisites 必须是数组")
                base["prerequisites"] = [str(x).strip() for x in prereq if str(x).strip()]
            if "visual_needs" in payload:
                vn = payload.get("visual_needs") or []
                if isinstance(vn, str):
                    vn = [x.strip() for x in vn.replace("，", ",").split(",") if x.strip()]
                if not isinstance(vn, list):
                    raise ValueError("visual_needs 必须是数组")
                base["visual_needs"] = [str(x).strip() for x in vn if str(x).strip()] or ["flow"]
            for key in ("subject", "grade", "chapter", "title"):
                if not str(base.get(key) or "").strip():
                    raise ValueError(f"缺少必填字段：{key}")
            base["id"] = pid
            base.setdefault("stage", "senior" if any(k in str(base.get("grade")) for k in ("必修", "选择性")) else "junior")
            base.setdefault("visual_needs", ["flow"])
            base.setdefault("exam_weight", 2)
            base.setdefault("priority", "")
            base.setdefault("review", "seed")
            base.setdefault("source", "管理后台新增")
            prereq = base.get("prerequisites") or []
            known = set(self.kps_by_id)
            known.add(pid)
            bad = [x for x in prereq if x not in known or x == pid]
            if bad:
                raise ValueError(f"先修知识点不存在或指向自身：{bad}")
            self.admin.setdefault("kps", {})[pid] = base
            self.save_admin()
            self.reload_knowledge()
        self._schedule_snapshot_release(f"kp-save:{pid}")
        if pid not in self.cards_by_id:
            try:
                self.request_card_generation(pid)
            except Exception as exc:  # noqa: BLE001
                log(f"[kp] auto card queue failed {pid}: {exc}")
        return base

    def batch_generate_kps(
        self, *, subject: str = "", q: str = "", limit: int = 20
    ) -> dict[str, Any]:
        """按当前筛选为尚无知识卡的知识点分批开启生成（一次只入队一批）。"""
        batch_limit = max(1, min(200, int(limit or 20)))
        ql = str(q or "").strip().lower()
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        selected: list[str] = []
        with self.knowledge_lock:
            missing_ids = [
                pid
                for pid in self.kps_order
                if pid in self.kps_by_id and pid not in self.cards_by_id
            ]
            for pid in missing_ids:
                kp = self.kps_by_id.get(pid) or {}
                if subject and str(kp.get("subject") or "") != subject:
                    continue
                if ql:
                    hay = " ".join(
                        str(kp.get(k) or "")
                        for k in ("id", "title", "grade", "chapter", "definition_hint")
                    ).lower()
                    if ql not in hay:
                        continue
                job = self._card_job(pid)
                if job.get("status") in ("queued", "running"):
                    continue
                selected.append(pid)
                if len(selected) >= batch_limit:
                    break
            for pid in selected:
                overlay = self.admin.setdefault("kps", {}).setdefault(pid, {})
                overlay["auto_generate"] = True
                overlay["batch_queued_at"] = now
                job = self.admin.setdefault("card_jobs", {}).setdefault(pid, {})
                job.update({"status": "queued", "error": "", "updated_at": now})
            if selected:
                self.save_admin()
                self.reload_knowledge()
            # 已入队/运行中的不算“剩余可再点”；已生成卡的也不再缺卡。
            queued_ids = {
                pid
                for pid in missing_ids
                if self._card_job(pid).get("status") in ("queued", "running")
            }
            remaining = max(0, len(missing_ids) - len(queued_ids))
            total_missing = len(missing_ids)
            thread_started = self._card_job_thread_started
        if selected:
            if not thread_started:
                self.start_card_job_thread()
            else:
                for pid in selected:
                    self.card_job_queue.put(pid)
                log(f"[admin] batch queued {len(selected)} kp(s), remaining={remaining}")
        return {
            "ok": True,
            "queued": len(selected),
            "ids": selected,
            "remaining": remaining,
            "total_missing": total_missing,
            "batch_limit": batch_limit,
        }

    def card_detail(self, cid: str) -> dict[str, Any]:
        with self.knowledge_lock:
            kp = self.kps_by_id.get(cid)
            if not kp:
                raise KeyError(f"知识点不存在：{cid}")
            card = self.cards_by_id.get(cid)
            entry = (self.admin.get("cards") or {}).get(cid) or {}
            validation: list[str] = []
            if isinstance(card, dict):
                try:
                    from build_knowledge_cards import validate_card

                    validation = validate_card(card, kp, set(self.kps_by_id))
                except Exception as exc:  # noqa: BLE001
                    validation = [f"校验异常：{exc}"]
            return {
                "id": cid,
                "kp": copy.deepcopy(kp),
                "card": copy.deepcopy(card) if isinstance(card, dict) else None,
                "review_status": self._card_review_status(cid),
                "review_source": str(entry.get("review_source") or ("ai" if entry.get("ai_review") else "")),
                "review_note": str(entry.get("review_note") or ""),
                "reviewed_at": str(entry.get("reviewed_at") or ""),
                "ai_review": copy.deepcopy(entry.get("ai_review") or {}),
                "card_version": self.card_versions.get(cid, ""),
                "source": str(entry.get("source") or ("bundled" if cid in self._base_cards else "cloud_factory")),
                "job": self._card_job(cid),
                "validation": validation,
            }

    def save_card(self, cid: str, card: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(card, dict):
            raise ValueError("card 必须是 JSON 对象")
        with self.knowledge_lock:
            kp = self.kps_by_id.get(cid)
            if not kp:
                raise KeyError(f"知识点不存在：{cid}")
            card = copy.deepcopy(card)
            card["id"] = cid
            from build_knowledge_cards import validate_card

            errors = validate_card(card, kp, set(self.kps_by_id))
            hard = [e for e in errors if not e.startswith("警告:")]
            if hard:
                raise ValueError("卡片校验未通过：" + "；".join(hard[:10]))
            entry = self.admin.setdefault("cards", {}).setdefault(cid, {})
            entry["card"] = card
            entry["card_version"] = card_version_for_data(card)
            entry["review_status"] = "pending"
            entry["review_source"] = ""
            entry["review_note"] = ""
            entry["reviewed_at"] = ""
            entry["source"] = "admin_edit"
            entry.pop("ai_review", None)
            entry.pop("review_next_at", None)
            self.save_admin()
            self.reload_knowledge()
        self._schedule_snapshot_release(f"card-edit:{cid}")
        return self.card_detail(cid)

    def review_card(self, cid: str, action: str, note: str = "") -> dict[str, Any]:
        actions = {"approve": "approved", "reject": "rejected", "reset": "pending"}
        if action not in actions:
            raise ValueError("action 必须是 approve / reject / reset")
        with self.knowledge_lock:
            if cid not in self.cards_by_id:
                raise ValueError("该知识点还没有知识卡，不能审核")
            card = self.cards_by_id.get(cid) or {}
            cv = self.card_versions.get(cid) or card_version_for_data(card)
            now = time.strftime("%Y-%m-%d %H:%M:%S")
            entry = self.admin.setdefault("cards", {}).setdefault(cid, {})
            entry["review_status"] = actions[action]
            entry["review_note"] = str(note or "")[:1000]
            entry["card_version"] = cv
            entry.pop("review_next_at", None)
            entry.pop("ai_review_error", None)
            if action == "reset":
                entry["review_source"] = ""
                entry["reviewed_at"] = ""
                entry.pop("ai_review", None)
            else:
                approved = action == "approve"
                entry["review_source"] = "manual"
                entry["reviewed_at"] = now
                summary = str(note or "").strip() or (
                    "管理员人工复核通过" if approved else "管理员人工复核驳回"
                )
                entry["ai_review"] = {
                    "verdict": "pass" if approved else "fail",
                    "summary": summary,
                    "issues": [],
                    "recalc": "",
                    "schema_issues": [],
                    "model": "manual-review",
                    "card_version": cv,
                    "reviewed_at": now,
                    "manual": True,
                    "manual_action": action,
                }
            self.save_admin()
        try:
            self.auto_publish_catalog()
            self._refresh_review_status()
        except Exception as exc:  # noqa: BLE001
            log(f"[review] auto publish after manual review failed {cid}: {exc}")
        self._schedule_snapshot_release(f"manual-card-{action}:{cid}")
        return self.card_detail(cid)

    async def _generate_card_for_kp(
        self, kp: dict[str, Any], fix_issues: str | None = None
    ) -> dict[str, Any]:
        from build_knowledge_cards import build_prompt, generate_one, validate_card

        point = copy.deepcopy(kp)
        point.setdefault("visual_needs", ["flow"])
        if not point["visual_needs"]:
            point["visual_needs"] = ["flow"]
        point.setdefault("exam_weight", 2)
        point.setdefault("prerequisites", [])
        point.setdefault("definition_hint", "")
        with self.knowledge_lock:
            # build_prompt only reads id/subject/title; a shallow snapshot avoids
            # copying all ~5k points on every generation call.
            index_points = dict(self.kps_by_id)
        prompt = build_prompt(point, index_points)
        textbook_block, textbook_refs = self._textbook_prompt_block(point)
        if textbook_block:
            prompt = prompt + "\n\n" + textbook_block
        known = set(index_points)
        problems: list[str] = []
        card: dict[str, Any] | None = None
        first_fix = fix_issues
        for attempt in range(2):
            card = await generate_one(
                point,
                prompt,
                verify=False,
                fix_issues=(first_fix if attempt == 0 and first_fix else ("；".join(problems) if problems else None)),
            )
            problems = [e for e in validate_card(card, point, known) if not e.startswith("警告:")]
            if not problems:
                break
        if problems:
            raise ValueError("知识卡自动校验未通过：" + "；".join(problems[:8]))
        assert card is not None
        card["review"] = "seed"
        card.setdefault("meta", {})
        card["meta"]["generated_by"] = f"cloudbase:{self.cfg.model}"
        card["meta"]["generated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        card["meta"]["generated_via"] = "cloud-factory-auto"
        if textbook_refs:
            card["meta"]["textbook_refs"] = textbook_refs
            card["meta"]["textbook_grounded"] = True
        return card

    def request_card_generation(self, cid: str) -> dict[str, Any]:
        with self.knowledge_lock:
            if cid not in self.kps_by_id:
                raise KeyError(f"知识点不存在：{cid}")
            existing_job = self._card_job(cid)
            if existing_job.get("status") in ("queued", "running"):
                return existing_job
            attempts = int(existing_job.get("attempts") or 0)
            job = {
                "status": "queued",
                "error": "",
                "attempts": attempts,
                "next_retry_at": 0,
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            self.admin.setdefault("card_jobs", {})[cid] = job
            self.save_admin()
        self.card_job_queue.put(cid)
        log(f"[card-job] queued {cid}")
        return job

    def _enqueue_card_generation_batch(self, cids: list[str]) -> list[str]:
        """批量登记并投递生成任务：一次 save_admin，避免上千点位逐条上传。"""
        queued: list[str] = []
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with self.knowledge_lock:
            jobs = self.admin.setdefault("card_jobs", {})
            for cid in cids:
                if cid not in self.kps_by_id:
                    continue
                existing = jobs.get(cid) if isinstance(jobs.get(cid), dict) else {}
                if existing.get("status") in ("queued", "running"):
                    continue
                jobs[cid] = {
                    "status": "queued",
                    "error": "",
                    "attempts": int(existing.get("attempts") or 0),
                    "next_retry_at": 0,
                    "updated_at": now,
                }
                queued.append(str(cid))
            if queued:
                self.save_admin()
        for cid in queued:
            self.card_job_queue.put(cid)
        return queued

    def _mark_card_job(
        self,
        cid: str,
        *,
        status: str,
        error: str = "",
        attempts: int | None = None,
        next_retry_at: float = 0,
    ) -> None:
        with self.knowledge_lock:
            job = self.admin.setdefault("card_jobs", {}).setdefault(cid, {})
            if attempts is not None:
                job["attempts"] = int(attempts)
            job["status"] = status
            job["error"] = str(error or "")[:1000]
            job["next_retry_at"] = float(next_retry_at or 0)
            job["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self.save_admin()

    def _card_job_loop(self) -> None:
        while True:
            cid = self.card_job_queue.get()
            try:
                with self.knowledge_lock:
                    job = (self.admin.get("card_jobs") or {}).get(cid)
                    if not isinstance(job, dict) or job.get("status") != "queued":
                        continue
                    job["status"] = "running"
                    prior_attempts = int(job.get("attempts") or 0)
                    prior_error = str(job.get("error") or "")
                    job["error"] = ""
                    job["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    kp = copy.deepcopy(self.kps_by_id.get(cid))
                    self.save_admin()
                if not kp:
                    raise ValueError("知识点不存在")
                log(f"[card-job] generating {cid} {kp.get('title','')} attempt={prior_attempts + 1}")
                fix_issues = prior_error[:1200] if prior_attempts > 0 and prior_error else None
                card = asyncio.run(self._generate_card_for_kp(kp, fix_issues=fix_issues))
                cv = card_version_for_data(card)
                with self.knowledge_lock:
                    entry = self.admin.setdefault("cards", {}).setdefault(cid, {})
                    entry["card"] = card
                    entry["card_version"] = cv
                    entry["source"] = "cloud_factory"
                    entry["review_status"] = "pending"
                    entry["review_note"] = ""
                    entry["reviewed_at"] = ""
                    entry["review_next_at"] = time.time() + 300
                    entry.pop("ai_review", None)
                    self.save_admin()
                    self.reload_knowledge()
                # 生成即自动 AI 审核；失败会带问题自动重写一次。
                review_status = asyncio.run(
                    self._review_card_entry(cid, store_card_on_fail=True, allow_repair=True)
                )
                if review_status == "approved":
                    self._mark_card_job(cid, status="done", error="", attempts=0, next_retry_at=0)
                else:
                    entry = self._card_review_entry(cid)
                    err = str(entry.get("review_note") or "AI 审核未通过")
                    attempts = prior_attempts + 1
                    retry_at = 0.0
                    if attempts < self.cfg.card_max_attempts:
                        retry_at = time.time() + min(1800, 60 * attempts)
                    self._mark_card_job(
                        cid, status="failed", error=err, attempts=attempts,
                        next_retry_at=retry_at,
                    )
                self.auto_publish_catalog()
                log(f"[card-job] done {cid} review={review_status}")
            except Exception as exc:  # noqa: BLE001
                detail = f"{type(exc).__name__}: {exc}"[:1000]
                try:
                    with self.knowledge_lock:
                        job = (self.admin.get("card_jobs") or {}).get(cid)
                        attempts = int((job or {}).get("attempts") or 0) + 1
                    retry_at = 0.0
                    if attempts < self.cfg.card_max_attempts:
                        retry_at = time.time() + min(1800, 60 * attempts)
                    self._mark_card_job(
                        cid, status="failed", error=detail, attempts=attempts,
                        next_retry_at=retry_at,
                    )
                except Exception:  # noqa: BLE001
                    pass
                log(f"[card-job] failed {cid}: {detail}")
            finally:
                self.card_job_queue.task_done()

    def start_card_job_thread(self) -> None:
        with self.knowledge_lock:
            if self._card_job_thread_started:
                return
            self._card_job_thread_started = True
            pending: list[str] = []
            for cid, job in (self.admin.get("card_jobs") or {}).items():
                if isinstance(job, dict) and job.get("status") in ("queued", "running"):
                    job["status"] = "queued"
                    job["error"] = ""
                    pending.append(str(cid))
            if pending:
                self.save_admin()
        for idx in range(max(1, int(getattr(self.cfg, "card_job_workers", 2) or 2))):
            threading.Thread(
                target=self._card_job_loop, daemon=True, name=f"card-jobs-{idx}"
            ).start()
        for cid in pending:
            self.card_job_queue.put(cid)

    # ---------- AI 自动审核（无人值守） ----------
    async def _ai_review_card(self, card: dict[str, Any], kp: dict[str, Any]) -> dict[str, Any]:
        """Independent AI reviewer: checks science, examples, level and hints."""
        from build_knowledge_cards import extract_json
        from deeptutor.services.llm.config import get_llm_config
        from deeptutor.services.llm.factory import complete_with_config
        from review_knowledge_cards import build_review_prompt

        with self.knowledge_lock:
            prereq_map = {
                pid: str((self.kps_by_id.get(pid) or {}).get("title") or pid)
                for pid in (card.get("prerequisites") or [])
            }
        prompt = build_review_prompt(card, kp, prereq_map)
        config = get_llm_config()
        config.reasoning_effort = "low"
        system = "You are a meticulous K12 curriculum reviewer. Always respond in JSON."
        last_error = ""
        for attempt in range(2):
            reply = await complete_with_config(
                config, prompt, system_prompt=system, max_tokens=8000
            )
            if not str(reply or "").strip():
                reply = await complete_with_config(
                    config, prompt, system_prompt=system, max_tokens=16000
                )
            data = extract_json(str(reply or ""))
            if isinstance(data, dict) and str(data.get("verdict") or "") in ("pass", "warn", "fail"):
                data["model"] = str(getattr(config, "model", self.cfg.model) or self.cfg.model)
                data["reviewed_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                return data
            last_error = "reviewer returned invalid JSON"
            prompt = prompt + "\n\n上一次输出不是合法 JSON；请只输出要求的 JSON 对象。"
        raise ValueError(last_error or "AI 复核失败")

    @staticmethod
    def _evaluate_ai_review(
        validation: list[str], result: dict[str, Any]
    ) -> tuple[bool, str]:
        hard = [e for e in validation if not str(e).startswith("警告:")]
        if hard:
            return False, "硬校验未通过：" + "；".join(hard[:8])
        verdict = str(result.get("verdict") or "fail")
        issues = result.get("issues") if isinstance(result.get("issues"), list) else []
        high = [
            i for i in issues
            if isinstance(i, dict) and str(i.get("severity") or "").lower() == "high"
        ]
        if verdict == "fail":
            summary = str(result.get("summary") or "AI 判定 fail")
            return False, f"AI 复核 fail：{summary}"
        if high:
            descs = "；".join(str(i.get("desc") or "")[:160] for i in high[:4])
            return False, f"AI 复核发现高危问题：{descs}"
        summary = str(result.get("summary") or "").strip()
        if verdict == "warn" and summary:
            return True, f"AI 复核通过（有提醒）：{summary}"
        return True, summary or "AI 复核通过"

    @staticmethod
    def _review_issue_text(validation: list[str], result: dict[str, Any]) -> str:
        parts: list[str] = []
        hard = [e for e in validation if not str(e).startswith("警告:")]
        for e in hard[:8]:
            parts.append(f"- {e}")
        for i in (result.get("issues") or []):
            if not isinstance(i, dict):
                continue
            if str(i.get("severity") or "").lower() in ("high", "mid"):
                parts.append(
                    f"- [{i.get('severity')}/{i.get('field')}] {i.get('desc')}"
                )
        recalc = str(result.get("recalc") or "").strip()
        if recalc:
            parts.append("- 复核重算依据：" + recalc[:600])
        return "\n".join(parts) or "上一版 AI 复核未通过，请重写并自查科学性与例题计算。"

    async def _review_card_entry(
        self,
        cid: str,
        *,
        store_card_on_fail: bool = False,
        allow_repair: bool = True,
    ) -> str:
        """Review one card; repair via LLM if needed; persist result in admin overlay."""
        from build_knowledge_cards import validate_card

        with self.knowledge_lock:
            kp_raw = self.kps_by_id.get(cid)
            card_raw = self.cards_by_id.get(cid)
            if not kp_raw or not card_raw:
                return "missing"
            kp = copy.deepcopy(kp_raw)
            card = copy.deepcopy(card_raw)
            original_cv = self.card_versions.get(cid) or card_version_for_data(card)
            known = set(self.kps_by_id)
        working_card = card
        working_cv = original_cv
        validation = validate_card(working_card, kp, known)
        result: dict[str, Any] | None = None
        cached = None
        try:
            from review_knowledge_cards import card_fingerprint

            rec = self._seed_review_cache.get(cid)
            if (
                isinstance(rec, dict)
                and rec.get("fp") == card_fingerprint(working_card)
                and isinstance(rec.get("result"), dict)
                and rec["result"].get("verdict") in ("pass", "warn", "fail")
            ):
                cached = copy.deepcopy(rec["result"])
                cached.setdefault("model", "cached-ai-review")
                cached["cache_source"] = "seed-ai-review"
                cached["reviewed_at"] = str(rec.get("ts") or time.strftime("%Y-%m-%d %H:%M:%S"))
        except Exception:  # noqa: BLE001
            cached = None
        if cached is not None:
            result = cached
        else:
            try:
                result = await self._ai_review_card(working_card, kp)
            except Exception as exc:  # noqa: BLE001
                detail = f"{type(exc).__name__}: {exc}"[:600]
                with self.knowledge_lock:
                    entry = self.admin.setdefault("cards", {}).setdefault(cid, {})
                    entry["review_next_at"] = time.time() + 60
                    entry["ai_review_error"] = detail
                    if entry.get("review_status") not in ("approved", "rejected"):
                        entry["review_status"] = "pending"
                    self.save_admin(upload=False)
                log(f"[ai-review] {cid} reviewer error (will retry): {detail}")
                return "pending"

        approved, note = self._evaluate_ai_review(validation, result)
        # 失败时自动带问题重写一次（base 卡与生成卡都适用），仍失败才标 AI 驳回。
        if not approved and allow_repair:
            issues_text = self._review_issue_text(validation, result)
            log(f"[ai-review] {cid} not passed, auto-repairing: {note[:180]}")
            try:
                repaired = await self._generate_card_for_kp(kp, fix_issues=issues_text)
                rep_validation = validate_card(repaired, kp, known)
                rep_result = await self._ai_review_card(repaired, kp)
                rep_approved, rep_note = self._evaluate_ai_review(rep_validation, rep_result)
                working_card = repaired
                working_cv = card_version_for_data(repaired)
                validation = rep_validation
                result = rep_result
                approved, note = rep_approved, rep_note
                if approved:
                    note = "自动重写后" + note
            except Exception as exc:  # noqa: BLE001
                log(f"[ai-review] {cid} auto-repair failed: {type(exc).__name__}: {exc}")

        now = time.strftime("%Y-%m-%d %H:%M:%S")
        status = "approved" if approved else "rejected"
        ai_payload = {
            "verdict": str((result or {}).get("verdict") or "fail"),
            "summary": str((result or {}).get("summary") or ""),
            "issues": copy.deepcopy((result or {}).get("issues") or []),
            "recalc": str((result or {}).get("recalc") or ""),
            "schema_issues": copy.deepcopy(validation),
            "model": str((result or {}).get("model") or self.cfg.model),
            "card_version": working_cv,
            "reviewed_at": now,
        }
        with self.knowledge_lock:
            # 防止审核期间卡片被并发修改：版本不一致就丢弃本次结果，稍后重审。
            current_cv = self.card_versions.get(cid) or ""
            if current_cv and original_cv and current_cv != original_cv and working_cv == original_cv:
                return "pending"
            entry = self.admin.setdefault("cards", {}).setdefault(cid, {})
            base_card = self._base_cards.get(cid)
            if approved or store_card_on_fail:
                if base_card is not None and working_card == base_card:
                    entry.pop("card", None)
                else:
                    entry["card"] = working_card
                entry["card_version"] = working_cv
                entry["source"] = str(entry.get("source") or ("bundled" if cid in self._base_cards else "cloud_factory"))
            else:
                entry["card_version"] = original_cv
            entry["review_status"] = status
            entry["review_source"] = "ai"
            entry["review_note"] = note[:1200]
            entry["reviewed_at"] = now
            entry["ai_review"] = ai_payload
            entry.pop("review_next_at", None)
            entry.pop("ai_review_error", None)
            if status == "approved":
                job = (self.admin.get("card_jobs") or {}).get(cid)
                if isinstance(job, dict) and job.get("status") in ("failed", "queued", "running"):
                    job.update({
                        "status": "done",
                        "error": "",
                        "attempts": 0,
                        "next_retry_at": 0,
                        "updated_at": now,
                    })
            self.save_admin(upload=False)
            if entry.get("card") is not None:
                self.reload_knowledge()
        log(
            f"[ai-review] {cid} {status} verdict={ai_payload['verdict']} "
            f"{note[:160]}"
        )
        self._schedule_snapshot_release(f"ai-review-{status}:{cid}")
        return status

    async def _review_batch(self, ids: list[str]) -> None:
        await asyncio.gather(
            *[self._review_card_entry(cid) for cid in ids],
            return_exceptions=True,
        )

    def pending_review_ids(self) -> list[str]:
        now = time.time()
        with self.knowledge_lock:
            catalog_ids = {
                str(e.get("lesson_id") or "")
                for e in (self.catalog.get("lessons") or [])
                if isinstance(e, dict)
                and str(e.get("content_type") or "knowledge") != "problem"
            }
            state_rows = self.state.get("lessons") or {}
            catalog_by_card: dict[str, dict[str, Any]] = {}
            for e in (self.catalog.get("lessons") or []):
                if (
                    isinstance(e, dict)
                    and e.get("card_id")
                    and str(e.get("content_type") or "knowledge") != "problem"
                    and not e.get("deleted")
                ):
                    catalog_by_card[str(e["card_id"])] = e
            rows: list[tuple[int, int, int, str]] = []
            for idx, cid in enumerate(self.kps_order):
                if cid not in self.cards_by_id:
                    continue
                card = self.cards_by_id.get(cid) or {}
                cv = self.card_versions.get(cid) or card_version_for_data(card)
                entry = self._card_review_entry(cid)
                status = self._card_review_status(cid)
                ai = entry.get("ai_review") if isinstance(entry.get("ai_review"), dict) else {}
                if status in ("approved", "rejected") and self._is_review_current(cid, entry):
                    continue
                if float(entry.get("review_next_at") or 0) > now:
                    continue
                row = state_rows.get(cid) or {}
                cat_entry = catalog_by_card.get(cid) or {}
                has_done_lesson = (
                    row.get("status") == "done" and f"{cid}:standard" in catalog_ids
                )
                needs_cloud_publish = bool(cat_entry.get("uploaded")) and not bool(cat_entry.get("published"))
                # 优先：缺微课的卡（尽快补齐）→ 已上传待自动发布的卡 → 其余。
                if not has_done_lesson:
                    rank = 0
                elif needs_cloud_publish:
                    rank = 1
                else:
                    rank = 2
                rows.append((rank, _card_priority_rank(card), idx, cid))
            rows.sort()
            return [cid for _, _, _, cid in rows]

    def _refresh_review_status(self) -> None:
        with self.knowledge_lock:
            counts = {"pending": 0, "approved": 0, "rejected": 0, "missing": 0}
            for pid in self.kps_order:
                st = self._card_review_status(pid)
                counts[st if st in counts else "pending"] += 1
            published = sum(
                1 for l in (self.catalog.get("lessons") or [])
                if isinstance(l, dict)
                and str(l.get("content_type") or "knowledge") != "problem"
                and not l.get("deleted")
                and l.get("published")
            )
        set_status(
            review_pending=counts["pending"],
            review_approved=counts["approved"],
            review_rejected=counts["rejected"],
            published=published,
        )

    def auto_publish_catalog(self) -> int:
        """Auto-publish uploaded lessons whose card passed AI review (and matches version)."""
        if not self.cfg.publish:
            return 0
        changed = 0
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with self.knowledge_lock:
            for entry in self.catalog.get("lessons") or []:
                if not isinstance(entry, dict):
                    continue
                # 已删除（软删除）与题目课件不走知识卡自动发布逻辑：
                # 题目课件由自己的审核/管理动作控制，且同样带关联 card_id。
                if entry.get("deleted") or entry.get("manual_unpublished"):
                    continue
                if str(entry.get("content_type") or "knowledge") == "problem":
                    continue
                cid = str(entry.get("card_id") or "")
                if "textbook_status" not in entry:
                    # 存量课件的教材紧扣度标记：有教材证据但尚未审计 → unverified；
                    # 无匹配教材证据（如地理/未对齐知识点）→ no_evidence。存量不因此被下架。
                    legacy_refs = self.textbook_refs_for({"id": cid}) if cid else []
                    entry["textbook_status"] = "unverified" if legacy_refs else "no_evidence"
                    entry["textbook_publish_allowed"] = True
                    changed += 1
                approved = cid in self.cards_by_id and self._card_review_status(cid) == "approved"
                grounding_ok = bool(entry.get("textbook_publish_allowed", True))
                cv = str(entry.get("card_version") or "")
                cur_cv = self.card_versions.get(cid) or ""
                # 旧版本云端生成卡未落盘 knowledge/cards，打包脚本把 card_version 记成
                # "unknown"，导致已生成课件永远对不上版本而停在 draft。用 state.json
                # 里该课件生成时记录的真实 card_version 自愈一次。
                if (not cv or cv == "unknown") and cur_cv:
                    st_cv = str(((self.state.get("lessons") or {}).get(cid) or {}).get("card_version") or "")
                    if st_cv and st_cv != "unknown":
                        cv = st_cv
                        entry["card_version"] = st_cv
                    elif approved:
                        # 无 state 记录时，对已审核通过的旧草稿按当前卡版本补齐
                        cv = cur_cv
                        entry["card_version"] = cur_cv
                version_ok = (not cv) or (not cur_cv) or cv == cur_cv
                want = bool(entry.get("uploaded")) and approved and version_ok and grounding_ok
                if want:
                    if not entry.get("published") or entry.get("status") != "published":
                        entry["published"] = True
                        entry["status"] = "published"
                        entry.setdefault("published_at", now)
                        entry["auto_published"] = True
                        changed += 1
                elif entry.get("published"):
                    entry["published"] = False
                    entry["status"] = "draft"
                    entry["unpublished_reason"] = (
                        "textbook_grounding" if not grounding_ok
                        else ("card_review" if not approved else "card_version_changed")
                    )
                    changed += 1
            if changed:
                self.save_catalog()
        if changed:
            log(f"[auto-publish] updated {changed} lesson(s)")
            self._refresh_review_status()
        return changed

    def _auto_queue_missing_cards(self) -> None:
        """无人值守补投递：缺卡点位 + AI 驳回/失败且仍可重试的点位。

        每轮最多补 `card_queue_batch` 个（默认 5000=一次全量入队），批量写一次
        admin.json，避免对数千知识点逐个上传。失败/驳回按 `card_max_attempts`
        指数退避重试，人工手动驳回（review_source=manual）不会被自动覆盖。
        """
        now = time.time()
        batch_limit = max(1, int(getattr(self.cfg, "card_queue_batch", 5000) or 5000))
        selected: list[tuple[int, int, str]] = []
        with self.knowledge_lock:
            jobs = self.admin.get("card_jobs") or {}
            for idx, pid in enumerate(self.kps_order):
                if pid not in self.kps_by_id:
                    continue
                job = jobs.get(pid) if isinstance(jobs.get(pid), dict) else {}
                status = str(job.get("status") or "")
                if status in ("queued", "running"):
                    continue
                attempts = int(job.get("attempts") or 0)
                if attempts >= self.cfg.card_max_attempts:
                    continue
                if float(job.get("next_retry_at") or 0) > now:
                    continue
                if pid not in self.cards_by_id:
                    if not self._kp_auto_generate(pid):
                        continue
                    selected.append((0, idx, pid))
                    continue
                entry = self._card_review_entry(pid)
                if self._card_review_status(pid) == "rejected" and self._review_source(entry) != "manual":
                    selected.append((1, idx, pid))
                if len(selected) >= batch_limit:
                    break
            selected.sort()
            batch = [pid for _, _, pid in selected[:batch_limit]]
        if not batch:
            return
        try:
            queued = self._enqueue_card_generation_batch(batch)
            if queued:
                log(f"[ai-review] auto queued cards: {len(queued)} (batch={batch_limit})")
        except Exception as exc:  # noqa: BLE001
            log(f"[ai-review] auto generate queue failed: {type(exc).__name__}: {exc}")

    def _auto_review_loop(self) -> None:
        log("[ai-review] background auto-review thread started")
        while True:
            try:
                self._auto_queue_missing_cards()
                ids = self.pending_review_ids()
                self._refresh_review_status()
                if not ids:
                    set_status(review_state="idle", review_current=[], review_pending=0)
                    self.auto_publish_catalog()
                    time.sleep(20)
                    continue
                batch = ids[: self.cfg.review_concurrency]
                set_status(
                    review_state="running",
                    review_current=batch,
                    review_pending=len(ids),
                )
                asyncio.run(self._review_batch(batch))
                self.save_admin()
                self.auto_publish_catalog()
                self._refresh_review_status()
                time.sleep(1)
            except Exception as exc:  # noqa: BLE001
                log(f"[ai-review] loop error: {type(exc).__name__}: {exc}")
                set_status(review_state="error", review_current=[], last_error=str(exc)[:300])
                time.sleep(30)

    def start_auto_review_thread(self) -> None:
        with self.knowledge_lock:
            if getattr(self, "_review_thread_started", False):
                return
            self._review_thread_started = True
        threading.Thread(
            target=self._auto_review_loop, daemon=True, name="ai-auto-review"
        ).start()

    def list_lessons(
        self,
        *,
        q: str = "",
        status: str = "",
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        ql = q.strip().lower()
        with self.knowledge_lock:
            catalog_lessons = list(self.catalog.get("lessons") or [])
            state_rows = copy.deepcopy(self.state.get("lessons") or {})
            current = list(status_snapshot().get("current") or [])
        rows: list[dict[str, Any]] = []
        for entry in catalog_lessons:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("content_type") or "knowledge") == "problem":
                continue
            cid = str(entry.get("card_id") or "")
            row = state_rows.get(cid) or {}
            if row.get("status") == "running" or cid in current:
                st = "generating"
            elif entry.get("published"):
                st = "published"
            else:
                st = "draft"
            if status and st != status:
                continue
            if ql:
                hay = " ".join(
                    str(entry.get(k) or "")
                    for k in ("lesson_id", "title", "subject", "grade", "chapter", "card_id")
                ).lower()
                if ql not in hay:
                    continue
            rows.append(
                {
                    "lesson_id": entry.get("lesson_id", ""),
                    "card_id": cid,
                    "title": entry.get("title", ""),
                    "subject": entry.get("subject", ""),
                    "grade": entry.get("grade", ""),
                    "chapter": entry.get("chapter", ""),
                    "status": st,
                    "published": bool(entry.get("published")),
                    "uploaded": bool(entry.get("uploaded")),
                    "duration_s": entry.get("duration_s", 0),
                    "card_version": entry.get("card_version", ""),
                    "lesson_key": entry.get("lesson_key", ""),
                    "uploaded_at": entry.get("uploaded_at", ""),
                    "review_status": self._card_review_status(cid),
                }
            )
        rows.sort(key=lambda r: (r["subject"], r["grade"], r["card_id"]))
        total = len(rows)
        return {
            "total": total,
            "offset": offset,
            "limit": limit,
            "items": rows[offset : offset + limit],
        }

    def set_lesson_published(self, lesson_id: str, published: bool) -> dict[str, Any]:
        with self.knowledge_lock:
            for entry in self.catalog.get("lessons") or []:
                if isinstance(entry, dict) and entry.get("lesson_id") == lesson_id:
                    entry["published"] = bool(published)
                    entry["status"] = "published" if published else "draft"
                    if published:
                        entry["published_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                        entry.pop("manual_unpublished", None)
                        entry.pop("unpublished_reason", None)
                    else:
                        # Keep auto_publish_catalog from republishing this row
                        # on the next loop iteration.
                        entry["manual_unpublished"] = True
                        entry["unpublished_reason"] = "manual"
                    self.save_catalog()
                    return copy.deepcopy(entry)
        raise KeyError(f"课件不存在：{lesson_id}")

    def mark_lessons_uploaded(
        self,
        *,
        lesson_ids: list[str] | None = None,
        subject: str = "",
        source: str = "",
        limit: int = 500,
    ) -> dict[str, Any]:
        """修复历史 local_staging 课件 uploaded 标记（对象已在桶内但标记缺失）。

        仅管理员显式调用；调用前应已确认对应对象存在。修复后立即走自动发布。
        """
        wanted_ids = {str(x).strip() for x in (lesson_ids or []) if str(x).strip()}
        wanted_subject = str(subject or "").strip()
        wanted_source = str(source or "").strip()
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        marked: list[str] = []
        with self.knowledge_lock:
            for entry in self.catalog.get("lessons") or []:
                if not isinstance(entry, dict) or entry.get("deleted"):
                    continue
                if str(entry.get("content_type") or "knowledge") == "problem":
                    continue
                if wanted_ids and str(entry.get("lesson_id") or "") not in wanted_ids:
                    continue
                if wanted_subject and str(entry.get("subject") or "") != wanted_subject:
                    continue
                if wanted_source and str(entry.get("source") or "") != wanted_source:
                    continue
                if entry.get("uploaded"):
                    continue
                entry["uploaded"] = True
                entry["uploaded_at"] = now
                entry["uploaded_repaired_by"] = "admin:mark-uploaded"
                marked.append(str(entry.get("lesson_id") or ""))
                if len(marked) >= max(1, min(int(limit or 500), 5000)):
                    break
            if marked:
                self.save_catalog()
        published = self.auto_publish_catalog() if marked else 0
        if marked:
            log(f"[admin] repaired uploaded flag for {len(marked)} lesson(s), auto-published={published}")
        return {
            "ok": True,
            "marked": len(marked),
            "lesson_ids": marked[:50],
            "auto_published": published,
        }

    def requeue_unverified_lessons(self, *, limit: int = 50) -> dict[str, Any]:
        """存量教材审计补齐：把有教材证据但尚未审计的存量课件重新入队生成。"""
        limit = max(1, min(500, int(limit or 50)))
        queued: list[str] = []
        annotated = 0
        with self.knowledge_lock, self.catalog_lock:
            entries = self.catalog.get("lessons") or []
            remaining = 0
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                if entry.get("deleted") or str(entry.get("content_type") or "knowledge") == "problem":
                    continue
                cid = str(entry.get("card_id") or "")
                if not cid:
                    continue
                status = str(entry.get("textbook_status") or "")
                if not status:
                    refs = self.textbook_refs_for({"id": cid})
                    status = "unverified" if refs else "no_evidence"
                    entry["textbook_status"] = status
                    entry["textbook_publish_allowed"] = True
                    annotated += 1
                if status not in ("unverified", "requeued"):
                    continue
                if status == "requeued":
                    continue
                refs = self.textbook_refs_for({"id": cid})
                if not refs:
                    entry["textbook_status"] = "no_evidence"
                    continue
                if len(queued) >= limit:
                    remaining += 1
                    continue
                if cid not in self.cards_by_id or self._card_review_status(cid) == "rejected":
                    continue
                row = self.state.setdefault("lessons", {}).setdefault(cid, {})
                row["status"] = "pending"
                row["step"] = "queued"
                row["attempts"] = 0
                row["job_epoch"] = int(row.get("job_epoch") or 0) + 1
                row["error"] = ""
                row["next_retry_at"] = 0
                row["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                entry["textbook_status"] = "requeued"
                queued.append(cid)
            if queued or annotated:
                self.save_state()
                self.save_catalog()
        return {"ok": True, "queued": len(queued), "ids": queued[:50], "remaining": remaining, "annotated": annotated}

    def regenerate_lesson(self, card_id: str) -> None:
        cid = str(card_id or "").strip()
        if cid not in self.cards_by_id:
            raise ValueError("该知识点还没有知识卡，不能生成微课")
        if self._card_review_status(cid) == "rejected":
            raise ValueError("该知识卡已驳回，请先重新审核通过")
        with self.knowledge_lock:
            row = self.state.setdefault("lessons", {}).setdefault(cid, {})
            row["status"] = "pending"
            row["step"] = "queued"
            row["attempts"] = 0
            row["job_epoch"] = int(row.get("job_epoch") or 0) + 1
            row["error"] = ""
            row["next_retry_at"] = 0
            row["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self.save_state()
        log(f"[admin] regenerate queued {cid}")

    # ---------- public cloud lesson API（应用端自动同步） ----------
    def _public_card_view(self, card: dict[str, Any]) -> dict[str, Any]:
        view = {
            k: copy.deepcopy(card.get(k))
            for k in (
                "id", "subject", "grade", "chapter", "title", "definition",
                "key_points", "prerequisites", "visual_needs", "review",
            )
        }
        # 先修回溯链（kgraph → prereq-lookup）：命中即覆盖卡内空值；
        # unreviewed 边照实携带 strength/review，消费侧纪律见 homework-tutor agent md。
        return _prereq_lookup.merge_prereq_into_view(view, str(card.get("id") or ""),
                                                     self.prereq_lookup)

    def public_knowledge_points(self) -> list[dict[str, Any]]:
        with self.knowledge_lock:
            return [
                copy.deepcopy(self.kps_by_id[pid])
                for pid in self.kps_order
                if pid in self.kps_by_id
            ]

    def public_cards(self) -> list[dict[str, Any]]:
        with self.knowledge_lock:
            return [
                self._public_card_view(self.cards_by_id[pid])
                for pid in self.kps_order
                if pid in self.cards_by_id
            ]

    @staticmethod
    def _card_match_text(card: dict[str, Any]) -> str:
        return " ".join(
            [
                str(card.get("title") or ""),
                str(card.get("definition") or ""),
                " ".join(str(x) for x in (card.get("key_points") or [])),
                str(card.get("chapter") or ""),
            ]
        )

    def public_match_cards(self, query: str, top_k: int = 3) -> list[tuple[dict[str, Any], float]]:
        q = str(query or "").strip()
        try:
            from deeptutor.services.question_text import extract_question_text

            q = extract_question_text(q).strip() or q
        except Exception:  # noqa: BLE001
            marker = q.rfind("题目：")
            if marker >= 0:
                q = q[marker + len("题目："):].strip()
        if not q:
            return []
        ql = q.lower()
        with self.knowledge_lock:
            cards = self._match_cards or [
                self.cards_by_id[pid]
                for pid in self.kps_order
                if pid in self.cards_by_id
            ]
            cards_by_id = self.cards_by_id
        # 先复用应用端同一套确定性匹配函数（基于云端内存中的全部卡片，
        # 含管理覆盖/AI 生成的新卡），再映射回云端对象；不整表 deepcopy。
        try:
            from deeptutor.services.knowledge_cards.match import match_question

            local_hits = match_question(q, cards=cards, top_k=top_k)
            mapped: list[tuple[dict[str, Any], float]] = []
            for card, score in local_hits:
                cid = str((card or {}).get("id") or "")
                if cid in cards_by_id:
                    mapped.append((cards_by_id[cid], float(score)))
            if mapped:
                return mapped
        except Exception:  # noqa: BLE001
            pass
        qbig = {ql[i:i + 2] for i in range(len(ql) - 1)}
        scored: list[tuple[dict[str, Any], float]] = []
        for card in cards:
            title = str(card.get("title") or "")
            tl = title.lower()
            hay = self._card_match_text(card).lower()
            score = 0.0
            if ql and (ql == tl or ql == str(card.get("id") or "").lower()):
                score = 120.0
            elif tl and (tl in ql or ql in tl):
                score = 92.0 + min(len(tl), 20) * 0.5
            elif ql and ql in hay:
                score = 72.0
            else:
                tbig = {tl[i:i + 2] for i in range(len(tl) - 1)}
                hbig = {hay[i:i + 2] for i in range(len(hay) - 1)}
                jac = len(qbig & tbig) / max(1, len(qbig | tbig))
                ratio = difflib.SequenceMatcher(None, ql, tl).ratio()
                hhit = len(qbig & hbig) / max(1, len(qbig))
                score = max(jac * 2.0, ratio, hhit) * 100.0
            if score >= 42.0:
                scored.append((card, score))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:max(1, min(10, top_k))]

    def public_match_cards_detailed(self, query: str, top_k: int = 3) -> dict[str, Any]:
        """Matches + option-level results for multi-concept questions."""
        q = str(query or "").strip()
        try:
            from deeptutor.services.question_text import extract_question_text

            q = extract_question_text(q).strip() or q
        except Exception:  # noqa: BLE001
            marker = q.rfind("题目：")
            if marker >= 0:
                q = q[marker + len("题目："):].strip()
        if not q:
            return {"matches": [], "option_matches": {}, "related": []}
        with self.knowledge_lock:
            cards = self._match_cards or [
                self.cards_by_id[pid]
                for pid in self.kps_order
                if pid in self.cards_by_id
            ]
            cards_by_id = self.cards_by_id

        def _map(rows: Any) -> list[tuple[dict[str, Any], float]]:
            out: list[tuple[dict[str, Any], float]] = []
            for card, score in rows or []:
                cid = str((card or {}).get("id") or "")
                if cid in cards_by_id:
                    out.append((cards_by_id[cid], float(score)))
            return out

        try:
            from deeptutor.services.knowledge_cards.match import match_question_detailed

            detail = match_question_detailed(q, cards=cards, top_k=top_k)
            matches = _map(detail.get("matches") or [])
            option_matches = {
                str(opt): _map(rows)
                for opt, rows in (detail.get("option_matches") or {}).items()
            }
            related: list[dict[str, Any]] = []
            for card in detail.get("related") or []:
                cid = str((card or {}).get("id") or "")
                if cid in cards_by_id:
                    related.append(cards_by_id[cid])
            return {"matches": matches, "option_matches": option_matches, "related": related}
        except Exception:  # noqa: BLE001
            return {
                "matches": self.public_match_cards(q, top_k=top_k),
                "option_matches": {},
                "related": [],
            }

    # ---------- verified solution bank (read-only, built from cards) ----------
    def build_solution_index_now(self) -> None:
        """从当前全部知识卡构建已验证解法索引（纯确定性，不调用模型）。"""
        try:
            from solution_bank_index import build_solution_index
        except Exception as exc:  # noqa: BLE001 — 缺模块不影响主服务
            log(f"[solutions] index module unavailable: {type(exc).__name__}: {exc}")
            return
        with self._solutions_lock:
            with self.knowledge_lock:
                cards = list(self.cards)
                versions = dict(self.card_versions)
            started = time.time()
            index = build_solution_index(cards)
            self._solutions_index = index
            self._solution_card_versions = {
                str(card.get("id") or ""): str(
                    versions.get(str(card.get("id") or ""), "")
                )
                for card in cards
            }
            log(
                f"[solutions] indexed {int(index.get('count') or 0)} verified "
                f"solution(s) from {len(cards)} cards in {time.time() - started:.2f}s"
            )

    def _refresh_solution_index_cards(self) -> None:
        """卡片重载后仅增量更新变化的卡片，避免每次重算全库。"""
        if self._solutions_index is None:
            return
        try:
            from solution_bank_index import update_card_solutions
        except Exception:  # noqa: BLE001
            return
        with self._solutions_lock:
            with self.knowledge_lock:
                cards = list(self.cards)
                versions = dict(self.card_versions)
            for card in cards:
                cid = str(card.get("id") or "")
                cv = str(versions.get(cid, ""))
                if self._solution_card_versions.get(cid) != cv:
                    try:
                        update_card_solutions(self._solutions_index, card)
                    except Exception:  # noqa: BLE001 — 单卡异常不影响索引
                        continue
                    self._solution_card_versions[cid] = cv

    def public_solution_lookup(self, payload: dict[str, Any]) -> dict[str, Any]:
        from solution_bank_index import lookup_solution

        if self._solutions_index is None:
            self.build_solution_index_now()
        with self._solutions_lock:
            index = self._solutions_index or {
                "by_hash": {},
                "by_template": {},
                "by_card": {},
                "count": 0,
            }
            return lookup_solution(
                index,
                str(payload.get("question_text") or payload.get("q") or ""),
                expected_hash=str(payload.get("canonical_hash") or ""),
            )

    def public_solution_template_lookup(self, payload: dict[str, Any]) -> dict[str, Any]:
        from solution_bank_index import lookup_template

        if self._solutions_index is None:
            self.build_solution_index_now()
        with self._solutions_lock:
            index = self._solutions_index or {
                "by_hash": {},
                "by_template": {},
                "by_card": {},
                "count": 0,
            }
            try:
                limit = int(payload.get("limit") or 5)
            except (TypeError, ValueError):
                limit = 5
            return lookup_template(
                index,
                str(payload.get("question_text") or payload.get("q") or ""),
                expected_key=str(payload.get("template_key") or ""),
                limit=limit,
            )

    def _public_lesson_ready(self, entry: dict[str, Any]) -> bool:
        if entry.get("deleted") or not entry.get("published") or not entry.get("uploaded"):
            return False
        if str(entry.get("content_type") or "knowledge") == "problem":
            return str(entry.get("review_status") or "approved") == "approved"
        cid = str(entry.get("card_id") or "")
        if cid in self.cards_by_id and self._card_review_status(cid) != "approved":
            return False
        return True

    def public_lesson_rows(self, subject: str = "") -> list[dict[str, Any]]:
        with self.knowledge_lock:
            entries = [
                copy.deepcopy(e) for e in (self.catalog.get("lessons") or [])
                if isinstance(e, dict)
                and not e.get("deleted")
                and str(e.get("content_type") or "knowledge") != "problem"
                and self._public_lesson_ready(e)
            ]
        if subject:
            entries = [e for e in entries if str(e.get("subject") or "") == subject]
        rows = []
        for l in entries:
            rows.append({
                "lesson_id": l.get("lesson_id"),
                "version": l.get("version"),
                "lesson_key": l.get("lesson_key"),
                "title": l.get("title"),
                "subject": l.get("subject"),
                "grade": l.get("grade"),
                "chapter": l.get("chapter"),
                "kp_ids": l.get("kp_ids") or [],
                "card_id": l.get("card_id"),
                "content_type": l.get("content_type") or "knowledge",
                "level": l.get("level") or "",
                "purposes": l.get("purposes") or [],
                "primary_kp": l.get("primary_kp") or l.get("card_id") or "",
                "variant_of": l.get("variant_of") or "",
                "lesson_version": l.get("lesson_version") or l.get("version") or 1,
                "scene_count": l.get("scene_count") or 0,
                "duration_s": l.get("duration_s"),
                "status": l.get("status"),
                "published": l.get("published"),
            })
        rows.sort(key=lambda r: (str(r.get("subject") or ""), str(r.get("grade") or ""), str(r.get("card_id") or "")))
        return rows

    def _find_public_lesson(self, lesson_id: str) -> dict[str, Any] | None:
        lid = str(lesson_id or "").strip()
        if not lid:
            return None
        with self.knowledge_lock:
            rows = [
                copy.deepcopy(e) for e in (self.catalog.get("lessons") or [])
                if isinstance(e, dict)
            ]
        ready = [e for e in rows if self._public_lesson_ready(e)]
        found = [e for e in ready if str(e.get("lesson_id") or "") == lid]
        if not found:
            safe = lid.replace(":", "_").replace("/", "_")
            found = [
                e for e in ready
                if str(e.get("lesson_id") or "").replace(":", "_").replace("/", "_") == safe
            ]
        if not found:
            return None
        return max(found, key=lambda e: int(e.get("version") or 0))

    def _download_storage_json(self, key: str) -> Any:
        with self._asset_cache_lock:
            if key in self._asset_cache:
                return copy.deepcopy(self._asset_cache[key])
        tmp = self.cfg.home / "public-cache" / (hashlib.sha256(key.encode("utf-8")).hexdigest() + ".json")
        if not self.storage.download(key, tmp):
            return None
        data = read_json(tmp, None)
        if data is not None:
            with self._asset_cache_lock:
                self._asset_cache[key] = data
        return copy.deepcopy(data)

    def public_lesson_payload(
        self, lesson: dict[str, Any], *, sign: bool = False
    ) -> dict[str, Any]:
        # 详情/匹配接口保持轻量：不额外 CLI 下载/签名，避免应用端超时；
        # 真正播放由 /v1/lessons/{id}/player 按需签名场景与引擎。
        manifest = {
            "lesson_id": lesson.get("lesson_id"),
            "version": lesson.get("version"),
            "lesson_key": lesson.get("lesson_key"),
            "title": lesson.get("title"),
            "subject": lesson.get("subject"),
            "grade": lesson.get("grade"),
            "chapter": lesson.get("chapter"),
            "card_id": lesson.get("card_id"),
            "content_type": lesson.get("content_type") or "knowledge",
            "level": lesson.get("level") or "",
            "purposes": lesson.get("purposes") or [],
            "kp_ids": lesson.get("kp_ids") or [],
            "primary_kp": lesson.get("primary_kp") or lesson.get("card_id") or "",
            "variant_of": lesson.get("variant_of") or "",
            "lesson_version": lesson.get("lesson_version") or lesson.get("version") or 1,
            "scene_count": lesson.get("scene_count") or 0,
            "duration_s": lesson.get("duration_s"),
            "engine_version": lesson.get("engine_version"),
            "format": lesson.get("format"),
            "question_hash": lesson.get("question_hash") or "",
            "figure_hash": lesson.get("figure_hash") or "",
            "template_key": lesson.get("template_key") or "",
            "question": lesson.get("question") or "",
            "entry": lesson.get("entry") or "",
        }
        meta = {
            "duration_s": int(lesson.get("duration_s") or 0),
            "content_type": lesson.get("content_type") or "knowledge",
            "level": lesson.get("level") or "",
            "purposes": lesson.get("purposes") or [],
            "kp_ids": lesson.get("kp_ids") or [],
            "primary_kp": lesson.get("primary_kp") or lesson.get("card_id") or "",
            "variant_of": lesson.get("variant_of") or "",
            "lesson_version": lesson.get("lesson_version") or lesson.get("version") or 1,
            "scene_count": lesson.get("scene_count") or 0,
            "question": lesson.get("question") or "",
            "question_hash": lesson.get("question_hash") or "",
            "figure_hash": lesson.get("figure_hash") or "",
            "template_key": lesson.get("template_key") or "",
            "title": lesson.get("title") or "",
            "subject": lesson.get("subject") or "",
            "grade": lesson.get("grade") or "",
            "chapters": list(lesson.get("chapters") or []),
            "summary": lesson.get("summary") or "",
            **(
                {"interactive_figure": lesson.get("interactive_figure")}
                if lesson.get("interactive_figure") not in (None, "", {})
                else {}
            ),
        }
        keys = [str(lesson["manifest"])]
        keys += [str(a["key"]) for a in (lesson.get("assets") or []) if isinstance(a, dict) and a.get("key")]
        if lesson.get("engine_version"):
            keys.append(f"engine/{lesson['engine_version']}/engine.js")
        urls = self.storage.sign(keys) if sign else {}
        safe = str(lesson["lesson_id"]).replace(":", "_").replace("/", "_")
        return {
            "lesson": lesson,
            "manifest": manifest,
            "meta": meta,
            "urls": urls,
            "player_path": f"/v1/lessons/{safe}/player",
            "expires_in": self.cfg.sign_ttl,
        }

    @staticmethod
    def _storage_shim_script() -> str:
        """沙箱 iframe（无 allow-same-origin）里 localStorage 会抛 SecurityError，
        而自包含 Remotion 播放器启动时会读取 localStorage。这里仅在原生访问失败时
        注入内存版 Storage，正常页面保持原生实现。
        """
        return (
            "<script data-lk-storage-shim>"
            "(function(){"
            "try{void window.localStorage;return;}catch(e){}"
            "try{var m={};"
            "Object.defineProperty(window,'localStorage',{configurable:true,value:{"
            "getItem:function(k){k=String(k);return Object.prototype.hasOwnProperty.call(m,k)?m[k]:null;},"
            "setItem:function(k,v){m[String(k)]=String(v);},"
            "removeItem:function(k){delete m[String(k)];},"
            "clear:function(){m={};},"
            "key:function(i){var ks=Object.keys(m);return i>=0&&i<ks.length?ks[i]:null;},"
            "get length(){return Object.keys(m).length;}"
            "}});"
            "}catch(e){}"
            "})();</script>"
        )

    @classmethod
    def _with_storage_shim(cls, html_text: str) -> str:
        if "data-lk-storage-shim" in html_text:
            return html_text
        shim = cls._storage_shim_script()
        lower = html_text.lower()
        idx = lower.find("<head")
        if idx >= 0:
            end = lower.find(">", idx)
            if end >= 0:
                return html_text[: end + 1] + shim + html_text[end + 1 :]
        idx = lower.find("<script")
        if idx >= 0:
            return html_text[:idx] + shim + html_text[idx:]
        return shim + html_text

    def _self_contained_lesson_html(self, lesson: dict[str, Any]) -> str:
        key = str(lesson.get("storage_prefix") or "") + "lesson.html"
        lock = getattr(self, "_player_html_lock", None)
        cache = getattr(self, "_player_html_cache", None)
        if lock is None or cache is None:
            lock = threading.Lock()
            cache = {}
            self._player_html_lock = lock
            self._player_html_cache = cache
        with lock:
            cached = cache.get(key)
            if cached is not None:
                return cached
        tmp = self.cfg.home / "public-cache" / (
            hashlib.sha256(key.encode("utf-8")).hexdigest() + ".html"
        )
        if not tmp.is_file():
            if not self.storage.download(key, tmp):
                raise RuntimeError("题目课件 HTML 下载失败")
        try:
            text = tmp.read_bytes().decode("utf-8")
        except OSError as exc:
            raise RuntimeError(f"题目课件 HTML 读取失败: {exc}") from exc
        except UnicodeDecodeError as exc:
            raise RuntimeError("题目课件 HTML 编码无效") from exc
        with lock:
            if len(cache) >= 8:
                cache.clear()
            cache[key] = text
        return text

    def public_player_html(self, lesson: dict[str, Any]) -> str:
        if (
            str(lesson.get("entry") or "") == "lesson.html"
            or str(lesson.get("format") or "") == "remotion-html-selfcontained"
        ):
            # 自包含题目课件：由服务端以 text/html 直接返回。
            # 不能跳转对象存储签名 URL：CloudBase 网关对签名下载返回
            # content-type: text/plain，浏览器不会把 HTML 当页面执行。
            return self._with_storage_shim(self._self_contained_lesson_html(lesson))
        shell = self._download_storage_json(str(lesson.get("storage_prefix") or "") + "shell.json") or {}
        if not isinstance(shell, dict):
            shell = {}
        scene_key = str(lesson["storage_prefix"]) + "scene.js"
        engine_key = f"engine/{lesson['engine_version']}/engine.js"
        urls = self.storage.sign([scene_key, engine_key])
        is_zh = str(shell.get("language") or "zh").startswith("zh")
        limits = [str(x).strip() for x in (shell.get("limits") or []) if str(x).strip()][:3]
        limits_html = ""
        if limits:
            label = "本片简化了" if is_zh else "Simplified here"
            items = "".join(f"<li>{html.escape(x)}</li>" for x in limits)
            limits_html = f'<div id="lk-limits"><b>{label}</b><ul>{items}</ul></div>'
        title = html.escape(str(shell.get("title") or lesson.get("title") or "视频讲解"))
        return CLOUD_SHELL_PAGE.format(
            lang="zh-CN" if is_zh else "en",
            title=title,
            kicker="知识微课 · LinKey" if is_zh else "Knowledge micro-lesson · LinKey",
            hint="点击画面开始播放" if is_zh else "Click to start",
            limits_html=limits_html,
            illustration_src=json.dumps(shell.get("illustration") or None),
            engine_url=html.escape(urls[engine_key]),
            scene_url=html.escape(urls[scene_key]),
        )

    def public_resolve(self, *, q: str = "", card_id: str = "", kp_id: str = "") -> dict[str, Any]:
        key = str(card_id or kp_id or "").strip()
        card: dict[str, Any] | None = None
        score = 0.0
        if key:
            with self.knowledge_lock:
                if key in self.cards_by_id:
                    card = copy.deepcopy(self.cards_by_id[key])
                elif key in self.kps_by_id:
                    card = {"id": key, **copy.deepcopy(self.kps_by_id[key])}
        elif q.strip():
            hits = self.public_match_cards(q, top_k=3)
            if hits:
                card, score = hits[0]
        if card is None:
            return {"hit": False, "reason": "no_card", "query": q, "needs_generation": True}
        cid = str(card.get("id") or "")
        with self.knowledge_lock:
            candidates = [
                copy.deepcopy(e) for e in (self.catalog.get("lessons") or [])
                if isinstance(e, dict)
                and str(e.get("content_type") or "knowledge") != "problem"
                and str(e.get("card_id") or "") == cid
                and self._public_lesson_ready(e)
            ]
        if not candidates:
            return {
                "hit": False,
                "reason": "no_lesson",
                "query": q,
                "card": self._public_card_view(card),
                "score": round(score, 1),
                "needs_generation": True,
            }
        lesson = max(candidates, key=lambda e: int(e.get("version") or 0))
        payload = self.public_lesson_payload(lesson)
        payload.update({
            "hit": True,
            "query": q,
            "card": self._public_card_view(card),
            "score": round(score, 1),
            "needs_generation": False,
        })
        return payload

    # ---------- user-contributed problem lesson bank ----------
    @staticmethod
    def _safe_lesson_id(lesson_id: str) -> str:
        return str(lesson_id or "").replace(":", "_").replace("/", "_")

    def _problem_rows(self) -> list[dict[str, Any]]:
        # Use catalog_lock (the lock that owns self.catalog) consistently:
        # taking knowledge_lock here while callers hold catalog_lock created
        # an ABBA deadlock with auto_publish_catalog (knowledge -> catalog).
        with self.catalog_lock:
            return [
                copy.deepcopy(e) for e in (self.catalog.get("lessons") or [])
                if isinstance(e, dict) and e.get("content_type") == "problem"
            ]

    def submit_problem_lesson(self, payload: dict[str, Any]) -> dict[str, Any]:
        parsed = parse_problem_contribution(payload)
        with self.catalog_lock:
            rows = self._problem_rows()
            existing = [
                row for row in rows
                if not row.get("deleted")
                and row.get("lesson_id") == parsed["lesson_id"]
                and row.get("lesson_key") == parsed["lesson_key"]
            ]
            if existing:
                entry = max(existing, key=lambda r: int(r.get("version") or 0))
                return {
                    "ok": True,
                    "duplicate": True,
                    "lesson": entry,
                    "review_status": entry.get("review_status"),
                }
            version = max(
                [int(r.get("version") or 0) for r in rows
                 if r.get("lesson_id") == parsed["lesson_id"]] or [0]
            ) + 1
            sid = self._safe_lesson_id(parsed["lesson_id"])
            prefix = f"lessons/{sid}/v{version}/{storage_key_dir(parsed['lesson_key'])}/"
            assets = [
                {
                    "path": "lesson.html",
                    "key": prefix + "lesson.html",
                    "sha256": parsed["html_sha256"],
                    "bytes": len(parsed["html_bytes"]),
                    "mime": "text/html",
                },
                {
                    "path": "meta.json",
                    "key": prefix + "meta.json",
                    "sha256": parsed["meta_sha256"],
                    "bytes": len(parsed["meta_bytes"]),
                    "mime": "application/json",
                },
            ]
            manifest = build_manifest(
                parsed, version=version, prefix=prefix, assets=assets
            )
            manifest_bytes = (
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
            ).encode("utf-8")
            tmp_dir = self.cfg.home / "problem-uploads" / (
                f"{int(time.time() * 1000)}-{threading.get_ident()}"
            )
            try:
                tmp_dir.mkdir(parents=True, exist_ok=True)
                files = {
                    "lesson.html": (parsed["html_bytes"], "text/html"),
                    "meta.json": (parsed["meta_bytes"], "application/json"),
                    "manifest.json": (manifest_bytes, "application/json"),
                }
                for name, (data, mime) in files.items():
                    path = tmp_dir / name
                    path.write_bytes(data)
                    self.storage.upload(
                        path,
                        prefix + name,
                        content_type=mime,
                        cache_control=(
                            "public, max-age=31536000, immutable"
                            if name != "manifest.json"
                            else "no-cache"
                        ),
                    )
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            now = now_text()
            entry = {
                "lesson_id": parsed["lesson_id"],
                "version": version,
                "lesson_key": parsed["lesson_key"],
                "title": parsed["title"],
                "subject": parsed["subject"],
                "stage": "",
                "grade": parsed["grade"],
                "chapter": parsed["chapter"],
                "kp_ids": parsed["kp_ids"],
                "card_id": parsed["card_id"],
                "variant": "user",
                "content_type": "problem",
                "level": parsed["level"],
                "purposes": parsed["purposes"],
                "primary_kp": parsed["primary_kp"],
                "variant_of": parsed["variant_of"],
                "lesson_version": parsed["lesson_version"],
                "scene_count": parsed["scene_count"],
                "duration_s": parsed["duration_s"],
                "format": "remotion-html-selfcontained",
                "entry": "lesson.html",
                "engine_version": "",
                "engine_required": False,
                "storage_prefix": prefix,
                "manifest": prefix + "manifest.json",
                "assets": assets,
                "status": "review_pending",
                "review_status": "pending",
                "published": False,
                "uploaded": True,
                "source": "user_upload",
                "question": parsed["question"],
                "question_hash": parsed["question_hash"],
                "figure_hash": parsed["figure_hash"],
                "template_key": parsed["template_key"],
                "summary": str(parsed["meta"].get("summary") or ""),
                "chapters": list(parsed["meta"].get("chapters") or []),
                "created_at": now,
                "updated_at": now,
                "uploaded_at": now,
            }
            if self.cfg.problem_auto_review:
                passed, reason = review_gate(entry)
                if passed:
                    review_update(entry, "approve", method="auto_gate",
                                  note="auto gate passed")
                else:
                    review_update(entry, "reject", method="auto_gate",
                                  note=f"auto gate failed: {reason}")
            with self.knowledge_lock:
                self.catalog.setdefault("lessons", []).append(entry)
            self.save_catalog()
            return {
                "ok": True,
                "duplicate": False,
                "lesson": entry,
                "review_status": entry.get("review_status"),
            }

    def resolve_problem_lesson(
        self, *, q: str = "", question_hash: str = "", figure_hash: str = ""
    ) -> dict[str, Any]:
        text = extract_question_text(q).strip()[:3000]
        digest = canonical_question_hash(text)
        if not digest:
            return {
                "hit": False,
                "reason": "empty_question",
                "needs_generation": True,
            }
        expected = str(question_hash or "").strip()
        if expected and expected != digest:
            raise ProblemLessonError(
                "question_hash 与题干不一致", status=409, code="hash-mismatch"
            )
        query_fig = str(figure_hash or "").strip()
        rows = [
            row for row in self._problem_rows()
            if row.get("lesson_id") == f"problem:{digest}"
            and not row.get("deleted")
            and row.get("published") and row.get("uploaded")
            and self._public_lesson_ready(row)
        ]
        matched = []
        for row in rows:
            stored_fig = str(row.get("figure_hash") or "").strip()
            if stored_fig or query_fig:
                if stored_fig != query_fig:
                    continue
            matched.append(row)
        if not matched:
            return {
                "hit": False,
                "reason": "not_found",
                "question_hash": digest,
                "needs_generation": True,
            }
        entry = max(matched, key=lambda r: int(r.get("version") or 0))
        payload = public_problem_payload(
            entry,
            player_path=f"/v1/lessons/{self._safe_lesson_id(entry['lesson_id'])}/player",
        )
        payload.update({
            "hit": True,
            "match": "exact",
            "query": q,
            "source": "question_bank",
            "needs_generation": False,
        })
        return payload

    def list_problem_lessons(
        self, *, status: str = "", limit: int = 100, offset: int = 0
    ) -> dict[str, Any]:
        rows = self._problem_rows()
        wanted = str(status or "").strip().lower()
        if wanted:
            if wanted == "published":
                rows = [r for r in rows if r.get("published")]
            else:
                rows = [r for r in rows if str(r.get("review_status") or "") == wanted]
        rows.sort(
            key=lambda r: (str(r.get("updated_at") or ""), int(r.get("version") or 0)),
            reverse=True,
        )
        total = len(rows)
        start = max(0, int(offset or 0))
        capped = max(1, min(int(limit or 100), 500))
        return {"ok": True, "total": total, "lessons": rows[start:start + capped]}

    def review_problem_lesson(
        self, lesson_id: str, action: str, note: str = "",
        method: str = "manual"
    ) -> dict[str, Any]:
        with self.catalog_lock:
            rows = [
                row for row in (self.catalog.get("lessons") or [])
                if isinstance(row, dict)
                and row.get("content_type") == "problem"
                and row.get("lesson_id") == lesson_id
            ]
            if not rows:
                raise ProblemLessonError("题目课件不存在", status=404)
            entry = max(rows, key=lambda r: int(r.get("version") or 0))
            review_update(entry, action, note=note, method=method)
            self.save_catalog()
            return {"ok": True, "lesson": copy.deepcopy(entry)}

    # ---------- unified video courseware management (admin) ----------
    @staticmethod
    def _video_lesson_type(entry: dict[str, Any]) -> str:
        return "problem" if str(entry.get("content_type") or "knowledge") == "problem" else "knowledge"

    @staticmethod
    def _video_lesson_status(
        entry: dict[str, Any],
        state_row: dict[str, Any] | None = None,
        current: list[str] | None = None,
    ) -> str:
        if entry.get("deleted"):
            return "deleted"
        if Worker._video_lesson_type(entry) == "problem":
            if entry.get("published"):
                return "published"
            rs = str(entry.get("review_status") or "pending")
            if rs in {"pending", "rejected", "revoked"}:
                return rs
            return "draft"
        cid = str(entry.get("card_id") or "")
        if state_row and (
            state_row.get("status") == "running" or cid in (current or [])
        ):
            return "generating"
        if entry.get("published"):
            return "published"
        return "draft"

    @staticmethod
    def _video_lesson_sort_key(entry: dict[str, Any]) -> str:
        return str(
            entry.get("updated_at")
            or entry.get("published_at")
            or entry.get("uploaded_at")
            or entry.get("created_at")
            or ""
        )

    @staticmethod
    def _video_lesson_row(entry: dict[str, Any], status: str) -> dict[str, Any]:
        ctype = Worker._video_lesson_type(entry)
        lesson_id = str(entry.get("lesson_id") or "")
        return {
            "lesson_id": lesson_id,
            "safe_id": str(lesson_id).replace(":", "_").replace("/", "_"),
            "content_type": ctype,
            "title": str(entry.get("title") or ""),
            "question": str(entry.get("question") or "")[:500],
            "summary": str(entry.get("summary") or "")[:400],
            "subject": str(entry.get("subject") or ""),
            "grade": str(entry.get("grade") or ""),
            "chapter": str(entry.get("chapter") or ""),
            "kp_ids": list(entry.get("kp_ids") or []),
            "card_id": str(entry.get("card_id") or ""),
            "primary_kp": str(entry.get("primary_kp") or entry.get("card_id") or ""),
            "duration_s": int(entry.get("duration_s") or 0),
            "scene_count": int(entry.get("scene_count") or 0),
            "lesson_version": int(entry.get("lesson_version") or entry.get("version") or 1),
            "version": int(entry.get("version") or 1),
            "lesson_key": str(entry.get("lesson_key") or ""),
            "format": str(entry.get("format") or ""),
            "entry": str(entry.get("entry") or ""),
            "source": str(entry.get("source") or ""),
            "uploaded": bool(entry.get("uploaded")),
            "published": bool(entry.get("published")) and not entry.get("deleted"),
            "deleted": bool(entry.get("deleted")),
            "status": status,
            "review_status": str(entry.get("review_status") or ""),
            "review_note": str(entry.get("review_note") or ""),
            "reviewed_at": str(entry.get("reviewed_at") or ""),
            "reviewed_by": str(entry.get("reviewed_by") or ""),
            "question_hash": str(entry.get("question_hash") or ""),
            "figure_hash": str(entry.get("figure_hash") or ""),
            "template_key": str(entry.get("template_key") or ""),
            "asset_count": len(entry.get("assets") or []),
            "created_at": str(entry.get("created_at") or ""),
            "updated_at": str(entry.get("updated_at") or ""),
            "uploaded_at": str(entry.get("uploaded_at") or ""),
            "published_at": str(entry.get("published_at") or ""),
            "deleted_at": str(entry.get("deleted_at") or ""),
            "deleted_note": str(entry.get("deleted_note") or ""),
            "unpublished_reason": str(entry.get("unpublished_reason") or ""),
            "textbook_status": str(entry.get("textbook_status") or ""),
            "textbook_publish_allowed": bool(entry.get("textbook_publish_allowed", True)),
            "textbook_grounding": entry.get("textbook_grounding") if isinstance(entry.get("textbook_grounding"), dict) else {},
            "textbook_refs": entry.get("textbook_refs") if isinstance(entry.get("textbook_refs"), list) else [],
        }

    @staticmethod
    def _video_stats(
        entries: list[dict[str, Any]],
        state_rows: dict[str, Any],
        current: list[str],
    ) -> dict[str, int]:
        stats = {
            "total": 0,
            "knowledge": 0,
            "problem": 0,
            "published": 0,
            "draft": 0,
            "generating": 0,
            "pending": 0,
            "rejected": 0,
            "revoked": 0,
            "deleted": 0,
            "uploaded": 0,
        }
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            stats["total"] += 1
            stats[Worker._video_lesson_type(entry)] += 1
            if entry.get("uploaded"):
                stats["uploaded"] += 1
            st = Worker._video_lesson_status(
                entry,
                state_rows.get(str(entry.get("card_id") or "")),
                current,
            )
            if st in stats:
                stats[st] += 1
        return stats

    def _find_lesson_entry(
        self, lesson_id: str, *, copy_entry: bool = True
    ) -> dict[str, Any] | None:
        lid = str(lesson_id or "").strip()
        if not lid:
            return None
        with self.knowledge_lock:
            rows = [
                e for e in (self.catalog.get("lessons") or [])
                if isinstance(e, dict)
            ]
            found = [e for e in rows if str(e.get("lesson_id") or "") == lid]
            if not found:
                safe = lid.replace(":", "_").replace("/", "_")
                found = [
                    e for e in rows
                    if str(e.get("lesson_id") or "").replace(":", "_").replace("/", "_") == safe
                ]
            if not found:
                return None
            best = max(found, key=lambda e: int(e.get("version") or 0))
            return copy.deepcopy(best) if copy_entry else best

    def list_video_lessons(
        self,
        *,
        q: str = "",
        content_type: str = "",
        status: str = "",
        subject: str = "",
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        ql = str(q or "").strip().lower()
        wanted_type = str(content_type or "").strip().lower()
        wanted_status = str(status or "").strip().lower()
        wanted_subject = str(subject or "").strip()
        with self.knowledge_lock:
            entries = [
                copy.deepcopy(e) for e in (self.catalog.get("lessons") or [])
                if isinstance(e, dict)
            ]
            state_rows = copy.deepcopy(self.state.get("lessons") or {})
            current = list(status_snapshot().get("current") or [])
        stats = self._video_stats(entries, state_rows, current)
        rows: list[dict[str, Any]] = []
        for entry in entries:
            ctype = self._video_lesson_type(entry)
            if wanted_type and ctype != wanted_type:
                continue
            st = self._video_lesson_status(
                entry, state_rows.get(str(entry.get("card_id") or "")), current
            )
            if wanted_status and st != wanted_status:
                continue
            if wanted_subject and str(entry.get("subject") or "") != wanted_subject:
                continue
            if ql:
                hay = " ".join(
                    [
                        str(entry.get(k) or "")
                        for k in (
                            "lesson_id",
                            "title",
                            "subject",
                            "grade",
                            "chapter",
                            "card_id",
                            "question",
                            "summary",
                            "question_hash",
                            "figure_hash",
                            "template_key",
                            "source",
                        )
                    ]
                    + [str(x) for x in (entry.get("kp_ids") or [])]
                ).lower()
                if ql not in hay:
                    continue
            row = self._video_lesson_row(entry, st)
            row["_sort"] = self._video_lesson_sort_key(entry)
            rows.append(row)
        rows.sort(
            key=lambda r: (
                str(r.get("_sort") or ""),
                int(r.get("version") or 0),
                str(r.get("lesson_id") or ""),
            ),
            reverse=True,
        )
        total = len(rows)
        start = max(0, int(offset or 0))
        capped = max(1, min(int(limit or 50), 200))
        for row in rows:
            row.pop("_sort", None)
        return {
            "ok": True,
            "total": total,
            "offset": start,
            "limit": capped,
            "items": rows[start : start + capped],
            "stats": stats,
        }

    def video_lesson_detail(self, lesson_id: str) -> dict[str, Any]:
        entry = self._find_lesson_entry(lesson_id)
        if entry is None:
            raise ProblemLessonError("视频课件不存在", status=404)
        meta: dict[str, Any] = {}
        prefix = str(entry.get("storage_prefix") or "")
        if prefix and entry.get("uploaded"):
            try:
                downloaded = self._download_storage_json(prefix + "meta.json")
                if isinstance(downloaded, dict):
                    meta = downloaded
            except Exception:  # noqa: BLE001 — detail still useful from catalog entry
                meta = {}
        for key in (
            "title",
            "subject",
            "grade",
            "chapter",
            "question",
            "summary",
            "chapters",
            "duration_s",
            "scene_count",
            "content_type",
            "level",
            "purposes",
            "kp_ids",
            "primary_kp",
            "variant_of",
            "lesson_version",
            "question_hash",
            "figure_hash",
            "template_key",
            "card_id",
        ):
            if entry.get(key) not in (None, "", []) and key not in meta:
                meta[key] = entry.get(key)
        with self.knowledge_lock:
            state_row = copy.deepcopy(
                (self.state.get("lessons") or {}).get(str(entry.get("card_id") or ""))
            )
            current = list(status_snapshot().get("current") or [])
        status = self._video_lesson_status(entry, state_row, current)
        row = self._video_lesson_row(entry, status)
        preview_url = ""
        public_url = ""
        safe = row["safe_id"]
        if entry.get("uploaded") and prefix:
            token = self._make_preview_token(str(entry.get("lesson_id") or ""))
            if token:
                preview_url = f"/v1/lessons/{safe}/player?preview_token={token}"
            if entry.get("published") and not entry.get("deleted"):
                public_url = f"/v1/lessons/{safe}/player"
        return {
            "ok": True,
            "lesson": row,
            "entry": entry,
            "meta": meta,
            "preview_url": preview_url,
            "public_url": public_url,
        }

    def video_lesson_action(
        self, lesson_id: str, action: str, note: str = ""
    ) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        allowed = {
            "publish",
            "unpublish",
            "approve",
            "reject",
            "revoke",
            "delete",
            "restore",
            "regenerate",
        }
        if act not in allowed:
            raise ProblemLessonError("不支持的操作", status=400)
        note_text = str(note or "").strip()[:500]
        now = now_text()
        with self.knowledge_lock, self.catalog_lock:
            entry = self._find_lesson_entry(lesson_id, copy_entry=False)
            if entry is None:
                raise ProblemLessonError("视频课件不存在", status=404)
            ctype = self._video_lesson_type(entry)
            if act == "regenerate":
                if ctype != "knowledge":
                    raise ProblemLessonError("只有知识点微课支持重新生成", status=400)
                cid = str(entry.get("card_id") or "")
                if not cid:
                    raise ProblemLessonError("该课件没有关联知识点，无法重新生成", status=400)
                self.regenerate_lesson(cid)
                return {
                    "ok": True,
                    "action": act,
                    "lesson": copy.deepcopy(entry),
                }
            if act == "delete":
                if not entry.get("deleted"):
                    entry["deleted"] = True
                    entry["deleted_at"] = now
                    entry["deleted_note"] = note_text
                    entry["deleted_by"] = "admin"
                entry["published"] = False
                entry["status"] = "deleted"
                entry["updated_at"] = now
                self.save_catalog()
                return {
                    "ok": True,
                    "action": act,
                    "lesson": copy.deepcopy(entry),
                }
            if act == "restore":
                if entry.get("deleted"):
                    entry["deleted"] = False
                    for key in ("deleted_at", "deleted_note", "deleted_by"):
                        entry.pop(key, None)
                    entry["status"] = "draft"
                    entry["published"] = False
                    if ctype == "knowledge":
                        # 恢复为草稿，避免自动发布循环立即重新上架；需管理员再点发布。
                        entry["manual_unpublished"] = True
                    entry["updated_at"] = now
                self.save_catalog()
                return {
                    "ok": True,
                    "action": act,
                    "lesson": copy.deepcopy(entry),
                }
            if entry.get("deleted"):
                raise ProblemLessonError("该课件已删除，请先恢复", status=400)
            if ctype == "problem":
                if act in {"publish", "approve"}:
                    if not entry.get("uploaded"):
                        raise ProblemLessonError("课件尚未上传，不能发布", status=400)
                    review_update(
                        entry,
                        "approve",
                        note=note_text or "manual approve",
                        method="admin",
                    )
                elif act == "reject":
                    review_update(entry, "reject", note=note_text, method="admin")
                elif act == "revoke":
                    review_update(entry, "revoke", note=note_text, method="admin")
                elif act == "unpublish":
                    entry["published"] = False
                    entry["status"] = "draft"
                    entry["unpublished_at"] = now
                    entry["unpublished_note"] = note_text
                    entry["updated_at"] = now
                else:
                    raise ProblemLessonError("题目课件不支持该操作", status=400)
            else:
                if act in {"publish", "approve"}:
                    if not entry.get("uploaded"):
                        raise ProblemLessonError("课件尚未上传，不能发布", status=400)
                    entry["published"] = True
                    entry["status"] = "published"
                    entry["published_at"] = now
                    entry.pop("unpublished_reason", None)
                    entry.pop("manual_unpublished", None)
                    entry["updated_at"] = now
                elif act in {"unpublish", "revoke"}:
                    entry["published"] = False
                    entry["status"] = "draft"
                    entry["unpublished_at"] = now
                    entry["unpublished_reason"] = note_text or "admin"
                    entry["manual_unpublished"] = True
                    entry["updated_at"] = now
                elif act == "reject":
                    raise ProblemLessonError(
                        "知识点微课不支持驳回，请使用下架", status=400
                    )
                else:
                    raise ProblemLessonError("知识点微课不支持该操作", status=400)
            self.save_catalog()
            return {
                "ok": True,
                "action": act,
                "lesson": copy.deepcopy(entry),
            }

    def _make_preview_token(self, lesson_id: str, ttl: int = 3600) -> str:
        secret = str(getattr(self.cfg, "admin_token", "") or "").strip()
        if not secret or not lesson_id:
            return ""
        exp = int(time.time()) + max(60, min(int(ttl or 3600), 7 * 24 * 3600))
        payload = f"video-preview|{lesson_id}|{exp}"
        sig = hmac.new(
            secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
        ).hexdigest()[:32]
        return f"{exp}.{sig}"

    def verify_preview_token(self, lesson_id: str, token: str) -> bool:
        raw = str(token or "").strip()
        if "." not in raw:
            return False
        exp_text, sig = raw.split(".", 1)
        try:
            exp = int(exp_text)
        except ValueError:
            return False
        if exp < int(time.time()):
            return False
        secret = str(getattr(self.cfg, "admin_token", "") or "").strip()
        if not secret or not lesson_id:
            return False
        payload = f"video-preview|{lesson_id}|{exp}"
        expected = hmac.new(
            secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
        ).hexdigest()[:32]
        return const_eq(expected, sig)

    def public_knowledge_snapshot(self) -> dict[str, Any]:
        with self.knowledge_lock:
            file_stamps: dict[str, list[int]] = {}
            for rel in (
                "textbook/structure.json",
                "textbook/mappings.json",
                "textbook/evidence_index.json",
                "textbook/books.json",
                "kgraph/aliases.json",
                "kgraph/extra_nodes.json",
                "kgraph/extra_edges.json",
            ):
                path = KNOWLEDGE / rel
                try:
                    stat = path.stat()
                    file_stamps[rel] = [stat.st_mtime_ns, stat.st_size]
                except OSError:
                    file_stamps[rel] = [0, 0]
            stamp_raw = json.dumps(
                [
                    self._knowledge_revision,
                    len(self.kps_order),
                    sorted(self.card_versions.items()),
                    file_stamps,
                ],
                ensure_ascii=False,
                sort_keys=True,
            )
            stamp = hashlib.sha256(stamp_raw.encode("utf-8")).hexdigest()
            if self._snapshot_cache and self._snapshot_cache[0] == stamp:
                return copy.deepcopy(self._snapshot_cache[1])
            points = [
                copy.deepcopy(self.kps_by_id[pid])
                for pid in self.kps_order
                if pid in self.kps_by_id
            ]
            cards = [
                copy.deepcopy(self.cards_by_id[pid])
                for pid in self.kps_order
                if pid in self.cards_by_id
            ]
        nodes = read_json(KNOWLEDGE / "kgraph" / "nodes.json", []) or []
        edges = read_json(KNOWLEDGE / "kgraph" / "edges.json", []) or []
        with self.knowledge_lock:
            kg_admin = self.admin.get("kg") if isinstance(self.admin.get("kg"), dict) else {}
            edge_overrides = kg_admin.get("edge_overrides") if isinstance(kg_admin.get("edge_overrides"), dict) else {}
        if edge_overrides and isinstance(nodes, list) and isinstance(edges, list):
            node_by_id = {
                str(n.get("id")): n for n in nodes if isinstance(n, dict) and n.get("id")
            }
            edges = kg_review_ops.apply_edge_overrides(edges, node_by_id, edge_overrides)
        taxonomy = read_json(KNOWLEDGE / "taxonomy" / "topics.json", {}) or {"version": 1, "topics": []}
        if not isinstance(taxonomy, dict) or not isinstance(taxonomy.get("topics"), list):
            taxonomy = {"version": 1, "topics": []}
        k12_index = {"points": points}
        payload: dict[str, Any] = {
            "schema_version": 1,
            "cards": cards,
            "k12_index": k12_index,
            "kgraph": {"nodes": nodes, "edges": edges},
            "taxonomy": taxonomy,
            "crosswalk": {"version": 1, "groups": []},
        }
        payload["snapshot_id"] = snapshot_payload_id(payload, knowledge_dir=KNOWLEDGE)
        payload["counts"] = {
            "cards": len(cards),
            "knowledge_points": len(points),
            "kgraph_nodes": len(nodes) if isinstance(nodes, list) else 0,
            "kgraph_edges": len(edges) if isinstance(edges, list) else 0,
            "taxonomy_topics": len(taxonomy.get("topics") or []),
            "crosswalk_groups": 0,
        }
        with self.knowledge_lock:
            self._snapshot_cache = (stamp, copy.deepcopy(payload))
        return payload

    def public_knowledge_snapshot_v2(self) -> tuple[dict[str, Any], dict[str, bytes]]:
        index_path = self.cfg.snapshot_store / "index.json"
        if index_path.is_file():
            try:
                mtime = index_path.stat().st_mtime
            except OSError:
                mtime = 0.0
            pinned_cache = getattr(self, "_snapshot_v2_pinned_cache", None)
            if (
                isinstance(pinned_cache, tuple)
                and len(pinned_cache) == 3
                and pinned_cache[0] == mtime
            ):
                return copy.deepcopy(pinned_cache[1]), pinned_cache[2]
            loaded = kg_snapshot_store.load_active(self.cfg.snapshot_store)
            if loaded is not None:
                manifest, files = loaded
                self._snapshot_v2_pinned_cache = (mtime, manifest, files)
                return copy.deepcopy(manifest), files
        snap = self.public_knowledge_snapshot()
        key = str(snap.get("snapshot_id") or "")
        cache = getattr(self, "_snapshot_v2_cache", None)
        if isinstance(cache, tuple) and len(cache) == 3 and cache[0] == key:
            return copy.deepcopy(cache[1]), cache[2]
        manifest, files = build_snapshot_v2_from_payload(
            snap, knowledge_dir=KNOWLEDGE
        )
        manifest = copy.deepcopy(manifest)
        manifest["snapshot_id"] = key or manifest.get("snapshot_id")
        self._snapshot_v2_cache = (key, manifest, files)
        return copy.deepcopy(manifest), files

    def _kg_admin_state(self) -> dict[str, Any]:
        with self.knowledge_lock:
            kg = self.admin.get("kg")
            if not isinstance(kg, dict):
                kg = {}
                self.admin["kg"] = kg
            if not isinstance(kg.get("decisions"), dict):
                kg["decisions"] = {}
            if not isinstance(kg.get("edge_overrides"), dict):
                kg["edge_overrides"] = {}
            return kg

    def _kg_candidates_file(self) -> Path:
        return KNOWLEDGE / "kgraph" / "candidates" / "edges.jsonl"

    def _abs_public_url(self, path: str) -> str:
        base = str(getattr(self.cfg, "public_base_url", "") or "").rstrip("/")
        rel = str(path or "").strip()
        if not rel:
            return ""
        if not rel.startswith("/"):
            rel = "/" + rel
        return f"{base}{rel}" if base else rel

    def _public_tutor_card(self, card: dict[str, Any], *, include_answers: bool = False) -> dict[str, Any]:
        """WorkBuddy 专家使用的教学视角：补充提示阶梯/常见错因/教学步骤。"""
        view = self._public_card_view(card)
        cid = str(card.get("id") or "")
        view["review_status"] = self._card_review_status(cid)
        refs = self.textbook_refs_for(card)
        if refs:
            view["textbook_refs"] = refs
        for key in ("teaching_steps", "hints_ladder", "common_mistakes", "visual_needs"):
            val = card.get(key)
            if isinstance(val, (list, dict)) and val:
                view[key] = copy.deepcopy(val)
        examples = card.get("example_problems")
        if isinstance(examples, list) and examples:
            if include_answers:
                view["example_problems"] = copy.deepcopy(examples[:3])
            else:
                view["example_problems"] = [
                    {"question": str(e.get("question") or ""), "has_answer": True}
                    for e in examples[:3] if isinstance(e, dict) and e.get("question")
                ]
        view["example_count"] = len(examples) if isinstance(examples, list) else 0
        return view

    def _best_public_knowledge_lesson(self, cid: str) -> dict[str, Any] | None:
        with self.knowledge_lock:
            rows = [
                copy.deepcopy(e) for e in (self.catalog.get("lessons") or [])
                if isinstance(e, dict)
                and str(e.get("content_type") or "knowledge") != "problem"
                and str(e.get("card_id") or "") == cid
                and not e.get("deleted")
                and self._public_lesson_ready(e)
            ]
        if not rows:
            return None
        def rank(e: dict[str, Any]) -> tuple[int, int]:
            status = str(e.get("textbook_status") or "")
            score = 3 if status == "grounded" else (1 if status in ("unverified", "no_evidence", "") else 0)
            return (score, int(e.get("version") or 0))
        lesson = max(rows, key=rank)
        safe = self._safe_lesson_id(str(lesson.get("lesson_id") or ""))
        path = f"/v1/lessons/{safe}/player"
        refs_brief = []
        for ref in lesson.get("textbook_refs") or []:
            if isinstance(ref, dict):
                refs_brief.append({
                    k: ref.get(k) for k in ("book_title", "chapter_title", "section_title", "section_id", "pages")
                    if ref.get(k) not in (None, "", [])
                })
        return {
            "lesson_id": lesson.get("lesson_id"),
            "title": lesson.get("title"),
            "subject": lesson.get("subject"),
            "grade": lesson.get("grade"),
            "chapter": lesson.get("chapter"),
            "kp_ids": lesson.get("kp_ids") or [cid],
            "card_id": cid,
            "duration_s": lesson.get("duration_s"),
            "scene_count": lesson.get("scene_count"),
            "lesson_version": lesson.get("lesson_version") or lesson.get("version") or 1,
            "textbook_status": lesson.get("textbook_status") or "",
            "textbook_refs": refs_brief,
            "player_path": path,
            "player_url": self._abs_public_url(path),
        }

    def recommend_for_question(self, arguments: dict[str, Any] | None) -> dict[str, Any]:
        """WorkBuddy 复合推荐：同题视频 + 关联知识点/微课/知识卡/教材依据。"""
        args = arguments if isinstance(arguments, dict) else {}
        q = str(args.get("question_text") or args.get("q") or "").strip()
        if not q:
            raise ValueError("question_text 必填")
        top_k = max(1, min(8, int(args.get("top_k") or 3)))
        include_answers = bool(args.get("include_answers") or False)
        include_examples = bool(args.get("include_examples") or False)
        subject = str(args.get("subject") or "").strip()
        grade = str(args.get("grade") or "").strip()
        try:
            prob = self.resolve_problem_lesson(
                q=q,
                question_hash=str(args.get("question_hash") or ""),
                figure_hash=str(args.get("figure_hash") or ""),
            )
        except ProblemLessonError as exc:
            prob = {
                "hit": False,
                "reason": exc.code or "error",
                "error": str(exc)[:300],
                "needs_generation": True,
            }
        question_hash = str(prob.get("question_hash") or "")
        template_key = ""
        if prob.get("hit"):
            lesson_obj = prob.get("lesson") if isinstance(prob.get("lesson"), dict) else {}
            meta_obj = prob.get("meta") if isinstance(prob.get("meta"), dict) else {}
            template_key = str(
                lesson_obj.get("template_key") or meta_obj.get("template_key") or ""
            )
            player_path = str(prob.get("player_path") or "")
            problem_lesson = {
                "hit": True,
                "match": prob.get("match") or "exact",
                "lesson_id": prob.get("lesson_id"),
                "title": prob.get("title"),
                "subject": prob.get("subject"),
                "duration_s": prob.get("duration_s"),
                "lesson_key": prob.get("lesson_key"),
                "question_hash": question_hash,
                "figure_hash": prob.get("figure_hash") or "",
                "template_key": template_key,
                "player_path": player_path,
                "player_url": self._abs_public_url(player_path),
                "needs_generation": False,
            }
        else:
            problem_lesson = {
                "hit": False,
                "reason": str(prob.get("reason") or "not_found"),
                "question_hash": question_hash,
                "needs_generation": True,
            }
        hits = self.public_match_cards(q, top_k=max(top_k * 3, 6))
        filtered: list[tuple[dict[str, Any], float]] = []
        for card, score in hits:
            if subject and str(card.get("subject") or "") != subject:
                continue
            if grade and str(card.get("grade") or "") != grade:
                continue
            filtered.append((card, score))
        if not filtered:
            filtered = hits
        if not filtered:
            # 轻量兜底：短语/短题干与卡片标题/关键点做二元组重合召回
            qn = "".join(ch for ch in q.lower() if ch.isalnum())
            qgrams = {qn[i:i + 2] for i in range(max(0, len(qn) - 1))}
            scored_fallback: list[tuple[float, dict[str, Any]]] = []
            if qgrams:
                with self.knowledge_lock:
                    candidates = list(self.cards)
                for card in candidates:
                    hay = "".join(
                        ch for ch in self._card_match_text(card).lower() if ch.isalnum()
                    )
                    grams = {hay[i:i + 2] for i in range(max(0, len(hay) - 1))}
                    if not grams:
                        continue
                    overlap = len(qgrams & grams)
                    if overlap <= 0:
                        continue
                    score = 2.0 * overlap / (len(qgrams) + len(grams))
                    hc = hay.count(qn) if len(qn) >= 2 else 0
                    scored_fallback.append((score * 100 + hc * 10, card))
            scored_fallback.sort(key=lambda item: -item[0])
            filtered = [(card, score) for score, card in scored_fallback[: max(top_k * 3, 6)]]
        recommendations: list[dict[str, Any]] = []
        seen: set[str] = set()
        for card, score in filtered:
            cid = str(card.get("id") or "")
            if not cid or cid in seen:
                continue
            seen.add(cid)
            full = self.cards_by_id.get(cid)
            full = full if isinstance(full, dict) else card
            kp = self.kps_by_id.get(cid) or {}
            refs = self.textbook_refs_for(full)[:2]
            tutor = self._public_tutor_card(full, include_answers=include_answers)
            if not include_examples and not include_answers:
                tutor.pop("example_problems", None)
            lesson = self._best_public_knowledge_lesson(cid)
            recommendations.append({
                "knowledge_point": {
                    "id": cid,
                    "title": str(kp.get("title") or full.get("title") or ""),
                    "subject": str(kp.get("subject") or full.get("subject") or ""),
                    "grade": str(kp.get("grade") or full.get("grade") or ""),
                    "chapter": str(kp.get("chapter") or full.get("chapter") or ""),
                    "section": str(kp.get("section") or ""),
                    "definition_hint": str(kp.get("definition_hint") or ""),
                    "match_score": round(float(score), 2),
                },
                "card": tutor,
                "micro_lesson": lesson,
                "textbook_refs": refs,
            })
            if len(recommendations) >= top_k:
                break
        return {
            "question_hash": question_hash,
            "template_key": template_key,
            "problem_lesson": problem_lesson,
            "recommendations": recommendations,
            "answer_policy": "answers_included" if include_answers else "hint_only",
            "disclaimer": "AI 生成内容仅供学习参考；教材出处以人民教育出版社教材为准。",
        }

    # ---------- MCP-ready read-only data layer ----------
    def _textbook_structure_data(self) -> dict[str, Any]:
        path = KNOWLEDGE / "textbook" / "structure.json"
        try:
            stat = path.stat()
            key: Any = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            return {}
        cache = getattr(self, "_textbook_structure_cache", None)
        if isinstance(cache, tuple) and len(cache) == 2 and cache[0] == key:
            return cache[1]
        data = read_json(path, {}) or {}
        if not isinstance(data, dict):
            data = {}
        self._textbook_structure_cache = (key, data)
        return data

    def _textbook_section_index(self) -> dict[str, dict[str, Any]]:
        books = self._textbook_structure_data().get("books") or []
        out: dict[str, dict[str, Any]] = {}
        for book in books:
            if not isinstance(book, dict):
                continue
            for chapter in book.get("chapters") or []:
                if not isinstance(chapter, dict):
                    continue
                for sec in chapter.get("sections") or []:
                    if not isinstance(sec, dict):
                        continue
                    sid = str(sec.get("section_id") or "").strip()
                    if not sid:
                        continue
                    out[sid] = {
                        "book_id": str(book.get("book_id") or ""),
                        "book_title": str(book.get("title") or ""),
                        "subject": str(book.get("subject") or ""),
                        "stage": str(book.get("stage") or ""),
                        "grade": str(book.get("grade") or ""),
                        "chapter_id": str(chapter.get("chapter_id") or ""),
                        "chapter_title": str(chapter.get("title") or ""),
                        "section_id": sid,
                        "section_title": str(sec.get("title") or ""),
                        "pages": sec.get("pages") if isinstance(sec.get("pages"), list) else [],
                    }
        return out

    def _textbook_mapping_by_section(self) -> dict[str, list[str]]:
        path = KNOWLEDGE / "textbook" / "mappings.json"
        try:
            stat = path.stat()
            key: Any = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            return {}
        cache = getattr(self, "_textbook_mapping_cache", None)
        if isinstance(cache, tuple) and len(cache) == 2 and cache[0] == key:
            return cache[1]
        data = read_json(path, {}) or {}
        by_section: dict[str, list[str]] = {}
        for row in data.get("items") or []:
            if not isinstance(row, dict):
                continue
            sid = str(row.get("section_id") or "").strip()
            kp = str(row.get("kp_id") or row.get("card_id") or "").strip()
            if sid and kp:
                bucket = by_section.setdefault(sid, [])
                if kp not in bucket:
                    bucket.append(kp)
        self._textbook_mapping_cache = (key, by_section)
        return by_section

    @staticmethod
    def _mcp_tool_defs() -> list[dict[str, Any]]:
        def schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
            return {
                "type": "object",
                "properties": properties,
                "required": required or [],
                "additionalProperties": False,
            }

        return [
            {
                "name": "recommend_for_question",
                "description": "复合推荐：输入一道题，一次返回同题视频匹配、关联知识点微课、知识卡提示/错因、教材依据。",
                "inputSchema": schema({
                    "question_text": {"type": "string"},
                    "question_hash": {"type": "string"},
                    "figure_hash": {"type": "string"},
                    "subject": {"type": "string"},
                    "grade": {"type": "string"},
                    "top_k": {"type": "integer", "minimum": 1, "maximum": 8},
                    "include_answers": {"type": "boolean"},
                    "include_examples": {"type": "boolean"},
                }, ["question_text"]),
            },
            {
                "name": "resolve_problem_lesson",
                "description": "按题干精确匹配云端同题题目视频课件（规范化题干 hash + 配图 hash）。",
                "inputSchema": schema({
                    "question_text": {"type": "string"},
                    "question_hash": {"type": "string"},
                    "figure_hash": {"type": "string"},
                }, ["question_text"]),
            },
            {
                "name": "search_knowledge_points",
                "description": "按关键词/学科/年级搜索 K12 知识点（分页）。",
                "inputSchema": schema({
                    "query": {"type": "string"},
                    "subject": {"type": "string"},
                    "grade": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "offset": {"type": "integer", "minimum": 0},
                }),
            },
            {
                "name": "get_knowledge_point",
                "description": "按 id 获取知识点详情、教材证据引用与知识卡审核状态。",
                "inputSchema": schema({"id": {"type": "string"}}, ["id"]),
            },
            {
                "name": "search_knowledge_cards",
                "description": "按关键词/学科/年级搜索知识卡。",
                "inputSchema": schema({
                    "query": {"type": "string"},
                    "subject": {"type": "string"},
                    "grade": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "offset": {"type": "integer", "minimum": 0},
                }),
            },
            {
                "name": "get_knowledge_card",
                "description": "按 id 获取知识卡（含教学步骤、提示阶梯、常见错因、例题、教材依据）。默认答案锁，include_answers=true 才返回例题答案。",
                "inputSchema": schema({
                    "id": {"type": "string"},
                    "include_answers": {"type": "boolean"},
                    "include_tutor": {"type": "boolean"},
                }, ["id"]),
            },
            {
                "name": "get_graph_neighbors",
                "description": "查询知识图谱节点的邻接节点与边（direction=out|in|both）。",
                "inputSchema": schema({
                    "node_id": {"type": "string"},
                    "direction": {"type": "string", "enum": ["out", "in", "both"]},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                }, ["node_id"]),
            },
            {
                "name": "search_textbooks",
                "description": "搜索已解析教材的章/节/书名，返回关联知识点 id。",
                "inputSchema": schema({
                    "query": {"type": "string"},
                    "subject": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                }),
            },
            {
                "name": "get_textbook_section",
                "description": "获取教材小节结构、教材原文证据及关联知识点。",
                "inputSchema": schema({"section_id": {"type": "string"}}, ["section_id"]),
            },
            {
                "name": "list_lessons",
                "description": "列出已发布的微课。",
                "inputSchema": schema({
                    "subject": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "offset": {"type": "integer", "minimum": 0},
                }),
            },
            {
                "name": "get_lesson",
                "description": "获取单个已发布微课的元数据与播放入口。",
                "inputSchema": schema({"lesson_id": {"type": "string"}}, ["lesson_id"]),
            },
            {
                "name": "resolve_lesson",
                "description": "按题干/知识点/卡片解析可播放微课。",
                "inputSchema": schema({
                    "q": {"type": "string"},
                    "kp_id": {"type": "string"},
                    "card_id": {"type": "string"},
                }),
            },
            {
                "name": "get_content_manifest",
                "description": "获取当前内容快照 manifest（版本、能力、文件哈希）。",
                "inputSchema": schema({}),
            },
            {
                "name": "get_content_stats",
                "description": "获取内容统计（知识点/卡片/图谱/教材/微课数量）。",
                "inputSchema": schema({}),
            },
        ]

    def mcp_manifest(self) -> dict[str, Any]:
        snapshot_id = ""
        try:
            manifest, _files = self.public_knowledge_snapshot_v2()
            snapshot_id = str(manifest.get("snapshot_id") or "")
        except Exception:  # noqa: BLE001
            snapshot_id = ""
        return {
            "ok": True,
            "protocol": "mcp",
            "protocolVersion": "2024-11-05",
            "transport": "http-jsonrpc",
            "endpoint": "/mcp",
            "auth": {
                "required": bool(self.cfg.mcp_require_auth),
                "headers": ["Authorization: Bearer <key>", "X-API-Key: <key>", "X-Admin-Token: <token>"],
            },
            "server": {"name": "linkey-content", "version": "1.0.0"},
            "snapshot_id": snapshot_id,
            "tools": [t["name"] for t in self._mcp_tool_defs()],
        }

    def _content_stats(self) -> dict[str, Any]:
        with self.knowledge_lock:
            kps = len(self.kps_order)
            cards = len(self.cards_by_id)
            review_counts = {"pending": 0, "approved": 0, "rejected": 0, "missing": 0}
            for pid in self.kps_order:
                st = self._card_review_status(pid)
                review_counts[st] = review_counts.get(st, 0) + 1
        lessons = self.public_lesson_rows("")
        structure = self._textbook_structure_data()
        books = structure.get("books") if isinstance(structure.get("books"), list) else []
        section_index = self._textbook_section_index()
        ev = self._textbook_evidence_data()
        return {
            "knowledge_points": kps,
            "knowledge_cards": cards,
            "review": review_counts,
            "graph": self._graph_summary(),
            "textbooks": {
                "books": len(books),
                "sections": len(section_index),
                "evidence_kps": len((ev.get("items") or {}) if isinstance(ev.get("items"), dict) else {}),
            },
            "lessons_published": len(lessons),
        }

    def mcp_call_tool(self, name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        args = arguments if isinstance(arguments, dict) else {}
        if name == "recommend_for_question":
            return self.recommend_for_question(args)
        if name == "resolve_problem_lesson":
            q = str(args.get("question_text") or args.get("q") or "").strip()
            if not q:
                raise ValueError("question_text 必填")
            result = self.resolve_problem_lesson(
                q=q,
                question_hash=str(args.get("question_hash") or ""),
                figure_hash=str(args.get("figure_hash") or ""),
            )
            if result.get("hit"):
                player_path = str(result.get("player_path") or "")
                result["player_url"] = self._abs_public_url(player_path)
            return result
        if name == "search_knowledge_points":
            q = str(args.get("query") or "").strip()
            qn = "".join(q.lower().split())
            subject = str(args.get("subject") or "").strip()
            grade = str(args.get("grade") or "").strip()
            limit = max(1, min(100, int(args.get("limit") or 20)))
            offset = max(0, int(args.get("offset") or 0))
            with self.knowledge_lock:
                rows = []
                for pid in self.kps_order:
                    kp = self.kps_by_id.get(pid)
                    if not isinstance(kp, dict):
                        continue
                    if subject and str(kp.get("subject") or "") != subject:
                        continue
                    if grade and str(kp.get("grade") or "") != grade:
                        continue
                    if qn:
                        hay = "".join(
                            str(kp.get(k) or "") for k in (
                                "id", "title", "chapter", "section", "definition_hint", "book_label"
                            )
                        ).lower()
                        if qn not in hay:
                            continue
                    rows.append(pid)
                total = len(rows)
                items = []
                for pid in rows[offset: offset + limit]:
                    kp = self.kps_by_id.get(pid) or {}
                    items.append({
                        k: kp.get(k) for k in (
                            "id", "subject", "stage", "grade", "chapter", "section",
                            "title", "definition_hint", "prerequisites", "visual_needs",
                            "exam_weight", "priority", "book_id", "book_label", "textbook",
                        ) if kp.get(k) is not None
                    })
            return {"total": total, "offset": offset, "limit": limit, "items": items}

        if name == "get_knowledge_point":
            pid = str(args.get("id") or "").strip()
            if not pid:
                raise ValueError("id 必填")
            with self.knowledge_lock:
                kp = copy.deepcopy(self.kps_by_id.get(pid))
                has_card = pid in self.cards_by_id
                review_status = self._card_review_status(pid)
            if kp is None:
                raise KeyError(f"知识点不存在：{pid}")
            return {
                "point": kp,
                "has_card": has_card,
                "card_review_status": review_status,
                "textbook_refs": self.textbook_refs_for(kp),
            }

        if name in ("search_knowledge_cards", "get_knowledge_card"):
            if name == "search_knowledge_cards":
                q = str(args.get("query") or "").strip()
                qn = "".join(q.lower().split())
                subject = str(args.get("subject") or "").strip()
                grade = str(args.get("grade") or "").strip()
                limit = max(1, min(100, int(args.get("limit") or 20)))
                offset = max(0, int(args.get("offset") or 0))
                rows = []
                for card in self.public_cards():
                    if subject and str(card.get("subject") or "") != subject:
                        continue
                    if grade and str(card.get("grade") or "") != grade:
                        continue
                    if qn:
                        hay = self._card_match_text(card).lower()
                        if qn not in hay:
                            continue
                    rows.append(card)
                total = len(rows)
                items = rows[offset: offset + limit]
                for item in items:
                    if not item.get("textbook_refs"):
                        refs = self.textbook_refs_for(item)
                        if refs:
                            item["textbook_refs"] = refs
                return {"total": total, "offset": offset, "limit": limit, "items": items}
            cid = str(args.get("id") or "").strip()
            if not cid:
                raise ValueError("id 必填")
            with self.knowledge_lock:
                card = self.cards_by_id.get(cid)
            if not isinstance(card, dict):
                raise KeyError(f"知识卡不存在：{cid}")
            include_tutor = args.get("include_tutor") is not False
            include_answers = bool(args.get("include_answers") or False)
            if include_tutor:
                return self._public_tutor_card(copy.deepcopy(card), include_answers=include_answers)
            view = self._public_card_view(copy.deepcopy(card))
            view["textbook_refs"] = self.textbook_refs_for(card)
            view["review_status"] = self._card_review_status(cid)
            return view

        if name == "get_graph_neighbors":
            node_id = str(args.get("node_id") or "").strip()
            if not node_id:
                raise ValueError("node_id 必填")
            direction = str(args.get("direction") or "both").strip().lower()
            if direction not in ("out", "in", "both"):
                direction = "both"
            limit = max(1, min(200, int(args.get("limit") or 50)))
            nodes = read_json(KNOWLEDGE / "kgraph" / "nodes.json", []) or []
            edges = read_json(KNOWLEDGE / "kgraph" / "edges.json", []) or []
            with self.knowledge_lock:
                kg_admin = self.admin.get("kg") if isinstance(self.admin.get("kg"), dict) else {}
                edge_overrides = kg_admin.get("edge_overrides") if isinstance(kg_admin.get("edge_overrides"), dict) else {}
            node_by_id = {
                str(n.get("id")): n for n in nodes if isinstance(n, dict) and n.get("id")
            }
            if edge_overrides and isinstance(edges, list):
                edges = kg_review_ops.apply_edge_overrides(edges, node_by_id, edge_overrides)
            node = node_by_id.get(node_id)
            if node is None:
                raise KeyError(f"图谱节点不存在：{node_id}")
            related_edges = []
            neighbor_ids: list[str] = []
            for edge in edges if isinstance(edges, list) else []:
                if not isinstance(edge, dict):
                    continue
                src = str(edge.get("source") or edge.get("from") or "")
                dst = str(edge.get("target") or edge.get("to") or "")
                match = False
                if direction in ("out", "both") and src == node_id:
                    match = True
                    other = dst
                elif direction in ("in", "both") and dst == node_id:
                    match = True
                    other = src
                else:
                    other = ""
                if match:
                    related_edges.append(edge)
                    if other and other not in neighbor_ids:
                        neighbor_ids.append(other)
                if len(related_edges) >= limit:
                    break
            neighbors = [
                {
                    "id": nid,
                    "name": str((node_by_id.get(nid) or {}).get("name") or ""),
                    "subject": str((node_by_id.get(nid) or {}).get("subject") or ""),
                    "grade": str((node_by_id.get(nid) or {}).get("grade") or ""),
                    "node_type": str((node_by_id.get(nid) or {}).get("node_type") or ""),
                }
                for nid in neighbor_ids[:limit]
            ]
            return {
                "node": node,
                "direction": direction,
                "edges": related_edges[:limit],
                "neighbors": neighbors,
            }

        if name == "search_textbooks":
            q = str(args.get("query") or "").strip()
            qn = "".join(q.lower().split())
            subject = str(args.get("subject") or "").strip()
            limit = max(1, min(100, int(args.get("limit") or 20)))
            section_index = self._textbook_section_index()
            by_section = self._textbook_mapping_by_section()
            rows = []
            for sid, sec in section_index.items():
                if subject and sec.get("subject") != subject:
                    continue
                hay = "".join(
                    str(sec.get(k) or "") for k in ("book_title", "chapter_title", "section_title", "section_id")
                ).lower()
                if qn and qn not in hay:
                    continue
                rows.append({**sec, "kp_ids": by_section.get(sid, [])[:20]})
            return {"total": len(rows), "items": rows[:limit]}

        if name == "get_textbook_section":
            sid = str(args.get("section_id") or "").strip()
            if not sid:
                raise ValueError("section_id 必填")
            section = self._textbook_section_index().get(sid)
            if section is None:
                raise KeyError(f"教材小节不存在：{sid}")
            kp_ids = self._textbook_mapping_by_section().get(sid, [])
            ev_items = self._textbook_evidence_data().get("items") or {}
            ev_items = ev_items if isinstance(ev_items, dict) else {}
            related = []
            evidence = []
            for kp_id in kp_ids[:20]:
                kp = self.kps_by_id.get(kp_id) or {}
                related.append({
                    "id": kp_id,
                    "title": str(kp.get("title") or ""),
                    "subject": str(kp.get("subject") or ""),
                    "grade": str(kp.get("grade") or ""),
                })
                row = ev_items.get(kp_id)
                refs = row.get("refs") if isinstance(row, dict) else row
                if isinstance(refs, list):
                    for ref in refs:
                        if isinstance(ref, dict) and str(ref.get("section_id") or "") == sid:
                            evidence.append({
                                "kp_id": kp_id,
                                "quote": str(ref.get("quote") or ""),
                                "score": ref.get("score"),
                            })
            return {
                "section": section,
                "related_knowledge_points": related,
                "evidence": evidence[:20],
            }

        if name == "list_lessons":
            subject = str(args.get("subject") or "").strip()
            limit = max(1, min(100, int(args.get("limit") or 20)))
            offset = max(0, int(args.get("offset") or 0))
            rows = self.public_lesson_rows(subject)
            return {
                "total": len(rows),
                "offset": offset,
                "limit": limit,
                "items": rows[offset: offset + limit],
            }

        if name == "get_lesson":
            lid = str(args.get("lesson_id") or "").strip()
            if not lid:
                raise ValueError("lesson_id 必填")
            entry = self._find_public_lesson(lid)
            if entry is None:
                raise KeyError(f"课件不存在或未发布：{lid}")
            safe = self._safe_lesson_id(str(entry.get("lesson_id") or lid))
            return {
                "lesson": {
                    k: entry.get(k) for k in (
                        "lesson_id", "title", "subject", "grade", "chapter", "kp_ids",
                        "card_id", "content_type", "duration_s", "version", "scene_count",
                        "published", "primary_kp", "textbook_status", "textbook_refs",
                        "textbook_grounding",
                    ) if entry.get(k) is not None
                },
                "player_path": f"/v1/lessons/{safe}/player",
            }

        if name == "resolve_lesson":
            return self.public_resolve(
                q=str(args.get("q") or ""),
                card_id=str(args.get("card_id") or ""),
                kp_id=str(args.get("kp_id") or ""),
            )

        if name == "get_content_manifest":
            manifest, _files = self.public_knowledge_snapshot_v2()
            return manifest

        if name == "get_content_stats":
            return self._content_stats()

        raise ValueError(f"未知工具：{name}")

    def list_kg_candidates(self, status: str = "") -> dict[str, Any]:
        candidates = kg_review_ops.load_candidates(self._kg_candidates_file())
        kg = self._kg_admin_state()
        rows = kg_review_ops.merge_candidates_with_decisions(
            candidates, kg.get("decisions"), status_filter=str(status or "")
        )
        return {
            "ok": True,
            "total": len(rows),
            "candidates": rows,
            "stats": kg_review_ops.candidate_stats(candidates, kg.get("decisions")),
        }

    def review_kg_candidate(
        self,
        candidate_id: str,
        decision: str,
        *,
        strength: str = "",
        reason: str = "",
        reviewer: str = "admin",
    ) -> dict[str, Any]:
        candidates = kg_review_ops.load_candidates(self._kg_candidates_file())
        kg = self._kg_admin_state()
        result = kg_review_ops.review_candidate(
            candidates,
            kg["decisions"],
            kg["edge_overrides"],
            candidate_id,
            decision=decision,
            strength=strength,
            reason=reason,
            reviewer=reviewer,
        )
        self.save_admin()
        # 清理快照缓存，使下一次请求反映新审核边
        with self.knowledge_lock:
            self._snapshot_cache = None
        self._schedule_snapshot_release(f"kg-review:{candidate_id}")
        return {
            "ok": True,
            "candidate": result["candidate"],
            "stats": kg_review_ops.candidate_stats(candidates, kg["decisions"]),
        }

    def list_textbooks(self) -> dict[str, Any]:
        data = read_json(self.cfg.home / "textbook_manifests.json", None)
        if not isinstance(data, dict):
            data = {"schema_version": 1, "books": {}}
        books = data.get("books") if isinstance(data.get("books"), dict) else {}
        status_counts: dict[str, int] = {}
        for row in books.values():
            if isinstance(row, dict):
                st = str(row.get("status") or "unknown")
                status_counts[st] = status_counts.get(st, 0) + 1
        return {
            "ok": True,
            "total": len(books),
            "status": status_counts,
            "updated_at": data.get("updated_at") or "",
            "books": books,
        }

    def list_kg_snapshots(self) -> dict[str, Any]:
        return kg_snapshot_store.list_snapshots(self.cfg.snapshot_store)

    def _persist_kg_snapshot_store(self) -> None:
        try:
            removed = kg_snapshot_store.prune_snapshots(
                self.cfg.snapshot_store,
                keep=int(getattr(self.cfg, "snapshot_keep", 8) or 8),
            )
            if removed.get("removed"):
                log(f"[snapshot] pruned {len(removed['removed'])} old snapshot(s)")
        except Exception as exc:  # noqa: BLE001
            log(f"[snapshot] prune skipped: {type(exc).__name__}: {exc}")
        data = kg_snapshot_store.export_tar(self.cfg.snapshot_store)
        tmp = self.cfg.home / "snapshot-store.tar.gz"
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(data)
        if not self.cfg.skip_upload:
            self.storage.upload(
                tmp, self.cfg.snapshot_store_key, content_type="application/gzip"
            )

    def release_kg_snapshot(
        self, *, note: str = "", activate: bool = True, skip_if_same: bool = False
    ) -> dict[str, Any]:
        with self._snapshot_release_lock:
            snap = self.public_knowledge_snapshot()
            snapshot_id = str(snap.get("snapshot_id") or "")
            if skip_if_same and snapshot_id:
                index = kg_snapshot_store.load_index(self.cfg.snapshot_store)
                if str(index.get("active_snapshot_id") or "") == snapshot_id:
                    return {
                        "ok": True,
                        "skipped": True,
                        "snapshot_id": snapshot_id,
                        "active_snapshot_id": snapshot_id,
                        "reason": "unchanged",
                    }
            manifest, files = build_snapshot_v2_from_payload(snap, knowledge_dir=KNOWLEDGE)
            manifest = dict(manifest)
            manifest["snapshot_id"] = snapshot_id or str(manifest.get("snapshot_id"))
            result = kg_snapshot_store.write_release(
                self.cfg.snapshot_store, manifest, files, note=note, activate=activate
            )
            self._persist_kg_snapshot_store()
            self._snapshot_v2_pinned_cache = None
            return result

    def _snapshot_release_loop(self) -> None:
        debounce = max(
            0.05,
            float(getattr(self.cfg, "snapshot_release_debounce", 120.0) or 120.0),
        )
        while not self._snapshot_release_stop.is_set():
            if not self._snapshot_release_event.wait(1.0):
                continue
            if self._snapshot_release_stop.wait(debounce):
                return
            self._snapshot_release_event.clear()
            try:
                result = self.release_kg_snapshot(
                    note="auto: knowledge content changed",
                    activate=True,
                    skip_if_same=True,
                )
                if result.get("skipped"):
                    log(f"[snapshot-auto] unchanged {result.get('snapshot_id')}")
                else:
                    log(
                        f"[snapshot-auto] released {result.get('snapshot_id')} "
                        f"active={result.get('active_snapshot_id')}"
                    )
            except Exception as exc:  # noqa: BLE001
                log(f"[snapshot-auto] release failed: {type(exc).__name__}: {exc}")

    def _start_snapshot_release_thread(self) -> None:
        with self.knowledge_lock:
            if self._snapshot_release_thread_started:
                return
            self._snapshot_release_thread_started = True
        threading.Thread(
            target=self._snapshot_release_loop,
            daemon=True,
            name="snapshot-auto-release",
        ).start()

    def _schedule_snapshot_release(self, reason: str = "") -> None:
        """Coalesce content mutations and publish a new active snapshot after quiet."""
        if not getattr(self.cfg, "auto_snapshot_release", True):
            return
        if self._snapshot_release_stop.is_set():
            return
        self._snapshot_release_event.set()
        self._start_snapshot_release_thread()

    def activate_kg_snapshot(self, snapshot_id: str) -> dict[str, Any]:
        result = kg_snapshot_store.activate_snapshot(self.cfg.snapshot_store, snapshot_id)
        self._persist_kg_snapshot_store()
        self._snapshot_v2_pinned_cache = None
        return result

    def rollback_kg_snapshot(self) -> dict[str, Any]:
        result = kg_snapshot_store.rollback_snapshot(self.cfg.snapshot_store)
        self._persist_kg_snapshot_store()
        self._snapshot_v2_pinned_cache = None
        return result

    def pending_cards(self) -> list[dict[str, Any]]:
        now = time.time()
        only = set(self.cfg.ids)
        done = self.state.setdefault("lessons", {})
        catalog_ids = {
            str(entry.get("lesson_id") or "")
            for entry in (self.catalog.get("lessons") or [])
            if isinstance(entry, dict)
        }
        rows: list[tuple[int, int, dict[str, Any], str]] = []
        for idx, card in enumerate(self.cards):
            cid = str(card.get("id") or "")
            subject = str(card.get("subject") or "")
            if only and cid not in only:
                continue
            # 只有通过 AI 审核的知识卡才进入微课生成队列；驳回/审核中一律跳过。
            if self._card_review_status(cid) != "approved":
                continue
            cv = self.card_versions.get(cid) or card_version_for(card)
            row = done.get(cid) or {}
            if row.get("status") == "done" and not self.cfg.force:
                if not row.get("card_version") or row.get("card_version") == cv:
                    # done 但目录里没有对应条目 = 上次上传/合并半途中断，重新生成修复。
                    if f"{cid}:standard" in catalog_ids:
                        continue
                    log(f"[repair] {cid} state=done 但 catalog 缺失，重新入队")
            if row.get("status") == "dead":
                continue
            if row.get("status") == "failed":
                if int(row.get("attempts") or 0) >= self.cfg.max_attempts:
                    row["status"] = "dead"
                    row["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    continue
                if float(row.get("next_retry_at") or 0) > now:
                    continue
            rows.append((_card_priority_rank(card), idx, card, cv))
        rows.sort(key=lambda item: (item[0], item[1]))
        return [
            {"card": card, "card_version": cv}
            for _, _, card, cv in rows
        ]

    def _sync_pending_jobs(self) -> int:
        """把待生成知识卡同步为 DB 队列 job（CLOUDFACTORY_USE_DB_QUEUE=1 时使用）。"""
        queued = 0
        lessons = self.state.get("lessons") or {}
        for row in self.pending_cards():
            card = row.get("card") or {}
            cid = str(card.get("id") or "")
            if not cid:
                continue
            cv = str(row.get("card_version") or self.card_versions.get(cid) or "")
            state_row = lessons.get(cid) if isinstance(lessons, dict) else None
            try:
                attempts = int((state_row or {}).get("attempts") or 0)
            except (TypeError, ValueError, AttributeError):
                attempts = 0
            try:
                epoch = int((state_row or {}).get("job_epoch") or 0)
            except (TypeError, ValueError, AttributeError):
                epoch = 0
            # Include the regeneration epoch: attempts reset to 0 on success
            # and on explicit regenerate, so without it the old succeeded
            # idempotency key would swallow the new job forever.
            idem = f"knowledge_lesson:{cid}:{cv}:a{attempts}:e{epoch}"
            priority = max(0, min(99, _card_priority_rank(card) + 1))
            _job, created = self.job_queue.enqueue(
                "knowledge_lesson",
                target_type="card",
                target_id=cid,
                target_version=cv,
                payload={"card_id": cid, "card_version": cv},
                idempotency_key=idem,
                priority=priority,
                max_attempts=self.cfg.max_attempts,
            )
            if created:
                queued += 1
        return queued

    # ---------- generation ----------
    def _script(self, name: str, args: list[str], timeout: int) -> None:
        env = os.environ.copy()
        env["DEEPTUTOR_HOME"] = str(self.cfg.home)
        env["DEEPTUTOR_REMOTION_RUNTIME"] = str(REMOTION_RUNTIME)
        env["PYTHONPATH"] = os.pathsep.join(
            [str(VENDOR), str(SCRIPTS), env.get("PYTHONPATH", "")]
        ).strip(os.pathsep)
        cmd = [sys.executable, str(SCRIPTS / name), *args]
        log(f"[script] {name} {' '.join(args[:4])}")
        r = subprocess.run(
            cmd,
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        out = ((r.stdout or "") + (r.stderr or "")).strip()
        if r.returncode != 0:
            raise RuntimeError(
                f"{name} failed rc={r.returncode}: {out[-1500:]}"
            )
        if out:
            log(f"[script] {name}: {out[-600:]}")

    async def _generate_capability(
        self, card: dict[str, Any], card_version: str
    ) -> Path:
        from deeptutor.agents.video_lesson.capability import VideoLessonCapability
        from deeptutor.core.context import UnifiedContext
        from deeptutor.runtime.stream_bus import StreamBus
        from build_builtin_lessons import build_lesson_prompt

        cid = str(card["id"])
        meta0 = card.get("meta") if isinstance(card.get("meta"), dict) else {}
        refs = meta0.get("textbook_refs") if isinstance(meta0.get("textbook_refs"), list) else []
        if not refs:
            refs = self.textbook_refs_for(card)
            if refs:
                card = copy.deepcopy(card)
                card.setdefault("meta", {})
                if isinstance(card["meta"], dict):
                    card["meta"]["textbook_refs"] = refs
        text = build_lesson_prompt(card)
        turn_id = f"turn_cloud_{cid}_{int(time.time())}_{os.getpid()}"
        ctx = UnifiedContext(
            session_id="cloud-factory",
            user_message=text,
            active_capability="video_lesson",
            language="zh",
            config_overrides={
                "lesson_mode": "knowledge_micro_lesson",
                "card_id": cid,
                "card_version": card_version,
                "textbook_refs": refs,
                "cache_salt": __import__("hashlib")
                .sha256(text.encode("utf-8"))
                .hexdigest()[:12],
            },
            metadata={
                "turn_id": turn_id,
                "lesson_mode": "knowledge_micro_lesson",
            },
        )
        bus = StreamBus(max_history=2000)

        async def consume() -> None:
            try:
                async for ev in bus.subscribe():
                    etype = getattr(ev.type, "value", str(ev.type))
                    if etype in {"stage", "progress", "error", "result"}:
                        content = (ev.content or "").replace("\n", " ")[:200]
                        log(
                            f"[event] {etype} {ev.source or ''} {ev.stage or ''} {content}"
                        )
            except asyncio.CancelledError:
                return

        consumer = asyncio.create_task(consume())
        started = time.monotonic()
        try:
            await asyncio.wait_for(
                VideoLessonCapability().run(ctx, bus),
                timeout=self.cfg.timeout,
            )
        finally:
            try:
                await bus.close()
            except Exception:  # noqa: BLE001
                pass
            consumer.cancel()
            try:
                await consumer
            except (asyncio.CancelledError, Exception):
                pass
        log(f"[generate] {cid} capability done in {time.monotonic() - started:.1f}s")

        from deeptutor.services.path_service import get_path_service

        base_dir = get_path_service().get_agent_dir("video_lesson") / turn_id
        if not (base_dir / "artifacts" / "lesson.html").is_file():
            # 兜底：按最新 mtime 找本次生成的 lesson.html
            root = get_path_service().get_agent_dir("video_lesson")
            candidates = sorted(
                (p.parent.parent for p in root.glob("*/artifacts/lesson.html")),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if candidates:
                base_dir = candidates[0]
        if not (base_dir / "artifacts" / "lesson.html").is_file():
            raise RuntimeError("generation finished without artifacts/lesson.html")
        return base_dir

    def _lesson_script_text(self, subject: str, cid: str) -> str:
        """读取已归档微课的脚本正文（lesson-spec.json），供教材紧扣度审计。"""
        from_path = LESSONS / subject / cid / "source" / "lesson-spec.json"
        if from_path.is_file():
            spec = read_json(from_path, None)
            if isinstance(spec, dict):
                try:
                    vendor = str(ROOT / "vendor" / "DeepTutor")
                    if vendor not in sys.path:
                        sys.path.insert(0, vendor)
                    from deeptutor.agents.video_lesson.textbook_check import spec_text

                    text = spec_text(spec)
                    if text.strip():
                        return text
                except Exception:  # noqa: BLE001
                    pass
        # 回退：至少汇总 meta 标题/摘要 + lesson-plan
        parts: list[str] = []
        meta = read_json(LESSONS / subject / cid / "meta.json", {}) or {}
        if isinstance(meta, dict):
            parts.extend([str(meta.get("title") or ""), str(meta.get("summary") or "")])
        return "\n".join(p for p in parts if p.strip())

    async def _ai_review_lesson_textbook(
        self,
        card: dict[str, Any],
        refs: list[dict[str, Any]],
        lesson_text: str,
    ) -> dict[str, Any]:
        """独立 AI 教研审核：对照教材摘录审查微课脚本是否紧扣教材。"""
        from build_knowledge_cards import extract_json
        from deeptutor.services.llm.config import get_llm_config
        from deeptutor.services.llm.factory import complete_with_config

        card_view = {
            k: card.get(k)
            for k in (
                "id", "title", "subject", "grade", "chapter", "definition",
                "key_points", "teaching_steps", "common_mistakes",
            )
            if card.get(k) not in (None, "", [])
        }
        refs_view = []
        for ref in refs[:2]:
            if not isinstance(ref, dict):
                continue
            refs_view.append({
                "book": str(ref.get("book_title") or ""),
                "chapter": str(ref.get("chapter_title") or ""),
                "section": str(ref.get("section_title") or ""),
                "section_id": str(ref.get("section_id") or ""),
                "pages": ref.get("pages") or [],
                "quote": str(ref.get("quote") or "")[:400],
            })
        prompt = (
            "你是 K12 教研审核员。请对照【知识卡】和【教材依据】审核下面这节微课脚本是否紧扣教材、科学正确。\n"
            "判定标准：\n"
            "- fail：与教材摘录/知识卡的核心定义、公式、定律或例题结论矛盾；编造教材出处/页码；明显超纲；存在高严重性科学错误；\n"
            "- warn：主口径与教材一致，但有轻微遗漏、表述不够准确或教材贴合度一般；\n"
            "- pass：核心概念、术语、步骤/例题口径与教材依据一致，紧扣教材。\n"
            "请只输出一个 JSON 对象，字段：verdict(pass|warn|fail)、summary(中文一句话)、"
            "textbook_fit(strong|partial|weak|none)、issues(数组，元素 {severity: high|mid|low, type: definition|scope|formula|example|citation|coverage|other, desc})、"
            "recalc(涉及例题/公式时的重算依据，可为空)。\n\n"
            f"【知识卡】\n{json.dumps(card_view, ensure_ascii=False)[:5000]}\n\n"
            f"【教材依据】\n{json.dumps(refs_view, ensure_ascii=False)[:4000]}\n\n"
            f"【微课脚本】\n{str(lesson_text or '')[:9000]}"
        )
        config = get_llm_config()
        config.reasoning_effort = "low"
        system = "You are a strict K12 textbook-fidelity reviewer. Always respond in JSON."
        last_error = ""
        for _attempt in range(2):
            reply = await complete_with_config(
                config, prompt, system_prompt=system, max_tokens=3000
            )
            if not str(reply or "").strip():
                reply = await complete_with_config(
                    config, prompt, system_prompt=system, max_tokens=6000
                )
            data = extract_json(str(reply or ""))
            if isinstance(data, dict) and str(data.get("verdict") or "") in ("pass", "warn", "fail"):
                data["model"] = str(getattr(config, "model", self.cfg.model) or self.cfg.model)
                data["reviewed_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                return data
            last_error = "lesson reviewer returned invalid JSON"
            prompt = prompt + "\n\n上一次输出不是合法 JSON；请只输出要求的 JSON 对象。"
        raise ValueError(last_error or "AI 微课审核失败")

    @staticmethod
    def _compact_lesson_audit(audit: dict[str, Any]) -> dict[str, Any]:
        ai = audit.get("ai_review") if isinstance(audit.get("ai_review"), dict) else {}
        issues = ai.get("issues") if isinstance(ai.get("issues"), list) else []
        return {
            "status": str(audit.get("status") or ""),
            "publish_allowed": bool(audit.get("publish_allowed", True)),
            "score": audit.get("score", 0.0),
            "quote_coverage": audit.get("quote_coverage", 0.0),
            "card_coverage": audit.get("card_coverage", 0.0),
            "refs_count": int(audit.get("refs_count") or 0),
            "min_coverage": audit.get("min_coverage"),
            "issues": [str(x)[:240] for x in (audit.get("issues") or [])][:4],
            "ai_review": {
                "verdict": str(ai.get("verdict") or ""),
                "summary": str(ai.get("summary") or "")[:300],
                "textbook_fit": str(ai.get("textbook_fit") or ""),
                "issues": issues[:5],
                "model": str(ai.get("model") or "")[:80],
                "reviewed_at": str(ai.get("reviewed_at") or ""),
            } if ai else None,
        }

    def _audit_lesson_textbook(
        self, card: dict[str, Any], subject: str, cid: str, card_version: str
    ) -> dict[str, Any]:
        """微课生成后的教材紧扣度审核（确定性 + AI 教研审核），决定能否自动发布。"""
        if not getattr(self.cfg, "textbook_gate_enabled", True):
            return {
                "status": "disabled",
                "publish_allowed": True,
                "score": 0.0,
                "quote_coverage": 0.0,
                "card_coverage": 0.0,
                "refs_count": 0,
                "issues": ["教材门禁已关闭"],
                "ai_review": None,
                "gate_strict": False,
                "card_version": card_version,
            }
        vendor = str(ROOT / "vendor" / "DeepTutor")
        if vendor not in sys.path:
            sys.path.insert(0, vendor)
        from deeptutor.agents.video_lesson.textbook_check import assess_textbook_grounding

        refs = self.textbook_refs_for(card)
        text = self._lesson_script_text(subject, cid)
        deterministic = assess_textbook_grounding(text, refs=refs, card=card)
        base: dict[str, Any] = {
            **deterministic,
            "card_id": cid,
            "card_version": card_version,
            "text_chars": len(text),
            "gate_strict": bool(getattr(self.cfg, "textbook_gate_strict", True)),
            "ai_review": None,
            "audited_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        if not refs:
            base["issues"] = ["未匹配教材证据：按 no_evidence 标记，不做教材贴合判定"]
            base["publish_allowed"] = not bool(getattr(self.cfg, "textbook_require_evidence", False))
            return base
        ai_review: dict[str, Any]
        try:
            ai_review = asyncio.run(
                self._ai_review_lesson_textbook(card, refs, text)
            )
        except Exception as exc:  # noqa: BLE001
            ai_review = {
                "verdict": "error",
                "summary": f"{type(exc).__name__}: {exc}"[:300],
                "textbook_fit": "unknown",
                "issues": [],
            }
        base["ai_review"] = ai_review
        verdict = str(ai_review.get("verdict") or "error")
        ai_issues = ai_review.get("issues") if isinstance(ai_review.get("issues"), list) else []
        high = [
            i for i in ai_issues
            if isinstance(i, dict) and str(i.get("severity") or "").lower() == "high"
        ]
        deterministic_ok = deterministic.get("status") == "grounded"
        ai_ok = verdict in ("pass", "warn") and not high
        if deterministic_ok and ai_ok:
            status = "grounded"
        elif deterministic_ok and (verdict == "fail" or high):
            status = "ungrounded"
        elif not deterministic_ok and ai_ok:
            status = "low_overlap"
        elif verdict == "error":
            status = "review_error"
        else:
            status = "ungrounded"
        base["status"] = status
        if status == "grounded":
            base["publish_allowed"] = True
        elif status in ("low_overlap", "review_error"):
            base["publish_allowed"] = not bool(getattr(self.cfg, "textbook_gate_strict", True))
        else:
            base["publish_allowed"] = False
        if not base["issues"]:
            base["issues"] = []
        return base

    def _write_lesson_audit_meta(
        self, card: dict[str, Any], subject: str, cid: str, audit: dict[str, Any]
    ) -> None:
        meta_path = LESSONS / subject / cid / "meta.json"
        meta = read_json(meta_path, {}) or {}
        if not isinstance(meta, dict):
            meta = {}
        refs = self.textbook_refs_for(card)
        if refs:
            meta["textbook_refs"] = refs[:2]
        meta["textbook_grounding"] = audit
        write_json(meta_path, meta)

    def _archive_lesson(
        self, base_dir: Path, card: dict[str, Any], card_version: str
    ) -> None:
        from build_builtin_lessons import LESSON_PROMPT_VERSION

        cid = str(card["id"])
        subject = str(card.get("subject") or "")
        out_dir = LESSONS / subject / cid
        if out_dir.exists():
            shutil.rmtree(out_dir)
        (out_dir / "source").mkdir(parents=True, exist_ok=True)
        shutil.copy2(base_dir / "artifacts" / "lesson.html", out_dir / "lesson.html")
        shutil.copy2(base_dir / "artifacts" / "meta.json", out_dir / "meta.json")
        src = base_dir / "source"
        for name in (
            "Lesson.tsx",
            "voice.ts",
            "lesson-spec.json",
            "lesson-plan.json",
            "scene_spec.tsx",
            "kit.tsx",
            "figures.tsx",
            "china_outline.json",
        ):
            if (src / name).is_file():
                shutil.copy2(src / name, out_dir / "source" / name)
        if not (out_dir / "source" / "Lesson.tsx").is_file():
            raise RuntimeError("generation produced no source/Lesson.tsx")

        meta = read_json(out_dir / "meta.json", {}) or {}
        interactive_figure = None
        if isinstance(meta, dict):
            meta["card_id"] = cid
            meta["subject"] = subject
            meta["grade"] = card.get("grade")
            meta["chapter"] = card.get("chapter")
            meta["card_version"] = card_version
            meta["prompt_version"] = LESSON_PROMPT_VERSION
            meta["source_review"] = str(card.get("review") or "seed")
            meta["lesson_mode"] = "knowledge_micro_lesson"
            meta["content_type"] = "knowledge"
            meta["kp_ids"] = [cid]
            meta["primary_kp"] = cid
            card_meta = card.get("meta") if isinstance(card.get("meta"), dict) else {}
            refs = card_meta.get("textbook_refs")
            if isinstance(refs, list) and refs:
                meta["textbook_refs"] = refs[:2]
            meta.setdefault("lesson_version", 1)
            # Teachable Figures 试点：云端微课同步归档配套交互图解。
            try:
                vendor = str(ROOT / "vendor" / "DeepTutor")
                if vendor not in sys.path:
                    sys.path.insert(0, vendor)
                from deeptutor.services.interactive_figures import attach_to_lesson_dir

                attached = attach_to_lesson_dir(card, out_dir)
                if attached:
                    meta["interactive_figure"] = attached
                    interactive_figure = attached
            except Exception as fig_exc:  # noqa: BLE001 — 图解可选，不挡出片
                log(f"[interactive-figure] {cid} attach skipped: {type(fig_exc).__name__}: {fig_exc}")
            write_json(out_dir / "meta.json", meta)

        duration_s = int(meta.get("duration_s") or 0)
        manifest = read_json(MANIFEST, {"lessons": {}}) or {"lessons": {}}
        manifest_entry = {
            "title": card.get("title", ""),
            "subject": subject,
            "grade": card.get("grade", ""),
            "path": f"{subject}/{cid}/lesson.html",
            "built_at": time.strftime("%Y-%m-%d %H:%M"),
            "bytes": (out_dir / "lesson.html").stat().st_size,
            "duration_s": duration_s,
            "card_version": card_version,
            "prompt_version": LESSON_PROMPT_VERSION,
        }
        if interactive_figure:
            manifest_entry["interactive_figure"] = interactive_figure
        manifest.setdefault("lessons", {})[cid] = manifest_entry
        write_json(MANIFEST, manifest)

    def _merge_catalog(self, cid: str) -> None:
        local_catalog = read_json(OUT / "cloud" / "catalog.json", {}) or {}
        local_lessons = local_catalog.get("lessons") or []
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        lessons = self.catalog.setdefault("lessons", [])
        idx = {l.get("lesson_id"): i for i, l in enumerate(lessons) if isinstance(l, dict)}
        audit = self._lesson_audits.pop(cid, None)
        for entry in local_lessons:
            entry = copy.deepcopy(entry)
            entry["uploaded"] = True
            entry["uploaded_at"] = now
            entry["source"] = "cloud_factory"
            gate_ok = True
            if isinstance(entry, dict) and str(entry.get("card_id") or cid) == cid:
                if audit is not None:
                    gate_ok = bool(audit.get("publish_allowed", True))
                    entry["textbook_status"] = str(audit.get("status") or "")
                    entry["textbook_publish_allowed"] = gate_ok
                    entry["textbook_grounding"] = self._compact_lesson_audit(audit)
                    refs_brief = []
                    for ref in self.textbook_refs_for({"id": cid})[:2]:
                        if isinstance(ref, dict):
                            refs_brief.append({
                                "book_id": ref.get("book_id"),
                                "book_title": ref.get("book_title"),
                                "chapter_title": ref.get("chapter_title"),
                                "section_id": ref.get("section_id"),
                                "section_title": ref.get("section_title"),
                                "pages": (ref.get("pages") or [])[:2],
                            })
                    if refs_brief:
                        entry["textbook_refs"] = refs_brief
            publish_now = bool(self.cfg.publish) and gate_ok
            entry["status"] = "published" if publish_now else "draft"
            entry["published"] = publish_now
            if publish_now:
                entry["published_at"] = now
                entry["auto_published"] = True
            elif not gate_ok and audit is not None:
                entry["unpublished_reason"] = f"textbook_{audit.get('status')}"
            lid = entry.get("lesson_id")
            if lid in idx:
                lessons[idx[lid]] = entry
            else:
                idx[lid] = len(lessons)
                lessons.append(entry)
        engines = self.catalog.setdefault("engines", [])
        engine_by_ver = {
            e.get("engine_version"): e for e in engines if isinstance(e, dict)
        }
        for engine in local_catalog.get("engines") or []:
            ver = engine.get("engine_version")
            if ver not in engine_by_ver:
                engine = copy.deepcopy(engine)
                engine["uploaded"] = True
                engine["uploaded_at"] = now
                engines.append(engine)
        self.catalog["schema_version"] = 2
        self.catalog.setdefault("base_url", self.cfg.storage_base_url)
        self.catalog.setdefault("gateway_url", self.cfg.gateway_url)
        self.catalog["generated_at"] = self.catalog.get("generated_at") or now
        self.catalog["note"] = (
            "CloudBase 云端工厂增量维护；AI 审核通过的知识卡对应课件自动发布，"
            "uploaded=true 表示对象已上传私有桶；应用端只读取 published+uploaded 的课件"
        )

    def process_one(self, task: dict[str, Any]) -> bool:
        card = task["card"]
        card_meta0 = card.get("meta") if isinstance(card.get("meta"), dict) else {}
        if not (isinstance(card_meta0.get("textbook_refs"), list) and card_meta0.get("textbook_refs")):
            refs0 = self.textbook_refs_for(card)
            if refs0:
                card = copy.deepcopy(card)
                card.setdefault("meta", {})
                if isinstance(card["meta"], dict):
                    card["meta"]["textbook_refs"] = refs0
        cid = str(card["id"])
        subject = str(card.get("subject") or "")
        cv = str(task["card_version"])
        row = self.state.setdefault("lessons", {}).setdefault(cid, {})
        attempts = int(row.get("attempts") or 0) + 1
        row.update(
            {
                "status": "running",
                "step": "generate",
                "attempts": attempts,
                "card_version": cv,
                "title": card.get("title", ""),
                "subject": subject,
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "error": "",
            }
        )
        set_status(
            state="running",
            current=[cid],
            done_today=self._done_today(),
            pending=len(self.pending_cards()),
        )
        self.save_state()
        started = time.time()
        base_dir: Path | None = None
        try:
            log(f"[task] {cid} start (attempt {attempts}) {card.get('title','')}")
            base_dir = asyncio.run(self._generate_capability(card, cv))
            row["step"] = "archive"
            self.save_state()
            self._archive_lesson(base_dir, card, cv)
            row["step"] = "audit"
            self.save_state()
            audit = self._audit_lesson_textbook(card, subject, cid, cv)
            self._lesson_audits[cid] = audit
            try:
                self._write_lesson_audit_meta(card, subject, cid, audit)
            except Exception as exc:  # noqa: BLE001 — audit metadata must not block
                log(f"[textbook-audit] meta write failed {cid}: {type(exc).__name__}: {exc}")
            row["textbook_status"] = audit.get("status")
            log(
                f"[textbook-audit] {cid} status={audit.get('status')} "
                f"score={audit.get('score')} ai={(audit.get('ai_review') or {}).get('verdict')}"
            )
            row["step"] = "scene"
            self.save_state()
            self._script(
                "build_builtin_player.py",
                ["--ids", cid, "--force-scene"],
                timeout=900,
            )
            if not (LESSONS / subject / cid / "scene.js").is_file():
                raise RuntimeError("externalize produced no scene.js")
            row["step"] = "package"
            self.save_state()
            self._script(
                "package_lesson_bundle.py",
                [
                    "--lesson-dir",
                    f"knowledge/lessons/{subject}/{cid}",
                    "--lesson-id",
                    f"{cid}:standard",
                    "--version",
                    "1",
                    "--card-version",
                    cv,
                ],
                timeout=300,
            )
            row["step"] = "staging"
            self.save_state()
            self._script(
                "build_cloud_staging.py",
                [
                    "--base-url",
                    self.cfg.storage_base_url,
                    "--gateway-url",
                    self.cfg.gateway_url,
                ],
                timeout=300,
            )
            if not self.cfg.skip_upload:
                row["step"] = "upload"
                self.save_state()
                self._script(
                    "upload_lesson_bundles.py",
                    [
                        "--backend",
                        "cloudbase",
                        "--bucket",
                        self.cfg.bucket,
                        "--lesson-id",
                        f"{cid}:standard",
                    ],
                    timeout=900,
                )
                # 上传后 merge catalog 并写回云端
                self._merge_catalog(cid)
                self.save_catalog()
            row.update(
                {
                    "status": "done",
                    "step": "upload" if not self.cfg.skip_upload else "staging",
                    "card_version": cv,
                    "duration_s": round(time.time() - started, 1),
                    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "error": "",
                    "next_retry_at": 0,
                    "attempts": 0,
                    "job_epoch": int(row.get("job_epoch") or 0) + 1,
                }
            )
            self.save_state()
            log(f"[task] {cid} DONE in {row['duration_s']}s")
            set_status(
                last_error="",
                done_today=self._done_today(),
                done_cards=self._done_cards(),
                pending=len(self.pending_cards()),
            )
            return True
        except Exception as exc:  # noqa: BLE001
            detail = f"{type(exc).__name__}: {exc}"[:1200]
            stack = traceback.format_exc()[-1500:]
            row.update(
                {
                    "status": "failed",
                    "error": detail,
                    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "next_retry_at": time.time() + min(3600, 300 * attempts),
                }
            )
            if attempts >= self.cfg.max_attempts:
                row["status"] = "dead"
            self.save_state()
            log(f"[task] {cid} FAILED: {detail}\n{stack}")
            set_status(last_error=detail)
            return False
        finally:
            # 清理本地大产物，保持容器磁盘干净（云端状态已持久化）。
            try:
                shutil.rmtree(LESSONS / subject / cid, ignore_errors=True)
                shutil.rmtree(OUT / "lesson-bundles", ignore_errors=True)
                shutil.rmtree(OUT / "cloud", ignore_errors=True)
                if base_dir is not None:
                    shutil.rmtree(base_dir, ignore_errors=True)
                cache = self.cfg.home / "data" / "user" / "workspace" / "chat" / "video_lesson" / "_cache"
                if cache.is_dir():
                    shutil.rmtree(cache, ignore_errors=True)
            except Exception:  # noqa: BLE001
                pass

    def prewarm_public_cache(self) -> None:
        try:
            self.cached_public_json_bytes(
                ("kp", "", "", ""),
                lambda: {"total": len(self.kps_order), "points": self.public_knowledge_points()},
            )
            self.cached_public_json_bytes(
                ("lessons", ""),
                lambda: (lambda rows: {"lessons": rows, "total": len(rows)})(self.public_lesson_rows("")),
            )
            self.cached_public_json_bytes(
                ("cards", "", "", 200),
                lambda: (lambda rows: {"total": len(rows), "cards": rows[:200]})(self.public_cards()),
            )
        except Exception as exc:  # noqa: BLE001
            log(f"[prewarm] public cache skipped: {type(exc).__name__}: {exc}")

    # ---------- main loop ----------
    def run(self, args: argparse.Namespace) -> int:
        local_only = bool(self.cfg.skip_upload or args.dry_run)
        if not local_only:
            if not self.storage.login():
                raise SystemExit("CloudBase tcb 登录失败，无法读写云端状态")
        else:
            log("[mode] 本地模式：跳过 tcb 登录与云端读写")
        bootstrap_runtime(self.cfg)
        if not local_only:
            self.init_cloud_state()
            self.start_card_job_thread()
            self.auto_publish_catalog()
            if self.cfg.auto_review:
                self.start_auto_review_thread()
        else:
            # 本地干跑：用镜像内 seed 状态
            seed_state = read_json(ROOT / "seed" / "state.json", {}) or {}
            self.state = copy.deepcopy(seed_state)
            self.state.setdefault("lessons", {})
        log(
            f"[config] env={self.cfg.env_id} model={self.cfg.model} "
            f"bucket={self.cfg.bucket} publish={self.cfg.publish} "
            f"auto_review={self.cfg.auto_review} review_concurrency={self.cfg.review_concurrency} "
            f"max_per_day={self.cfg.max_per_day} ids={self.cfg.ids or '(all)'} "
            f"skip_upload={self.cfg.skip_upload} admin={'on' if self.cfg.admin_token else 'off'}"
        )
        self.reload_knowledge()
        self.build_solution_index_now()
        self.ready = True
        if getattr(self.cfg, "auto_snapshot_release", True):
            self._start_snapshot_release_thread()
        if env_bool("CLOUDFACTORY_PREWARM_PUBLIC", True):
            threading.Thread(
                target=self.prewarm_public_cache, daemon=True, name="prewarm-public"
            ).start()
        set_status(total_cards=len(self.cards), done_cards=self._done_cards())
        pending = self.pending_cards()
        log(f"[queue] cards={len(self.cards)} pending={len(pending)}")
        if args.dry_run:
            for row in pending[: args.limit or 50]:
                card = row["card"]
                log(f"  pending {card.get('id')} {card.get('priority')} {card.get('title')}")
            return 0

        if not local_only and env_bool("CLOUDFACTORY_RECLAIM_ON_START", True):
            try:
                # Only reclaim leases that have actually expired; forcing all
                # running jobs expired can steal live work from another instance.
                reclaimed = self.job_queue.reclaim_expired()
                if reclaimed.get("requeued") or reclaimed.get("dead"):
                    log(f"[jobs] startup reclaim: {reclaimed}")
                    self._persist_job_queue(wait=True)
            except Exception as exc:  # noqa: BLE001
                log(f"[jobs] startup reclaim failed: {exc}")
        if getattr(self.cfg, "textbook_jobs", True) and not local_only:
            try:
                pipeline = CloudTextbookPipeline(
                    storage=self.storage,
                    job_queue=self.job_queue,
                    cfg=self.cfg,
                    knowledge_dir=KNOWLEDGE,
                    work_dir=self.cfg.home / "textbook-work",
                    log=log,
                    on_change=self._textbook_job_changed,
                )
                thread_count = max(1, int(getattr(self.cfg, "textbook_threads", 1) or 1))
                for idx in range(thread_count):
                    threading.Thread(
                        target=pipeline.run_forever,
                        args=(f"textbook-{idx}-{os.getpid()}-{int(time.time())}",),
                        kwargs={"poll_seconds": max(5.0, min(self.cfg.idle_sleep, 30.0))},
                        daemon=True,
                        name=f"textbook-jobs-{idx}",
                    ).start()
                log(f"[textbook] job worker threads started: {thread_count}")
            except Exception as exc:  # noqa: BLE001
                log(f"[textbook] start job worker failed: {exc}")

        processed = 0
        db_queue = bool(getattr(self.cfg, "use_db_queue", False))
        queue_worker_id = f"worker-{os.getpid()}-{int(time.time())}"
        while True:
            self.auto_publish_catalog()
            self._refresh_review_status()
            set_status(
                state="idle",
                pending=len(self.pending_cards()),
                done_today=self._done_today(),
                done_cards=self._done_cards(),
                current=[],
            )
            if self.cfg.max_per_day:
                done_today = self._done_today()
                if done_today >= self.cfg.max_per_day:
                    log(f"[queue] 今日已完成 {done_today}/{self.cfg.max_per_day}，等待明天")
                    set_status(state="daily_cap")
                    if args.once:
                        return 0
                    time.sleep(min(self.cfg.idle_sleep, 600))
                    continue
            if db_queue:
                try:
                    reclaimed = self.job_queue.reclaim_expired()
                    if reclaimed.get("requeued") or reclaimed.get("dead"):
                        log(f"[jobs] periodic reclaim: {reclaimed}")
                        self._persist_job_queue()
                except Exception as exc:  # noqa: BLE001
                    log(f"[jobs] periodic reclaim failed: {exc}")
                if self._sync_pending_jobs():
                    self._persist_job_queue()
                job = self.job_queue.claim(
                    queue_worker_id,
                    kinds=["knowledge_lesson"],
                    lease_seconds=max(300.0, float(self.cfg.timeout) + 120.0),
                )
                if job is None:
                    if args.once:
                        return 0
                    set_status(state="idle", pending=len(self.pending_cards()), current=[])
                    time.sleep(self.cfg.idle_sleep)
                    continue
                cid = str(job.get("target_id") or "")
                task = next(
                    (
                        row for row in self.pending_cards()
                        if str((row.get("card") or {}).get("id") or "") == cid
                    ),
                    None,
                )
                if task is None:
                    self.job_queue.complete(job["id"], queue_worker_id, result_ref="skipped")
                    self._persist_job_queue()
                    continue
                log(f"[db-queue] claimed {job['id']} card={cid} attempts={job.get('attempts')}")
                ok = self.process_one(task)
                self.auto_publish_catalog()
                self._refresh_review_status()
                processed += 1
                if ok:
                    self.job_queue.complete(
                        job["id"], queue_worker_id,
                        result_ref=f"{cid}:{job.get('target_version')}",
                    )
                else:
                    state_row = (self.state.get("lessons") or {}).get(cid) or {}
                    retryable = isinstance(state_row, dict) and state_row.get("status") != "dead"
                    self.job_queue.fail(
                        job["id"], queue_worker_id,
                        str((state_row or {}).get("error") or "failed"),
                        retryable=retryable,
                    )
                self._persist_job_queue()
                if args.once or (args.limit and processed >= args.limit):
                    return 0 if ok else 1
                if not ok:
                    time.sleep(min(120, self.cfg.idle_sleep))
                continue
            tasks = self.pending_cards()
            if not tasks:
                log("[queue] 没有待处理的知识点")
                set_status(state="idle", pending=0, current=[])
                if args.once:
                    return 0
                time.sleep(self.cfg.idle_sleep)
                continue
            task = tasks[0]
            ok = self.process_one(task)
            self.auto_publish_catalog()
            self._refresh_review_status()
            processed += 1
            if args.once or (args.limit and processed >= args.limit):
                return 0 if ok else 1
            if not ok:
                time.sleep(min(120, self.cfg.idle_sleep))


STATUS_PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>LinKey 云端微课工厂</title>
<style>
  * { box-sizing: border-box; }
  body { margin: 0; min-height: 100vh; display: grid; place-items: center;
    font-family: "PingFang SC", "Microsoft YaHei", system-ui, sans-serif;
    background: #f5f1e8; color: #2b2622; padding: 24px; }
  .card { width: min(680px, 100%); background: #fffdf8; border: 1px solid #e3dccd;
    border-radius: 22px; padding: 30px 32px; box-shadow: 0 18px 50px rgba(80,60,30,.10); }
  h1 { margin: 0 0 6px; font-size: 24px; letter-spacing: .02em; }
  .sub { color: #8a857e; font-size: 14px; margin-bottom: 22px; }
  .stateRow { display: flex; align-items: center; gap: 12px; margin-bottom: 22px; }
  .badge { display: inline-flex; align-items: center; gap: 8px; padding: 7px 14px;
    border-radius: 999px; font-size: 14px; font-weight: 600; background: #eee; }
  .dot { width: 9px; height: 9px; border-radius: 50%; background: #999; }
  .badge.running { background: #e5f5ec; color: #16794a; }
  .badge.running .dot { background: #1aa55c; box-shadow: 0 0 0 4px rgba(26,165,92,.16); }
  .badge.idle { background: #eef2fa; color: #33548a; }
  .badge.idle .dot { background: #4b76b8; }
  .badge.err { background: #fdeceb; color: #a2362f; }
  .badge.err .dot { background: #d64c42; }
  .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
  .item { border: 1px solid #ece5d6; border-radius: 14px; padding: 14px 16px; background: #fff; }
  .label { font-size: 12px; color: #8a857e; margin-bottom: 5px; }
  .value { font-size: 18px; font-weight: 600; word-break: break-all; }
  .value.small { font-size: 14px; font-weight: 500; }
  .errBox { margin-top: 14px; padding: 12px 14px; border-radius: 12px;
    background: #fdeceb; color: #a2362f; font-size: 13px; line-height: 1.6; display: none; }
  .foot { margin-top: 20px; display: flex; justify-content: space-between;
    color: #9a948b; font-size: 12px; gap: 12px; flex-wrap: wrap; }
  .bar { height: 8px; border-radius: 99px; background: #eee8dc; overflow: hidden; margin: 16px 0 4px; }
  .bar > i { display: block; height: 100%; width: 0%; border-radius: 99px;
    background: linear-gradient(90deg, #c97b4a, #e0a15d); transition: width .4s ease; }
  .barText { display: flex; justify-content: space-between; font-size: 12px; color: #8a857e; }
  @media (max-width: 520px) { .grid { grid-template-columns: 1fr; } .card { padding: 22px; } }
</style>
</head>
<body>
<div class="card">
  <h1>LinKey 云端微课工厂</h1>
  <div class="sub">微课自动生成 · 只读状态页</div>
  <div class="stateRow">
    <span id="badge" class="badge"><span class="dot"></span><span id="stateText">读取中…</span></span>
  </div>
  <div class="grid">
    <div class="item">
      <div class="label">当前正在生成</div>
      <div id="current" class="value small">—</div>
    </div>
    <div class="item">
      <div class="label">最近更新时间</div>
      <div id="updated" class="value small">—</div>
    </div>
    <div class="item">
      <div class="label">今日已完成</div>
      <div id="doneToday" class="value">—</div>
    </div>
    <div class="item">
      <div class="label">待生成</div>
      <div id="pending" class="value">—</div>
    </div>
    <div class="item" style="grid-column:1/-1">
      <div class="label">AI 审核 / 自动发布</div>
      <div id="reviewInfo" class="value small">—</div>
    </div>
  </div>
  <div class="bar"><i id="barFill"></i></div>
  <div class="barText">
    <span id="progressText">读取进度中…</span>
    <span id="percentText"></span>
  </div>
  <div id="errBox" class="errBox"></div>
  <div class="foot">
    <span>每 10 秒自动刷新</span>
    <span id="liveHint">正在连接云端…</span>
  </div>
</div>
<script>
const STATE_LABEL = {
  starting: ["启动中", ""],
  running: ["正在生成微课", "running"],
  idle: ["空闲 · 等待下一轮", "idle"],
  daily_cap: ["今日已达上限", "idle"],
  backoff: ["暂时退避重试", "err"],
};
function fmtTime(ts) {
  if (!ts) return "—";
  try { return new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false }); }
  catch (e) { return "—"; }
}
async function refresh() {
  try {
    const res = await fetch("/status?t=" + Date.now(), { cache: "no-store" });
    if (!res.ok) throw new Error("HTTP " + res.status);
    const data = await res.json();
    const pair = STATE_LABEL[data.state] || [data.state || "未知", ""];
    const badge = document.getElementById("badge");
    badge.className = "badge " + pair[1];
    document.getElementById("stateText").textContent = pair[0];
    const cur = Array.isArray(data.current) && data.current.length ? data.current.join("、") : "无（等待下一轮）";
    document.getElementById("current").textContent = cur;
    document.getElementById("updated").textContent = fmtTime(data.updated_ts) || data.updated_at || "—";
    document.getElementById("doneToday").textContent = data.done_today ?? 0;
    document.getElementById("pending").textContent = data.pending ?? "—";
    document.getElementById("reviewInfo").textContent =
      `待审 ${data.review_pending ?? "—"} · 通过 ${data.review_approved ?? 0} · 驳回 ${data.review_rejected ?? 0} · 已发布 ${data.published ?? 0}`;
    const total = Number(data.total_cards || 0);
    const done = Number(data.done_cards || 0);
    if (total > 0) {
      const pct = Math.max(0, Math.min(100, Math.round(done / total * 1000) / 10));
      document.getElementById("barFill").style.width = pct + "%";
      document.getElementById("progressText").textContent = "总进度 " + done + " / " + total + " 节";
      document.getElementById("percentText").textContent = pct + "%";
    }
    const errBox = document.getElementById("errBox");
    if (data.last_error) { errBox.style.display = "block"; errBox.textContent = "最近一次错误：" + data.last_error; }
    else { errBox.style.display = "none"; }
    document.getElementById("liveHint").textContent = "云端在线";
  } catch (err) {
    document.getElementById("liveHint").textContent = "暂时连不上，稍后自动重试";
  }
}
refresh();
setInterval(refresh, 10000);
</script>
</body>
</html>"""


ACTIVE_WORKER: Worker | None = None
_SECURITY_LOCK = threading.Lock()
_AUTH_FAILS: dict[str, list[float]] = {}
_RATE_HITS: dict[str, list[float]] = {}
_AUTH_FAIL_WINDOW = 300.0
_AUTH_FAIL_MAX = 10


def _load_admin_html() -> bytes:
    candidates = [
        ROOT / "admin.html",
        ROOT / "cloud-factory" / "admin.html",
        Path(__file__).resolve().parent.parent / "cloud-factory" / "admin.html",
    ]
    for path in candidates:
        try:
            if path.is_file():
                return path.read_bytes()
        except OSError:
            continue
    return (
        "<!doctype html><meta charset=utf-8><h1>管理后台尚未打包 admin.html</h1>"
    ).encode("utf-8")


class _HealthHandler(BaseHTTPRequestHandler):
    def _send(
        self,
        code: int,
        body: bytes,
        ctype: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        extra = dict(extra_headers or {})
        headers_lower = {k.lower() for k in extra}
        accept_encoding = str(self.headers.get("Accept-Encoding") or "")
        compressible = (
            len(body) >= 1024
            and "gzip" in accept_encoding.lower()
            and ("json" in ctype.lower() or "text/" in ctype.lower())
            and "content-encoding" not in headers_lower
        )
        if compressible:
            cache_key = hashlib.sha256(body).digest()
            cached_gzip = None
            with _GZIP_CACHE_LOCK:
                cached_gzip = _GZIP_CACHE.get(cache_key)
            if cached_gzip is None:
                cached_gzip = gzip.compress(body, compresslevel=4)
                with _GZIP_CACHE_LOCK:
                    if len(_GZIP_CACHE) >= 32:
                        _GZIP_CACHE.clear()
                    _GZIP_CACHE[cache_key] = cached_gzip
            body = cached_gzip
            extra["Content-Encoding"] = "gzip"
            extra["Vary"] = "Accept-Encoding"
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if "text/html" in ctype.lower():
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self' 'unsafe-inline' data: https:; frame-ancestors 'self'",
            )
        self.send_header("Content-Length", str(len(body)))
        for key, value in extra.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, payload: Any) -> None:
        self._send(
            code,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
        )

    def _drain_body(self, max_bytes: int = 2 * 1024 * 1024) -> None:
        """在提前返回 401/403 前丢弃请求体，避免客户端仍在写 body 时连接被重置。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if 0 < length <= max_bytes:
            try:
                self.rfile.read(length)
            except Exception:  # noqa: BLE001
                pass

    def _body(self, *, max_bytes: int = 24 * 1024 * 1024) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > max_bytes:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except Exception as exc:
            raise ValueError(f"请求体不是合法 JSON：{exc}")
        if not isinstance(data, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return data

    def _client_ip(self) -> str:
        forwarded = str(self.headers.get("X-Forwarded-For") or "").strip()
        if forwarded:
            # Use the right-most hop: proxies append the real client address,
            # so taking the first user-controlled entry bypasses rate limits
            # and brute-force lockouts.
            return forwarded.split(",")[-1].strip()[:64]
        try:
            return str(self.client_address[0])[:64]
        except Exception:  # noqa: BLE001
            return "unknown"

    def _rate_limited(self, bucket: str, limit: int, window: float = 60.0) -> bool:
        key = f"{bucket}:{self._client_ip()}"
        now = time.time()
        with _SECURITY_LOCK:
            hits = [t for t in _RATE_HITS.get(key, []) if now - t < window]
            if len(hits) >= limit:
                _RATE_HITS[key] = hits
                return True
            hits.append(now)
            _RATE_HITS[key] = hits
            if len(_RATE_HITS) > 4096:
                for old_key in list(_RATE_HITS)[:1024]:
                    _RATE_HITS.pop(old_key, None)
            return False

    def _auth_failed_locked(self) -> bool:
        key = self._client_ip()
        now = time.time()
        with _SECURITY_LOCK:
            fails = [t for t in _AUTH_FAILS.get(key, []) if now - t < _AUTH_FAIL_WINDOW]
            _AUTH_FAILS[key] = fails
            return len(fails) >= _AUTH_FAIL_MAX

    def _record_auth_fail(self) -> None:
        key = self._client_ip()
        now = time.time()
        with _SECURITY_LOCK:
            fails = [t for t in _AUTH_FAILS.get(key, []) if now - t < _AUTH_FAIL_WINDOW]
            fails.append(now)
            _AUTH_FAILS[key] = fails
            if len(_AUTH_FAILS) > 4096:
                for old_key in list(_AUTH_FAILS)[:1024]:
                    _AUTH_FAILS.pop(old_key, None)

    def _admin_auth_ok(self, worker: Worker) -> bool:
        expected = str(getattr(worker.cfg, "admin_token", "") or "").strip()
        supplied = str(self.headers.get("X-Admin-Token") or "")
        return bool(expected and supplied and const_eq(expected, supplied))

    def _content_authorized(self, worker: Worker) -> bool:
        """只读内容接口鉴权：配置 CONTENT_API_TOKEN 时要求 Bearer/X-API-Key。"""
        expected = str(getattr(worker.cfg, "content_api_token", "") or "").strip()
        admin_token = str(getattr(worker.cfg, "admin_token", "") or "").strip()
        if not expected:
            return True
        supplied = str(self.headers.get("X-API-Key") or "").strip()
        if not supplied:
            authz = str(self.headers.get("Authorization") or "").strip()
            if authz.lower().startswith("bearer "):
                supplied = authz[7:].strip()
        if not supplied:
            try:
                qs = parse_qs(urlparse(self.path).query)
                supplied = str((qs.get("api_key") or qs.get("token") or [""])[0]).strip()
            except Exception:  # noqa: BLE001
                supplied = ""
        if not supplied:
            return False
        if expected and const_eq(supplied, expected):
            return True
        return bool(admin_token and const_eq(supplied, admin_token))

    def _upload_token_ok(self, worker: Worker) -> bool:
        upload_expected = str(getattr(worker.cfg, "upload_token", "") or "").strip()
        upload_supplied = str(self.headers.get("X-Upload-Token") or "").strip()
        return bool(
            upload_expected
            and upload_supplied
            and const_eq(upload_expected, upload_supplied)
        )

    def _write_authorized(self, worker: Worker) -> bool:
        """写接口：管理员令牌；仅当显式关闭严格模式才允许上传令牌。"""
        if self._admin_auth_ok(worker):
            return True
        if not getattr(worker.cfg, "strict_auth", True) and self._upload_token_ok(worker):
            return True
        return False

    def _supplied_api_key(self) -> str:
        supplied = str(self.headers.get("X-API-Key") or "").strip()
        if not supplied:
            authz = str(self.headers.get("Authorization") or "").strip()
            if authz.lower().startswith("bearer "):
                supplied = authz[7:].strip()
        if not supplied:
            try:
                qs = parse_qs(urlparse(self.path).query)
                supplied = str((qs.get("api_key") or qs.get("token") or [""])[0]).strip()
            except Exception:  # noqa: BLE001
                supplied = ""
        return supplied

    def _expert_authorized(self, worker: Worker) -> bool:
        """WorkBuddy 专家只读 Key（或内容 Key/管理员 Key）鉴权。"""
        if self._admin_auth_ok(worker):
            return True
        supplied = self._supplied_api_key()
        if not supplied:
            return False
        for name in ("expert_api_token", "content_api_token"):
            expected = str(getattr(worker.cfg, name, "") or "").strip()
            if expected and const_eq(supplied, expected):
                return True
        return False

    def _mcp_authorized(self, worker: Worker) -> bool:
        if not getattr(worker.cfg, "mcp_require_auth", True):
            return True
        if self._expert_authorized(worker):
            return True
        # 允许上传令牌仅用于上传场景，不授予 MCP 读权限
        return False

    def _auth_worker(self) -> Worker | None:
        worker = ACTIVE_WORKER
        if worker is None or not worker.cfg.admin_token:
            self._json(503, {"error": "管理后台未配置管理员密码（FACTORY_ADMIN_TOKEN）"})
            return None
        if self._auth_failed_locked():
            self._json(429, {"error": "登录失败次数过多，请稍后再试"})
            return None
        supplied = self.headers.get("X-Admin-Token") or ""
        if not const_eq(supplied, worker.cfg.admin_token):
            self._record_auth_fail()
            self._json(401, {"error": "未登录或管理员密码错误"})
            return None
        return worker

    def _admin_dispatch(self, method: str, path: str, qs: dict[str, list[str]]) -> None:
        worker = self._auth_worker()
        if worker is None:
            return
        if not getattr(worker, "ready", False):
            self._json(503, {"error": "云端数据加载中，请稍候"})
            return
        allowed_mutation = (
            method == "POST"
            and (
                path == "/admin/api/kps"
                or path == "/admin/api/kps/batch-generate"
                or path.startswith("/admin/api/kps/")
                or path.startswith("/admin/api/cards/")
                or path.startswith("/admin/api/lessons/")
                or path.startswith("/admin/api/problem-lessons/")
                or path.startswith("/admin/api/video-lessons/")
                or path.startswith("/admin/api/jobs/")
                or path.startswith("/admin/api/snapshots")
                or path.startswith("/admin/api/kg/")
            )
        ) or (method == "PUT" and path.startswith("/admin/api/cards/")) or (
            method == "PUT" and path.startswith("/admin/api/kps/")
        )
        if method != "GET" and not allowed_mutation:
            self._json(
                403,
                {
                    "error": "后台为只读查看模式：仅支持知识点分批生成、题目课件审核和视频课件管理，其余由系统自动完成"
                },
            )
            return
        if method != "GET":
            if self._rate_limited("admin_write", max(60, int(getattr(worker.cfg, "rate_limit_rpm", 300) or 300))):
                self._json(429, {"error": "操作过于频繁，请稍后再试"})
                return
            worker.audit_event(
                "admin_mutation", method=method, path=path, ip=self._client_ip(),
            )
        q = lambda key, default="": (qs.get(key) or [default])[0]
        try:
            if method == "GET" and path == "/admin/api/audit":
                try:
                    limit = max(1, min(200, int(q("limit", "50") or 50)))
                except ValueError:
                    limit = 50
                with worker.knowledge_lock:
                    rows = list(worker.admin.get("audit") or [])[-limit:]
                self._json(200, {"ok": True, "total": len(rows), "items": rows})
                return
            if method == "GET" and path == "/admin/api/textbooks":
                self._json(200, worker.list_textbooks())
                return
            if method == "GET" and path == "/admin/api/kg/candidates":
                self._json(200, worker.list_kg_candidates(status=q("status")))
                return
            if method == "POST" and path.startswith("/admin/api/kg/candidates/") and path.endswith("/review"):
                cid = unquote(path[len("/admin/api/kg/candidates/"): -len("/review")]).strip("/")
                body = self._body()
                try:
                    result = worker.review_kg_candidate(
                        cid,
                        str(body.get("decision") or ""),
                        strength=str(body.get("strength") or ""),
                        reason=str(body.get("reason") or ""),
                        reviewer=str(body.get("reviewer") or "admin"),
                    )
                except KeyError as exc:
                    self._json(404, {"error": str(exc)})
                    return
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                self._json(200, result)
                return
            if method == "GET" and path == "/admin/api/snapshots":
                self._json(
                    200,
                    {
                        "ok": True,
                        "store_dir": str(worker.cfg.snapshot_store),
                        **worker.list_kg_snapshots(),
                    },
                )
                return
            if method == "POST" and path == "/admin/api/snapshots/release":
                body = self._body()
                self._json(
                    200,
                    worker.release_kg_snapshot(
                        note=str(body.get("note") or ""),
                        activate=bool(body.get("activate", True)),
                    ),
                )
                return
            if method == "POST" and path == "/admin/api/snapshots/rollback":
                try:
                    self._json(200, worker.rollback_kg_snapshot())
                except ValueError as exc:
                    self._json(409, {"error": str(exc)})
                return
            if method == "POST" and path.startswith("/admin/api/snapshots/") and path.endswith("/activate"):
                snapshot_id = unquote(path[len("/admin/api/snapshots/"): -len("/activate")]).strip("/")
                try:
                    self._json(200, worker.activate_kg_snapshot(snapshot_id))
                except KeyError as exc:
                    self._json(404, {"error": str(exc)})
                return
            if method == "GET" and path == "/admin/api/jobs":
                self._json(
                    200,
                    {
                        "ok": True,
                        "jobs": worker.job_queue.list_jobs(
                            status=q("status"),
                            kind=q("kind"),
                            limit=max(1, min(500, int(q("limit", "100") or 100))),
                        ),
                        "stats": worker.job_queue.stats(),
                    },
                )
                return
            if method == "POST" and path.startswith("/admin/api/jobs/"):
                rest = path[len("/admin/api/jobs/"):]
                if rest.endswith("/retry"):
                    job_id = unquote(rest[: -len("/retry")]).strip("/")
                    if not worker.job_queue.retry_dead(job_id):
                        self._json(409, {"error": "只能重试 dead 状态任务"})
                        return
                    worker._persist_job_queue()
                    self._json(200, {"ok": True, "job": worker.job_queue.get(job_id)})
                    return
                if rest.endswith("/cancel"):
                    job_id = unquote(rest[: -len("/cancel")]).strip("/")
                    if not worker.job_queue.cancel(job_id):
                        self._json(409, {"error": "只能取消 queued/running 任务"})
                        return
                    worker._persist_job_queue()
                    self._json(200, {"ok": True, "job": worker.job_queue.get(job_id)})
                    return
            if method == "GET" and path == "/admin/api/video-lessons":
                self._json(
                    200,
                    worker.list_video_lessons(
                        q=q("q"),
                        content_type=q("type") or q("content_type"),
                        status=q("status"),
                        subject=q("subject"),
                        offset=max(0, int(q("offset", "0") or 0)),
                        limit=max(1, min(200, int(q("limit", "50") or 50))),
                    ),
                )
                return
            if method == "GET" and path.startswith("/admin/api/video-lessons/"):
                lesson_id = unquote(path[len("/admin/api/video-lessons/"):]).strip("/")
                self._json(200, worker.video_lesson_detail(lesson_id))
                return
            if method == "POST" and path.startswith("/admin/api/video-lessons/"):
                rest = path[len("/admin/api/video-lessons/"):]
                if rest.endswith("/action"):
                    lesson_id = unquote(rest[: -len("/action")]).strip("/")
                    body = self._body()
                    self._json(
                        200,
                        worker.video_lesson_action(
                            lesson_id,
                            str(body.get("action") or ""),
                            str(body.get("note") or ""),
                        ),
                    )
                    return
            if method == "GET" and path == "/admin/api/problem-lessons":
                self._json(
                    200,
                    worker.list_problem_lessons(
                        status=q("status"),
                        offset=max(0, int(q("offset", "0") or 0)),
                        limit=max(1, min(200, int(q("limit", "50") or 50))),
                    ),
                )
                return
            if method == "POST" and path.startswith("/admin/api/problem-lessons/"):
                rest = path[len("/admin/api/problem-lessons/"):]
                if rest.endswith("/review"):
                    lesson_id = unquote(rest[: -len("/review")])
                    body = self._body()
                    self._json(
                        200,
                        worker.review_problem_lesson(
                            lesson_id,
                            str(body.get("action") or ""),
                            str(body.get("note") or ""),
                        ),
                    )
                    return
            if method == "GET" and path == "/admin/api/overview":
                self._json(200, worker.overview())
                return
            if method == "GET" and path == "/admin/api/kps":
                self._json(
                    200,
                    worker.list_kps(
                        q=q("q"),
                        subject=q("subject"),
                        status=q("status"),
                        offset=max(0, int(q("offset", "0") or 0)),
                        limit=max(1, min(200, int(q("limit", "50") or 50))),
                    ),
                )
                return
            if method == "POST" and path == "/admin/api/kps/batch-generate":
                body = self._body()
                self._json(
                    200,
                    worker.batch_generate_kps(
                        subject=str(body.get("subject") or ""),
                        q=str(body.get("q") or ""),
                        limit=int(body.get("limit") or 20),
                    ),
                )
                return
            if method == "GET" and path.startswith("/admin/api/cards/"):
                cid = unquote(path[len("/admin/api/cards/"):])
                self._json(200, worker.card_detail(cid))
                return
            if method == "GET" and path == "/admin/api/lessons":
                self._json(
                    200,
                    worker.list_lessons(
                        q=q("q"),
                        status=q("status"),
                        offset=max(0, int(q("offset", "0") or 0)),
                        limit=max(1, min(200, int(q("limit", "50") or 50))),
                    ),
                )
                return
            if method == "POST" and path == "/admin/api/kps":
                self._json(200, worker.save_kp(None, self._body()))
                return
            if method == "PUT" and path.startswith("/admin/api/kps/"):
                cid = unquote(path[len("/admin/api/kps/"):])
                self._json(200, worker.save_kp(cid, self._body()))
                return
            if method == "POST" and path.startswith("/admin/api/cards/"):
                rest = path[len("/admin/api/cards/"):]
                if rest.endswith("/generate"):
                    cid = unquote(rest[: -len("/generate")])
                    self._json(200, worker.request_card_generation(cid))
                    return
                if rest.endswith("/review"):
                    cid = unquote(rest[: -len("/review")])
                    body = self._body()
                    self._json(
                        200,
                        worker.review_card(
                            cid, str(body.get("action") or ""), str(body.get("note") or "")
                        ),
                    )
                    return
            if method == "PUT" and path.startswith("/admin/api/cards/"):
                cid = unquote(path[len("/admin/api/cards/"):])
                body = self._body()
                self._json(200, worker.save_card(cid, body.get("card")))
                return
            if method == "POST" and path == "/admin/api/lessons/reaudit":
                body = self._body(max_bytes=256 * 1024)
                try:
                    limit = int(body.get("limit") or 50)
                except (TypeError, ValueError):
                    limit = 50
                self._json(200, worker.requeue_unverified_lessons(limit=limit))
                return
            if method == "POST" and path == "/admin/api/lessons/mark-uploaded":
                body = self._body()
                self._json(
                    200,
                    worker.mark_lessons_uploaded(
                        lesson_ids=body.get("lesson_ids") if isinstance(body.get("lesson_ids"), list) else None,
                        subject=str(body.get("subject") or ""),
                        source=str(body.get("source") or ""),
                        limit=int(body.get("limit") or 500),
                    ),
                )
                return
            if method == "POST" and path == "/admin/api/lessons/publish":
                body = self._body()
                self._json(
                    200,
                    worker.set_lesson_published(
                        str(body.get("lesson_id") or ""),
                        bool(body.get("published")),
                    ),
                )
                return
            if method == "POST" and path == "/admin/api/lessons/regenerate":
                body = self._body()
                worker.regenerate_lesson(str(body.get("card_id") or ""))
                self._json(200, {"ok": True})
                return
            self._json(404, {"error": "接口不存在"})
        except ProblemLessonError as exc:
            self._json(exc.status, {"error": str(exc), "code": exc.code})
        except KeyError as exc:
            self._json(404, {"error": str(exc)})
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            log(f"[admin] {method} {path} failed: {traceback.format_exc()[-1200:]}")
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"})

    def _public_dispatch(self, path: str, qs: dict[str, list[str]]) -> None:
        """Read-only cloud lesson API consumed by the desktop app (auto-sync)."""
        worker = ACTIVE_WORKER
        if worker is None or not getattr(worker, "ready", False):
            self._json(503, {"error": "云端数据加载中，请稍候"})
            return
        if self._rate_limited("public_read", int(getattr(worker.cfg, "rate_limit_rpm", 300) or 300)):
            self._json(429, {"error": "请求过于频繁，请稍后再试"})
            return
        if not self._content_authorized(worker):
            self._json(401, {"error": "内容接口需要有效的 API Key"})
            return
        q = lambda key, default="": (qs.get(key) or [default])[0]
        try:
            if path == "/v1/knowledge-points":
                subject, grade, priority = q("subject"), q("grade"), q("priority")
                def _build_points():
                    rows = worker.public_knowledge_points()
                    if subject:
                        rows = [p for p in rows if str(p.get("subject") or "") == subject]
                    if grade:
                        rows = [p for p in rows if str(p.get("grade") or "") == grade]
                    if priority:
                        rows = [p for p in rows if str(p.get("priority") or "") == priority]
                    return {"total": len(rows), "points": rows}
                body = worker.cached_public_json_bytes(("kp", subject, grade, priority), _build_points)
                self._send(200, body, "application/json; charset=utf-8")
                return
            if path == "/v1/lessons":
                subject = q("subject")
                def _build_lessons():
                    rows = worker.public_lesson_rows(subject=subject)
                    return {"lessons": rows, "total": len(rows)}
                body = worker.cached_public_json_bytes(("lessons", subject), _build_lessons)
                self._send(200, body, "application/json; charset=utf-8")
                return
            if path == "/v1/resolve":
                self._json(
                    200,
                    worker.public_resolve(
                        q=q("q"), card_id=q("card_id"), kp_id=q("kp_id")
                    ),
                )
                return
            if path == "/v1/problem-lessons/resolve":
                self._json(
                    200,
                    worker.resolve_problem_lesson(
                        q=q("q"),
                        question_hash=q("question_hash"),
                        figure_hash=q("figure_hash"),
                    ),
                )
                return
            if path == "/v1/cards":
                subject, grade = q("subject"), q("grade")
                limit = max(1, min(2000, int(q("limit", "200") or 200)))
                def _build_cards():
                    rows = worker.public_cards()
                    if subject:
                        rows = [c for c in rows if str(c.get("subject") or "") == subject]
                    if grade:
                        rows = [c for c in rows if str(c.get("grade") or "") == grade]
                    return {"total": len(rows), "cards": rows[:limit]}
                body = worker.cached_public_json_bytes(("cards", subject, grade, limit), _build_cards)
                self._send(200, body, "application/json; charset=utf-8")
                return
            if path == "/v1/cards/match":
                top_k = max(1, min(10, int(q("top_k", "3") or 3)))
                detail = worker.public_match_cards_detailed(q("q"), top_k=top_k)
                payload: dict[str, Any] = {
                    "query": q("q"),
                    "matches": [
                        {"score": round(score, 1), "card": worker._public_card_view(card)}
                        for card, score in (detail.get("matches") or [])
                    ],
                }
                option_matches = detail.get("option_matches") or {}
                if option_matches:
                    payload["option_matches"] = {
                        str(opt): [
                            {"score": round(score, 1), "card": worker._public_card_view(card)}
                            for card, score in rows[:3]
                        ]
                        for opt, rows in option_matches.items()
                    }
                related = detail.get("related") or []
                if related:
                    payload["related_cards"] = [
                        worker._public_card_view(card) for card in related[:8]
                    ]
                self._json(200, payload)
                return
            if path.startswith("/v1/cards/"):
                cid = unquote(path[len("/v1/cards/"):]).strip("/")
                cards = {str(c.get("id") or ""): c for c in worker.public_cards()}
                card = cards.get(cid)
                if card is None:
                    self._json(404, {"found": False, "error": f"card 不存在: {cid}"})
                else:
                    self._json(200, {"found": True, "card": card})
                return
            if path == "/v1/knowledge-snapshot/meta":
                manifest, _files = worker.public_knowledge_snapshot_v2()
                self._json(200, manifest)
                return
            if path == "/v1/knowledge-snapshot/file":
                manifest, files = worker.public_knowledge_snapshot_v2()
                file_path = q("path")
                if not file_path or file_path not in files:
                    self._json(404, {"ok": False, "error": "snapshot file not found"})
                    return
                gzip_requested = q("gzip") in {"1", "true", "yes"}
                entry = next(
                    (f for f in manifest.get("files") or [] if f.get("path") == file_path),
                    {},
                )
                body, ctype, _encoding = snapshot_v2_file_bytes(
                    files, file_path, gzip_requested=gzip_requested
                )
                headers = {
                    "x-content-sha256": str(entry.get("sha256") or ""),
                    "ETag": '"' + str(entry.get("sha256") or "") + '"',
                }
                if gzip_requested:
                    headers["x-snapshot-encoding"] = "gzip"
                    ctype = "application/gzip"
                self._send(200, body, ctype, headers)
                return
            if path == "/v1/knowledge-snapshot":
                self._json(200, {"ok": True, **worker.public_knowledge_snapshot()})
                return
            if path.startswith("/v1/jobs/"):
                if not self._jobs_authorized(worker):
                    self._json(401, {"error": "任务接口需要管理员令牌或上传令牌"})
                    return
                job_id = unquote(path[len("/v1/jobs/"):]).strip("/")
                job = worker.job_queue.get(job_id) if job_id else None
                if job is None:
                    self._json(404, {"ok": False, "error": "任务不存在"})
                else:
                    self._json(200, {"ok": True, "job": job})
                return
            if path.startswith("/v1/lessons/"):
                rest = unquote(path[len("/v1/lessons/"):]).strip("/")
                if rest.endswith("/player"):
                    lid = rest[: -len("/player")]
                    lesson = None
                    preview_token = q("preview_token")
                    if preview_token:
                        candidate = worker._find_lesson_entry(lid)
                        if candidate is not None and worker.verify_preview_token(
                            str(candidate.get("lesson_id") or ""), preview_token
                        ):
                            lesson = candidate
                    if lesson is None:
                        lesson = worker._find_public_lesson(lid)
                    if lesson is None:
                        self._json(404, {"error": f"课件不存在或未发布: {lid}"})
                        return
                    self._send(
                        200,
                        worker.public_player_html(lesson).encode("utf-8"),
                        "text/html; charset=utf-8",
                    )
                    return
                if rest.endswith("/manifest"):
                    lid = rest[: -len("/manifest")]
                    lesson = worker._find_public_lesson(lid)
                    if lesson is None:
                        self._json(404, {"error": f"课件不存在或未发布: {lid}"})
                        return
                    manifest = worker._download_storage_json(str(lesson["manifest"]))
                    if not isinstance(manifest, dict):
                        self._json(502, {"error": "manifest 缺失"})
                        return
                    self._json(200, manifest)
                    return
                lesson = worker._find_public_lesson(rest)
                if lesson is None:
                    self._json(404, {"error": f"课件不存在或未发布: {rest}"})
                    return
                self._json(200, worker.public_lesson_payload(lesson))
                return
            self._json(404, {"error": "接口不存在"})
        except ProblemLessonError as exc:
            self._json(exc.status, {"error": str(exc), "code": exc.code})
        except RuntimeError as exc:
            self._json(502, {"error": str(exc)[:500]})
        except Exception as exc:  # noqa: BLE001
            log(f"[public] {path} failed: {traceback.format_exc()[-1000:]}")
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"[:500]})

    def _jobs_authorized(self, worker: Worker) -> bool:
        return self._write_authorized(worker)

    def _public_post_dispatch(self, path: str) -> None:
        """Public POST endpoints: 读解析 + 管理员写入（严格模式下禁止外部写入）。"""
        worker = ACTIVE_WORKER
        if worker is None or not getattr(worker, "ready", False):
            self._json(503, {"error": "云端数据加载中，请稍候"})
            return
        if path not in {
            "/v1/problem-lessons/contribute",
            "/v1/problem-lessons/resolve",
            "/v1/solutions/lookup",
            "/v1/solutions/template-lookup",
            "/v1/assist/recommend",
            "/v1/assist/card",
            "/v1/assist/problem-lesson",
            "/v1/jobs",
        }:
            self._json(404, {"error": "接口不存在"})
            return
        read_only = path in {
            "/v1/problem-lessons/resolve",
            "/v1/solutions/lookup",
            "/v1/solutions/template-lookup",
            "/v1/assist/recommend",
            "/v1/assist/card",
            "/v1/assist/problem-lesson",
        }
        if not read_only:
            if self._rate_limited("public_write", max(30, int(getattr(worker.cfg, "rate_limit_rpm", 300) or 300))):
                self._json(429, {"error": "请求过于频繁，请稍后再试"})
                return
        elif self._rate_limited("public_post", max(60, int(getattr(worker.cfg, "rate_limit_rpm", 300) or 300))):
            self._json(429, {"error": "请求过于频繁，请稍后再试"})
            return
        try:
            if read_only:
                if path.startswith("/v1/assist/"):
                    # WorkBuddy 专家接口：可使用专用只读专家 Key（不影响桌面端公开只读接口）
                    if not self._expert_authorized(worker):
                        self._json(401, {"error": "专家接口需要有效的专家 API Key"})
                        return
                elif not self._content_authorized(worker):
                    self._json(401, {"error": "内容接口需要有效的 API Key"})
                    return
                body = self._body()
                if path == "/v1/assist/recommend":
                    self._json(200, worker.mcp_call_tool("recommend_for_question", body))
                    return
                if path == "/v1/assist/card":
                    self._json(200, worker.mcp_call_tool("get_knowledge_card", body))
                    return
                if path == "/v1/assist/problem-lesson":
                    self._json(200, worker.mcp_call_tool("resolve_problem_lesson", body))
                    return
                if path == "/v1/problem-lessons/resolve":
                    self._json(
                        200,
                        worker.resolve_problem_lesson(
                            q=str(body.get("question_text") or body.get("q") or ""),
                            question_hash=str(body.get("question_hash") or ""),
                            figure_hash=str(body.get("figure_hash") or ""),
                        ),
                    )
                    return
                try:
                    if path == "/v1/solutions/lookup":
                        result = worker.public_solution_lookup(body)
                    else:
                        result = worker.public_solution_template_lookup(body)
                    self._json(200, result)
                except ValueError as exc:
                    status = 409 if "不一致" in str(exc) else 400
                    self._json(status, {"error": str(exc)})
                return
            # 写接口（入队/提交课件）：管理员令牌；配置允许时，题目课件贡献也可用上传令牌
            # （严格模式仍不对 /v1/jobs 与后台接口放行上传令牌）。
            upload_allowed = bool(
                getattr(worker.cfg, "allow_upload_token", False)
            ) and self._upload_token_ok(worker)
            authorized = self._write_authorized(worker) or (
                path == "/v1/problem-lessons/contribute" and upload_allowed
            )
            if not authorized:
                try:
                    if worker is not None:
                        worker.audit_event(
                            "write_denied", method="POST", path=path,
                            ip=self._client_ip(), ok=False, upload=False,
                        )
                except Exception:  # noqa: BLE001
                    pass
                self._drain_body()
                self._json(401, {"error": "写入接口仅管理员令牌可用"})
                return
            worker.audit_event(
                "public_write", method="POST", path=path, ip=self._client_ip(),
            )
            body = self._body()
            if path == "/v1/jobs":
                kind = str(body.get("kind") or "").strip()
                if not kind:
                    self._json(400, {"error": "kind 必填"})
                    return
                if len(kind) > 64:
                    self._json(400, {"error": "kind 过长"})
                    return
                try:
                    priority = int(body.get("priority") or 5)
                    max_attempts = int(body.get("max_attempts") or 3)
                except (TypeError, ValueError):
                    self._json(400, {"error": "priority/max_attempts 必须为整数"})
                    return
                job, created = worker.job_queue.enqueue(
                    kind,
                    target_type=str(body.get("target_type") or "")[:64],
                    target_id=str(body.get("target_id") or "")[:256],
                    target_version=str(body.get("target_version") or "")[:128],
                    payload=body.get("payload") if isinstance(body.get("payload"), dict) else {},
                    idempotency_key=str(body.get("idempotency_key") or "")[:191] or None,
                    priority=max(0, min(priority, 99)),
                    max_attempts=max(1, min(max_attempts, 10)),
                )
                worker._persist_job_queue()
                self._json(200, {"ok": True, "created": created, "job": job})
                return
            self._json(200, worker.submit_problem_lesson(body))
        except ProblemLessonError as exc:
            self._json(exc.status, {"error": str(exc), "code": exc.code})
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            log(f"[public] {path} failed: {traceback.format_exc()[-1200:]}")
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"[:500]})

    def _mcp_manifest(self) -> None:
        worker = ACTIVE_WORKER
        if worker is None or not getattr(worker, "ready", False):
            self._json(503, {"error": "云端数据加载中，请稍候"})
            return
        if not getattr(worker.cfg, "mcp_enabled", True):
            self._json(404, {"error": "MCP 接口未启用"})
            return
        if not self._mcp_authorized(worker):
            self._json(401, {"error": "MCP 接口需要管理员令牌或内容 API Key"})
            return
        self._json(200, worker.mcp_manifest())

    def _mcp_dispatch(self) -> None:
        """只读 MCP JSON-RPC 2.0 接口（initialize / tools/list / tools/call / resources/*）。"""
        worker = ACTIVE_WORKER
        if worker is None or not getattr(worker, "ready", False):
            self._json(503, {"error": "云端数据加载中，请稍候"})
            return
        if not getattr(worker.cfg, "mcp_enabled", True):
            self._drain_body()
            self._json(404, {"error": "MCP 接口未启用"})
            return
        if not self._mcp_authorized(worker):
            self._drain_body()
            self._json(401, {"error": "MCP 接口需要管理员令牌或内容 API Key"})
            return
        if self._rate_limited("mcp", max(60, int(getattr(worker.cfg, "rate_limit_mcp", 300) or 300))):
            self._drain_body()
            self._json(429, {"error": "请求过于频繁，请稍后再试"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 2 * 1024 * 1024:
            self._drain_body()
            self._json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request size"}})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:  # noqa: BLE001
            self._json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            return

        def handle_one(req: Any) -> dict[str, Any] | None:
            if not isinstance(req, dict):
                return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
            rid = req.get("id")
            method = str(req.get("method") or "")
            params = req.get("params") if isinstance(req.get("params"), dict) else {}
            is_notification = "id" not in req
            if method == "initialize":
                result: Any = {
                    "protocolVersion": str(params.get("protocolVersion") or "2024-11-05"),
                    "capabilities": {"tools": {"listChanged": False}, "resources": {"subscribe": False, "listChanged": False}},
                    "serverInfo": {"name": "linkey-content", "version": "1.0.0"},
                }
            elif method in ("notifications/initialized", "notifications/cancelled"):
                return None
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": worker._mcp_tool_defs()}
            elif method == "tools/call":
                name = str(params.get("name") or "")
                arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
                try:
                    data = worker.mcp_call_tool(name, arguments)
                    result = {
                        "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                        "structuredContent": data,
                        "isError": False,
                    }
                except Exception as exc:  # noqa: BLE001
                    result = {
                        "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                        "isError": True,
                    }
            elif method == "resources/list":
                result = {"resources": [
                    {"uri": "linkey://content/manifest", "name": "Content snapshot manifest", "mimeType": "application/json"},
                    {"uri": "linkey://content/stats", "name": "Content statistics", "mimeType": "application/json"},
                ]}
            elif method == "resources/read":
                uri = str(params.get("uri") or "")
                if uri == "linkey://content/manifest":
                    manifest, _files = worker.public_knowledge_snapshot_v2()
                    body = manifest
                elif uri == "linkey://content/stats":
                    body = worker._content_stats()
                else:
                    return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": f"unknown resource: {uri}"}}
                result = {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(body, ensure_ascii=False)}]}
            else:
                return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"method not found: {method}"}}
            if is_notification:
                return None
            return {"jsonrpc": "2.0", "id": rid, "result": result}

        try:
            if isinstance(payload, list):
                responses = [r for r in (handle_one(x) for x in payload) if r is not None]
                if responses:
                    self._json(200, responses)
                else:
                    self._send(202, b"", "application/json; charset=utf-8")
                return
            response = handle_one(payload)
        except Exception as exc:  # noqa: BLE001
            log(f"[mcp] request failed: {traceback.format_exc()[-800:]}")
            self._json(500, {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": f"{type(exc).__name__}: {exc}"[:300]}})
            return
        if response is None:
            self._send(202, b"", "application/json; charset=utf-8")
            return
        self._json(200, response)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        if path in {"/", "/index.html"}:
            self._send(200, STATUS_PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif path in {"/healthz", "/health"}:
            worker = ACTIVE_WORKER
            ready = bool(worker is not None and getattr(worker, "ready", False))
            self._json(200, {"status": "ok", "ready": ready})
        elif path == "/status":
            worker = ACTIVE_WORKER
            full = bool(worker is not None and self._admin_auth_ok(worker))
            if full and worker is not None:
                self._json(200, status_snapshot())
            else:
                snap = status_snapshot()
                self._json(200, {
                    "state": snap.get("state"),
                    "updated_at": snap.get("updated_at"),
                    "updated_ts": snap.get("updated_ts"),
                })
        elif path == "/readyz":
            worker = ACTIVE_WORKER
            if worker is None or not getattr(worker, "ready", False):
                self._json(503, {"ok": False, "error": "worker starting"})
                return
            try:
                manifest, _files = worker.public_knowledge_snapshot_v2()
                self._json(
                    200,
                    {
                        "ok": True,
                        "snapshot_id": manifest.get("snapshot_id"),
                        "snapshot_files": len(manifest.get("files") or []),
                    },
                )
            except Exception as exc:  # noqa: BLE001
                self._json(503, {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]})
        elif path in {"/mcp/manifest", "/v1/mcp/manifest"}:
            self._mcp_manifest()
        elif path.startswith("/v1/"):
            self._public_dispatch(path, parse_qs(parsed.query))
        elif path in {"/admin", "/admin/"}:
            if self._rate_limited("admin_page", 120):
                self._json(429, {"error": "请求过于频繁"})
                return
            self._send(200, _load_admin_html(), "text/html; charset=utf-8")
        elif path.startswith("/admin/api/"):
            self._admin_dispatch("GET", path, parse_qs(parsed.query))
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path.startswith("/admin/api/"):
            self._admin_dispatch("POST", parsed.path, parse_qs(parsed.query))
        elif parsed.path in {"/mcp", "/v1/mcp"}:
            self._mcp_dispatch()
        elif parsed.path.startswith("/v1/"):
            self._public_post_dispatch(parsed.path)
        else:
            self.send_response(404)
            self.end_headers()

    def do_PUT(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path.startswith("/admin/api/"):
            self._admin_dispatch("PUT", parsed.path, parse_qs(parsed.query))
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return


def main() -> int:
    parser = argparse.ArgumentParser(description="CloudBase cloud factory worker")
    parser.add_argument("--serve", action="store_true", help="start HTTP health server + daemon loop")
    parser.add_argument("--once", action="store_true", help="process one task and exit")
    parser.add_argument("--limit", type=int, default=0, help="max tasks in once mode")
    parser.add_argument("--ids", default="", help="only process these card ids")
    parser.add_argument("--force", action="store_true", help="regenerate even if done")
    parser.add_argument("--timeout", type=float, default=0, help="per-lesson timeout seconds")
    parser.add_argument("--skip-upload", action="store_true", help="local dry run, no cloud IO")
    parser.add_argument("--dry-run", action="store_true", help="list pending tasks and exit")
    args = parser.parse_args()

    cfg = Config(args)
    worker = Worker(cfg)
    global ACTIVE_WORKER
    ACTIVE_WORKER = worker

    if args.serve and not args.once and not args.dry_run:
        port = int(os.environ.get("PORT", "8080") or 8080)
        server = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
        threading.Thread(target=server.serve_forever, daemon=True, name="health").start()
        log(f"[http] listening on 0.0.0.0:{port}")
    try:
        return worker.run(args)
    except KeyboardInterrupt:
        log("[shutdown] interrupted")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
