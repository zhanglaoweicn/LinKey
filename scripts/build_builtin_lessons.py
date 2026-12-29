#!/usr/bin/env python3
"""内置微课预生成器（Phase 4c）。

打包前在本机批量生成内置微课：逐张知识卡走与前端完全相同的链路
（启动真实后端 → WS start_turn，capability=video_lesson），
产物 lesson.html 归档到 knowledge/lessons/<subject>/<card_id>/，
并产出 manifest.json 供打包管线与课件页"缓存优先"消费。

用法（便携运行时 + DEEPTUTOR_HOME=data-home）：
  --ids math-003,math-011      按卡 id 生成
  --subject math --limit 2     按学科试产
  --dry-run                    只打印将要发送的提示词，不起服务
  --timeout 900                单节课等待上限（秒）

注意：与知识卡生成脚本共用同一模型配置，别与全量生成同时大批量跑；
试产 2~3 节没问题（流水线内部有信号量串行）。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CARDS_DIR = ROOT / "knowledge" / "cards"
LESSONS_DIR = ROOT / "knowledge" / "lessons"
MANIFEST_PATH = LESSONS_DIR / "manifest.json"
BACKEND_PORT = 18771

SUBJECT_NAME = {"math": "数学", "physics": "物理", "chemistry": "化学", "biology": "生物"}
#: 微课写作提示词/内容契约的版本。与 card_version 一起决定已有内置课是否能复用：
#: 卡改了要重建，提示词或内容门禁改了同样不能继续拿旧口径充数。
LESSON_PROMPT_VERSION = "2"


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def all_cards() -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for f in sorted(CARDS_DIR.glob("*/*.json")):
        card = load_json(f)
        out[card["id"]] = card
    return out


def _format_mistake(item: Any) -> str:
    """Format a card's common-mistake entry (dict/str) as readable prompt text."""
    if isinstance(item, dict):
        wrong = str(item.get("wrong") or item.get("mistake") or "").strip()
        why = str(item.get("why") or item.get("reason") or "").strip()
        fix = str(item.get("fix") or item.get("correct") or "").strip()
        parts = []
        if wrong:
            parts.append(f"错误：{wrong}")
        if why:
            parts.append(f"原因：{why}")
        if fix:
            parts.append(f"纠正：{fix}")
        return "；".join(parts)
    return str(item or "").strip()


def build_lesson_prompt(card: dict[str, Any]) -> str:
    """把知识卡口径转成微课写作指令。

    内容来自知识卡（口径来源；卡自身审核状态写入 meta.source_review，不假装已
    全量人工复核）。提醒 writer 保住例题答案/验算一致，不把错误方法当正确示范。
    """
    subject = SUBJECT_NAME.get(card["subject"], card["subject"])
    steps = "\n".join(
        (f"  {i}. {s.get('step', '')}: {s.get('detail', '')}"
         if isinstance(s, dict) else f"  {i}. {s}")
        for i, s in enumerate(card.get("teaching_steps", []), 1)
    )
    mistakes = "\n".join(
        f"  - {_format_mistake(m)}"
        for m in card.get("common_mistakes", [])[:3]
        if _format_mistake(m)
    )
    points = "\n".join(f"  - {p}" for p in card.get("key_points", [])[:4])
    ex = (card.get("example_problems") or [{}])[0]
    prereq = prerequisite_block(str(card.get("id") or ""))
    prereq_section = (chr(10) * 2 + prereq) if prereq else ""
    textbook_section = ""
    card_meta = card.get("meta") if isinstance(card.get("meta"), dict) else {}
    tb_refs = card_meta.get("textbook_refs") if isinstance(card_meta.get("textbook_refs"), list) else []
    if tb_refs:
        tb_lines = ["【教材依据】（来自已解析教材；引用出处/原文与下述知识卡口径一致，不得编造页码）"]
        for ref in tb_refs[:2]:
            if not isinstance(ref, dict):
                continue
            label = "·".join(
                part for part in (
                    str(ref.get("book_title") or ""),
                    str(ref.get("chapter_title") or ""),
                    str(ref.get("section_title") or ""),
                ) if part
            )
            pages = ref.get("pages") if isinstance(ref.get("pages"), list) else []
            if pages:
                label += f"（p.{pages[0]}）"
            if label:
                tb_lines.append(f"- 出处：{label}")
            quote = str(ref.get("quote") or "").strip()
            if quote:
                tb_lines.append(f"  原文摘录：{quote}")
        if len(tb_lines) > 1:
            textbook_section = "\n\n" + "\n".join(tb_lines)
    ex_text = ""
    if ex.get("question"):
        ex_lines = [
            "【例题示范】（可改编使用，讲法以此为准）",
            f"题目：{ex['question']}",
            f"解答：{ex.get('answer', '')}",
        ]
        ex_steps = ex.get("steps") or []
        if isinstance(ex_steps, list) and ex_steps:
            ex_lines.append(
                "步骤：\n" + "\n".join(
                    f"  {i}. {s}" for i, s in enumerate(ex_steps, 1)
                )
            )
        if ex.get("check"):
            ex_lines.append(f"验算/依据：{ex['check']}")
        ex_lines.append(
            "要求：若改编例题，每一步变形必须等价、最终答案与验算一致；"
            "不能确认时直接沿用原题、原步骤与原答案。"
        )
        ex_text = "\n".join(ex_lines)
    return (
        f"请把下面这个{subject}知识点做成一节 1-3 分钟（约 90–180 秒）的视频课件，通常组织为 6–10 幕，每幕旁白 55–80 字，"
        f"面向{card['grade']}学生。讲解口径必须严格遵循下面的参考资料："
        f"术语、符号、步骤顺序都与资料一致，不要扩展超纲内容。\n\n"
        f"【知识点】{card['title']}（{subject} · {card['grade']} · {card['chapter']}）\n\n"
        f"【一句话定义】{card.get('definition', '')}\n\n"
        f"【讲法步骤】\n{steps}\n\n"
        f"【关键点】\n{points}\n\n"
        f"【学生常错】\n{mistakes}\n\n"
        f"{ex_text}{textbook_section}{prereq_section}"
    )


