#!/usr/bin/env python3
"""逐节抽取教材知识图谱（kgraph v2）候选节点/边。

输入：``knowledge/textbook/structure.json`` + ``data/textbooks/<book_id>/sections/*.md``
输出：
  <out>/nodes_raw.jsonl   候选节点（带 book/section/pages 来源）
  <out>/edges_raw.jsonl   候选边（带 type/strength/confidence/evidence 原文短引）

约束（对齐论文/方案）：
- 节点类型限 concept/skill/experiment/exercise/figure/visual_element；
- 边类型限 14 类；端点必须是本节抽出的节点（按 local_id 或 name）；
- 每条边必须有 evidence（原文短引）与 confidence；无证据边丢弃并计数；
- 结果只进候选文件，不直接改写正式图谱；经 merge + 审核后才入图。

用法：
  # 无 API 时先 dry-run 看提示词/分节
  python scripts/extract_kg_v2.py --book pep_math_7a_2024 --dry-run --limit 1
  # 正式抽取（OpenAI 兼容接口；模型/密钥走环境变量）
  python scripts/extract_kg_v2.py --book pep_math_7a_2024 \
      --model gpt-5.2 --base-url "$OPENAI_BASE_URL" --api-key-env OPENAI_API_KEY
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PARSED_DIR = ROOT / "data" / "textbooks"
DEFAULT_STRUCTURE = ROOT / "knowledge" / "textbook" / "structure.json"
DEFAULT_OUT = ROOT / "knowledge" / "kgraph" / "candidates" / "extracted"
DEFAULT_CACHE = ROOT / "data" / "textbooks" / ".cache" / "kg_extract"

NODE_TYPES = {"concept", "skill", "experiment", "exercise", "figure", "visual_element"}
EDGE_TYPES = {
    "prerequisites_for", "is_a", "relates_to", "appears_in", "leads_to", "is_part_of",
    "verifies", "tests_concept", "tests_skill", "contains_visual_element",
    "refers_to", "illustrates", "requires_figure", "supports_edge",
}
PROMPT_VERSION = "kg_v2_extract.v1"

PROMPT = """你是 K12 教材知识图谱抽取专家。请只根据下面这一节教材文本，抽取真正重要、明确呈现的知识结构，并输出严格 JSON（不要 markdown 代码块、不要解释）。

允许的节点类型（node_type）：
- concept：概念（name, definition, importance: understand|master|important；可选 formula/aliases/examples）
- skill：可迁移的方法/技能（name, description）
- experiment：实验（name, instruments, is_student: true|false, process, phenomena, conclusion）
- exercise：教材例题/习题（name 或 stem, answer, difficulty 1-5）
- figure：图示（name, description, textual_evidence, role）
- visual_element：图内局部元素（name, description, text_on_img）

允许的边类型（type）：
prerequisites_for, is_a, relates_to, appears_in, leads_to, is_part_of,
verifies, tests_concept, tests_skill, contains_visual_element, refers_to,
illustrates, requires_figure, supports_edge

输出 JSON 结构：
{{
  "nodes": [
    {{"local_id": "n1", "node_type": "concept", "name": "正数", "definition": "...", "importance": "master"}},
    ...
  ],
  "edges": [
    {{"type": "prerequisites_for", "source": "n2", "target": "n1",
      "strength": "hard|soft", "confidence": 0.0-1.0,
      "evidence": [{{"quote": "必须来自本节原文的短句", "page": 3}}]}}
  ]
}}

规则：
1. 只抽“真正重要且明确呈现”的内容；技能要可概括，不要把某道题的细节当概念；
2. quality over quantity：没有把握的节点/边宁可不输出；
3. 每条边的 evidence.quote 必须是本节原文中可直接支持该关系的短句（≤60字）；
4. source/target 使用节点的 local_id；边必须有 confidence（0~1）；
   prerequisites_for 的方向：source=本节主题（后学的），target=它的先修（先学的）；
5. 实验类只用 verifies/supports_edge 关联概念；习题用 tests_concept/tests_skill 关联概念/技能；
6. 不要引入本节文本以外的常识或教材外内容。

教材元信息：{meta}

