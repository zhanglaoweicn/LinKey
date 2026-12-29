#!/usr/bin/env python3
"""组装 CloudBase 云端微课工厂的部署上下文（Docker source deploy 用）。

输出到 out/cloud-factory/（git 忽略）：
  Dockerfile
  requirements.txt
  app/
    scripts/                  云端工人与生成/打包/上传脚本
    vendor/DeepTutor/          DeepTutor 源码（含 video_lesson 与 prompt/remotion kit）
    knowledge/cards/           689 张知识卡
    knowledge/k12/             K12 索引
    knowledge/kgraph/          先修图（prompt 先修摘要用）
    knowledge/interactive_figures/  Teachable Figures 交互图解（试点，可选）
    knowledge/lessons/player/engine.js
    settings/agents.yaml       默认 agent 预算配置
    seed/state.json            基线已完成课件台账（从本地 manifest 导出）
    seed/catalog.json          基线云端目录（从 out/cloud/catalog.json 导出）

用法：
  python scripts/build_cloud_factory_bundle.py
  python scripts/build_cloud_factory_bundle.py --out out/cloud-factory
"""

from __future__ import annotations

import argparse
import json
import shutil
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENDOR = ROOT / "vendor" / "DeepTutor"
KNOWLEDGE = ROOT / "knowledge"
DATA_HOME = ROOT / "data-home"

SCRIPT_FILES = (
    "cloud_factory_worker.py",
    "cloud_job_queue.py",
    "cloudbase_storage.py",
    "cloud_textbook_pipeline.py",
    "prepare_textbooks.py",
    "pdf_fast_parser.py",
    "build_textbook_structure.py",
    "extract_kg_v2.py",
    "merge_kg_v2.py",
    "kg_candidate_review.py",
    "prereq_lookup.py",
    "kg_review_ops.py",
    "kg_snapshot_store.py",
    "knowledge_snapshot_v2.py",
    "backfill_card_evidence.py",
    "textbook_evidence.py",
    "build_curriculum_bench.py",
    "eval_curriculum_bench.py",
    "problem_lesson_bank.py",
    "solution_bank_index.py",
    "review_knowledge_cards.py",
    "build_knowledge_cards.py",
    "build_builtin_lessons.py",
    "build_builtin_player.py",
    "package_lesson_bundle.py",
    "build_cloud_staging.py",
    "upload_lesson_bundles.py",
)

IGNORE = shutil.ignore_patterns(
    "__pycache__",
    "*.pyc",
    "*.pyo",
    "node_modules",
    ".git",
    ".pytest_cache",
    "*.tmp",
)


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def requirements_text() -> str:
    core = read_json(
        VENDOR / "deeptutor" / "modules" / "manifests" / "core.json", {}
    ).get("requirements") or []
    extras = [
        "edge-tts>=7.0,<8.0",
        "Pillow>=10.0.0",
        "websockets>=12.0",
        "pymupdf>=1.24.0",
        "pymupdf4llm>=0.0.10",
        # 例题方程代入验证与云端解题索引（solution_bank_index）需要；缺失会让
        # verify_equation_answer 永远返回 None，索引为空且内容校验静默跳过。
        "sympy>=1.12,<2.0",
    ]
    lines = [str(req).strip() for req in [*core, *extras] if str(req).strip()]
    return "\n".join(dict.fromkeys(lines)) + "\n"


def build_seed_state() -> dict:
    manifest = read_json(KNOWLEDGE / "lessons" / "manifest.json", {}) or {}
    lessons = {}
    for cid, entry in (manifest.get("lessons") or {}).items():
        if not isinstance(entry, dict):
            continue
        lessons[str(cid)] = {
            "status": "done",
            "card_version": str(entry.get("card_version") or ""),
            "title": entry.get("title", ""),
            "subject": entry.get("subject", ""),
            "source": "seed",
            "updated_at": "",
            "attempts": 0,
            "error": "",
        }
    return {"version": 1, "source": "bundled_seed", "lessons": lessons}


