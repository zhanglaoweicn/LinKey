#!/usr/bin/env python3
"""CloudBase 课件签名/播放服务（研究版 MVP）。

数据源：out/cloud/catalog.json + 本地 staging 文件
存储：CloudBase 私有桶（默认 linktutor-lessons）
签名：调用 `tcb storage objects sign`，结果按 TTL 缓存，批量签名

接口：
  GET /healthz
  GET /v1/lessons                         课件目录
  GET /v1/lessons/{lesson_id}             元数据 + manifest + 签名 URL
  GET /v1/lessons/{lesson_id}/manifest    只返回 manifest
  GET /v1/lessons/{lesson_id}/player      可直接打开的播放页（引擎+场景均为签名 URL）

用法：
  tcb login && tcb env use <envId>
  python scripts/serve_cloud_lessons.py --port 8788

环境变量：
  CLOUD_DIR      默认 out/cloud
  CLOUD_BUCKET   默认 linktutor-lessons
  TCB_BIN        默认 tcb
  SIGN_TTL       签名有效期秒数，默认 600
"""

from __future__ import annotations

import argparse
import base64
import difflib
import hashlib
import hmac
import html
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response

ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
sys.path.insert(0, _SCRIPTS_DIR)

import prereq_lookup as _prereq_lookup  # noqa: E402 — 先修回溯链合并（与 worker parity）

_PREREQ_LOOKUP_PATH = ROOT / "knowledge" / "kgraph" / "prereq-lookup.json"
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from cloud_job_queue import JobQueue  # noqa: E402
import kg_snapshot_store  # noqa: E402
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


def _canonical_question_digest(question: str) -> str:
    """Same canonical question hash as the desktop client."""
    vendor = str(ROOT / "vendor" / "DeepTutor")
    if vendor not in sys.path:
        sys.path.insert(0, vendor)
    try:
        from deeptutor.services.question_text import (
            canonical_question_hash,
            extract_question_text,
        )

        return canonical_question_hash(extract_question_text(str(question or "")))
    except Exception:
        raw = re.sub(r"\s+", "", str(question or "").strip().lower())
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _question_template_key(question: str) -> str:
    """Same-structure signature (numbers folded to #) as the desktop client."""
    vendor = str(ROOT / "vendor" / "DeepTutor")
    if vendor not in sys.path:
        sys.path.insert(0, vendor)
    try:
        from deeptutor.services.question_text import (
            extract_question_text,
            question_template_key,
        )

        return question_template_key(extract_question_text(str(question or "")))
    except Exception:
        raw = re.sub(r"\s+", "", str(question or "").strip().lower())
        return re.sub(r"\d+(?:\.\d+)?", "#", raw)

