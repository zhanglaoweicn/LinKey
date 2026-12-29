#!/usr/bin/env python3
"""把 cn-math-taxonomy 参考数据对照到本仓知识点体系。

只做研究/教研参考，不修改正式图谱、知识卡、微课或运行时 taxonomy：
  1. 学科 / 学段 / 年级覆盖对照（本仓 5,199 知识点、689 卡片、503 微课）；
  2. 高置信名称对齐（上游 id → 本仓 id），保守规则，宁缺毋滥；
  3. 上游 hard/soft 先修边 → 本仓候选边（默认只写待审队列，不进入 edges.json）；
  4. 命中卡片的“上游掌握标准 / 诊断题 / 课标”整理成卡片验收参考。

数据源支持 release zip 或解压目录（含 topics.json / dependencies.json /
questions.json，可选 cn-curriculum-standards.json）：

  python scripts/taxonomy_reference.py \
      --source path/to/cn-math-taxonomy-data-v2026.12.11.zip \
      --apply-candidates

输出（默认 knowledge/review/taxonomy-reference/，不随安装包分发）：
  report.md / summary.json / crosswalk.json / candidate_edges.jsonl / card_rubric.jsonl
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import unicodedata
import zipfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "knowledge" / "review" / "taxonomy-reference"
DEFAULT_CANDIDATES_FILE = ROOT / "knowledge" / "kgraph" / "candidates" / "edges.jsonl"

SUBJECT_BY_PREFIX = {
    "cnm": "math",
    "cnc": "chinese",
    "cne": "english",
    "cns": "science",
    "cnp": "physics",
    "cnd": "morality",
    "cnh": "history",
    "cnb": "biology",
    "cng": "geography",
    "cnz": "politics",
    "cnk": "chemistry",
    "cna": "ai_literacy",
    "cnr": "coding",
}
SUBJECT_LABELS = {
    "math": "数学",
    "physics": "物理",
    "chemistry": "化学",
    "biology": "生物",
    "geography": "地理",
    "chinese": "语文",
    "english": "英语",
    "science": "科学",
    "morality": "道德与法治",
    "history": "历史",
    "politics": "思想政治",
    "ai_literacy": "人工智能素养",
    "coding": "编程",
}
LOCAL_SUBJECTS = ("math", "physics", "chemistry", "biology", "geography")
CN_DIGITS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
# 人工复核发现的“包含关系误判”对齐（子串/前缀修饰改变语义），固定排除。
CROSSWALK_REJECTS = {
    ("cnm_p005", "sxp-math-3c244cfd78a6"),   # 0的认识 ↔ 10的认识
    ("cnm_p246", "sxp-math-9ce2a86dfa0a"),   # 倒数的认识 ↔ 数的认识
    ("cnm_h027", "math-s019"),               # 函数的概念 ↔ 三角函数的概念
    ("cnm_h032", "sxp-math-a2385b79d994"),   # 函数的单调性 ↔ 幂函数的单调性
    ("cnm_h035", "sxp-math-635d8b1c2266"),   # 函数的奇偶性 ↔ 幂函数的奇偶性
    ("cnm_h078", "math-s012"),               # 三角函数的应用 ↔ 函数的应用（一）
    ("cnm_h078", "math-s017"),               # 三角函数的应用 ↔ 函数的应用（二）
    ("cnm_h174", "sxp-math-4ffcda499e59"),   # 点到直线的距离 ↔ 圆上点到直线的距离范围
}
NOISE_RE = re.compile(r"[^\w\u4e00-\u9fff]+")


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    tmp.replace(path)


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    tmp.replace(path)


def normalize(text: Any) -> str:
    raw = unicodedata.normalize("NFKC", str(text or "")).lower()
    return NOISE_RE.sub("", raw)


def core_title(text: Any) -> str:
    raw = unicodedata.normalize("NFKC", str(text or ""))
    raw = re.split(r"[：:]", raw, maxsplit=1)[0]
    raw = re.sub(r"[（(][^）)]*[）)]", "", raw)
    return normalize(raw)


def bigrams(text: Any) -> set[str]:
    s = normalize(text)
    if len(s) < 2:
        return {s} if s else set()
    return {s[i : i + 2] for i in range(len(s) - 1)}


def parse_grade(raw: Any, subject: str) -> tuple[int | None, int | None]:
    """本仓年级 → (可比年级 1–16, 学期 0上/1下/None全)。

    对应上游编码：小学/初中 1–9；高中必修 10-12、选择性必修 12–15
    （物理必修三册、数/化/生/地必修两册）。
    """
    text = unicodedata.normalize("NFKC", str(raw or "")).strip()
    m = re.match(r"^([一二三四五六七八九])年级\s*(上|下|全一册)?$", text)
    if m:
        term = {"上": 0, "下": 1}.get(m.group(2) or "")
        return CN_DIGITS[m.group(1)], term
    if "选择性必修" in text:
        m = re.search(r"[1-3一二三]", text)
        if not m:
            return None, None
        token = m.group()
        num = CN_DIGITS[token] if token in CN_DIGITS else int(token)
        base = 12 if subject == "physics" else 11
        return base + num, 0
    if "必修" in text:
        m = re.search(r"[1-3一二三]", text)
        if not m:
            return None, None
        token = m.group()
        num = CN_DIGITS[token] if token in CN_DIGITS else int(token)
        return 9 + num, 0
    return None, None


def upstream_subject(topic: dict[str, Any]) -> str:
    tid = str(topic.get("id") or "")
    m = re.match(r"([a-z]+)", tid)
    prefix = m.group(1) if m else ""
    return SUBJECT_BY_PREFIX.get(prefix) or str(topic.get("subject") or prefix or "unknown")


class Source:
    """读取 release zip 或解压目录，兼容 data/ 子目录。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.version = ""
        self.topics: list[dict[str, Any]] = []
        self.dependencies: list[dict[str, Any]] = []
        self.questions: list[dict[str, Any]] = []
        self.standards: dict[str, dict[str, Any]] = {}
        self._load()

    def _read_member(self, name: str) -> Any | None:
        if self.path.is_file() and self.path.suffix.lower() == ".zip":
            with zipfile.ZipFile(self.path) as zf:
                names = set(zf.namelist())
                candidates = [name, f"data/{name}"]
                for cand in candidates:
                    if cand in names:
                        return json.loads(zf.read(cand).decode("utf-8"))
                base = name.rsplit("/", 1)[-1]
                for member in names:
                    if member.endswith("/" + base) or member == base:
                        return json.loads(zf.read(member).decode("utf-8"))
            return None
        directory = self.path if self.path.is_dir() else self.path.parent
        for cand in (directory / name, directory / "data" / name):
            if cand.is_file():
                return read_json(cand)
        return None

    def _load(self) -> None:
        if not self.path.exists():
            raise FileNotFoundError(f"上游数据源不存在：{self.path}")
        self.topics = list(self._read_member("topics.json") or [])
        self.dependencies = list(self._read_member("dependencies.json") or [])
        self.questions = list(self._read_member("questions.json") or [])
        standards = self._read_member("cn-curriculum-standards.json") or {}
        self.standards = {
            str(item.get("id")): item
            for item in (standards.get("items") or [])
            if isinstance(item, dict) and item.get("id")
        }
        # 版本标识：优先读包内《数据说明.md》的“版本”，否则用文件名。
        version = ""
        if self.path.is_file() and self.path.suffix.lower() == ".zip":
            with zipfile.ZipFile(self.path) as zf:
                for member in zf.namelist():
                    if member.endswith("数据说明.md"):
                        text = zf.read(member).decode("utf-8", errors="ignore")
                        m = re.search(r"版本[^\n]*?v([0-9][0-9.]+)", text)
                        if m:
                            version = "v" + m.group(1)
                        break
        if not version:
            m = re.search(r"v[0-9][0-9.]+", self.path.name)
            version = m.group() if m else "unknown"
        self.version = version


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def match_topics(
    upstream_topics: list[dict[str, Any]],
    local_points: list[dict[str, Any]],
    *,
    min_confidence: float = 0.85,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """保守的高置信 1:1 对齐。

    规则：同一学科、年级不冲突；标题核心（冒号前）完全一致 / 包含比例 ≥ 0.6 /
    字符 bigram 高重合。宁缺毋滥：低置信和抢同一个本仓点的不入 crosswalk。
    """
    local_by_subject: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for point in local_points:
        local_by_subject[str(point.get("subject") or "")].append(point)
    card_ids = {
        str(point.get("id"))
        for point in local_points
        if point.get("card_path")
    }

    pairs: list[tuple[float, str, str, str]] = []
    for topic in upstream_topics:
        subject = upstream_subject(topic)
        if subject not in local_by_subject:
            continue
        uname = str(topic.get("name") or "")
        unorm = normalize(uname)
        ubig = bigrams(uname)
        ugrade = topic.get("grade")
        if isinstance(ugrade, str) and ugrade.isdigit():
            ugrade = int(ugrade)
        for point in local_by_subject[subject]:
            lgrade, _ = parse_grade(point.get("grade"), subject)
            if lgrade is not None and isinstance(ugrade, int) and lgrade != ugrade:
                continue
            head = core_title(point.get("title"))
            if not head:
                continue
            hbig = bigrams(head)
            score = 0.0
            method = ""
            if head == unorm:
                score, method = 0.99, "exact"
            elif (
                len(head) >= 3
                and len(unorm) >= 3
                and (head in unorm or unorm in head)
            ):
                ratio = min(len(head), len(unorm)) / max(len(head), len(unorm))
                if ratio >= 0.6:
                    score, method = 0.86 + 0.1 * ratio, "contains"
            if score == 0.0 and hbig and ubig:
                dice = 2 * len(hbig & ubig) / (len(hbig) + len(ubig))
                contain = len(hbig & ubig) / min(len(hbig), len(ubig))
                ratio = min(len(head), len(unorm)) / max(len(head), len(unorm))
                if dice >= 0.72 and contain >= 0.85 and ratio >= 0.6:
                    score, method = min(0.9, 0.5 + dice * 0.4), "bigram"
            if score <= 0.0:
                continue
            if (str(topic.get("id")), str(point.get("id"))) in CROSSWALK_REJECTS:
                continue
            if lgrade is None or not isinstance(ugrade, int):
                score = round(score - 0.05, 3)
            if score >= min_confidence:
                pairs.append((score, str(topic.get("id")), str(point.get("id")), method))

    # 高分优先；同分优先有卡的节点，再按 id 稳定排序。
    pairs.sort(key=lambda row: (-row[0], 0 if row[2] in card_ids else 1, row[1], row[2]))
    used_upstream: set[str] = set()
    used_local: set[str] = set()
    crosswalk: dict[str, dict[str, Any]] = {}
    for score, uid, lid, method in pairs:
        if uid in used_upstream or lid in used_local:
            continue
        used_upstream.add(uid)
        used_local.add(lid)
        crosswalk[uid] = {
            "upstream_id": uid,
            "local_id": lid,
            "score": round(score, 3),
            "method": method,
        }
    stats = {
        "pairs_total": len(pairs),
        "matched_upstream": len(crosswalk),
        "matched_local": len(used_local),
        "ambiguous_dropped": len(pairs) - len(crosswalk),
    }
    return crosswalk, stats


def build_candidate_edges(
    dependencies: list[dict[str, Any]],
    crosswalk: dict[str, dict[str, Any]],
    *,
    local_titles: dict[str, str],
    valid_nodes: set[str],
    existing_edges: set[tuple[str, str]],
    upstream_names: dict[str, str],
    upstream_version: str,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    rows: list[dict[str, Any]] = []
    skipped = Counter()
    seen: set[tuple[str, str]] = set()
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    for dep in dependencies:
        uid = str(dep.get("topicId") or "")
        pid = str(dep.get("prerequisiteId") or "")
        if uid not in crosswalk or pid not in crosswalk:
            continue
        source = crosswalk[uid]["local_id"]
        target = crosswalk[pid]["local_id"]
        if source == target:
            skipped["self"] += 1
            continue
        if source not in valid_nodes or target not in valid_nodes:
            skipped["missing_node"] += 1
            continue
        if (source, target) in existing_edges:
            skipped["existing"] += 1
            continue
        if (source, target) in seen:
            skipped["duplicate"] += 1
            continue
        seen.add((source, target))
        strength = str(dep.get("strength") or "soft")
        if strength not in {"hard", "soft"}:
            strength = "soft"
        confidence = round(min(crosswalk[uid]["score"], crosswalk[pid]["score"]), 3)
        reason = str(dep.get("reason") or "").strip()
        raw_id = f"prerequisites_for:{source}->{target}"
        rows.append(
            {
                "id": "cand_" + hashlib.sha1(raw_id.encode("utf-8")).hexdigest()[:12],
                "type": "prerequisites_for",
                "source": source,
                "target": target,
                "strength": strength,
                "confidence": confidence,
                "evidence": [
                    {
                        "upstream_dataset": "cn-math-taxonomy",
                        "upstream_version": upstream_version,
                        "upstream_topic_id": uid,
                        "upstream_topic_name": upstream_names.get(uid, ""),
                        "upstream_prerequisite_id": pid,
                        "upstream_prerequisite_name": upstream_names.get(pid, ""),
                        "upstream_strength": dep.get("strength"),
                        "upstream_reason": reason,
                    }
                ],
                "reason": (
                    f"上游参考：{reason}"
                    if reason
                    else f"上游参考先修边：{local_titles.get(source, source)} ← {local_titles.get(target, target)}"
                ),
                "status": "pending",
                "source_method": "taxonomy_reference",
                "created_at": now,
                "reviewed_at": "",
                "reviewer": "",
                "decision_reason": "",
            }
        )
    # 候选边也保持 DAG：按置信度优先，避免 approve 后产生环。
    adjacency: dict[str, list[str]] = defaultdict(list)
    for source, target in existing_edges:
        adjacency[source].append(target)

    def reaches(start: str, goal: str) -> bool:
        stack = [start]
        seen_nodes = {start}
        while stack:
            node = stack.pop()
            if node == goal:
                return True
            for nxt in adjacency.get(node, ()):
                if nxt not in seen_nodes:
                    seen_nodes.add(nxt)
                    stack.append(nxt)
        return False

    kept: list[dict[str, Any]] = []
    for row in sorted(rows, key=lambda r: (-float(r["confidence"]), r["id"])):
        if reaches(str(row["target"]), str(row["source"])):
            skipped["cycle"] += 1
            continue
        adjacency[str(row["source"])].append(str(row["target"]))
        kept.append(row)
    return kept, dict(skipped)


def append_candidates(path: Path, rows: list[dict[str, Any]]) -> int:
    existing_ids: set[str] = set()
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("id"):
                existing_ids.add(str(row["id"]))
    path.parent.mkdir(parents=True, exist_ok=True)
    added = 0
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            if row["id"] in existing_ids:
                continue
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
            existing_ids.add(row["id"])
            added += 1
    return added


def collect_card_rubric(
    crosswalk: dict[str, dict[str, Any]],
    *,
    topics_by_id: dict[str, dict[str, Any]],
    local_points_by_id: dict[str, dict[str, Any]],
    prereqs_by_topic: dict[str, list[dict[str, Any]]],
    standards: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for uid, match in sorted(crosswalk.items()):
        point = local_points_by_id.get(match["local_id"])
        if not point or not point.get("card_path"):
            continue
        card_file = ROOT / str(point["card_path"])
        if not card_file.is_file():
            continue
        card = read_json(card_file)
        topic = topics_by_id.get(uid) or {}
        std_rows = []
        for ref in topic.get("standards") or []:
            if not isinstance(ref, dict):
                continue
            sid = str(ref.get("id") or "")
            item = standards.get(sid) or {}
            std_rows.append(
                {
                    "id": sid,
                    "confidence": ref.get("confidence"),
                    "text": item.get("text") or "",
                }
            )
        rows.append(
            {
                "card_id": str(card.get("id") or point.get("id")),
                "card_title": str(card.get("title") or point.get("title") or ""),
                "subject": str(card.get("subject") or point.get("subject") or ""),
                "grade": str(card.get("grade") or point.get("grade") or ""),
                "upstream_id": uid,
                "upstream_name": str(topic.get("name") or ""),
                "match_score": match["score"],
                "match_method": match["method"],
                "upstream_description": str(topic.get("description") or ""),
                "upstream_mastery_criteria": list(topic.get("mastery_criteria") or []),
                "upstream_diagnostic_question": topic.get("diagnostic_question") or {},
                "upstream_standards": std_rows,
                "upstream_prerequisites": prereqs_by_topic.get(uid, []),
            }
        )
    return rows


STOP_BIGRAMS = {
    "的是", "了", "和", "在", "能", "会", "并", "与", "及", "中", "对", "为", "把", "用",
    "或", "等", "时", "后", "先", "再", "要", "不", "有", "可以", "通过", "理解", "掌握",
    "说出", "区分", "分析", "比较", "说明", "判断", "知道", "认识", "了解", "运用", "经历",
    "体会", "形成", "发展", "能够", "简单", "具体", "基本", "常见", "相关", "以及", "并能",
    "结合", "根据", "进行", "提出", "解决", "描述", "解释", "归纳", "总结", "举例", "列举",
    "识别", "写出", "读出", "计算", "推导", "证明", "应用", "感受", "养成", "树立", "增强",
    "关注", "参与", "尝试", "学会", "初步", "能说", "能区", "能根", "能结", "能依",
    "能通", "能分", "能使", "能判", "能列", "能画", "能比", "能辨", "能归", "能运", "能正",
}


def content_bigrams(text: Any) -> set[str]:
    return {b for b in bigrams(text) if b not in STOP_BIGRAMS}


def collect_relaxed_candidates(
    upstream_topics: list[dict[str, Any]],
    local_points: list[dict[str, Any]],
    crosswalk: dict[str, dict[str, Any]],
    *,
    min_score: float = 0.62,
) -> list[dict[str, Any]]:
    """第二档“待复核”对齐候选：标题相似但未达到高置信规则。只供人工复核，不生成候选边。"""
    matched_up = set(crosswalk)
    matched_local = {m["local_id"] for m in crosswalk.values()}
    up_by_subject: dict[str, list[tuple[dict[str, Any], set[str]]]] = defaultdict(list)
    for topic in upstream_topics:
        subject = upstream_subject(topic)
        up_by_subject[subject].append((topic, bigrams(str(topic.get("name") or ""))))
    local_by_subject: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for point in local_points:
        if str(point.get("id")) not in matched_local:
            local_by_subject[str(point.get("subject") or "")].append(point)

    rows: list[dict[str, Any]] = []
    for subject, points in local_by_subject.items():
        upstream_rows = up_by_subject.get(subject) or []
        if not upstream_rows:
            continue
        for point in points:
            lgrade, _ = parse_grade(point.get("grade"), subject)
            hbig = bigrams(core_title(point.get("title")))
            if not hbig:
                continue
            scored: list[tuple[float, float, float, dict[str, Any]]] = []
            for topic, ubig in upstream_rows:
                if str(topic.get("id")) in matched_up:
                    continue
                ugrade = topic.get("grade")
                if isinstance(ugrade, str) and ugrade.isdigit():
                    ugrade = int(ugrade)
                if lgrade is not None and isinstance(ugrade, int) and lgrade != ugrade:
                    continue
                if not ubig:
                    continue
                dice = 2 * len(hbig & ubig) / (len(hbig) + len(ubig))
                contain = len(hbig & ubig) / min(len(hbig), len(ubig))
                score = 0.7 * dice + 0.3 * contain
                if score >= min_score:
                    scored.append((score, dice, contain, topic))
            if not scored:
                continue
            scored.sort(key=lambda row: (-row[0], str(row[3].get("id"))))
            score, dice, contain, topic = scored[0]
            margin = score - (scored[1][0] if len(scored) > 1 else 0.0)
            rows.append(
                {
                    "local_id": str(point.get("id") or ""),
                    "local_title": str(point.get("title") or ""),
                    "local_grade": str(point.get("grade") or ""),
                    "subject": subject,
                    "has_card": bool(point.get("card_path")),
                    "upstream_id": str(topic.get("id") or ""),
                    "upstream_name": str(topic.get("name") or ""),
                    "upstream_grade": topic.get("grade"),
                    "score": round(score, 3),
                    "dice": round(dice, 3),
                    "contain": round(contain, 3),
                    "margin": round(margin, 3),
                    "status": "pending_review",
                    "source_method": "taxonomy_title_fuzzy",
                }
            )
    rows.sort(key=lambda row: (-row["score"], row["local_id"], row["upstream_id"]))
    return rows


def card_text(card: dict[str, Any]) -> str:
    parts: list[str] = [
        str(card.get("title") or ""),
        str(card.get("definition") or ""),
    ]
    parts.extend(str(x) for x in (card.get("key_points") or []))
    for step in card.get("teaching_steps") or []:
        if isinstance(step, dict):
            parts.append(str(step.get("step") or ""))
            parts.append(str(step.get("detail") or ""))
        else:
            parts.append(str(step))
    for mistake in card.get("common_mistakes") or []:
        if isinstance(mistake, dict):
            parts.extend(str(mistake.get(k) or "") for k in ("wrong", "why", "fix"))
        else:
            parts.append(str(mistake))
    parts.extend(str(x) for x in (card.get("hints_ladder") or []))
    for problem in card.get("example_problems") or []:
        if isinstance(problem, dict):
            parts.append(str(problem.get("question") or ""))
            parts.append(str(problem.get("answer") or ""))
            parts.extend(str(x) for x in (problem.get("steps") or []))
            parts.append(str(problem.get("check") or ""))
            parts.extend(str(x) for x in (problem.get("variants") or []))
        else:
            parts.append(str(problem))
    return " ".join(part for part in parts if part)


def audit_card_rubric(
    card_rubric: list[dict[str, Any]],
    cards_by_id: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in card_rubric:
        card = cards_by_id.get(str(item.get("card_id") or ""))
        if not card:
            continue
        text_bigrams = content_bigrams(card_text(card))
        criteria_rows: list[dict[str, Any]] = []
        for criterion in item.get("upstream_mastery_criteria") or []:
            qbig = content_bigrams(criterion)
            coverage = (len(qbig & text_bigrams) / len(qbig)) if qbig else 0.0
            criteria_rows.append(
                {
                    "criterion": str(criterion),
                    "coverage": round(coverage, 3),
                    "missing_terms": sorted(qbig - text_bigrams)[:8],
                }
            )
        coverages = [row["coverage"] for row in criteria_rows]
        rows.append(
            {
                "card_id": str(item.get("card_id") or ""),
                "card_title": str(item.get("card_title") or ""),
                "subject": str(item.get("subject") or ""),
                "grade": str(item.get("grade") or ""),
                "upstream_id": str(item.get("upstream_id") or ""),
                "upstream_name": str(item.get("upstream_name") or ""),
                "match_score": item.get("match_score"),
                "criteria": criteria_rows,
                "min_coverage": min(coverages) if coverages else 0.0,
                "avg_coverage": round(sum(coverages) / len(coverages), 3) if coverages else 0.0,
            }
        )
    rows.sort(key=lambda row: (row["min_coverage"], row["avg_coverage"], row["card_id"]))
    return rows


def collect_question_seeds(
    questions: list[dict[str, Any]],
    crosswalk: dict[str, dict[str, Any]],
    *,
    topics_by_id: dict[str, dict[str, Any]],
    local_points_by_id: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """命中知识点的上游题参考（含题干/答案/解析/verify）；全部标记未审核，不进入运行题库。"""
    rows: list[dict[str, Any]] = []
    for q in questions:
        uid = str(q.get("topicId") or "")
        match = crosswalk.get(uid)
        if not match:
            continue
        point = local_points_by_id.get(match["local_id"]) or {}
        topic = topics_by_id.get(uid) or {}
        flags: list[str] = []
        if not str(q.get("verify") or "").strip():
            flags.append("missing_verify")
        explanation = str(q.get("explanation") or "")
        if len(explanation) < 15:
            flags.append("short_explanation")
        if q.get("type") == "choice" and not (q.get("choices") or []):
            flags.append("missing_choices")
        if q.get("type") == "self":
            flags.append("self_rated")
        rows.append(
            {
                "question_id": str(q.get("id") or ""),
                "upstream_topic_id": uid,
                "upstream_topic_name": str(topic.get("name") or ""),
                "local_point_id": match["local_id"],
                "local_title": str(point.get("title") or ""),
                "subject": str(point.get("subject") or ""),
                "grade": str(point.get("grade") or ""),
                "has_card": bool(point.get("card_path")),
                "match_score": match["score"],
                "difficulty": str(q.get("difficulty") or ""),
                "type": str(q.get("type") or ""),
                "prompt": str(q.get("prompt") or ""),
                "choices": q.get("choices") or [],
                "answer": str(q.get("answer") or ""),
                "explanation": explanation,
                "verify": str(q.get("verify") or ""),
                "figure": q.get("figure") or "",
                "quality_flags": flags,
                "status": "reference_only",
                "review_status": "unreviewed_ai",
                "source_method": "taxonomy_reference",
            }
        )
    rows.sort(key=lambda row: (row["subject"], row["local_point_id"], row["question_id"]))
    return rows


def make_report(
    *,
    source: Source,
    source_digest: str,
    local_points: list[dict[str, Any]],
    local_cards: list[dict[str, Any]],
    lesson_ids: set[str],
    crosswalk: dict[str, dict[str, Any]],
    crosswalk_stats: dict[str, Any],
    candidates: list[dict[str, Any]],
    candidate_skipped: dict[str, int],
    card_rubric: list[dict[str, Any]],
    card_audit: list[dict[str, Any]],
    relaxed: list[dict[str, Any]],
    question_seeds: list[dict[str, Any]],
    applied: int,
    queue_present: int,
) -> tuple[str, dict[str, Any], list[str]]:
    topics_by_id = {str(t.get("id")): t for t in source.topics}
    topic_subject = {str(t.get("id")): upstream_subject(t) for t in source.topics}
    q_count_by_subject = Counter(topic_subject.get(str(q.get("topicId")), "unknown") for q in source.questions)
    deps_by_subject = Counter(topic_subject.get(str(d.get("topicId")), "unknown") for d in source.dependencies)
    up_points_by_subject = Counter(topic_subject.values())
    local_by_subject: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for point in local_points:
        local_by_subject[str(point.get("subject") or "")].append(point)
    card_by_id = {str(c.get("id")): c for c in local_cards if c.get("id")}
    local_by_id = {str(p.get("id")): p for p in local_points if p.get("id")}

    matched_local = {m["local_id"] for m in crosswalk.values() if m["local_id"]}
    matched_by_subject = Counter(
        str(local_by_id[lid].get("subject") or "")
        for lid in matched_local
        if lid in local_by_id
    )
    cand_by_subject = Counter(
        str(local_by_id.get(str(row["source"]), {}).get("subject") or "") for row in candidates
    )
    cand_hard = Counter(
        str(local_by_id.get(str(row["source"]), {}).get("subject") or "")
        for row in candidates
        if row.get("strength") == "hard"
    )

    lines: list[str] = []
    lines.append("# cn-math-taxonomy 参考对照报告（自动生成）")
    lines.append("")
    lines.append(f"> 生成脚本：`scripts/taxonomy_reference.py`；上游版本：`{source.version}`；")
    lines.append(f"> 数据源：`{source.path.name}`；sha256：`{source_digest}`；生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}。")
    lines.append("> 本目录是研究/教研参考，不随安装包分发；不会修改正式 `knowledge/kgraph/edges.json`、知识卡或微课。")
    lines.append("")
    lines.append("## 1. 总览")
    lines.append("")
    lines.append("| 项 | 数量 |")
    lines.append("|---|---:|")
    lines.append(f"| 上游知识点 | {len(source.topics)} |")
    lines.append(f"| 上游先修边 | {len(source.dependencies)} |")
    lines.append(f"| 上游题 | {len(source.questions)} |")
    lines.append(f"| 上游课程标准条目 | {len(source.standards)} |")
    lines.append(f"| 本仓知识点 | {len(local_points)} |")
    lines.append(f"| 本仓知识卡 | {len(local_cards)} |")
    lines.append(f"| 本仓内置微课（manifest） | {len(lesson_ids)} |")
    lines.append(f"| 高置信对齐（上游→本仓） | {len(crosswalk)}（{crosswalk_stats['matched_local']} 个本仓点） |")
    lines.append(f"| 候选先修边（待审） | {len(candidates)} |")
    lines.append(f"| 卡片验收参考条目 | {len(card_rubric)} |")
    lines.append(f"| 卡片验收预筛（字面覆盖率） | {len(card_audit)} |")
    lines.append(f"| 待复核对齐候选（第二档） | {len(relaxed)} |")
    lines.append(f"| 题集参考（命中点，未审核） | {len(question_seeds)} |")
    lines.append("")
    lines.append("高置信规则：同学科、年级不冲突；标题核心完全一致 / 包含比例 ≥ 0.6 / 字符 bigram 高重合；")
    lines.append("采用 1:1 贪心去重（同分优先有知识卡的点）。这是刻意保守的下界，**未对齐 ≠ 本仓没有该知识点**。")
    lines.append("")
    lines.append("## 2. 本仓已有学科覆盖")
    lines.append("")
    lines.append("| 学科 | 上游点 | 上游边 | 上游题 | 本仓点 | 高置信对齐 | 对齐率(本仓) | 对齐点有卡 | 对齐点有微课 | 候选边(硬/软) |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for subject in LOCAL_SUBJECTS:
        total_local = len(local_by_subject.get(subject, []))
        matched = matched_by_subject.get(subject, 0)
        rate = f"{matched / total_local * 100:.1f}%" if total_local else "0.0%"
        with_card = sum(
            1 for lid in matched_local
            if str(local_by_id.get(lid, {}).get("subject") or "") == subject
            and str(local_by_id.get(lid, {}).get("id") or "") in card_by_id
        )
        with_lesson = sum(
            1 for lid in matched_local
            if str(local_by_id.get(lid, {}).get("subject") or "") == subject
            and str(local_by_id.get(lid, {}).get("id") or "") in lesson_ids
        )
        n_cand = cand_by_subject.get(subject, 0)
        hard = cand_hard.get(subject, 0)
        lines.append(
            f"| {SUBJECT_LABELS.get(subject, subject)} | {up_points_by_subject.get(subject, 0)} | "
            f"{deps_by_subject.get(subject, 0)} | {q_count_by_subject.get(subject, 0)} | {total_local} | "
            f"{matched} | {rate} | {with_card} | {with_lesson} | {n_cand}（{hard}/{n_cand - hard}） |"
        )
    lines.append("")
    lines.append("## 3. 本仓尚未建点的上游学科（覆盖地图参考）")
    lines.append("")
    lines.append("| 学科 | 上游点 | 上游先修边 | 上游题 |")
    lines.append("|---|---:|---:|---:|")
    local_subjects = set(local_by_subject)
    for subject in sorted(up_points_by_subject):
        if subject in local_subjects:
            continue
        lines.append(
            f"| {SUBJECT_LABELS.get(subject, subject)} | {up_points_by_subject.get(subject, 0)} | "
            f"{deps_by_subject.get(subject, 0)} | {q_count_by_subject.get(subject, 0)} |"
        )
    lines.append("")
    lines.append("## 4. 学段/年级覆盖")
    lines.append("")
    lines.append("| 学科 | 学段 | 上游点 | 本仓点 | 高置信对齐 |")
    lines.append("|---|---|---:|---:|---:|")
    up_stage: dict[tuple[str, str], int] = Counter()
    for topic in source.topics:
        subject = upstream_subject(topic)
        if subject not in LOCAL_SUBJECTS:
            continue
        grade = topic.get("grade")
        if not isinstance(grade, int):
            stage = "其他"
        elif grade <= 6:
            stage = "小学"
        elif grade <= 9:
            stage = "初中"
        else:
            stage = "高中"
        up_stage[(subject, stage)] += 1
    local_stage: dict[tuple[str, str], int] = Counter()
    local_stage_by_id: dict[str, str] = {}
    for point in local_points:
        subject = str(point.get("subject") or "")
        if subject not in LOCAL_SUBJECTS:
            continue
        stage = str(point.get("stage") or "")
        stage_cn = {"primary": "小学", "junior": "初中", "senior": "高中"}.get(stage, stage or "其他")
        local_stage[(subject, stage_cn)] += 1
        local_stage_by_id[str(point.get("id"))] = stage_cn
    matched_stage: dict[tuple[str, str], int] = Counter()
    for lid in matched_local:
        point = local_by_id.get(lid)
        if point:
            matched_stage[(str(point.get("subject") or ""), local_stage_by_id.get(lid, "其他"))] += 1
    for subject in LOCAL_SUBJECTS:
        for stage in ("小学", "初中", "高中"):
            if up_stage.get((subject, stage), 0) or local_stage.get((subject, stage), 0):
                lines.append(
                    f"| {SUBJECT_LABELS.get(subject, subject)} | {stage} | {up_stage.get((subject, stage), 0)} | "
                    f"{local_stage.get((subject, stage), 0)} | {matched_stage.get((subject, stage), 0)} |"
                )
    lines.append("")
    lines.append("## 5. 候选先修边（待人工审核）")
    lines.append("")
    lines.append(f"- 生成条数：{len(candidates)}（硬先修 {sum(1 for r in candidates if r['strength'] == 'hard')}，软先修 {sum(1 for r in candidates if r['strength'] == 'soft')}）")
    lines.append(f"- 跳过：{json.dumps(candidate_skipped, ensure_ascii=False) if candidate_skipped else '无'}")
    lines.append(
        f"- 候选审核队列：`knowledge/kgraph/candidates/edges.jsonl`（本次新增 {applied} 条，"
        f"队列中已存在 {queue_present}/{len(candidates)} 条）"
        if queue_present
        else "- 候选审核队列：未写入（仅生成本目录 jsonl）"
    )
    lines.append("- 说明：全部 `status=pending`、`source_method=taxonomy_reference`，必须人工/教研审核后才会进入 `overrides.json` → `edges.json`；脚本已做 DAG 过滤与既有边去重。")
    lines.append("")
    if candidates:
        lines.append("| 候选边（后续 ← 先修） | 强度 | 置信度 | 上游依据 |")
        lines.append("|---|---|---:|---|")
        for row in candidates[:12]:
            src = str(row["source"])
            tgt = str(row["target"])
            ev = (row.get("evidence") or [{}])[0]
            lines.append(
                f"| `{local_by_id.get(src, {}).get('title', src)}` ← `{local_by_id.get(tgt, {}).get('title', tgt)}` | "
                f"{row['strength']} | {row['confidence']} | {ev.get('upstream_topic_name', '')} ← {ev.get('upstream_prerequisite_name', '')} |"
            )
        if len(candidates) > 12:
            lines.append(f"| ……其余 {len(candidates) - 12} 条见 `candidate_edges.jsonl` / 候选审核队列 | | | |")
        lines.append("")
    lines.append("## 6. 卡片验收参考")
    lines.append("")
    lines.append("把上游 `description / mastery_criteria / diagnostic_question / standards` 按命中卡片输出到 `card_rubric.jsonl`，")
    lines.append("供后续人工或 LLM 审计卡片是否覆盖掌握标准；不会改写卡片正文，也不会进入运行时注入。")
    by_subject_cards = Counter(str(r.get("subject") or "") for r in card_rubric)
    lines.append("")
    lines.append("| 学科 | 命中卡片数 |")
    lines.append("|---|---:|")
    for subject in LOCAL_SUBJECTS:
        if by_subject_cards.get(subject, 0):
            lines.append(f"| {SUBJECT_LABELS.get(subject, subject)} | {by_subject_cards[subject]} |")
    lines.append("")
    lines.append("## 7. 卡片验收预筛（字面覆盖率，仅作 triage）")
    lines.append("")
    lines.append("按命中卡片逐条比较上游 `mastery_criteria` 与卡片全文的字符 bigram 覆盖率（去常见停用 bigram）；")
    lines.append("**覆盖低 ≠ 卡片没讲**（同义改写会漏匹配），只用于排优先级，仍需人工/LLM 复核。")
    lines.append("")
    if card_audit:
        by_subj_audit: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in card_audit:
            by_subj_audit[str(row.get("subject") or "")].append(row)
        lines.append("| 学科 | 命中卡片 | 平均字面覆盖率 | min<0.25 卡片 |")
        lines.append("|---|---:|---:|---:|")
        for subject in LOCAL_SUBJECTS:
            rows_s = by_subj_audit.get(subject) or []
            if not rows_s:
                continue
            avg = sum(float(r["avg_coverage"]) for r in rows_s) / len(rows_s)
            low = sum(1 for r in rows_s if float(r["min_coverage"]) < 0.25)
            lines.append(f"| {SUBJECT_LABELS.get(subject, subject)} | {len(rows_s)} | {avg:.2f} | {low} |")
        lines.append("")
        lines.append("| 低覆盖卡片（优先复核） | 学科 | 上游知识点 | 最低/平均覆盖率 | 未覆盖标准示例 |")
        lines.append("|---|---|---|---:|---|")
        for row in card_audit[:15]:
            crit = next((c for c in row["criteria"] if c["coverage"] == row["min_coverage"]), row["criteria"][0] if row["criteria"] else {})
            lines.append(
                f"| `{row['card_id']}` {row['card_title']} | {SUBJECT_LABELS.get(row['subject'], row['subject'])} | "
                f"{row['upstream_name']} | {row['min_coverage']:.2f}/{row['avg_coverage']:.2f} | {str(crit.get('criterion',''))[:40]} |"
            )
        lines.append("")
    lines.append("## 8. 待复核对齐候选（第二档）")
    lines.append("")
    lines.append(f"- 共 {len(relaxed)} 条（其中命中知识卡 {sum(1 for r in relaxed if r.get('has_card'))} 条），写入 `crosswalk_candidates.jsonl`；")
    lines.append("- 规则：已排除高置信对齐端点；同学科、年级不冲突；标题字符 bigram 相似度 ≥ 0.62；**只作人工复核线索，不生成候选边**。")
    if relaxed:
        lines.append("")
        lines.append("| 本仓点 | 上游点 | 分数 | 是否卡片 |")
        lines.append("|---|---|---:|---|")
        for row in relaxed[:10]:
            lines.append(
                f"| `{row['local_id']}` {row['local_title']} | {row['upstream_name']} (`{row['upstream_id']}`) | "
                f"{row['score']} | {'是' if row['has_card'] else '否'} |"
            )
    lines.append("")
    lines.append("## 9. 题集参考（仅研究，未审核）")
    lines.append("")
    lines.append("把命中本仓知识点的上游题导出到 `question_seeds.jsonl`：含题干、选项、答案、解析、`verify`、配图；")
    lines.append("全部标记 `status=reference_only`、`review_status=unreviewed_ai`。上游题 AI 生成、无教师审核，")
    lines.append("**不直接并入题库**；建议先抽样复核，再选择性作为诊断题/变式种子。")
    lines.append("")
    if question_seeds:
        by_subject_q = Counter(str(r.get("subject") or "") for r in question_seeds)
        by_type_q = Counter(str(r.get("type") or "") for r in question_seeds)
        by_diff_q = Counter(str(r.get("difficulty") or "") for r in question_seeds)
        verified = sum(1 for r in question_seeds if str(r.get("verify") or "").strip())
        flagged = sum(1 for r in question_seeds if r.get("quality_flags"))
        lines.append("| 学科 | 题数 |")
        lines.append("|---|---:|")
        for subject in LOCAL_SUBJECTS:
            if by_subject_q.get(subject):
                lines.append(f"| {SUBJECT_LABELS.get(subject, subject)} | {by_subject_q[subject]} |")
        lines.append("")
        lines.append(
            f"- 题型：{dict(by_type_q)}；难度：{dict(by_diff_q)}；"
            f"有 `verify`：{verified}/{len(question_seeds)}；带质量标记：{flagged}。"
        )
        lines.append("")
    lines.append("## 10. 建议下一步")
    lines.append("")
    lines.append("1. 先审候选边：从 `candidate_edges.jsonl` 或云端「图谱审核」按学科抽样，硬先修优先；批准后写入 `overrides.json` 并重建 `kgraph`。")
    lines.append("2. 用 `card_audit.jsonl` / `card_rubric.jsonl` 复核低覆盖卡片，再补卡片要点或改写。")
    lines.append("3. 复核 `crosswalk_candidates.jsonl` 的第二档对齐；确认后再进正式 crosswalk / 候选边。")
    lines.append("4. 题目只做覆盖与出题参考：上游题 AI 生成未审核，不直接并入题库。")
    lines.append("")

    summary = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "upstream": {
            "version": source.version,
            "source": source.path.name,
            "sha256": source_digest,
            "topics": len(source.topics),
            "dependencies": len(source.dependencies),
            "questions": len(source.questions),
            "standards": len(source.standards),
        },
        "local": {
            "points": len(local_points),
            "cards": len(local_cards),
            "lessons": len(lesson_ids),
        },
        "crosswalk": {
            "matches": len(crosswalk),
            "matched_local": crosswalk_stats["matched_local"],
            "by_subject": dict(matched_by_subject),
            "stats": crosswalk_stats,
        },
        "candidates": {
            "count": len(candidates),
            "hard": sum(1 for r in candidates if r["strength"] == "hard"),
            "soft": sum(1 for r in candidates if r["strength"] == "soft"),
            "by_subject": dict(cand_by_subject),
            "skipped": candidate_skipped,
            "applied": applied,
            "queue_present": queue_present,
        },
        "card_rubric": {
            "count": len(card_rubric),
            "by_subject": dict(by_subject_cards),
        },
        "card_audit": {
            "count": len(card_audit),
            "low_coverage_cards": sum(1 for r in card_audit if float(r.get("min_coverage", 0)) < 0.25),
        },
        "relaxed_crosswalk": {
            "count": len(relaxed),
            "with_card": sum(1 for r in relaxed if r.get("has_card")),
        },
        "question_seeds": {
            "count": len(question_seeds),
            "with_verify": sum(1 for r in question_seeds if str(r.get("verify") or "").strip()),
            "flagged": sum(1 for r in question_seeds if r.get("quality_flags")),
            "by_subject": dict(Counter(str(r.get("subject") or "") for r in question_seeds)),
            "by_type": dict(Counter(str(r.get("type") or "") for r in question_seeds)),
            "by_difficulty": dict(Counter(str(r.get("difficulty") or "") for r in question_seeds)),
        },
        "upstream_subjects": dict(up_points_by_subject),
        "upstream_deps_by_subject": dict(deps_by_subject),
        "upstream_questions_by_subject": dict(q_count_by_subject),
    }
    return "\n".join(lines) + "\n", summary, lines


def main() -> int:
    parser = argparse.ArgumentParser(description="cn-math-taxonomy 参考对照分析")
    parser.add_argument(
        "--source",
        default=os.environ.get("CN_MATH_TAXONOMY_SOURCE", ""),
        help="上游 release zip 或解压目录；也可设 CN_MATH_TAXONOMY_SOURCE",
    )
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="报告输出目录")
    parser.add_argument("--min-confidence", type=float, default=0.85, help="对齐最低置信度（默认 0.85）")
    parser.add_argument(
        "--apply-candidates",
        action="store_true",
        help="把候选边追加到 knowledge/kgraph/candidates/edges.jsonl（默认只写报告目录）",
    )
    args = parser.parse_args()
    if not args.source:
        print("需要 --source <release.zip 或解压目录>，或设置 CN_MATH_TAXONOMY_SOURCE", file=sys.stderr)
        return 2
    source_path = Path(args.source)
    out_dir = Path(args.out)

    source = Source(source_path)
    if not source.topics:
        print(f"上游 topics.json 为空：{source_path}", file=sys.stderr)
        return 2

    index = read_json(ROOT / "knowledge" / "k12" / "index.json")
    local_points = list(index.get("points") or [])
    cards = []
    for path in sorted((ROOT / "knowledge" / "cards").rglob("*.json")):
        if path.name == "index.json":
            continue
        try:
            card = read_json(path)
        except (OSError, ValueError):
            continue
        if isinstance(card, dict) and card.get("id"):
            cards.append(card)
    manifest = read_json(ROOT / "knowledge" / "lessons" / "manifest.json")
    lesson_ids = set((manifest.get("lessons") or {}).keys())

    crosswalk, cw_stats = match_topics(source.topics, local_points, min_confidence=args.min_confidence)

    topics_by_id = {str(t.get("id")): t for t in source.topics}
    upstream_names = {uid: str(t.get("name") or "") for uid, t in topics_by_id.items()}
    local_by_id = {str(p.get("id")): p for p in local_points}
    local_titles = {pid: str(p.get("title") or "") for pid, p in local_by_id.items()}
    prereqs_by_topic: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for dep in source.dependencies:
        uid = str(dep.get("topicId") or "")
        pid = str(dep.get("prerequisiteId") or "")
        prereqs_by_topic[uid].append(
            {
                "id": pid,
                "name": upstream_names.get(pid, ""),
                "strength": dep.get("strength"),
                "reason": dep.get("reason", ""),
            }
        )

    existing_edges: set[tuple[str, str]] = set()
    edges_path = ROOT / "knowledge" / "kgraph" / "edges.json"
    if edges_path.is_file():
        for edge in read_json(edges_path):
            if str(edge.get("type") or "prerequisites_for") == "prerequisites_for":
                existing_edges.add((str(edge.get("source") or ""), str(edge.get("target") or "")))
    nodes_path = ROOT / "knowledge" / "kgraph" / "nodes.json"
    valid_nodes = {str(n.get("id")) for n in read_json(nodes_path)} if nodes_path.is_file() else set(local_by_id)

    candidates, candidate_skipped = build_candidate_edges(
        source.dependencies,
        crosswalk,
        local_titles=local_titles,
        valid_nodes=valid_nodes,
        existing_edges=existing_edges,
        upstream_names=upstream_names,
        upstream_version=source.version,
    )
    card_rubric = collect_card_rubric(
        crosswalk,
        topics_by_id=topics_by_id,
        local_points_by_id=local_by_id,
        prereqs_by_topic=prereqs_by_topic,
        standards=source.standards,
    )
    cards_by_id = {str(card.get("id")): card for card in cards if card.get("id")}
    card_audit = audit_card_rubric(card_rubric, cards_by_id)
    relaxed = collect_relaxed_candidates(source.topics, local_points, crosswalk)
    question_seeds = collect_question_seeds(
        source.questions,
        crosswalk,
        topics_by_id=topics_by_id,
        local_points_by_id=local_by_id,
    )

    source_digest = sha256_file(source_path) if source_path.is_file() else ""
    applied = 0
    if args.apply_candidates:
        applied = append_candidates(DEFAULT_CANDIDATES_FILE, candidates)
    queue_ids: set[str] = set()
    if DEFAULT_CANDIDATES_FILE.is_file():
        for line in DEFAULT_CANDIDATES_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("id"):
                queue_ids.add(str(row["id"]))
    queue_present = sum(1 for row in candidates if row["id"] in queue_ids)
    report, summary, _ = make_report(
        source=source,
        source_digest=source_digest,
        local_points=local_points,
        local_cards=cards,
        lesson_ids=lesson_ids,
        crosswalk=crosswalk,
        crosswalk_stats=cw_stats,
        candidates=candidates,
        candidate_skipped=candidate_skipped,
        card_rubric=card_rubric,
        card_audit=card_audit,
        relaxed=relaxed,
        question_seeds=question_seeds,
        applied=applied,
        queue_present=queue_present,
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.md").write_text(report, encoding="utf-8", newline="\n")
    write_json(out_dir / "summary.json", summary)
    write_json(
        out_dir / "crosswalk.json",
        {
            "upstream_version": source.version,
            "min_confidence": args.min_confidence,
            "stats": cw_stats,
            "matches": [
                {
                    **match,
                    "upstream_name": upstream_names.get(uid, ""),
                    "local_title": local_titles.get(match["local_id"], ""),
                }
                for uid, match in sorted(crosswalk.items())
            ],
        },
    )
    write_jsonl(out_dir / "candidate_edges.jsonl", candidates)
    write_jsonl(out_dir / "card_rubric.jsonl", card_rubric)
    write_jsonl(out_dir / "card_audit.jsonl", card_audit)
    write_jsonl(out_dir / "crosswalk_candidates.jsonl", relaxed)
    write_jsonl(out_dir / "question_seeds.jsonl", question_seeds)

    print(f"[taxonomy] upstream={source.version} topics={len(source.topics)} deps={len(source.dependencies)} qs={len(source.questions)}")
    print(f"[taxonomy] crosswalk={len(crosswalk)} local_matched={cw_stats['matched_local']} card_rubric={len(card_rubric)}")
    print(f"[taxonomy] card_audit={len(card_audit)} relaxed_candidates={len(relaxed)} question_seeds={len(question_seeds)}")
    print(f"[taxonomy] candidates={len(candidates)} skipped={candidate_skipped} applied={applied}")
    print(f"[taxonomy] wrote {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