def card_version_for(card: dict[str, Any]) -> str:
    """Content-addressed card version used to invalidate stale micro-lessons."""
    path = CARDS_DIR / str(card.get("subject") or "") / f"{card.get('id')}.json"
    if not path.is_file():
        return "unknown"
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def prerequisite_block(card_id: str) -> str:
    """kgraph prerequisite/reverse-edge summary for opening recap + closing bridge."""
    try:
        vendor = str(ROOT / "vendor" / "DeepTutor")
        if vendor not in sys.path:
            sys.path.insert(0, vendor)
        from deeptutor.services.knowledge_cards.runtime_context import (
            prerequisite_lesson_block,
        )
        return prerequisite_lesson_block(card_id, language="zh")
    except Exception:  # noqa: BLE001 — graph summary is optional, never blocks pregen
        return ""


def wait_port(port: int, deadline_s: float = 90.0) -> bool:
    import urllib.request

    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/sessions", timeout=2
            ) as r:
                return r.status < 500
        except Exception:
            time.sleep(1.0)
    return False


def snapshot_lesson_dirs(home: Path) -> set[str]:
    base = home / "data" / "user" / "workspace" / "chat" / "video_lesson"
    if not base.exists():
        return set()
    return {d.name for d in base.iterdir() if d.is_dir() and d.name != "_cache"}


async def wait_new_lesson(
    home: Path, before: set[str], timeout_s: float
) -> Path | None:
    """等新 turn 目录出现 lesson.html 且体积稳定。"""
    base = home / "data" / "user" / "workspace" / "chat" / "video_lesson"
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        await asyncio.sleep(5)
        if not base.exists():
            continue
        new = [d for d in base.iterdir() if d.is_dir() and d.name not in before]
        for d in new:
            f = d / "artifacts" / "lesson.html"
            if f.exists():
                s1 = f.stat().st_size
                await asyncio.sleep(15)
                s2 = f.stat().st_size
                if s1 == s2 and s1 > 100_000:
                    return f
        # 新 turn 已出现但可能已失败（目录在、没产物且 20 分钟无动静）——继续等总量
    return None


