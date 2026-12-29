#!/usr/bin/env python3
"""为开发版准备独立的测试数据目录（模型配置 + 测试学习数据）。

默认从现有 data-home 复制模型配置/档案/知识快照/错题与练习数据，并写入
可重复的 K12 学情证据、学习会话与内容反馈样本，避免开发测试污染 data-home。

示例：
  python scripts/seed_dev_test_home.py --force
  python scripts/seed_dev_test_home.py --target-home data-dev-home --force
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_VENDOR = ROOT / "vendor" / "DeepTutor"
if str(_VENDOR) not in sys.path:
    sys.path.insert(0, str(_VENDOR))


def _copy_dir(src: Path, dst: Path) -> None:
    if src.is_dir():
        shutil.copytree(src, dst, dirs_exist_ok=True)


def _copy_file(src: Path, dst: Path) -> None:
    if src.is_file():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def _remove_target(target: Path) -> None:
    if not target.exists():
        return
    # 先拆掉 knowledge 目录联接/符号链接，避免 rmtree 穿过链接删到仓库知识库。
    link = target / "knowledge"
    if link.is_symlink() or os.path.isjunction(link):
        if os.name == "nt":
            os.rmdir(link)
        else:
            link.unlink()
    shutil.rmtree(target)


def _link_knowledge(target: Path) -> bool:
    """让内置微课（knowledge/lessons）在开发态可读；用目录联接避免复制大文件。"""
    link = target / "knowledge"
    repo_knowledge = ROOT / "knowledge"
    if not repo_knowledge.is_dir():
        return False
    if link.exists():
        return True
    if os.name == "nt":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(repo_knowledge)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return result.returncode == 0 and link.exists()
    link.symlink_to(repo_knowledge, target_is_directory=True)
    return True


def prepare_home(source: Path, target: Path) -> None:
    _remove_target(target)
    target.mkdir(parents=True, exist_ok=True)

    # 模型与档案配置（含本地 API Key，仅本地开发测试目录使用）
    _copy_dir(
        source / "data" / "user" / "settings",
        target / "data" / "user" / "settings",
    )
    # 版本化知识快照（689 知识点/知识卡/图谱/新旧课程对应）
    _copy_dir(source / "knowledge-synced", target / "knowledge-synced")
    # 既有测试数据：错题快照、练习记录、解题卡、历史反馈
    _copy_dir(source / "mistakes", target / "mistakes")
    _copy_dir(source / "practice", target / "practice")
    _copy_file(
        source / "data" / "user" / "solution_cards.sqlite3",
        target / "data" / "user" / "solution_cards.sqlite3",
    )
    _copy_file(
        source / "data" / "feedback" / "feedback.jsonl",
        target / "data" / "feedback" / "feedback.jsonl",
    )
    _copy_file(
        source / "cloud_lessons_api.txt",
        target / "cloud_lessons_api.txt",
    )
    # 内置微课（lessons/manifest.json + 502 节 scene.js）走目录联接，不复制。
    _link_knowledge(target)


def seed_learning_data(target: Path) -> None:
    from deeptutor.services import content_feedback
    from deeptutor.services.k12_study import evidence, sessions

    child = "default"
    node = "math-009"
    subject = "math"
    title = "解一元一次方程：合并同类项与移项"

    # 已系统验证的独立练习 -> L2，再补 5 题 + 复述 -> L3（verified）
    for _ in range(5):
        evidence.record_evidence(
            {
                "child_id": child,
                "node_id": node,
                "subject": subject,
                "title": title,
                "evidence_type": "retrieval",
                "result": "correct",
                "hints_level": 0,
                "independence": "independent",
                "source": "dev_seed_verified_practice",
            },
            home=target,
        )
    evidence.record_evidence(
        {
            "child_id": child,
            "node_id": node,
            "subject": subject,
            "title": title,
            "evidence_type": "explanation",
            "result": "passed",
            "retell_passed": True,
            "source": "dev_seed_verified_retell",
        },
        home=target,
    )

    # 仅有自评自检的知识点：只到 L1，用于验证“自评不计掌握”
    self_node = "math-j3-c05-kp08"
    self_title = "解一元一次方程：移项"
    for index in range(3):
        evidence.record_evidence(
            {
                "child_id": child,
                "node_id": self_node,
                "subject": subject,
                "title": self_title,
                "evidence_type": "retrieval",
                "result": "correct",
                "self_reported": True,
                "source": "micro_lesson_self_check",
                "source_id": f"dev-seed:{index}",
                "metadata": {"self_report": True},
            },
            home=target,
        )

    # 今日活动会话（复述/作答事件，用于日报与今日学习卡）
    session = sessions.create_session(
        {
            "child_id": child,
            "mode": "full",
            "subject": subject,
            "node_id": node,
            "node_title": title,
            "budget_min": 30,
        },
        home=target,
    )
    sid = session["id"]
    sessions.log_event(
        sid,
        {
            "kind": "answer",
            "node_id": node,
            "subject": subject,
            "payload": {
                "correct": True,
                "hints_level": 0,
                "qType": "choice",
                "item_id": "seed-q1",
                "question": "解方程 3x + 7 = 22",
                "seconds": 42,
            },
        },
        home=target,
    )
    sessions.log_event(
        sid,
        {
            "kind": "answer",
            "node_id": node,
            "subject": subject,
            "payload": {
                "correct": True,
                "hints_level": 0,
                "qType": "fill",
                "item_id": "seed-q2",
                "question": "解方程 5x - 4 = 2x + 11",
                "seconds": 38,
            },
        },
        home=target,
    )
    sessions.log_event(
        sid,
        {
            "kind": "retell",
            "node_id": node,
            "subject": subject,
            "payload": {"quality": "full", "text": "移项要变号，合并同类项只加减系数。"},
        },
        home=target,
    )

    # 第二个档案的轻量会话与活动记录
    other = "eef7ef2afa"
    other_session = sessions.create_session(
        {
            "child_id": other,
            "mode": "light",
            "subject": subject,
            "node_id": "math-001",
            "node_title": "有理数",
            "budget_min": 15,
        },
        home=target,
    )
    sessions.log_event(
        other_session["id"],
        {
            "kind": "stuck",
            "node_id": "math-001",
            "subject": subject,
            "payload": {"detail": "负数减法符号总弄反"},
        },
        home=target,
    )

    # 内容反馈样本（供运营 CLI 与统计接口验证）
    content_feedback.submit_feedback(
        {
            "child_id": child,
            "target_type": "video_lesson",
            "target_id": "builtin_math-009",
            "card_id": "math-009",
            "lesson_title": title,
            "category": "unclear",
            "message": "第 3 幕移项变号讲得有点快，想再看一个例子",
        },
        home=target,
    )
    content_feedback.submit_feedback(
        {
            "child_id": child,
            "target_type": "video_lesson",
            "target_id": "builtin_math-010",
            "card_id": "math-010",
            "lesson_title": "去括号解方程",
            "category": "wrong_answer",
            "message": "例题答案和我算的不一样，请核对",
        },
        home=target,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-home", default=str(ROOT / "data-home"))
    parser.add_argument("--target-home", default=str(ROOT / "data-dev-home"))
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)

    source = Path(args.source_home)
    target = Path(args.target_home)
    if not source.is_dir():
        print(f"source home not found: {source}")
        return 1
    if target.exists() and not args.force:
        print(f"target exists: {target} (use --force to recreate)")
        return 1
    prepare_home(source, target)
    seed_learning_data(target)
    print(
        {
            "ok": True,
            "target_home": str(target),
            "has_model_config": (target / "data" / "user" / "settings" / "model_catalog.json").is_file(),
            "has_profiles": (target / "data" / "user" / "settings" / "profiles.json").is_file(),
            "has_knowledge_snapshot": (target / "knowledge-synced" / "knowledge").is_dir(),
            "has_builtin_lessons": (target / "knowledge" / "lessons" / "manifest.json").is_file(),
            "has_mistakes": (target / "mistakes" / "mistakes.json").is_file(),
            "has_k12_study": (target / "data" / "k12_study.sqlite3").is_file(),
            "has_content_feedback": (target / "data" / "content_feedback.sqlite3").is_file(),
        }
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
