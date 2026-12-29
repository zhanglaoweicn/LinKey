#!/usr/bin/env python3
"""云端已验证解题卡管理工具（导入 / 审核 / 列出 / 反馈）。

示例：
  python scripts/solution_bank_admin.py list --status pending
  python scripts/solution_bank_admin.py import --file verified.jsonl --token $CLOUD_SOLUTION_ADMIN_TOKEN
  python scripts/solution_bank_admin.py import --from-local --status verified
  python scripts/solution_bank_admin.py review sol_xxx --status verified \\
      --method deterministic_substitution+reviewer --evidence "左=右=22" --reviewer teacher_01
  python scripts/solution_bank_admin.py feedback sol_xxx --kind wrong_answer --message "步骤有疑问"

云端地址默认读 CLOUD_LESSONS_API 或 http://127.0.0.1:8788；管理员 token 默认读
CLOUD_SOLUTION_ADMIN_TOKEN。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent


def resolve_base_url(explicit: str = "") -> str:
    if explicit.strip():
        return explicit.strip().rstrip("/")
    env = os.environ.get("CLOUD_LESSONS_API", "").strip().rstrip("/")
    if env:
        return env
    return "http://127.0.0.1:8788"


def resolve_token(explicit: str = "") -> str:
    token = explicit.strip() or os.environ.get("CLOUD_SOLUTION_ADMIN_TOKEN", "").strip()
    if token:
        return token
    for candidate in (
        Path(os.environ.get("DEEPTUTOR_HOME", "")).expanduser() / "cloud_solution_admin_token.txt"
        if os.environ.get("DEEPTUTOR_HOME", "").strip()
        else None,
        ROOT / "cloud_solution_admin_token.txt",
        ROOT / "data-home" / "cloud_solution_admin_token.txt",
    ):
        if candidate is None:
            continue
        try:
            value = candidate.read_text(encoding="utf-8").strip()
        except OSError:
            value = ""
        if value:
            return value
    return ""


def request_json(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    token: str = "",
    timeout: float = 15.0,
) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}{path}"
    body = (
        json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if payload is not None
        else None
    )
    headers = {"Content-Type": "application/json"} if body is not None else {}
    if token:
        headers["x-admin-token"] = token
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(detail)
            detail = parsed.get("detail") or parsed.get("error") or detail
        except ValueError:
            pass
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"无法连接云端服务：{exc.reason}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError("云端返回不是 JSON") from exc
    if not isinstance(data, dict):
        raise RuntimeError("云端返回格式错误")
    return data


def load_solution_payloads(path: Path) -> list[dict[str, Any]]:
    """Read a JSON array/object or JSONL file of solution payloads."""
    text = path.read_text(encoding="utf-8")
    raw: Any
    if path.suffix.lower() == ".jsonl":
        rows = []
        for line_no, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line))
            except ValueError as exc:
                raise ValueError(f"第 {line_no} 行不是合法 JSON: {exc}") from exc
        raw = rows
    else:
        try:
            raw = json.loads(text)
        except ValueError as exc:
            raise ValueError(f"文件不是合法 JSON: {exc}") from exc
    if isinstance(raw, dict):
        if isinstance(raw.get("solutions"), list):
            raw = raw["solutions"]
        elif isinstance(raw.get("items"), list):
            raw = raw["items"]
        else:
            raw = [raw]
    if not isinstance(raw, list):
        raise ValueError("导入文件必须是 JSON 数组或 JSONL")
    out: list[dict[str, Any]] = []
    for index, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {index} 条不是对象")
        question = str(item.get("question_text") or "").strip()
        answer = str(item.get("answer") or "").strip()
        solution = str(item.get("solution_text") or "").strip()
        if not question or not answer or not solution:
            raise ValueError(f"第 {index} 条缺少 question_text/answer/solution_text")
        payload = dict(item)
        payload["question_text"] = question
        payload["answer"] = answer
        payload["solution_text"] = solution
        out.append(payload)
    return out


def _default_home() -> Path:
    env = os.environ.get("DEEPTUTOR_HOME", "").strip()
    if env:
        return Path(env)
    for candidate in (ROOT, ROOT / "data-home"):
        db = candidate / "data" / "user" / "solution_cards.sqlite3"
        if db.is_file():
            return candidate
    return ROOT


def load_local_verified_cards(
    home: Path, *, only_status: str = "verified"
) -> list[dict[str, Any]]:
    db = home / "data" / "user" / "solution_cards.sqlite3"
    if not db.is_file():
        raise ValueError(f"本地解法卡数据库不存在: {db}")
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        columns = {
            str(row["name"]) for row in conn.execute("PRAGMA table_info(solution_cards)")
        }
        where = "WHERE status = ?" if only_status and "status" in columns else ""
        params = (only_status,) if where else ()
        rows = conn.execute(
            f"SELECT * FROM solution_cards {where} ORDER BY updated_at DESC",
            params,
        ).fetchall()
    finally:
        conn.close()
    out: list[dict[str, Any]] = []
    for row in rows:
        data = dict(row)
        steps: list[str] = []
        kp_ids: list[str] = []
        for key, target in (("steps_json", steps), ("kp_ids_json", kp_ids)):
            try:
                parsed = json.loads(data.get(key) or "[]")
                if isinstance(parsed, list):
                    target.extend(str(x) for x in parsed if isinstance(x, str))
            except (TypeError, ValueError):
                pass
        out.append(
            {
                "question_text": data.get("question_text") or "",
                "answer": data.get("answer") or "",
                "solution_text": data.get("solution_text") or "",
                "steps": steps,
                "kp_ids": kp_ids,
                "subject": data.get("subject") or "",
                "grade_band": data.get("grade_band") or "",
                "verification_method": data.get("verification_method") or "",
                "verification_evidence": data.get("verification_evidence") or "",
                "verified_by": data.get("verified_by") or "",
                "source": data.get("source") or "local_verified",
                "status": data.get("status") or only_status,
                "canonical_hash": data.get("canonical_hash") or "",
            }
        )
    return out


def cmd_list(args: argparse.Namespace) -> int:
    params = [f"limit={int(args.limit)}", f"offset={int(args.offset)}"]
    if args.status:
        params.insert(0, f"status={args.status}")
    data = request_json(args.base_url, "/v1/solutions?" + "&".join(params))
    rows = data.get("solutions") or []
    print(f"共 {data.get('total', len(rows))} 条，当前显示 {len(rows)} 条")
    for item in rows:
        print(
            f"{item.get('id')} | {item.get('status')} | v{item.get('version')} | "
            f"{str(item.get('question_text') or '')[:60]} | hits={item.get('hit_count')}"
        )
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    if args.from_local:
        home = Path(args.home) if args.home else _default_home()
        payloads = load_local_verified_cards(home, only_status=args.local_status)
    else:
        if not args.file:
            print("需要 --file 或 --from-local", file=sys.stderr)
            return 2
        payloads = load_solution_payloads(Path(args.file))
    if args.status:
        for payload in payloads:
            payload["status"] = args.status
    if args.dry_run:
        print(f"[dry-run] 将导入 {len(payloads)} 条，其中 status="
              f"{args.status or '保留原值'}")
        for sample in payloads[:3]:
            print(" -", str(sample.get("question_text") or "")[:70])
        return 0
    token = resolve_token(args.token)
    if args.status == "verified" and not token:
        print(
            "[warn] 未提供管理员 token，verified 状态会被云端降级为 pending",
            file=sys.stderr,
        )
    ok = failed = 0
    for payload in payloads:
        try:
            result = request_json(
                args.base_url,
                "/v1/solutions/contribute",
                method="POST",
                payload=payload,
                token=token,
            )
            solution = result.get("solution") or {}
            print(
                f"[OK] {solution.get('id')} | {solution.get('status')} | "
                f"{str(payload.get('question_text') or '')[:50]}"
            )
            ok += 1
        except Exception as exc:  # noqa: BLE001 — keep going through a batch
            print(
                f"[FAIL] {str(payload.get('question_text') or '')[:50]}: {exc}",
                file=sys.stderr,
            )
            failed += 1
    print(f"导入完成：成功 {ok}，失败 {failed}")
    return 0 if failed == 0 else 1


def cmd_review(args: argparse.Namespace) -> int:
    payload: dict[str, Any] = {"status": args.status}
    if args.method:
        payload["verification_method"] = args.method
    if args.evidence:
        payload["verification_evidence"] = args.evidence
    if args.reviewer:
        payload["verified_by"] = args.reviewer
    data = request_json(
        args.base_url,
        f"/v1/solutions/{args.solution_id}/review",
        method="POST",
        payload=payload,
        token=resolve_token(args.token),
    )
    card = data.get("solution") or {}
    print(f"[OK] {card.get('id')} -> {card.get('status')} (method={card.get('verification_method')})")
    return 0


def cmd_feedback(args: argparse.Namespace) -> int:
    request_json(
        args.base_url,
        f"/v1/solutions/{args.solution_id}/feedback",
        method="POST",
        payload={"kind": args.kind, "message": args.message},
    )
    print("[OK] 反馈已记录")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="", help="云端服务地址（默认环境变量或 127.0.0.1:8788）")
    parser.add_argument("--token", default="", help="管理员 token（默认读 CLOUD_SOLUTION_ADMIN_TOKEN）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="列出解题卡")
    p_list.add_argument("--status", default="")
    p_list.add_argument("--limit", type=int, default=50)
    p_list.add_argument("--offset", type=int, default=0)
    p_list.set_defaults(func=cmd_list)

    p_import = sub.add_parser("import", help="导入解题卡")
    p_import.add_argument("--file", help="JSON 数组/对象或 JSONL 文件")
    p_import.add_argument("--from-local", action="store_true", help="从本地 solution_cards.sqlite3 导出")
    p_import.add_argument("--home", help="本地 DEEPTUTOR_HOME（--from-local 用）")
    p_import.add_argument("--local-status", default="verified", help="只导出本地该状态的卡")
    p_import.add_argument("--status", choices=["verified", "pending", "revoked"], default="")
    p_import.add_argument("--dry-run", action="store_true")
    p_import.set_defaults(func=cmd_import)

    p_review = sub.add_parser("review", help="管理员审核")
    p_review.add_argument("solution_id")
    p_review.add_argument("--status", choices=["verified", "pending", "revoked"], required=True)
    p_review.add_argument("--method", default="")
    p_review.add_argument("--evidence", default="")
    p_review.add_argument("--reviewer", default="")
    p_review.set_defaults(func=cmd_review)

    p_feedback = sub.add_parser("feedback", help="记录用户反馈")
    p_feedback.add_argument("solution_id")
    p_feedback.add_argument("--kind", default="feedback")
    p_feedback.add_argument("--message", required=True)
    p_feedback.set_defaults(func=cmd_feedback)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.base_url = resolve_base_url(args.base_url)
    if not hasattr(args, "token"):
        args.token = ""
    try:
        return int(args.func(args))
    except Exception as exc:  # noqa: BLE001
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