async def run(args: argparse.Namespace) -> int:
    cards = all_cards()
    if args.ids:
        ids = [i.strip() for i in args.ids.split(",") if i.strip()]
        missing = [i for i in ids if i not in cards]
        if missing:
            print(f"卡库中不存在的 id: {missing}")
            return 1
        targets = [cards[i] for i in ids]
    else:
        pool = [c for c in cards.values() if c["subject"] == (args.subject or c["subject"])]
        targets = pool[: args.limit] if args.limit else pool

    if not targets:
        print("没有待生成的卡")
        return 0
    print(f"待生成 {len(targets)} 节: {[c['id'] for c in targets]}")

    prompts = {c["id"]: build_lesson_prompt(c) for c in targets}
    if args.dry_run:
        print(prompts[targets[0]["id"]])
        return 0

    home = ROOT / "data-home"
    env = {**os.environ, "DEEPTUTOR_HOME": str(home), "BACKEND_PORT": str(BACKEND_PORT)}
    server = subprocess.Popen(
        [sys.executable, "-m", "deeptutor.api.run_server"],
        cwd=str(ROOT / "vendor" / "DeepTutor"),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    manifest = load_json(MANIFEST_PATH) if MANIFEST_PATH.exists() else {"lessons": {}}
    ok = failed = 0
    try:
        if not wait_port(BACKEND_PORT):
            print("后端启动失败")
            return 1
        print(f"后端就绪 (port {BACKEND_PORT})")

        import websockets

        for card in targets:
            cid = card["id"]
            out_dir = LESSONS_DIR / card["subject"] / cid
            card_version = card_version_for(card)
            if (out_dir / "lesson.html").exists() and not args.force:
                try:
                    existing_meta = load_json(out_dir / "meta.json")
                    existing_version = str((existing_meta or {}).get("card_version") or "")
                    existing_prompt_version = str(
                        (existing_meta or {}).get("prompt_version") or ""
                    )
                except Exception:
                    existing_version = ""
                    existing_prompt_version = ""
                if (
                    existing_version == card_version
                    and existing_prompt_version == LESSON_PROMPT_VERSION
                ):
                    print(
                        f"[skip] {cid} 已有内置课（card_version/prompt_version 未变）"
                    )
                    continue
                reasons = []
                if existing_version != card_version:
                    reasons.append(
                        f"知识卡更新（{existing_version or '无版本'} -> {card_version}）"
                    )
                if existing_prompt_version != LESSON_PROMPT_VERSION:
                    reasons.append(
                        f"提示词版本更新（{existing_prompt_version or '无版本'} -> {LESSON_PROMPT_VERSION}）"
                    )
                print(f"[rebuild] {cid} {'；'.join(reasons)}")
            before = snapshot_lesson_dirs(home)
            text = prompts[cid]
            try:
                async with websockets.connect(
                    f"ws://127.0.0.1:{BACKEND_PORT}/ws", max_size=2**26
                ) as ws:
                    await ws.send(
                        json.dumps(
                            {
                                "type": "start_turn",
                                "protocol_version": "2.0",
                                "content": text,
                                "capability": "video_lesson",
                                "language": "zh",
                                "config": {
                                    "lesson_mode": "knowledge_micro_lesson",
                                    "card_id": cid,
                                    "card_version": card_version,
                                    "cache_salt": hashlib.sha256(text.encode("utf-8")).hexdigest()[:12],
                                },
                            },
                            ensure_ascii=False,
                        )
                    )
                    # 首个响应可能是协议错误——必须检查；正常情况是事件流
                    submitted = False
                    try:
                        for _ in range(5):
                            reply = json.loads(await asyncio.wait_for(ws.recv(), timeout=20))
                            rtype = reply.get("type", "")
                            if rtype in ("protocol_error", "error"):
                                raise RuntimeError(
                                    f"{reply.get('error_code')}: {reply.get('message')}"
                                )
                            if rtype in ("turn_started", "turn", "session_event"):
                                submitted = True
                                break
                    except (asyncio.TimeoutError, websockets.exceptions.ConnectionClosed):
                        pass
                    if not submitted:
                        print(f"[warn] {cid} 未确认受理（按轮询产物判断结果）")
            except Exception as exc:
                print(f"[warn] {cid} WS 提交异常（生成可能仍已受理）: {exc}")

            lesson = await wait_new_lesson(home, before, args.timeout)
            if lesson is None:
                print(f"[FAIL] {cid} 超时未产出 lesson.html")
                failed += 1
                continue
            out_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(lesson, out_dir / "lesson.html")
            # 归档生成源码（Phase 4b 外置打包要重编译 scene.js，lesson_writer 源头在此）
            src_dir = lesson.parent.parent / "source"
            if src_dir.is_dir():
                (out_dir / "source").mkdir(exist_ok=True)
                # 2026-12-13：spec 管线新增 lesson-spec/scene_spec/kit/figures；
                # 外置打包（build_builtin_player.py）需要这些文件一起编译。
                for name in (
                    "Lesson.tsx", "voice.ts", "lesson-spec.json", "lesson-plan.json",
                    "scene_spec.tsx", "kit.tsx", "figures.tsx", "china_outline.json",
                ):
                    if (src_dir / name).is_file():
                        shutil.copy2(src_dir / name, out_dir / "source" / name)
            duration_s = 0
            meta_src = lesson.parent / "meta.json"
            if meta_src.is_file():
                shutil.copy2(meta_src, out_dir / "meta.json")
                try:
                    duration_s = int(
                        (load_json(meta_src) or {}).get("duration_s") or 0
                    )
                except Exception:
                    duration_s = 0
            # meta.json 补写 card_id（2026-12-04）：列表端点靠它把管线生成的
            # 知识点课与内置课精确去重归类，不依赖提示词前缀做脆弱判定。
            meta_out = out_dir / "meta.json"
            interactive_figure = None
            try:
                meta_data = load_json(meta_out) or {}
                if isinstance(meta_data, dict):
                    meta_data["card_id"] = cid
                    # 科目/年级/章节以知识卡为准：关键词分类可能把数学课判成化学。
                    meta_data["subject"] = card["subject"]
                    meta_data["grade"] = card["grade"]
                    meta_data["chapter"] = card["chapter"]
                    meta_data["card_version"] = card_version
                    meta_data["prompt_version"] = LESSON_PROMPT_VERSION
                    meta_data["source_review"] = str(card.get("review") or "seed")
                    meta_data["lesson_mode"] = "knowledge_micro_lesson"
                    meta_data["content_type"] = "knowledge"
                    meta_data["kp_ids"] = [cid]
                    meta_data["primary_kp"] = cid
                    meta_data.setdefault("lesson_version", 1)
                    # Teachable Figures 试点：匹配到交互图解时随课归档。
                    try:
                        vendor = str(ROOT / "vendor" / "DeepTutor")
                        if vendor not in sys.path:
                            sys.path.insert(0, vendor)
                        from deeptutor.services.interactive_figures import (
                            attach_to_lesson_dir,
                        )

                        attached = attach_to_lesson_dir(card, out_dir)
                        if attached:
                            meta_data["interactive_figure"] = attached
                            interactive_figure = attached
                    except Exception as fig_exc:  # noqa: BLE001 — 图解可选，不挡出片
                        print(f"[warn] {cid} 交互图解附加失败（继续）: {fig_exc}")
                    meta_out.write_text(
                        json.dumps(meta_data, ensure_ascii=False, indent=1),
                        encoding="utf-8",
                    )
            except Exception as exc:
                print(f"[warn] {cid} meta.json 补 card_id 失败（不影响归档）: {exc}")
            manifest_entry = {
                "title": card["title"],
                "subject": card["subject"],
                "grade": card["grade"],
                "path": f"{card['subject']}/{cid}/lesson.html",
                "built_at": time.strftime("%Y-%m-%d %H:%M"),
                "bytes": (out_dir / "lesson.html").stat().st_size,
                "duration_s": duration_s,
                "card_version": card_version,
                "prompt_version": LESSON_PROMPT_VERSION,
            }
            if interactive_figure:
                manifest_entry["interactive_figure"] = interactive_figure
            manifest["lessons"][cid] = manifest_entry
            MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
            MANIFEST_PATH.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8"
            )
            print(f"[OK] {cid} {card['title']} -> {out_dir / 'lesson.html'}")
            ok += 1
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()

    print(f"\n完成 {ok} 节，失败 {failed} 节")
    return 0 if failed == 0 else 1


def main() -> None:
    p = argparse.ArgumentParser(description="内置微课预生成")
    p.add_argument("--ids", help="逗号分隔的卡 id")
    p.add_argument("--subject", help="按学科筛选")
    p.add_argument("--limit", type=int, default=3)
    p.add_argument("--force", action="store_true", help="已有也重生成")
    p.add_argument("--dry-run", action="store_true", help="只打印提示词")
    p.add_argument("--timeout", type=float, default=900, help="单节课等待秒数")
    args = p.parse_args()
    sys.exit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