SHELL_PAGE = """<!doctype html>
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


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def jwt_exp(token: str) -> float | None:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload))
        return float(data["exp"])
    except Exception:
        return None


class Store:
    def __init__(self, cloud_dir: Path, bucket: str, tcb_bin: str, ttl: int,
                 gateway: str = ""):
        self.cloud_dir = cloud_dir
        self.bucket = bucket
        self.tcb_bin = tcb_bin
        self.ttl = ttl
        self.gateway = gateway or os.environ.get("CLOUDBASE_GATEWAY_URL", "")
        self._catalog: dict | None = None
        self._mtime = 0.0
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[str, float]] = {}

    # ---------- catalog ----------
    def catalog(self) -> dict:
        path = self.cloud_dir / "catalog.json"
        if not path.is_file():
            raise HTTPException(500, f"缺少 {path}")
        mtime = path.stat().st_mtime
        if self._catalog is None or mtime != self._mtime:
            with self._lock:
                if self._catalog is None or mtime != self._mtime:
                    self._catalog = json.loads(path.read_text(encoding="utf-8"))
                    self._mtime = mtime
        return self._catalog

    def find(self, lesson_id: str, version: int | None) -> dict:
        rows = [l for l in self.catalog().get("lessons", [])
                if l.get("lesson_id") == lesson_id]
        if not rows and ":" not in lesson_id:
            # 允许用 URL 友好的 safe id（math-003_standard）查询
            rows = [l for l in self.catalog().get("lessons", [])
                    if safe_id(l.get("lesson_id") or "") == lesson_id]
        if version is not None:
            rows = [l for l in rows if int(l.get("version") or 0) == version]
        if not rows:
            raise HTTPException(404, f"lesson 不存在: {lesson_id}")
        return max(rows, key=lambda l: int(l.get("version") or 0))

    def lesson_for_card(self, card_id: str) -> dict | None:
        rows = [
            l for l in self.catalog().get("lessons", [])
            if str(l.get("content_type") or "knowledge") != "problem"
            and (l.get("card_id") == card_id or card_id in (l.get("kp_ids") or []))
        ]
        if not rows:
            return None
        return max(rows, key=lambda l: int(l.get("version") or 0))

    def engine(self, engine_version: str) -> dict | None:
        for e in self.catalog().get("engines", []):
            if e.get("engine_version") == engine_version:
                return e
        return None

    def local(self, key: str) -> Path:
        path = self.cloud_dir / key
        if not path.is_file():
            raise HTTPException(500, f"本地 staging 缺文件: {key}")
        return path

    # ---------- signing ----------
    def _tcb_cmd(self) -> list[str]:
        exe = shutil.which(self.tcb_bin) or self.tcb_bin
        cmd = [exe]
        if os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
            cmd = ["cmd", "/c", exe]
        return cmd

    def sign(self, keys: list[str]) -> dict[str, str]:
        now = time.time()
        with self._lock:
            out = {k: v[0] for k, v in self._cache.items() if v[1] - now > 60}
            todo = [k for k in dict.fromkeys(keys) if k not in out]
            if todo:
                signed = self._sign_cli(todo)
                missing = [k for k in todo if k not in signed]
                if missing:
                    # CLI 偶发返回缺项/空项，退避后重试一次
                    time.sleep(0.5)
                    signed.update(self._sign_cli(missing))
                out.update(signed)
            return {k: out[k] for k in keys if k in out}

    def _sign_cli(self, keys: list[str]) -> dict[str, str]:
        result: dict[str, str] = {}
        for i in range(0, len(keys), 20):
            chunk = keys[i:i + 20]
            cmd = [
                *self._tcb_cmd(), "storage", "objects", "sign", *chunk,
                "-b", self.bucket, "--expires-in", str(self.ttl), "--json",
            ]
            proc = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120,
            )
            raw = proc.stdout or ""
            start = raw.find("{")
            if proc.returncode != 0 or start < 0:
                raise HTTPException(
                    502, f"签名失败: {(proc.stderr or raw).strip()[-400:]}"
                )
            try:
                data = json.loads(raw[start:]).get("data") or []
            except json.JSONDecodeError:
                raise HTTPException(502, "签名返回不是 JSON")
            for item in data:
                key = item.get("path")
                url = item.get("fullSignedURL")
                if not url and item.get("signedURL"):
                    base = self.gateway or self.catalog().get("gateway_url", "")
                    if not base:
                        raise HTTPException(
                            500, "缺少 gateway_url：用 --gateway-url 或 CLOUDBASE_GATEWAY_URL 指定"
                        )
                    url = base.rstrip("/") + item["signedURL"]
                if not key or not url or item.get("error"):
                    print(f"[sign] skip {key}: {item.get('error')}")
                    continue
                exp = jwt_exp(url.split("token=")[-1]) if "token=" in url else None
                result[key] = url
                self._cache[key] = (url, exp or (time.time() + self.ttl - 30))
        return result


def shell_html(store: Store, lesson: dict, urls: dict[str, str]) -> str:
    shell_path = store.local(lesson["storage_prefix"] + "shell.json")
    shell = json.loads(shell_path.read_text(encoding="utf-8"))
    is_zh = str(shell.get("language") or "zh").startswith("zh")
    limits = [str(x).strip() for x in (shell.get("limits") or []) if str(x).strip()][:3]
    limits_html = ""
    if limits:
        label = "本片简化了" if is_zh else "Simplified here"
        items = "".join(f"<li>{html.escape(x)}</li>" for x in limits)
        limits_html = f'<div id="lk-limits"><b>{label}</b><ul>{items}</ul></div>'
    title = str(shell.get("title") or lesson.get("title") or "视频讲解")
    # 外置播放始终用 scene.js；bundle 的 entry 可能是自包含 lesson.html。
    scene_key = lesson["storage_prefix"] + "scene.js"
    engine = lesson.get("engine_version")
    engine_key = f"engine/{engine}/engine.js"
    if scene_key not in urls or engine_key not in urls:
        raise HTTPException(502, "缺少场景/引擎签名 URL")
    return SHELL_PAGE.format(
        lang="zh-CN" if is_zh else "en",
        title=html.escape(title),
        kicker="知识微课 · LinKey" if is_zh else "Knowledge micro-lesson · LinKey",
        hint="点击画面开始播放" if is_zh else "Click to start",
        limits_html=limits_html,
        illustration_src=json.dumps(shell.get("illustration") or None),
        engine_url=html.escape(urls[engine_key]),
        scene_url=html.escape(urls[scene_key]),
    )


def safe_id(lesson_id: str) -> str:
    return lesson_id.replace(":", "_").replace("/", "_")


_CARDS: list[dict] | None = None
_CARDS_LOCK = threading.Lock()


def all_cards() -> list[dict]:
    global _CARDS
    if _CARDS is None:
        with _CARDS_LOCK:
            if _CARDS is None:
                sys.path.insert(0, str(ROOT / "vendor" / "DeepTutor"))
                from deeptutor.services.knowledge_cards.store import list_cards
                _CARDS = list_cards()
    return _CARDS


def card_view(card: dict) -> dict:
    view = {
        k: card.get(k)
        for k in ("id", "subject", "grade", "chapter", "title",
                  "definition", "key_points", "prerequisites",
                  "visual_needs", "review")
    }
    return _prereq_lookup.merge_prereq_into_view(
        view, str(card.get("id") or ""),
        _prereq_lookup.load_prereq_lookup(_PREREQ_LOOKUP_PATH))


def _bigrams(text: str) -> set[str]:
    text = "".join(str(text).split())
    return {text[i:i + 2] for i in range(len(text) - 1)}


_INTENT_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (r"\|[^|]*\||绝对值", ("绝对值",)),
    (r"数轴", ("数轴",)),
    (r"相反数", ("相反数",)),
    (r"运进|运出|收入|支出|上升|下降|零上|零下|相反意义", ("正数", "负数", "正负数", "相反意义")),
    # 不能把任意 `^` 都当成乘方：化学/物理题里的价层电子排布
    # （如 `3d^54s^1`、`1s^2 2s^2`）也带 LaTeX/ASCII 上标记号，旧规则
    # 会把铬元素第一电离能题错配到《有理数的乘方》（2026-12-15 真机）。
    # 只认中文乘方术语、纯数值幂（2^3）或常见变量幂（x^2）。
    (r"乘方|次方|平方(?!米|厘|毫|分|千|公)|(?<![A-Za-z0-9])\d+\s*\^|(?<![A-Za-z])[xyzXYZ]\s*\^", ("乘方",)),
    # 只认明确提到“有理数 / 正负数”的加减法题；不能凭裸数字 + 加减号就归到
    # 有理数加法——「计算：3+5×2」其实是运算顺序题，旧正则会把纯数值计算
    # 错配到有理数加法卡（2026-12-14 学生流程实测）。纯数值题与本地
    # match_question 口径一致：不归类，回退自由发挥。
    (r"有理数.*(?:加|减)|(?:加|减).*有理数|正负数.*(?:加|减)", ("有理数加法", "有理数减法", "加减混合运算")),
    (r"同类项|合并同类项", ("同类项",)),
    # 化学方程式/离子方程式的“方程”不是一元一次方程；用定长后顾排除。
    (r"一元一次方程|解方程|(?<!化学)(?<!离子)(?<!反应)方程", ("一元一次方程", "方程")),
    (r"线段|中点", ("线段",)),
    (r"角平分线", ("角平分线",)),
    (r"余角|补角", ("余角", "补角")),
)

# 剥掉数字、运算符和标点后，再剥掉泛化的做题指令词；剩下的才是可归类的
# 学科信号（如「数轴」「同类项」「坐标系」）。只剩这些指令词的纯计算题
# 不走意图/二元组兜底，避免错配到无关知识卡。
_NOISE_RE = re.compile(
    r"[\s\d　-〿!-/:-@\[-`{-~，。；：？！（）《》“”‘’、·…—×÷=+\-*/^]+"
)
_PROMPT_RE = re.compile(
    r"请|帮我|麻烦|计算|求解|解方程|化简|算出|求值|下列|这道题|题目|等于|多少|一下|怎么做|怎么写|过程|答案|求"
)


def _has_concept_signal(query: str) -> bool:
    text = _NOISE_RE.sub("", query)
    text = _PROMPT_RE.sub("", text)
    return len(text) >= 2


def _intent_cards(query: str) -> list[tuple[dict, float]]:
    terms: list[str] = []
    for pattern, words in _INTENT_RULES:
        if re.search(pattern, query):
            terms.extend(words)
    if not terms:
        return []
    out: list[tuple[dict, float]] = []
    for card in all_cards():
        text = str(card.get("title") or "") + str(card.get("definition") or "")
        hit = [t for t in terms if t in text]
        if hit:
            out.append((card, 34.0 + 4.0 * len(hit)))
    out.sort(key=lambda x: x[1], reverse=True)
    return out


def _extract_question_text(question: str) -> str:
    """Strip handoff instruction lines (“请用图示…题目：…”) before matching."""
    vendor = str(ROOT / "vendor" / "DeepTutor")
    if vendor not in sys.path:
        sys.path.insert(0, vendor)
    try:
        from deeptutor.services.question_text import extract_question_text

        return extract_question_text(str(question or ""))
    except Exception:
        text = str(question or "").strip()
        marker = text.rfind("题目：")
        return text[marker + len("题目："):].strip() if marker >= 0 else text


def match_cards(query: str, top_k: int = 3) -> list[tuple[dict, float]]:
    """题干/知识点名 → 知识卡。先用运行时确定性匹配，失败再走意图/二元组兜底。"""
    query = _extract_question_text(query).strip()
    if not query:
        return []
    try:
        sys.path.insert(0, str(ROOT / "vendor" / "DeepTutor"))
        from deeptutor.services.knowledge_cards.match import match_question
        hits = match_question(query, top_k=top_k)
        if hits:
            return hits
    except Exception:
        pass
    # 纯数值/纯指令题（如「计算：3+5×2」）没有学科词语信号：
    # 与本地 match_question 一样宁缺毋滥，交给自由发挥，不强行归类。
    if not _has_concept_signal(query):
        return []
    intent = _intent_cards(query)
    if intent:
        return intent[:top_k]
    qg = _bigrams(query)
    scored: list[tuple[dict, float]] = []
    for card in all_cards():
        title = str(card.get("title") or "")
        ratio = difflib.SequenceMatcher(None, query, title).ratio()
        tg = _bigrams(title)
        jac = len(qg & tg) / max(1, len(qg | tg))
        score = max(ratio, jac * 1.6, 0.0) * 100
        if score >= 28:
            scored.append((card, score))
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[:top_k]


_SNAPSHOT_CACHE: dict = {"stamp": None, "data": None}
_SNAPSHOT_LOCK = threading.Lock()


def _read_json_file(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _knowledge_crosswalk() -> dict:
    """Old-card → new-curriculum point mapping from K12 sub-indexes."""
    groups: dict[str, list[str]] = {}
    k12_root = ROOT / "knowledge" / "k12"
    for idx_path in sorted(k12_root.glob("*/index.json")):
        try:
            data = json.loads(idx_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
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


def knowledge_snapshot() -> dict:
    """Versioned full knowledge snapshot: cards + k12 points + kgraph + taxonomy.

    The snapshot id hashes the canonical payload itself, so clients can compare
    ids without downloading the full body first. Cached by source mtimes.
    """
    root = ROOT / "knowledge"
    stamp_parts = []
    for rel in (
        "cards",
        "k12/index.json",
        "kgraph/nodes.json",
        "kgraph/edges.json",
        "taxonomy/topics.json",
        "textbook/structure.json",
    ):
        p = root / rel
        if p.is_dir():
            files = sorted(p.rglob("*.json"))
            stamp_parts.append((rel, len(files), max((f.stat().st_mtime for f in files), default=0)))
        elif p.is_file():
            stamp_parts.append((rel, 1, p.stat().st_mtime))
    k12_children = sorted((root / "k12").glob("*/index.json"))
    if k12_children:
        stamp_parts.append(
            ("k12/children", len(k12_children), max(f.stat().st_mtime for f in k12_children))
        )
    stamp = tuple(stamp_parts)
    with _SNAPSHOT_LOCK:
        if _SNAPSHOT_CACHE["data"] is not None and _SNAPSHOT_CACHE["stamp"] == stamp:
            return _SNAPSHOT_CACHE["data"]
    cards = all_cards()
    k12_index = _read_json_file(root / "k12" / "index.json", {})
    nodes = _read_json_file(root / "kgraph" / "nodes.json", [])
    edges = _read_json_file(root / "kgraph" / "edges.json", [])
    taxonomy = _read_json_file(root / "taxonomy" / "topics.json", {})
    crosswalk = _knowledge_crosswalk()
    payload = {
        "schema_version": 1,
        "cards": cards,
        "k12_index": k12_index,
        "kgraph": {"nodes": nodes, "edges": edges},
        "taxonomy": taxonomy,
        "crosswalk": crosswalk,
    }
    payload["snapshot_id"] = snapshot_payload_id(payload, knowledge_dir=root)
    payload["counts"] = {
        "cards": len(cards),
        "knowledge_points": len(k12_index.get("points") or []) if isinstance(k12_index, dict) else 0,
        "kgraph_nodes": len(nodes) if isinstance(nodes, list) else 0,
        "kgraph_edges": len(edges) if isinstance(edges, list) else 0,
        "taxonomy_topics": len(taxonomy.get("topics") or []) if isinstance(taxonomy, dict) else 0,
        "crosswalk_groups": len(crosswalk.get("groups") or []),
    }
    with _SNAPSHOT_LOCK:
        _SNAPSHOT_CACHE.update(stamp=stamp, data=payload)
    return payload


_SNAPSHOT_V2_CACHE: dict = {"key": None, "manifest": None, "files": None}


def snapshot_store_dir() -> Path:
    raw = os.environ.get("CLOUD_SNAPSHOT_STORE", "").strip()
    return Path(raw) if raw else (ROOT / "out" / "cloud" / "snapshots")


def _pinned_snapshot_v2() -> tuple[dict, dict[str, bytes]] | None:
    store_dir = snapshot_store_dir()
    idx_path = store_dir / "index.json"
    if not idx_path.is_file():
        return None
    try:
        mtime = idx_path.stat().st_mtime
    except OSError:
        return None
    with _SNAPSHOT_LOCK:
        key = _SNAPSHOT_V2_CACHE.get("key")
        if (
            isinstance(key, tuple)
            and key[0] == "pinned"
            and key[1] == str(store_dir)
            and key[2] == mtime
            and _SNAPSHOT_V2_CACHE.get("manifest") is not None
        ):
            return _SNAPSHOT_V2_CACHE["manifest"], _SNAPSHOT_V2_CACHE["files"]
    loaded = kg_snapshot_store.load_active(store_dir)
    if loaded is None:
        return None
    manifest, files = loaded
    with _SNAPSHOT_LOCK:
        _SNAPSHOT_V2_CACHE.update(
            key=("pinned", str(store_dir), mtime), manifest=manifest, files=files
        )
    return manifest, files


def knowledge_snapshot_v2() -> tuple[dict, dict[str, bytes]]:
    """v2 manifest + 文件字节（优先发布存储 active 快照；否则动态构建）。"""
    pinned = _pinned_snapshot_v2()
    if pinned is not None:
        return pinned
    snap = knowledge_snapshot()
    key = str(snap.get("snapshot_id") or "")
    with _SNAPSHOT_LOCK:
        if _SNAPSHOT_V2_CACHE["key"] == key and _SNAPSHOT_V2_CACHE["manifest"] is not None:
            return _SNAPSHOT_V2_CACHE["manifest"], _SNAPSHOT_V2_CACHE["files"]
    manifest, files = build_snapshot_v2_from_payload(
        snap,
        knowledge_dir=ROOT / "knowledge",
    )
    manifest = dict(manifest)
    manifest["snapshot_id"] = key or manifest.get("snapshot_id")
    with _SNAPSHOT_LOCK:
        _SNAPSHOT_V2_CACHE.update(key=key, manifest=manifest, files=files)
    return manifest, files


class SolutionStore:
    """已验证解题卡 SQLite 存储（研究版）。

    lookup 只返回 status=verified 的最新版本；贡献默认 pending，需管理员
    审核或带 CLOUD_SOLUTION_ADMIN_TOKEN 才能标记 verified。
    """

    def __init__(self, cloud_dir: Path):
        self.path = cloud_dir / "solutions.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS solutions (
                    id TEXT PRIMARY KEY,
                    canonical_hash TEXT NOT NULL,
                    question_text TEXT NOT NULL,
                    answer TEXT NOT NULL,
                    answer_normalized TEXT NOT NULL DEFAULT '',
                    solution_text TEXT NOT NULL,
                    steps_json TEXT NOT NULL DEFAULT '[]',
                    kp_ids_json TEXT NOT NULL DEFAULT '[]',
                    template_key TEXT NOT NULL DEFAULT '',
                    subject TEXT NOT NULL DEFAULT '',
                    grade_band TEXT NOT NULL DEFAULT '',
                    verification_method TEXT NOT NULL DEFAULT '',
                    verification_evidence TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'platform',
                    version INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'pending',
                    verified_by TEXT NOT NULL DEFAULT '',
                    verified_at REAL NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    hit_count INTEGER NOT NULL DEFAULT 0,
                    last_used_at REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_solutions_hash
                    ON solutions(canonical_hash, status, version DESC);
                CREATE TABLE IF NOT EXISTS solution_feedback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    solution_id TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'feedback',
                    message TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
                """
            )
            columns = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(solutions)").fetchall()
            }
            if "template_key" not in columns:
                conn.execute(
                    "ALTER TABLE solutions ADD COLUMN template_key TEXT NOT NULL DEFAULT ''"
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_solutions_template "
                "ON solutions(template_key, status, version DESC)"
            )
            missing = conn.execute(
                "SELECT id, question_text FROM solutions "
                "WHERE COALESCE(template_key, '') = ''"
            ).fetchall()
            for row in missing:
                conn.execute(
                    "UPDATE solutions SET template_key = ? WHERE id = ?",
                    (_question_template_key(str(row["question_text"] or "")), row["id"]),
                )
            conn.commit()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @staticmethod
    def _card(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        card = dict(row)
        for key, target in (("steps_json", "steps"), ("kp_ids_json", "kp_ids")):
            try:
                parsed = json.loads(card.get(key) or "[]")
            except (TypeError, ValueError):
                parsed = []
            card[target] = (
                [str(x) for x in parsed if isinstance(x, str)]
                if isinstance(parsed, list)
                else []
            )
        return card

    def lookup(self, digest: str) -> dict | None:
        now = time.time()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM solutions
                WHERE canonical_hash = ? AND status = 'verified'
                ORDER BY version DESC, updated_at DESC
                LIMIT 1
                """,
                (digest,),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE solutions SET hit_count = hit_count + 1, last_used_at = ? WHERE id = ?",
                (now, row["id"]),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM solutions WHERE id = ?", (row["id"],)).fetchone()
        return self._card(row)

    def template_lookup(self, key: str, limit: int = 5) -> list[dict]:
        """Verified cards sharing a same-structure signature (numbers masked)."""
        template_key = str(key or "").strip()
        if not template_key:
            return []
        capped = max(1, min(int(limit or 5), 20))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM solutions
                WHERE template_key = ? AND status = 'verified'
                ORDER BY hit_count DESC, verified_at DESC, updated_at DESC, version DESC
                LIMIT ?
                """,
                (template_key, capped),
            ).fetchall()
            if not rows:
                return []
            conn.execute(
                "UPDATE solutions SET hit_count = hit_count + 1, last_used_at = ? WHERE id = ?",
                (time.time(), rows[0]["id"]),
            )
            conn.commit()
        return [card for card in (self._card(row) for row in rows) if card]

    def get(self, solution_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM solutions WHERE id = ?", (solution_id,)
            ).fetchone()
        return self._card(row)

    def add(self, payload: dict, *, admin: bool = False) -> dict:
        question = str(payload.get("question_text") or "").strip()[:4000]
        answer = str(payload.get("answer") or "").strip()[:500]
        solution = str(payload.get("solution_text") or "").strip()[:12000]
        if not question or not answer or not solution:
            raise HTTPException(400, "question_text、answer、solution_text 必填")
        digest = _canonical_question_digest(question)
        if not digest:
            raise HTTPException(400, "题目无法规范化")
        requested_hash = str(payload.get("canonical_hash") or "").strip()
        if requested_hash and requested_hash != digest:
            raise HTTPException(409, "canonical_hash 与题干不一致")
        status = str(payload.get("status") or "pending").strip().lower()
        if status not in {"pending", "verified", "revoked"}:
            status = "pending"
        if not admin:
            status = "pending"
        verification_method = str(payload.get("verification_method") or "").strip()[:80]
        verification_evidence = str(payload.get("verification_evidence") or "").strip()[:500]
        if status == "verified" and not verification_method:
            raise HTTPException(400, "verified 解法必须提供 verification_method")
        steps = [
            str(x).strip()[:1000]
            for x in (payload.get("steps") or [])
            if isinstance(x, str) and str(x).strip()
        ][:20] if isinstance(payload.get("steps"), list) else []
        kp_ids = [
            str(x).strip()[:100]
            for x in (payload.get("kp_ids") or [])
            if str(x).strip()
        ][:20] if isinstance(payload.get("kp_ids"), list) else []
        normalized_answer = re.sub(r"\s+", "", answer.lower())
        template_key = _question_template_key(question)
        with self._connect() as conn:
            max_version = conn.execute(
                "SELECT COALESCE(MAX(version), 0) FROM solutions WHERE canonical_hash = ?",
                (digest,),
            ).fetchone()[0]
            version = max(1, int(max_version or 0) + 1)
            solution_id = "sol_" + uuid.uuid4().hex[:16]
            now = time.time()
            conn.execute(
                """
                INSERT INTO solutions (
                    id, canonical_hash, question_text, answer, answer_normalized,
                    solution_text, steps_json, kp_ids_json, template_key,
                    subject, grade_band,
                    verification_method, verification_evidence, model, source,
                    version, status, verified_by, verified_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    solution_id,
                    digest,
                    question,
                    answer,
                    normalized_answer,
                    solution,
                    json.dumps(steps, ensure_ascii=False),
                    json.dumps(kp_ids, ensure_ascii=False),
                    template_key,
                    str(payload.get("subject") or "")[:40],
                    str(payload.get("grade_band") or "")[:40],
                    verification_method,
                    verification_evidence,
                    str(payload.get("model") or "")[:120],
                    str(payload.get("source") or "platform")[:40],
                    version,
                    status,
                    str(payload.get("verified_by") or "")[:80],
                    time.time() if status == "verified" else 0.0,
                    now,
                    now,
                ),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM solutions WHERE id = ?", (solution_id,)).fetchone()
        return self._card(row) or {}

    def list(self, *, status: str = "", limit: int = 100, offset: int = 0) -> tuple[list[dict], int]:
        capped = max(1, min(int(limit or 100), 500))
        start = max(0, int(offset or 0))
        where = "WHERE status = ?" if status else ""
        params = (status,) if status else ()
        with self._connect() as conn:
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM solutions {where}", params
                ).fetchone()[0]
            )
            rows = conn.execute(
                f"SELECT * FROM solutions {where} ORDER BY updated_at DESC, version DESC LIMIT ? OFFSET ?",
                (*params, capped, start),
            ).fetchall()
        return [card for card in (self._card(row) for row in rows) if card], total

    def review(self, solution_id: str, payload: dict, *, admin: bool) -> dict:
        if not admin:
            raise HTTPException(403, "需要管理员 token")
        card = self.get(solution_id)
        if card is None:
            raise HTTPException(404, "solution 不存在")
        status = str(payload.get("status") or "").strip().lower()
        if status not in {"verified", "pending", "revoked"}:
            raise HTTPException(400, "status 必须是 verified、pending 或 revoked")
        method = str(
            payload.get("verification_method") or card.get("verification_method") or ""
        ).strip()[:80]
        if status == "verified" and not method:
            raise HTTPException(400, "verified 解法必须提供 verification_method")
        evidence = str(
            payload.get("verification_evidence") or card.get("verification_evidence") or ""
        ).strip()[:500]
        reviewer = str(
            payload.get("verified_by") or payload.get("reviewer") or card.get("verified_by") or ""
        ).strip()[:80]
        verified_at = time.time() if status == "verified" else 0.0
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE solutions
                SET status = ?, verification_method = ?, verification_evidence = ?,
                    verified_by = ?, verified_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, method, evidence, reviewer, verified_at, time.time(), solution_id),
            )
            conn.commit()
        return self.get(solution_id) or {}

    def feedback(self, solution_id: str, payload: dict) -> dict:
        if self.get(solution_id) is None:
            raise HTTPException(404, "solution 不存在")
        message = str(payload.get("message") or "").strip()[:1000]
        kind = str(payload.get("kind") or "feedback").strip()[:40]
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO solution_feedback (solution_id, kind, message, created_at) VALUES (?, ?, ?, ?)",
                (solution_id, kind, message, time.time()),
            )
            conn.commit()
        return {"ok": True}


class ProblemLessonStore:
    """User-contributed problem lessons in the local staging catalog.

    Uploads are validated, stored as versioned self-contained HTML bundles, and
    only become visible to /v1/problem-lessons/resolve after review approval
    (automatic gate by default, or admin approval/rejection).
    """

    def __init__(self, cloud_dir: Path) -> None:
        self.cloud_dir = Path(cloud_dir)
        self.path = self.cloud_dir / "catalog.json"
        self._lock = threading.RLock()

    def _load(self) -> dict:
        if not self.path.is_file():
            return {"schema_version": 2, "lessons": [], "engines": []}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ProblemLessonError(f"catalog 读取失败: {exc}", status=500)
        if not isinstance(data, dict):
            return {"schema_version": 2, "lessons": [], "engines": []}
        if not isinstance(data.get("lessons"), list):
            data["lessons"] = []
        return data

    def _save(self, catalog: dict) -> None:
        catalog["updated_at"] = now_text()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(
            json.dumps(catalog, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self.path)

    def _problem_rows(self, catalog: dict) -> list[dict]:
        return [
            row
            for row in (catalog.get("lessons") or [])
            if isinstance(row, dict) and row.get("content_type") == "problem"
        ]

    def submit(self, payload: dict) -> dict:
        parsed = parse_problem_contribution(payload)
        with self._lock:
            catalog = self._load()
            rows = self._problem_rows(catalog)
            existing = [
                row for row in rows
                if not row.get("deleted")
                and row.get("lesson_id") == parsed["lesson_id"]
                and row.get("lesson_key") == parsed["lesson_key"]
            ]
            if existing:
                entry = max(existing, key=lambda r: int(r.get("version") or 0))
                return {"ok": True, "duplicate": True, "lesson": entry,
                        "review_status": entry.get("review_status")}
            version = max(
                [int(r.get("version") or 0) for r in rows
                 if r.get("lesson_id") == parsed["lesson_id"]] or [0]
            ) + 1
            sid = safe_id(parsed["lesson_id"])
            prefix = f"lessons/{sid}/v{version}/{storage_key_dir(parsed['lesson_key'])}/"
            target = self.cloud_dir / prefix
            target.mkdir(parents=True, exist_ok=True)
            html_path = target / "lesson.html"
            meta_path = target / "meta.json"
            manifest_path = target / "manifest.json"
            html_path.write_bytes(parsed["html_bytes"])
            meta_path.write_bytes(parsed["meta_bytes"])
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
            manifest = build_manifest(parsed, version=version, prefix=prefix, assets=assets)
            manifest_bytes = (
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
            ).encode("utf-8")
            manifest_path.write_bytes(manifest_bytes)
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
            catalog.setdefault("lessons", []).append(entry)
            auto_raw = (
                os.environ.get("CLOUD_PROBLEM_AUTO_REVIEW")
                or os.environ.get("CLOUDFACTORY_PROBLEM_AUTO_REVIEW")
                or "1"
            )
            auto = str(auto_raw).strip().lower() not in {
                "0", "false", "no", "off",
            }
            if auto:
                passed, reason = review_gate(entry)
                if passed:
                    review_update(entry, "approve", method="auto_gate",
                                  note="auto gate passed")
                else:
                    review_update(entry, "reject", method="auto_gate",
                                  note=f"auto gate failed: {reason}")
            self._save(catalog)
            return {"ok": True, "duplicate": False, "lesson": entry,
                    "review_status": entry.get("review_status")}

    def resolve(self, q: str, figure_hash: str = "") -> dict:
        text = extract_question_text(q).strip()[:3000]
        digest = canonical_question_hash(text)
        if not digest:
            return {"hit": False, "reason": "invalid_question", "needs_generation": True}
        query_fig = str(figure_hash or "").strip()
        with self._lock:
            catalog = self._load()
            rows = [
                row for row in self._problem_rows(catalog)
                if row.get("lesson_id") == f"problem:{digest}"
                and not row.get("deleted")
                and row.get("published") and row.get("uploaded")
                and str(row.get("review_status") or "approved") == "approved"
            ]
            matched = []
            for row in rows:
                stored_fig = str(row.get("figure_hash") or "").strip()
                # 有图题必须图一致；两边任一有图而另一边没有也拒绝。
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
                player_path=f"/v1/lessons/{safe_id(entry['lesson_id'])}/player",
            )
            payload.update({
                "hit": True,
                "match": "exact",
                "query": q,
                "source": "question_bank",
                "needs_generation": False,
            })
            return payload

    def list(self, status: str = "", limit: int = 100, offset: int = 0) -> dict:
        with self._lock:
            rows = self._problem_rows(self._load())
        wanted = str(status or "").strip().lower()
        if wanted:
            if wanted == "published":
                rows = [r for r in rows if r.get("published")]
            else:
                rows = [r for r in rows if str(r.get("review_status") or "") == wanted]
        rows.sort(key=lambda r: (str(r.get("updated_at") or ""), int(r.get("version") or 0)), reverse=True)
        total = len(rows)
        start = max(0, int(offset or 0))
        capped = max(1, min(int(limit or 100), 500))
        return {"ok": True, "total": total, "lessons": rows[start:start + capped]}

    def review(self, lesson_id: str, action: str, note: str = "",
               method: str = "manual") -> dict:
        with self._lock:
            catalog = self._load()
            rows = [
                row for row in self._problem_rows(catalog)
                if row.get("lesson_id") == lesson_id
            ]
            if not rows:
                raise ProblemLessonError("题目课件不存在", status=404)
            entry = max(rows, key=lambda r: int(r.get("version") or 0))
            review_update(entry, action, note=note, method=method)
            self._save(catalog)
            return {"ok": True, "lesson": entry}


def create_app(cloud_dir: Path, bucket: str, tcb_bin: str, ttl: int,
               gateway: str = "") -> FastAPI:
    store = Store(cloud_dir, bucket, tcb_bin, ttl, gateway)
    solution_store = SolutionStore(cloud_dir)
    problem_store = ProblemLessonStore(cloud_dir)
    jobs_db_path = Path(
        os.environ.get("CLOUD_JOB_DB", "").strip() or (cloud_dir / "jobs.sqlite3")
    )
    job_queue = JobQueue(jobs_db_path)
    app = FastAPI(title="LinKey Cloud Lessons", version="0.1")

    def _solution_hash(question: str) -> str:
        return _canonical_question_digest(question)

    def _const_eq(a: str, b: str) -> bool:
        return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))

    def _is_admin(request: Request) -> bool:
        tokens = [
            os.environ.get("CLOUD_SOLUTION_ADMIN_TOKEN", "").strip(),
            os.environ.get("CLOUD_PROBLEM_ADMIN_TOKEN", "").strip(),
        ]
        header = str(request.headers.get("x-admin-token") or "").strip()
        return bool(header) and any(
            token and _const_eq(token, header) for token in tokens
        )

    def _require_upload_token(request: Request) -> None:
        """上传入口鉴权：未配置 token 时放行（本地/内网联调用法）；

        配置后要求 x-upload-token 匹配，持有效管理员令牌也可通过
        （管理员本就拥有更高权限，可审核/直接发布，不应被上传门禁挡住，
        这也是 solution_bank_admin.py 等管理工具只携带 x-admin-token 的前提）。
        """
        expected = (
            os.environ.get("CLOUD_PROBLEM_UPLOAD_TOKEN", "").strip()
            or os.environ.get("FACTORY_UPLOAD_TOKEN", "").strip()
        )
        if not expected:
            return
        supplied = str(request.headers.get("x-upload-token") or "").strip()
        if supplied and _const_eq(expected, supplied):
            return
        if _is_admin(request):
            return
        raise HTTPException(401, "上传令牌无效")

    def _raise_problem_error(exc: ProblemLessonError) -> None:
        raise HTTPException(exc.status, str(exc))

    @app.get("/v1/knowledge-snapshot/meta")
    def knowledge_snapshot_meta():
        manifest, _files = knowledge_snapshot_v2()
        return manifest

    @app.get("/v1/knowledge-snapshot")
    def knowledge_snapshot_full():
        snap = knowledge_snapshot()
        return {"ok": True, **snap}

    @app.get("/v1/knowledge-snapshot/file")
    def knowledge_snapshot_file(
        path: str = Query(..., min_length=1),
        gzip: int = Query(0, ge=0, le=1),
    ):
        manifest, files = knowledge_snapshot_v2()
        if path not in files:
            raise HTTPException(404, "snapshot file not found")
        entry = next((f for f in manifest.get("files") or [] if f.get("path") == path), {})
        body, ctype, _encoding = snapshot_v2_file_bytes(
            files, path, gzip_requested=bool(gzip)
        )
        headers = {
            "x-content-sha256": str(entry.get("sha256") or ""),
            "ETag": '"' + str(entry.get("sha256") or "") + '"',
        }
        if gzip:
            headers["x-snapshot-encoding"] = "gzip"
            ctype = "application/gzip"
        return Response(content=body, media_type=ctype, headers=headers)

    @app.get("/v1/solutions")
    def solution_list(request: Request, status: str = "", limit: int = 100, offset: int = 0):
        # Public listing must only expose verified answers; pending/revoked
        # rows are admin-review material.
        if not _is_admin(request):
            status = "verified"
        rows, total = solution_store.list(status=status, limit=limit, offset=offset)
        return {"ok": True, "total": total, "solutions": rows}

    @app.post("/v1/solutions/lookup")
    def solution_lookup(payload: dict = Body(...)):
        """精确匹配已验证解题卡；只返回 status=verified 的最新版本。"""
        question = str(payload.get("question_text") or "").strip()
        if not question:
            raise HTTPException(400, "question_text 必填")
        digest = _solution_hash(question)
        expected = str(payload.get("canonical_hash") or "").strip()
        if expected and expected != digest:
            raise HTTPException(409, "canonical_hash 与题干不一致")
        card = solution_store.lookup(digest)
        if card is None:
            return {"hit": False, "reason": "not_found", "canonical_hash": digest}
        return {"hit": True, "match": "exact", "solution": card}

    @app.post("/v1/solutions/template-lookup")
    def solution_template_lookup(payload: dict = Body(...)):
        """同结构题型检索：数字折叠后匹配已验证例题，只返回元数据/例题本身。"""
        question = str(payload.get("question_text") or "").strip()
        if not question:
            raise HTTPException(400, "question_text 必填")
        key = _question_template_key(question)
        expected = str(payload.get("template_key") or "").strip()
        if expected and expected != key:
            raise HTTPException(409, "template_key 与题干不一致")
        templates = solution_store.template_lookup(key)
        if not templates:
            return {
                "hit": False,
                "reason": "not_found",
                "template_key": key,
                "templates": [],
            }
        return {
            "hit": True,
            "match": "template",
            "template_key": key,
            "templates": templates,
        }

    @app.post("/v1/solutions/contribute")
    def solution_contribute(request: Request, payload: dict = Body(...)):
        """贡献候选解法：默认 pending；管理员 token 才可直接 verified。

        与 problem-lessons/contribute 对齐：配置上传令牌后必须鉴权，
        防止匿名无限提交垃圾数据（弱 DoS 面）。
        """
        _require_upload_token(request)
        card = solution_store.add(payload, admin=_is_admin(request))
        return {"ok": True, "solution": card}

    @app.post("/v1/solutions/{solution_id}/review")
    def solution_review(solution_id: str, request: Request, payload: dict = Body(...)):
        """管理员审核：verified / pending / revoked。"""
        card = solution_store.review(
            solution_id, payload, admin=_is_admin(request)
        )
        return {"ok": True, "solution": card}

    @app.get("/v1/solutions/{solution_id}")
    def solution_get(solution_id: str, request: Request):
        card = solution_store.get(solution_id)
        if card is None or (
            str(card.get("status") or "") != "verified" and not _is_admin(request)
        ):
            raise HTTPException(404, "solution 不存在")
        return {"ok": True, "solution": card}

    @app.post("/v1/solutions/{solution_id}/feedback")
    def solution_feedback(solution_id: str, payload: dict = Body(...)):
        return solution_store.feedback(solution_id, payload)

    # ── 题目视频课件公共题库 ─────────────────────────────────────────────
    @app.get("/v1/problem-lessons/resolve")
    def problem_resolve(q: str = "", question_hash: str = "",
                        figure_hash: str = ""):
        """题干精确匹配已审核发布的同题课件；未命中返回 needs_generation。"""
        if not q.strip():
            return {"hit": False, "reason": "empty_question", "needs_generation": True}
        digest = canonical_question_hash(q)
        expected = str(question_hash or "").strip()
        if expected and expected != digest:
            raise HTTPException(409, "question_hash 与题干不一致")
        return problem_store.resolve(q, figure_hash=figure_hash)

    @app.post("/v1/problem-lessons/resolve")
    def problem_resolve_post(payload: dict = Body(...)):
        """POST 版本：长题干走 JSON body，避免 URL 长度限制。"""
        question = str(payload.get("question_text") or payload.get("q") or "").strip()
        if not question:
            return {"hit": False, "reason": "empty_question", "needs_generation": True}
        digest = canonical_question_hash(question)
        expected = str(payload.get("question_hash") or "").strip()
        if expected and expected != digest:
            raise HTTPException(409, "question_hash 与题干不一致")
        return problem_store.resolve(
            question, figure_hash=str(payload.get("figure_hash") or "")
        )

    @app.post("/v1/problem-lessons/contribute")
    def problem_contribute(request: Request, payload: dict = Body(...)):
        """用户生成题目课件的自动贡献入口：校验后进入审核队列。"""
        _require_upload_token(request)
        try:
            return problem_store.submit(payload)
        except ProblemLessonError as exc:
            _raise_problem_error(exc)

    @app.get("/v1/problem-lessons/review")
    def problem_review_list(request: Request, status: str = "pending",
                            limit: int = 100, offset: int = 0):
        if not _is_admin(request):
            raise HTTPException(401, "需要管理员令牌")
        return problem_store.list(status=status, limit=limit, offset=offset)

    @app.post("/v1/problem-lessons/{lesson_id}/review")
    def problem_review(lesson_id: str, request: Request, payload: dict = Body(...)):
        if not _is_admin(request):
            raise HTTPException(401, "需要管理员令牌")
        try:
            return problem_store.review(
                lesson_id,
                str(payload.get("action") or ""),
                note=str(payload.get("note") or ""),
            )
        except ProblemLessonError as exc:
            _raise_problem_error(exc)

    # ── 异步任务队列（内容生成/审核/抽取等；客户端轮询状态） ──────────
    @app.post("/v1/jobs")
    def job_create(request: Request, payload: dict = Body(...)):
        _require_upload_token(request)
        kind = str(payload.get("kind") or "").strip()
        if not kind:
            raise HTTPException(400, "kind 必填")
        if len(kind) > 64:
            raise HTTPException(400, "kind 过长")
        try:
            priority = int(payload.get("priority") or 5)
            max_attempts = int(payload.get("max_attempts") or 3)
        except (TypeError, ValueError):
            raise HTTPException(400, "priority/max_attempts 必须为整数")
        job, created = job_queue.enqueue(
            kind,
            target_type=str(payload.get("target_type") or "")[:64],
            target_id=str(payload.get("target_id") or "")[:256],
            target_version=str(payload.get("target_version") or "")[:128],
            payload=payload.get("payload") if isinstance(payload.get("payload"), dict) else {},
            idempotency_key=str(payload.get("idempotency_key") or "")[:191] or None,
            priority=max(0, min(priority, 99)),
            max_attempts=max(1, min(max_attempts, 10)),
        )
        return {"ok": True, "created": created, "job": job}

    @app.get("/v1/jobs/{job_id}")
    def job_get(job_id: str, request: Request):
        if not _is_admin(request):
            raise HTTPException(401, "需要管理员令牌")
        job = job_queue.get(job_id)
        if job is None:
            raise HTTPException(404, "任务不存在")
        return {"ok": True, "job": job}

    @app.get("/admin/api/jobs")
    def admin_jobs(request: Request, status: str = "", kind: str = "", limit: int = 100):
        if not _is_admin(request):
            raise HTTPException(401, "需要管理员令牌")
        rows = job_queue.list_jobs(
            status=status, kind=kind, limit=max(1, min(limit, 500))
        )
        return {"ok": True, "jobs": rows, "stats": job_queue.stats()}

    @app.post("/admin/api/jobs/{job_id}/retry")
    def admin_job_retry(job_id: str, request: Request):
        if not _is_admin(request):
            raise HTTPException(401, "需要管理员令牌")
        if not job_queue.retry_dead(job_id):
            raise HTTPException(409, "只能重试 dead 状态任务")
        return {"ok": True, "job": job_queue.get(job_id)}

    @app.post("/admin/api/jobs/{job_id}/cancel")
    def admin_job_cancel(job_id: str, request: Request):
        if not _is_admin(request):
            raise HTTPException(401, "需要管理员令牌")
        if not job_queue.cancel(job_id):
            raise HTTPException(409, "只能取消 queued/running 任务")
        return {"ok": True, "job": job_queue.get(job_id)}

    # ── 快照发布 / 激活 / 回滚（发布存储 active 优先被 /v1/knowledge-snapshot 读取） ──
    @app.get("/admin/api/snapshots")
    def admin_snapshots(request: Request):
        if not _is_admin(request):
            raise HTTPException(401, "需要管理员令牌")
        index = kg_snapshot_store.list_snapshots(snapshot_store_dir())
        return {"ok": True, "store_dir": str(snapshot_store_dir()), **index}

    @app.post("/admin/api/snapshots/release")
    def admin_snapshot_release(request: Request, payload: dict = Body(default={})):
        if not _is_admin(request):
            raise HTTPException(401, "需要管理员令牌")
        try:
            result = kg_snapshot_store.release_from_knowledge_dir(
                ROOT / "knowledge",
                snapshot_store_dir(),
                note=str(payload.get("note") or ""),
                activate=bool(payload.get("activate", True)),
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(500, f"快照发布失败：{type(exc).__name__}: {exc}")
        return result

    @app.post("/admin/api/snapshots/rollback")
    def admin_snapshot_rollback(request: Request):
        if not _is_admin(request):
            raise HTTPException(401, "需要管理员令牌")
        try:
            return kg_snapshot_store.rollback_snapshot(snapshot_store_dir())
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(500, f"快照回滚失败：{type(exc).__name__}: {exc}")

    @app.post("/admin/api/snapshots/{snapshot_id}/activate")
    def admin_snapshot_activate(snapshot_id: str, request: Request):
        if not _is_admin(request):
            raise HTTPException(401, "需要管理员令牌")
        try:
            return kg_snapshot_store.activate_snapshot(snapshot_store_dir(), snapshot_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc))
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(500, f"快照激活失败：{type(exc).__name__}: {exc}")

    @app.get("/", response_class=HTMLResponse)
    def index():
        rows = []
        for l in store.catalog().get("lessons") or []:
            lid = html.escape(l["lesson_id"])
            title = html.escape(str(l.get("title") or lid))
            meta = " · ".join(x for x in (l.get("grade"), l.get("chapter")) if x)
            dur = l.get("duration_s")
            rows.append(
                f'<li><a href="/v1/lessons/{lid}/player">{title}</a>'
                f'<span>{html.escape(meta)}'
                f'{f" · {dur}s" if dur else ""}</span></li>'
            )
        body = "".join(rows)
        return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>LinKey 云端课件</title>
<style>
body{{margin:0;background:#fdfcf9;color:#2b2622;font:16px/1.6 Geist,system-ui,sans-serif}}
main{{max-width:900px;margin:0 auto;padding:48px 24px}}
h1{{font:600 34px/1.25 Lora,"Songti SC",serif;margin:0 0 6px}}
p{{color:#8a857e;margin:0 0 28px}}
ul{{list-style:none;padding:0;margin:0;display:grid;gap:10px}}
li{{display:flex;justify-content:space-between;gap:16px;padding:14px 16px;
   border:1px solid #e6decc;border-radius:10px;background:#fff}}
a{{color:#b0501e;text-decoration:none;font-weight:500}}
a:hover{{text-decoration:underline}}
span{{color:#8a857e;font-size:13px;white-space:nowrap}}
</style></head><body><main>
<h1>LinKey 云端课件</h1>
<p>私有桶 {html.escape(bucket)} · 播放时由服务端换签名 URL</p>
<ul>{body}</ul>
</main></body></html>"""

    @app.get("/healthz")
    def healthz():
        cat = store.catalog()
        return {
            "ok": True,
            "bucket": bucket,
            "lessons": len(cat.get("lessons") or []),
            "engines": len(cat.get("engines") or []),
            "cached_signatures": len(store._cache),
        }

    @app.get("/readyz")
    def readyz():
        try:
            manifest, _files = knowledge_snapshot_v2()
            return {
                "ok": True,
                "snapshot_id": manifest.get("snapshot_id"),
                "snapshot_files": len(manifest.get("files") or []),
                "jobs": job_queue.stats(),
                "cloud_dir": str(cloud_dir),
                "cloud_dir_writable": os.access(str(cloud_dir), os.W_OK),
            }
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(503, f"not ready: {type(exc).__name__}: {exc}")

    @app.get("/v1/lessons")
    def list_lessons(subject: str | None = None, include_problem: bool = False):
        rows = []
        for l in store.catalog().get("lessons") or []:
            if l.get("deleted") or l.get("published") is False:
                continue
            if subject and l.get("subject") != subject:
                continue
            if not include_problem and str(l.get("content_type") or "knowledge") == "problem":
                continue
            rows.append({
                "lesson_id": l["lesson_id"],
                "version": l["version"],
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
                **(
                    {"interactive_figure": l.get("interactive_figure")}
                    if l.get("interactive_figure") not in (None, "", {})
                    else {}
                ),
                "status": l.get("status"),
                "published": l.get("published"),
            })
        return {"lessons": rows, "total": len(rows)}

    def _lesson_payload(lesson: dict) -> dict:
        self_contained = (
            str(lesson.get("entry") or "") == "lesson.html"
            or str(lesson.get("format") or "") == "remotion-html-selfcontained"
        )
        manifest_path = store.cloud_dir / str(lesson.get("manifest") or "")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if self_contained:
            # 自包含题目课件直接本地读取播放，避免依赖对象存储签名。
            urls: dict[str, str] = {}
        else:
            keys = [lesson["manifest"]]
            keys += [a["key"] for a in lesson.get("assets") or []]
            if lesson.get("engine_version"):
                keys.append(f"engine/{lesson['engine_version']}/engine.js")
            urls = store.sign(keys)
            missing = [key for key in keys if key not in urls]
            if missing:
                # 目录已有但远端对象缺失（例如此前上传中断）：明确失败，让
                # 应用端回退到本地内置课，而不是把坏链交给 iframe。
                raise HTTPException(502, f"课件对象缺失: {missing[0]}")
        meta = None
        meta_path = store.cloud_dir / (lesson.get("storage_prefix") or "") / "meta.json"
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                meta = None
        if not isinstance(meta, dict):
            meta = {}
        meta.setdefault("duration_s", int(lesson.get("duration_s") or 0))
        for key in (
            "content_type",
            "level",
            "purposes",
            "kp_ids",
            "primary_kp",
            "variant_of",
            "lesson_version",
            "scene_count",
            "chapters",
            "summary",
            "question",
            "question_hash",
            "figure_hash",
            "template_key",
            "title",
            "subject",
            "grade",
            "interactive_figure",
        ):
            if lesson.get(key) not in (None, "", []) and key not in meta:
                meta[key] = lesson.get(key)
        if (
            "interactive_figure" not in meta
            and manifest.get("interactive_figure") not in (None, "", {})
        ):
            meta["interactive_figure"] = manifest.get("interactive_figure")
        return {
            "lesson": lesson,
            "manifest": manifest,
            "meta": meta,
            "urls": urls,
            "player_path": f"/v1/lessons/{safe_id(lesson['lesson_id'])}/player",
            "expires_in": ttl,
        }

    @app.get("/v1/cards/match")
    def cards_match(q: str = "", top_k: int = 3):
        hits = match_cards(q, max(1, min(10, top_k)))
        return {
            "query": q,
            "matches": [{"score": round(score, 1), "card": card_view(c)} for c, score in hits],
        }

    @app.get("/v1/cards")
    def list_cards(subject: str = "", grade: str = "", limit: int = 200):
        rows = all_cards()
        if subject:
            rows = [c for c in rows if c.get("subject") == subject]
        if grade:
            rows = [c for c in rows if c.get("grade") == grade]
        rows = rows[:max(1, min(2000, limit))]
        return {"total": len(rows), "cards": [card_view(c) for c in rows]}

    @app.get("/v1/cards/{card_id}")
    def get_card_view(card_id: str):
        for card in all_cards():
            if card.get("id") == card_id:
                return {"found": True, "card": card_view(card)}
        raise HTTPException(404, f"card 不存在: {card_id}")

    @app.get("/v1/knowledge-points")
    def knowledge_points(subject: str = "", grade: str = "", priority: str = ""):
        rows = []
        # 优先读正式 KP 索引；没有就按知识卡汇总
        idx = ROOT / "knowledge" / "k12" / "index.json"
        if idx.is_file():
            data = json.loads(idx.read_text(encoding="utf-8"))
            rows = data.get("points") or []
        else:
            rows = [card_view(c) for c in all_cards()]
        if subject:
            rows = [p for p in rows if p.get("subject") == subject]
        if grade:
            rows = [p for p in rows if p.get("grade") == grade]
        if priority:
            rows = [p for p in rows if p.get("priority") == priority]
        return {"total": len(rows), "points": rows}

    @app.get("/v1/resolve")
    def resolve(q: str = "", card_id: str = "", kp_id: str = "",
                version: int | None = Query(default=None)):
        """题干 / 知识点 → 知识卡 → 云端课件。"""
        key = (card_id or kp_id).strip()
        card: dict | None = None
        score = 0.0
        if key:
            for item in all_cards():
                if item.get("id") == key:
                    card = item
                    break
        elif q.strip():
            hits = match_cards(q, 3)
            if hits:
                card, score = hits[0]
        if card is None:
            return {"hit": False, "reason": "no_card", "query": q,
                    "needs_generation": True}
        lesson = store.lesson_for_card(str(card.get("id")))
        if lesson is None:
            return {
                "hit": False,
                "reason": "no_lesson",
                "query": q,
                "card": card_view(card),
                "score": round(score, 1),
                "needs_generation": True,
            }
        payload = _lesson_payload(lesson)
        payload.update({
            "hit": True,
            "query": q,
            "card": card_view(card),
            "score": round(score, 1),
            "needs_generation": False,
        })
        return payload

    @app.get("/v1/lessons/{lesson_id}")
    def get_lesson(lesson_id: str, version: int | None = Query(default=None)):
        lesson = store.find(lesson_id, version)
        return _lesson_payload(lesson)

    @app.get("/v1/lessons/{lesson_id}/manifest")
    def get_manifest(lesson_id: str, version: int | None = Query(default=None)):
        lesson = store.find(lesson_id, version)
        return json.loads(store.local(lesson["manifest"]).read_text(encoding="utf-8"))

    @app.get("/v1/lessons/{lesson_id}/player", response_class=HTMLResponse)
    def player(lesson_id: str, version: int | None = Query(default=None)):
        lesson = store.find(lesson_id, version)
        if (
            str(lesson.get("entry") or "") == "lesson.html"
            or str(lesson.get("format") or "") == "remotion-html-selfcontained"
        ):
            page = store.local(str(lesson.get("storage_prefix") or "") + "lesson.html")
            return HTMLResponse(page.read_text(encoding="utf-8"))
        keys = [lesson["storage_prefix"] + "scene.js"]
        if lesson.get("engine_version"):
            keys.append(f"engine/{lesson['engine_version']}/engine.js")
        urls = store.sign(keys)
        return HTMLResponse(shell_html(store, lesson, urls))

    @app.get("/v1/lessons/{lesson_id}/verify")
    def verify(lesson_id: str, version: int | None = Query(default=None)):
        """下载签名 URL 并校验 sha256，用于联调。"""
        lesson = store.find(lesson_id, version)
        import urllib.request
        result = []
        keys = [lesson["manifest"]] + [a["key"] for a in lesson.get("assets") or []]
        if lesson.get("engine_version"):
            keys.append(f"engine/{lesson['engine_version']}/engine.js")
        urls = store.sign(keys)
        expected = {lesson["manifest"]: sha256_file(store.local(lesson["manifest"]))}
        expected.update({
            a["key"]: a["sha256"] for a in lesson.get("assets") or []
        })
        if lesson.get("engine_version"):
            e = store.engine(lesson["engine_version"])
            if e:
                expected[f"engine/{lesson['engine_version']}/engine.js"] = e["sha256"]
        for key in keys:
            url = urls.get(key)
            if not url:
                result.append({"key": key, "ok": False, "error": "no signed url"})
                continue
            try:
                with urllib.request.urlopen(url, timeout=30) as resp:
                    body = resp.read()
                got = hashlib.sha256(body).hexdigest()
                result.append({
                    "key": key, "ok": got == expected.get(key),
                    "bytes": len(body), "sha256": got,
                })
            except Exception as exc:
                result.append({"key": key, "ok": False, "error": str(exc)})
        return {"lesson_id": lesson_id, "version": lesson["version"],
                "all_ok": all(r["ok"] for r in result), "objects": result}

    return app


def main() -> int:
    ap = argparse.ArgumentParser(description="CloudBase 课件签名/播放服务")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8788)
    ap.add_argument("--cloud-dir", default=os.environ.get("CLOUD_DIR", "out/cloud"))
    ap.add_argument("--bucket", default=os.environ.get("CLOUD_BUCKET", "linktutor-lessons"))
    ap.add_argument("--tcb-bin", default=os.environ.get("TCB_BIN", "tcb"))
    ap.add_argument("--sign-ttl", type=int, default=int(os.environ.get("SIGN_TTL", "600")))
    ap.add_argument("--gateway-url",
                    default=os.environ.get("CLOUDBASE_GATEWAY_URL", ""),
                    help="签名 URL 的网关；默认读 catalog.gateway_url")
    args = ap.parse_args()

    cloud_dir = Path(args.cloud_dir)
    if not cloud_dir.is_absolute():
        cloud_dir = ROOT / cloud_dir

    app = create_app(cloud_dir, args.bucket, args.tcb_bin, args.sign_ttl,
                     args.gateway_url)
    import uvicorn
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
