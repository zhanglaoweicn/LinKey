#!/usr/bin/env python3
"""知识点课件持续生成队列（断点续跑）。

链路（每个知识点）：
  生成 lesson.html → 外置 scene.js/shell.json → 打包 bundle
  → 重建云端 staging → 上传 CloudBase

特性：
- 状态落盘 data/kp/lesson_queue.json，可随时中断/续跑；
- 默认只处理“有知识卡、还没课件”的知识点；
- P0/P1 优先（math_g7 清单里的 priority 会合入）；
- 失败不阻塞队列，连续失败超过 --max-fail 才停；
- --watch 常驻，按 --interval 轮询，直到没有待办。

用法：
  python scripts/generate_lesson_queue.py --report
  python scripts/generate_lesson_queue.py --ids math-j3-c01-kp03 --limit 1
  python scripts/generate_lesson_queue.py --limit 2 --watch --interval 600
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "knowledge" / "k12" / "index.json"
CARDS = ROOT / "knowledge" / "cards"
LESSONS = ROOT / "knowledge" / "lessons"
STATE = ROOT / "data" / "kp" / "lesson_queue.json"
LOG = ROOT / "data" / "kp" / "lesson_queue.log"
STATUS = ROOT / "data" / "kp" / "factory_status.json"
LOCK = ROOT / "data" / "kp" / "lesson_factory.lock"
RUNTIME_PY = ROOT / "src-tauri" / "runtime" / "python" / "python.exe"

PRIORITY_ORDER = {"P0": 0, "P1": 1, "P2": 2, "": 9}


def load_json(path: Path, default=None):
    if not path.is_file():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def priority_map() -> dict[str, str]:
    out: dict[str, str] = {}
    idx = load_json(ROOT / "knowledge" / "k12" / "math_g7" / "index.json", {}) or {}
    for p in idx.get("points") or []:
        if p.get("id"):
            out[p["id"]] = str(p.get("priority") or "")
    return out


def all_points() -> list[dict]:
    idx = load_json(INDEX, {}) or {}
    points = idx.get("points") or []
    prio = priority_map()
    for p in points:
        p["priority"] = prio.get(p["id"], p.get("priority") or "")
    return points


def has_card(point: dict) -> bool:
    subject = str(point.get("subject") or "")
    return (CARDS / subject / f"{point['id']}.json").is_file()


def has_lesson(point: dict) -> bool:
    subject = str(point.get("subject") or "")
    return (LESSONS / subject / str(point["id"]) / "lesson.html").is_file()


def card_version_for(point: dict) -> str:
    subject = str(point.get("subject") or "")
    path = CARDS / subject / f"{point['id']}.json"
    if not path.is_file():
        return "unknown"
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def lesson_card_version(point: dict) -> str:
    subject = str(point.get("subject") or "")
    meta_path = LESSONS / subject / str(point["id"]) / "meta.json"
    if meta_path.is_file():
        try:
            meta = load_json(meta_path, {}) or {}
            version = str(meta.get("card_version") or "")
            if version:
                return version
        except Exception:
            pass
    manifest = load_json(LESSONS / "manifest.json", {}) or {}
    entry = (manifest.get("lessons") or {}).get(str(point["id"])) or {}
    return str(entry.get("card_version") or "")


def lesson_is_stale(point: dict) -> bool:
    return bool(has_lesson(point) and lesson_card_version(point) != card_version_for(point))


def has_bundle(point: dict) -> bool:
    pid = str(point["id"])
    return (
        ROOT / "out" / "lesson-bundles" / f"{pid}_standard_v1.manifest.json"
    ).is_file()


def count_pending(points: list[dict]) -> int:
    return sum(
        1 for p in points
        if has_card(p) and (not has_lesson(p) or lesson_is_stale(p))
    )


def select(points: list[dict], state: dict, args) -> list[dict]:
    only = set(args.ids or [])
    rows = []
    for p in points:
        pid = str(p.get("id") or "")
        if not pid or not has_card(p):
            continue
        if only and pid not in only:
            continue
        if args.subject and p.get("subject") != args.subject:
            continue
        if args.grade and p.get("grade") != args.grade:
            continue
        if args.priority and p.get("priority") != args.priority:
            continue
        st = state.get(pid) or {}
        if has_lesson(p) and not args.force:
            # 知识卡内容更新（card_version 变化）时必须重建微课，不能沿用旧课。
            if lesson_is_stale(p):
                rows.append(p)
                continue
            # 已生成课件但上一步（外置/打包/上传）失败：必须继续重试，
            # 不能因为 lesson.html 已存在就把 failed 改写成 done existing，
            # 否则云端缺对象会永久被掩盖。
            if st.get("status") == "failed":
                if not args.retry_failed and not args.daemon:
                    continue
                if int(st.get("attempts") or 0) >= 3 and not args.daemon:
                    continue
                rows.append(p)
                continue
            # 历史课件只有 lesson.html，没有进入 bundle/staging/云端：
            # 补打包与上传（process_one 会跳过已完成的生成/外置步骤）。
            if not args.skip_upload and not has_bundle(p):
                rows.append(p)
                continue
            if st.get("status") != "done":
                state[pid] = {"status": "done", "step": "existing",
                              "title": p.get("title"), "subject": p.get("subject"),
                              "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")}
            continue
        if st.get("status") == "done" and not args.force:
            continue
        if st.get("status") == "failed" and not args.retry_failed and not args.force:
            continue
        if st.get("status") == "failed" and int(st.get("attempts") or 0) >= 3 and not args.daemon:
            continue
        rows.append(p)
    def repair_rank(point: dict) -> int:
        # 知识卡已变更的旧课最优先重建；其次是尚未打包/上云的旧课。
        if lesson_is_stale(point):
            return 0
        if not args.skip_upload and has_lesson(point) and not has_bundle(point):
            return 0
        return 1

    rows.sort(key=lambda p: (
        repair_rank(p),
        PRIORITY_ORDER.get(str(p.get("priority") or ""), 9),
        str(p.get("subject") or ""), str(p.get("grade") or ""), str(p["id"]),
    ))
    if args.limit:
        rows = rows[:args.limit]
    return rows


def run(cmd: list[str], env: dict, timeout: int | None = None) -> tuple[bool, str]:
    try:
        proc = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True,
                              text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"timeout after {timeout}s"
    out = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode == 0, out[-1200:]


def python_bin() -> str:
    return str(RUNTIME_PY) if RUNTIME_PY.is_file() else sys.executable


def process_one(point: dict, state: dict, args, env: dict) -> bool:
    pid = str(point["id"])
    subject = str(point.get("subject") or "")
    py = python_bin()
    card_dir = LESSONS / subject / pid
    st = state.get(pid) or {}
    failed_step = st.get("step") if st.get("status") == "failed" else None

    # 失败后从失败步骤续跑：已有 lesson/scene 不重复烧 token 生成。
    # 知识卡版本变了则强制重建 lesson 与 scene。
    card_version = card_version_for(point)
    has_lesson_files = (card_dir / "lesson.html").is_file() and (card_dir / "meta.json").is_file()
    stale = bool(has_lesson_files and lesson_card_version(point) != card_version)
    force_lesson = bool(args.force or stale)
    need_lesson = bool(force_lesson or not has_lesson_files or failed_step == "lesson")
    # 历史课件（done/existing）首次补进云端链路时，旧 scene.js 可能是
    # 旧版共享引擎编译的；按当前 engine.js 重编译场景再打包，避免云端
    # 加载到不兼容的旧场景。
    legacy_repack = bool(
        st.get("status") == "done"
        and st.get("step") == "existing"
        and not has_bundle(point)
    )
    need_scene = bool(
        need_lesson
        or force_lesson
        or args.force
        or stale
        or legacy_repack
        or failed_step == "scene"
        or not (card_dir / "scene.js").is_file()
        or not (card_dir / "shell.json").is_file()
    )

    steps: list[tuple[str, list[str], int]] = []
    if need_lesson:
        steps.append((
            "lesson",
            [py, "scripts/build_builtin_lessons.py", "--ids", pid,
             "--force", "--timeout", str(args.timeout)],
            args.timeout + 120,
        ))
    if need_scene:
        scene_cmd = [py, "scripts/build_builtin_player.py", "--ids", pid]
        if (
            args.force
            or force_lesson
            or stale
            or legacy_repack
            or failed_step == "scene"
            or not (card_dir / "scene.js").is_file()
        ):
            scene_cmd.append("--force-scene")
        steps.append(("scene", scene_cmd, args.timeout + 120))
    steps.extend([
        ("package", [py, "scripts/package_lesson_bundle.py",
                     "--lesson-dir", f"knowledge/lessons/{subject}/{pid}",
                     "--lesson-id", f"{pid}:standard", "--version", "1"], 300),
        ("staging", [py, "scripts/build_cloud_staging.py",
                     "--base-url", args.base_url, "--gateway-url", args.gateway_url], 300),
    ])
    if not args.skip_upload:
        steps.append((
            "upload",
            [py, "scripts/upload_lesson_bundles.py", "--backend", "cloudbase",
             "--bucket", args.bucket,
             "--lesson-id", f"{pid}:standard"],
            900,
        ))

    state.setdefault(pid, {})
    for name, cmd, timeout in steps:
        state[pid].update({
            "status": "running", "step": name,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "title": point.get("title"), "subject": subject,
        })
        write_json(STATE, state)
        log(f"{pid} {name}: {' '.join(cmd[1:3])}")
        ok, out = run(cmd, env, timeout)
        if not ok:
            state[pid].update({
                "status": "failed", "step": name,
                "error": out[-800:],
                "attempts": int(state[pid].get("attempts") or 0) + 1,
            })
            write_json(STATE, state)
            log(f"{pid} FAILED at {name}: {out[-300:]}")
            return False
    state[pid].update({
        "status": "done", "step": "upload" if not args.skip_upload else "staging",
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "error": "", "attempts": 0, "card_version": card_version,
    })
    write_json(STATE, state)
    log(f"{pid} DONE")
    return True


def report(points: list[dict], state: dict) -> None:
    total = len(points)
    with_card = sum(1 for p in points if has_card(p))
    with_lesson = sum(1 for p in points if has_lesson(p))
    done = sum(1 for p in points if (state.get(p["id"]) or {}).get("status") == "done")
    failed = [p["id"] for p in points
              if (state.get(p["id"]) or {}).get("status") == "failed"]
    pending = sum(1 for p in points
                  if has_card(p) and not has_lesson(p)
                  and (state.get(p["id"]) or {}).get("status") != "failed")
    stale_count = sum(1 for p in points if has_card(p) and lesson_is_stale(p))
    print(f"知识点 {total}  有卡 {with_card}  有课件 {with_lesson}  队列完成 {done}")
    print(f"待生成 {pending}（含卡片更新待重建 {stale_count}）  失败 {len(failed)}")
    if failed:
        print("失败样例:", failed[:10])


def done_today(state: dict) -> int:
    today = time.strftime("%Y-%m-%d")
    return sum(
        1 for v in state.values()
        if v.get("status") == "done" and str(v.get("updated_at", "")).startswith(today)
    )


def write_status(**fields) -> None:
    data = {
        "pid": os.getpid(),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        **fields,
    }
    write_json(STATUS, data)


def acquire_lock(force: bool) -> bool:
    if LOCK.is_file() and not force:
        try:
            old = LOCK.read_text(encoding="utf-8").strip()
        except OSError:
            old = "?"
        print(f"[lock] 已有工厂在跑（{old}）；确认无进程后加 --force-lock")
        return False
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    LOCK.write_text(f"{os.getpid()} {time.strftime('%Y-%m-%d %H:%M:%S')}",
                    encoding="utf-8")
    return True


def release_lock() -> None:
    try:
        LOCK.unlink(missing_ok=True)
    except OSError:
        pass


def main() -> int:
    ap = argparse.ArgumentParser(description="知识点课件持续生成队列")
    ap.add_argument("--ids", help="逗号分隔的知识点 id")
    ap.add_argument("--subject")
    ap.add_argument("--grade")
    ap.add_argument("--priority", help="只生成指定优先级（P0/P1/P2）")
    ap.add_argument("--limit", type=int, default=1, help="本轮处理数量，0=全部")
    ap.add_argument("--force", action="store_true", help="已完成的也重做")
    ap.add_argument("--retry-failed", action="store_true")
    ap.add_argument("--skip-upload", action="store_true")
    ap.add_argument("--watch", action="store_true")
    ap.add_argument("--daemon", action="store_true",
                    help="常驻工厂：没有待办也继续等，失败退避后重试")
    ap.add_argument("--idle-sleep", type=int, default=300,
                    help="daemon 空闲轮询秒数")
    ap.add_argument("--max-per-day", type=int, default=0,
                    help="每天最多完成几节，0=不限")
    ap.add_argument("--force-lock", action="store_true")
    ap.add_argument("--interval", type=int, default=600)
    ap.add_argument("--max-fail", type=int, default=3)
    ap.add_argument("--timeout", type=int, default=900)
    ap.add_argument("--bucket", default="linktutor-lessons")
    ap.add_argument("--base-url",
                    default="https://env-d2g836paydfc54e3f.storage.tcloudbase.com")
    ap.add_argument("--gateway-url",
                    default="https://env-d2g836paydfc54e3f.api.tcloudbasegateway.com")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if args.ids:
        args.ids = [x.strip() for x in args.ids.split(",") if x.strip()]

    points = all_points()
    state = load_json(STATE, {}) or {}
    if args.report:
        report(points, state)
        return 0

    if args.daemon:
        args.watch = True
        args.retry_failed = True
        if not acquire_lock(args.force_lock):
            return 1
    env = {**os.environ, "DEEPTUTOR_HOME": str(ROOT / "data-home")}

    try:
        while True:
            today = done_today(state)
            if args.max_per_day and today >= args.max_per_day:
                log(f"今日已完成 {today}/{args.max_per_day}，等待明天")
                write_status(state="daily_cap", done_today=today, pending=count_pending(points))
                if not args.daemon:
                    return 0
                time.sleep(min(args.idle_sleep, 3600))
                continue
            rows = select(points, state, args)
            write_json(STATE, state)
            if not rows:
                log("没有待处理的知识点")
                write_status(state="idle", done_today=today, pending=count_pending(points))
                if not args.daemon:
                    return 0
                time.sleep(args.idle_sleep)
                continue
            log(f"本轮 {len(rows)} 个: {[r['id'] for r in rows]}")
            if args.dry_run:
                for p in rows:
                    print(f"  {p['id']}  {p.get('subject')} {p.get('grade')} "
                          f"{p.get('priority')}  {p.get('title')}")
                return 0
            write_status(state="running", done_today=today,
                         pending=count_pending(points), current=[r["id"] for r in rows])
            fails = 0
            for point in rows:
                if process_one(point, state, args, env):
                    fails = 0
                else:
                    fails += 1
                    if fails >= args.max_fail:
                        log(f"连续失败 {fails} 次")
                        if args.daemon:
                            write_status(state="backoff", done_today=done_today(state),
                                         pending=count_pending(points),
                                         last_error=state.get(point["id"], {}).get("error", ""))
                            time.sleep(max(600, args.idle_sleep))
                            fails = 0
                            break
                        return 1
            if not args.watch:
                return 0
            log(f"sleep {args.interval}s")
            time.sleep(args.interval)
    finally:
        if args.daemon:
            release_lock()


if __name__ == "__main__":
    raise SystemExit(main())