def main() -> int:
    ap = argparse.ArgumentParser(description="组装云端微课工厂部署上下文")
    ap.add_argument("--out", default="out/cloud-factory")
    ap.add_argument("--clean", action="store_true", default=True)
    args = ap.parse_args()
    out = Path(args.out)
    if not out.is_absolute():
        out = ROOT / out
    if out.exists():
        shutil.rmtree(out)
    app = out / "app"
    (app / "scripts").mkdir(parents=True, exist_ok=True)

    # 1) Dockerfile + requirements + admin UI
    shutil.copy2(ROOT / "cloud-factory" / "Dockerfile", out / "Dockerfile")
    admin_html = ROOT / "cloud-factory" / "admin.html"
    if admin_html.is_file():
        shutil.copy2(admin_html, app / "admin.html")
    (out / "requirements.txt").write_text(requirements_text(), encoding="utf-8")

    # 2) worker + scripts it calls
    for name in SCRIPT_FILES:
        src = ROOT / "scripts" / name
        if not src.is_file():
            raise SystemExit(f"missing script: {src}")
        shutil.copy2(src, app / "scripts" / name)

    # 3) vendored DeepTutor source (needed for prompt/capability + source_checkout)
    vendor_dst = app / "vendor" / "DeepTutor"
    vendor_dst.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        VENDOR / "deeptutor", vendor_dst / "deeptutor", ignore=IGNORE
    )
    # Tests embedded under the package are not needed in the worker image.
    shutil.rmtree(vendor_dst / "deeptutor" / "learning" / "tests", ignore_errors=True)
    for rel in (
        "pyproject.toml",
        "build_metadata.py",
        "build_support.py",
        "scripts/build_modules.py",
    ):
        src = VENDOR / rel
        if src.is_file():
            dst = vendor_dst / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    # 4) knowledge inputs (cards/k12/kgraph/player engine only)
    for rel in ("cards", "k12", "kgraph"):
        shutil.copytree(
            KNOWLEDGE / rel, app / "knowledge" / rel, ignore=IGNORE
        )
    # 外部批量导入知识点（如 shuxuepai 全站目录）合并进云端索引，基线 689 条保持不变。
    sxp_index_path = app / "knowledge" / "k12" / "shuxuepai" / "index.json"
    base_index_path = app / "knowledge" / "k12" / "index.json"
    if sxp_index_path.is_file():
        base_index = read_json(base_index_path, {}) or {}
        sxp_index = read_json(sxp_index_path, {}) or {}
        points = list(base_index.get("points") or [])
        seen = {str(p.get("id") or "") for p in points if isinstance(p, dict)}
        added = 0
        for p in sxp_index.get("points") or []:
            if not isinstance(p, dict):
                continue
            pid = str(p.get("id") or "")
            if not pid or pid in seen:
                continue
            points.append(p)
            seen.add(pid)
            added += 1
        if added:
            by_subject: dict[str, int] = {}
            for p in points:
                subj = str(p.get("subject") or "")
                by_subject[subj] = by_subject.get(subj, 0) + 1
            base_index["points"] = points
            base_index["total"] = len(points)
            base_index["by_subject"] = dict(sorted(by_subject.items()))
            base_index["generated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            base_index["shuxuepai_imported"] = added
            write_json(base_index_path, base_index)
            print(f"merged shuxuepai kps: +{added} -> {len(points)}")
    taxonomy_src = KNOWLEDGE / "taxonomy"
    if taxonomy_src.is_dir():
        shutil.copytree(
            taxonomy_src, app / "knowledge" / "taxonomy", ignore=IGNORE
        )
    textbook_src = KNOWLEDGE / "textbook"
    if textbook_src.is_dir():
        textbook_dst = app / "knowledge" / "textbook"
        textbook_dst.mkdir(parents=True, exist_ok=True)
        for pattern in ("*.json", "*.yaml", "*.yml"):
            for src in textbook_src.glob(pattern):
                if src.is_file():
                    shutil.copy2(src, textbook_dst / src.name)
    review_state = KNOWLEDGE / "review" / ".review-state.json"
    if review_state.is_file():
        (app / "knowledge" / "review").mkdir(parents=True, exist_ok=True)
        shutil.copy2(review_state, app / "knowledge" / "review" / ".review-state.json")
    # Teachable Figures 试点：交互图解目录随云端微课工厂打包，供
    # cloud_factory_worker 在 _archive_lesson 中按知识点匹配并归档。
    interactive_figures_src = KNOWLEDGE / "interactive_figures"
    if interactive_figures_src.is_dir():
        shutil.copytree(
            interactive_figures_src,
            app / "knowledge" / "interactive_figures",
            ignore=IGNORE,
        )
    engine = KNOWLEDGE / "lessons" / "player" / "engine.js"
    if not engine.is_file():
        raise SystemExit(f"missing engine.js: {engine}")
    (app / "knowledge" / "lessons" / "player").mkdir(parents=True, exist_ok=True)
    shutil.copy2(engine, app / "knowledge" / "lessons" / "player" / "engine.js")
    write_json(app / "knowledge" / "lessons" / "manifest.json", {"lessons": {}})

    # 5) default agents.yaml
    agents_yaml = DATA_HOME / "data" / "user" / "settings" / "agents.yaml"
    if agents_yaml.is_file():
        (app / "settings").mkdir(parents=True, exist_ok=True)
        shutil.copy2(agents_yaml, app / "settings" / "agents.yaml")

    # 6) seed state + seed catalog
    write_json(app / "seed" / "state.json", build_seed_state())
    seed_catalog = read_json(
        ROOT / "out" / "cloud" / "catalog.json",
        {"schema_version": 2, "lessons": [], "engines": []},
    )
    # 本地联调目录可能包含自动上传的题目课件（对象只在本地 staging，不在云端桶）；
    # 题目课件由运行期用户上传/云端存储维护，绝不随部署种子打包进线上目录。
    if isinstance(seed_catalog, dict):
        seed_catalog["lessons"] = [
            item
            for item in (seed_catalog.get("lessons") or [])
            if isinstance(item, dict)
            and str(item.get("content_type") or "knowledge") != "problem"
            and not item.get("deleted")
        ]
    write_json(app / "seed" / "catalog.json", seed_catalog)

    # 7) sizes summary
    total = sum(p.stat().st_size for p in out.rglob("*") if p.is_file())
    files = sum(1 for p in out.rglob("*") if p.is_file())
    print(f"bundle: {out}")
    print(f"files: {files}  bytes: {total:,} ({total / 1024 / 1024:.1f} MiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