本节正文：
{text}
"""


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


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    tmp.replace(path)


def _strip_code_fence(text: str) -> str:
    raw = str(text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    return raw.strip()


def parse_llm_json(text: str) -> dict[str, Any]:
    raw = _strip_code_fence(text)
    try:
        data = json.loads(raw)
    except ValueError:
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("LLM output has no JSON object")
        data = json.loads(raw[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("LLM output JSON must be an object")
    return data


def build_prompt(section_text: str, meta: dict[str, Any]) -> str:
    meta_text = json.dumps(meta, ensure_ascii=False, sort_keys=True)
    return PROMPT.format(meta=meta_text, text=str(section_text or "").strip())


def normalize_extraction(
    data: dict[str, Any],
    *,
    section_meta: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """校验并规范化 LLM 输出 -> (nodes, edges, counters)。"""
    counters = {"nodes_in": 0, "nodes_kept": 0, "edges_in": 0, "edges_kept": 0, "edges_dropped": 0}
    raw_nodes = data.get("nodes") if isinstance(data, dict) else []
    raw_edges = data.get("edges") if isinstance(data, dict) else []
    if not isinstance(raw_nodes, list):
        raw_nodes = []
    if not isinstance(raw_edges, list):
        raw_edges = []

    book_id = str(section_meta.get("book_id") or "")
    section_id = str(section_meta.get("section_id") or "")
    pages = section_meta.get("pages") or []
    subject = str(section_meta.get("subject") or "")

    nodes: list[dict[str, Any]] = []
    local_to_node: dict[str, dict[str, Any]] = {}
    name_to_node: dict[str, dict[str, Any]] = {}
    for raw in raw_nodes:
        if not isinstance(raw, dict):
            continue
        counters["nodes_in"] += 1
        node_type = str(raw.get("node_type") or "").strip()
        name = str(raw.get("name") or raw.get("title") or "").strip()
        if node_type not in NODE_TYPES or not name:
            continue
        local_id = str(raw.get("local_id") or f"n{len(nodes) + 1}").strip()
        node: dict[str, Any] = {
            "local_id": local_id,
            "node_type": node_type,
            "name": name,
            "subject": subject,
            "source_refs": [{
                "book_id": book_id,
                "section_id": section_id,
                "pages": pages,
            }],
        }
        for key in (
            "definition", "importance", "formula", "aliases", "examples", "description",
            "instruments", "is_student", "process", "phenomena", "conclusion", "stem",
            "answer", "difficulty", "img_path", "textual_evidence", "role", "bbox",
            "bbox_conf", "text_on_img",
        ):
            if raw.get(key) not in (None, "", []):
                node[key] = raw[key]
        nodes.append(node)
        counters["nodes_kept"] += 1
        local_to_node[local_id] = node
        name_to_node[name] = node

    def resolve_ref(value: Any) -> dict[str, Any] | None:
        ref = str(value or "").strip()
        if not ref:
            return None
        return local_to_node.get(ref) or name_to_node.get(ref)

    edges: list[dict[str, Any]] = []
    for raw in raw_edges:
        if not isinstance(raw, dict):
            continue
        counters["edges_in"] += 1
        edge_type = str(raw.get("type") or "").strip()
        if edge_type not in EDGE_TYPES:
            counters["edges_dropped"] += 1
            continue
        source_node = resolve_ref(raw.get("source"))
        target_node = resolve_ref(raw.get("target"))
        if source_node is None or target_node is None or source_node is target_node:
            counters["edges_dropped"] += 1
            continue
        evidence_raw = raw.get("evidence")
        if isinstance(evidence_raw, dict):
            evidence_raw = [evidence_raw]
        if not isinstance(evidence_raw, list):
            evidence_raw = []
        evidence: list[dict[str, Any]] = []
        for item in evidence_raw:
            if not isinstance(item, dict):
                continue
            quote = str(item.get("quote") or item.get("text") or "").strip()
            if not quote:
                continue
            row = {
                "book_id": book_id,
                "section_id": section_id,
                "quote": quote[:120],
            }
            page = item.get("page") if item.get("page") is not None else (pages[0] if pages else None)
            if page is not None:
                row["page"] = page
            if item.get("bbox") is not None:
                row["bbox"] = item["bbox"]
            evidence.append(row)
        if not evidence:
            counters["edges_dropped"] += 1
            continue
        confidence = raw.get("confidence")
        try:
            confidence_val = max(0.0, min(1.0, float(confidence)))
        except (TypeError, ValueError):
            confidence_val = 0.5
        strength = str(raw.get("strength") or "soft").strip()
        if edge_type == "prerequisites_for" and strength not in {"hard", "soft"}:
            strength = "soft"
        edge = {
            "type": edge_type,
            "source_name": str(source_node["name"]),
            "target_name": str(target_node["name"]),
            "source_local_id": str(source_node["local_id"]),
            "target_local_id": str(target_node["local_id"]),
            "source_node_type": str(source_node["node_type"]),
            "target_node_type": str(target_node["node_type"]),
            "strength": strength,
            "confidence": round(confidence_val, 3),
            "evidence": evidence,
            "reason": str(raw.get("reason") or "")[:300],
            "subject": subject,
            "book_id": book_id,
            "section_id": section_id,
            "pages": pages,
        }
        edges.append(edge)
        counters["edges_kept"] += 1

    return nodes, edges, counters


class OpenAICompatClient:
    """Minimal OpenAI-compatible chat client (stdlib urllib, no extra deps)."""

    def __init__(self, *, base_url: str, api_key: str, model: str, timeout: float = 120.0):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    def chat(self, prompt: str) -> str:
        url = f"{self.base_url}/chat/completions"
        payload = {
            "model": self.model,
            "temperature": 0,
            "messages": [{"role": "user", "content": prompt}],
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        choices = body.get("choices") if isinstance(body, dict) else None
        if not choices:
            raise ValueError(f"no choices in response: {str(body)[:300]}")
        message = choices[0].get("message") or {}
        content = message.get("content")
        if isinstance(content, list):
            content = "".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
        return str(content or "")


def iter_sections(
    structure: dict[str, Any],
    *,
    parsed_dir: Path,
    only_book: str = "",
    only_section: str = "",
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for book in structure.get("books") or []:
        if not isinstance(book, dict):
            continue
        book_id = str(book.get("book_id") or "")
        if only_book and book_id != only_book and str(book.get("book_prefix") or "") != only_book:
            continue
        for chapter in book.get("chapters") or []:
            if not isinstance(chapter, dict):
                continue
            for section in chapter.get("sections") or []:
                if not isinstance(section, dict):
                    continue
                section_id = str(section.get("section_id") or "")
                if only_section and section_id != only_section:
                    continue
                md_rel = str(section.get("md_path") or "")
                md_path = parsed_dir / book_id / md_rel
                if not md_path.is_file():
                    continue
                rows.append({
                    "book_id": book_id,
                    "book_title": book.get("title") or "",
                    "subject": book.get("subject") or "",
                    "stage": book.get("stage") or "",
                    "grade": book.get("grade") or "",
                    "chapter_title": chapter.get("title") or "",
                    "section_id": section_id,
                    "section_title": section.get("title") or "",
                    "pages": section.get("pages") or [],
                    "md_path": str(md_path),
                })
    return rows


def extract_section(
    section: dict[str, Any],
    *,
    client: Any,
    cache_dir: Path | None = None,
    prompt_version: str = PROMPT_VERSION,
    model: str = "",
) -> dict[str, Any]:
    md_path = Path(str(section.get("md_path") or ""))
    text = md_path.read_text(encoding="utf-8", errors="replace")
    meta = {k: section.get(k) for k in ("book_id", "subject", "stage", "grade", "chapter_title", "section_id", "section_title", "pages")}
    prompt = build_prompt(text, meta)
    cache_key = hashlib.sha256(
        f"{prompt_version}|{model}|{json.dumps(meta, ensure_ascii=False, sort_keys=True)}|{text}".encode("utf-8")
    ).hexdigest()
    cache_path = (cache_dir / f"{cache_key}.json") if cache_dir else None
    if cache_path and cache_path.is_file():
        raw = read_json(cache_path, None)
        if isinstance(raw, dict):
            parsed = raw
        else:
            parsed = parse_llm_json(str(raw))
    else:
        raw_text = client.chat(prompt) if hasattr(client, "chat") else client(prompt)
        parsed = parse_llm_json(raw_text)
        if cache_path:
            write_json(cache_path, parsed)
    nodes, edges, counters = normalize_extraction(parsed, section_meta=meta)
    for node in nodes:
        node.update({
            "book_title": section.get("book_title") or "",
            "subject": section.get("subject") or node.get("subject") or "",
            "stage": section.get("stage") or "",
            "grade": section.get("grade") or "",
            "chapter_title": section.get("chapter_title") or "",
            "section_title": section.get("section_title") or "",
            "section_id": section.get("section_id") or "",
        })
    return {
        "section_id": section.get("section_id"),
        "book_id": section.get("book_id"),
        "title": section.get("section_title"),
        "nodes": nodes,
        "edges": edges,
        "counters": counters,
        "cache_key": cache_key,
    }


def run_extraction(
    sections: list[dict[str, Any]],
    *,
    client: Any,
    cache_dir: Path | None = None,
    prompt_version: str = PROMPT_VERSION,
    model: str = "",
    limit: int = 0,
) -> dict[str, Any]:
    all_nodes: list[dict[str, Any]] = []
    all_edges: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    for idx, section in enumerate(sections):
        if limit and idx >= limit:
            break
        try:
            result = extract_section(
                section, client=client, cache_dir=cache_dir,
                prompt_version=prompt_version, model=model,
            )
        except Exception as exc:  # noqa: BLE001
            results.append({
                "section_id": section.get("section_id"),
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            })
            continue
        all_nodes.extend(result["nodes"])
        all_edges.extend(result["edges"])
        results.append({
            "section_id": result["section_id"],
            "title": result["title"],
            "ok": True,
            "nodes": len(result["nodes"]),
            "edges": len(result["edges"]),
            "counters": result["counters"],
        })
    return {
        "sections": len(results),
        "ok": sum(1 for r in results if r.get("ok")),
        "nodes": all_nodes,
        "edges": all_edges,
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="逐节抽取教材知识图谱候选（kgraph v2）")
    parser.add_argument("--structure", type=Path, default=DEFAULT_STRUCTURE)
    parser.add_argument("--parsed-dir", type=Path, default=DEFAULT_PARSED_DIR)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--book", default="")
    parser.add_argument("--section", default="")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--model", default=os.environ.get("KG_EXTRACT_MODEL", ""))
    parser.add_argument("--base-url", default=os.environ.get("OPENAI_BASE_URL", ""))
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    structure = read_json(args.structure, {})
    if not isinstance(structure, dict) or not structure.get("books"):
        print(f"[extract] structure.json 为空或不存在：{args.structure}（先运行 build_textbook_structure.py）", file=sys.stderr)
        return 2
    parsed_dir = args.parsed_dir if args.parsed_dir.is_absolute() else (ROOT / args.parsed_dir)
    sections = iter_sections(
        structure, parsed_dir=parsed_dir, only_book=args.book, only_section=args.section
    )
    if not sections:
        print("[extract] 没有可抽取的 section（检查 book/section 路径与 Markdown 是否存在）", file=sys.stderr)
        return 2
    if args.dry_run:
        print(f"[extract] dry-run: sections={len(sections)}")
        first = sections[0]
        print(json.dumps({
            "section_id": first.get("section_id"),
            "title": first.get("section_title"),
            "md_path": first.get("md_path"),
            "prompt_chars": len(build_prompt(Path(first["md_path"]).read_text(encoding="utf-8", errors="replace"), first)),
        }, ensure_ascii=False, indent=2))
        return 0

    api_key = os.environ.get(args.api_key_env, "").strip()
    if not args.base_url or not api_key or not args.model:
        print(
            "[extract] 需要 --base-url / 环境变量 OPENAI_BASE_URL、--api-key-env 对应密钥、--model/KG_EXTRACT_MODEL",
            file=sys.stderr,
        )
        return 2
    client = OpenAICompatClient(
        base_url=args.base_url, api_key=api_key, model=args.model
    )
    out_dir = args.out if args.out.is_absolute() else (ROOT / args.out)
    cache_dir = args.cache_dir if args.cache_dir.is_absolute() else (ROOT / args.cache_dir)
    result = run_extraction(
        sections, client=client, cache_dir=cache_dir, model=args.model, limit=args.limit
    )
    write_jsonl(out_dir / "nodes_raw.jsonl", result["nodes"])
    write_jsonl(out_dir / "edges_raw.jsonl", result["edges"])
    summary = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "model": args.model,
        "prompt_version": PROMPT_VERSION,
        "sections": result["sections"],
        "ok": result["ok"],
        "nodes": len(result["nodes"]),
        "edges": len(result["edges"]),
        "results": result["results"],
    }
    write_json(out_dir / "summary.json", summary)
    print(
        f"[extract] sections={result['ok']}/{result['sections']} "
        f"nodes={len(result['nodes'])} edges={len(result['edges'])} -> {out_dir}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
