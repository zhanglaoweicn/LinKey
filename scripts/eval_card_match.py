#!/usr/bin/env python3
"""Evaluate question → knowledge-card matching against the fixed benchmark.

Usage:
  python scripts/eval_card_match.py
  python scripts/eval_card_match.py --matcher hybrid --json out/eval.json
  python scripts/eval_card_match.py --cards-dir work/cloud-cards
"""

from __future__ import annotations

import argparse
import collections
import gzip
import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BENCH = ROOT / "knowledge" / "bench" / "card_match_v1.jsonl"
DEFAULT_BASE = "https://linkey-cloud-factory-366349-14-1258703484.sh.run.tcloudbase.com"
SUBJECTS = ("math", "physics", "chemistry", "biology", "geography")


def load_bench(path: Path) -> list[dict[str, Any]]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def _fetch_gzip(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"Accept": "application/gzip"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read()


def load_cards(cards_dir: Path | None, base: str, local: bool) -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = []
    if cards_dir and cards_dir.is_dir():
        # Aggregate snapshot files live directly in cards/; the repo-local
        # layout stores one card per subject subdirectory. Support both.
        paths = sorted(
            p for p in cards_dir.glob("*.json*")
            if p.is_file() and p.name != "index.json" and not p.name.startswith(".")
        )
        if not paths:
            paths = sorted(
                p for p in cards_dir.rglob("*.json")
                if p.is_file() and not p.name.startswith(".")
            )
        seen_ids: set[str] = set()
        for p in paths:
            raw = p.read_bytes()
            if p.suffix == ".gz":
                raw = gzip.decompress(raw)
            data = json.loads(raw.decode("utf-8"))
            rows = data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])
            for card in rows:
                if not isinstance(card, dict):
                    continue
                cid = str(card.get("id") or "")
                if cid and cid in seen_ids:
                    continue
                if cid:
                    seen_ids.add(cid)
                cards.append(card)
        if cards:
            return cards
    if local:
        for p in sorted((ROOT / "knowledge" / "cards").glob("*/*.json")):
            try:
                cards.append(json.loads(p.read_text(encoding="utf-8")))
            except Exception:
                continue
        return cards
    meta_url = base.rstrip("/") + "/v1/knowledge-snapshot/meta"
    with urllib.request.urlopen(urllib.request.Request(meta_url, headers={"Accept": "application/json"}), timeout=30) as r:
        meta = json.loads(r.read().decode("utf-8"))
    snap = str(meta.get("snapshot_id") or "unknown")
    cache = ROOT / "work" / "eval-cards" / snap
    cache.mkdir(parents=True, exist_ok=True)
    hit_count = 0
    for subj in SUBJECTS:
        target = cache / f"{subj}.json"
        if target.is_file():
            try:
                rows = json.loads(target.read_text(encoding="utf-8"))
                cards.extend(rows)
                hit_count += len(rows)
                continue
            except Exception:
                pass
        url = base.rstrip("/") + "/v1/knowledge-snapshot/file?" + urllib.parse.urlencode(
            {"path": f"cards/{subj}.json", "gzip": "1"}
        )
        try:
            raw = gzip.decompress(_fetch_gzip(url))
            target.write_bytes(raw)
            rows = json.loads(raw.decode("utf-8"))
            cards.extend(rows)
            hit_count += len(rows)
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] load {subj} failed: {exc}", file=sys.stderr)
    if not cards:
        raise SystemExit("no cards loaded")
    return cards


def evaluate(rows: list[dict[str, Any]], cards: list[dict[str, Any]], matcher_name: str) -> dict[str, Any]:
    sys.path.insert(0, str(ROOT / "vendor" / "DeepTutor"))
    from deeptutor.services.knowledge_cards import match as legacy

    if matcher_name == "hybrid":
        from deeptutor.services.knowledge_cards import retrieval
        search = retrieval.search_cards
    else:
        search = legacy.match_question
    details = []
    top1_ok = top3_ok = abstain = wrong_top1 = mrr_sum = 0.0
    option_total = option_ok = 0
    by_type: dict[str, dict[str, float]] = collections.defaultdict(lambda: {"n": 0, "top1": 0, "top3": 0})
    by_subject: dict[str, dict[str, float]] = collections.defaultdict(
        lambda: {"n": 0, "top1": 0, "top3": 0}
    )
    started = time.time()
    for row in rows:
        question = row.get("question") or (row["stem"] + " " + row.get("options", ""))
        hits = search(question, cards=cards, top_k=5)
        ids = [str((c or {}).get("id") or "") for c, _ in hits]
        acceptable = set(row.get("acceptable_cards") or row.get("gold_cards") or [])
        gold = set(row.get("gold_cards") or acceptable)
        t1 = bool(ids and ids[0] in acceptable)
        t3 = any(cid in acceptable for cid in ids[:3])
        top1_ok += int(t1)
        top3_ok += int(t3)
        if not hits:
            abstain += 1
            wrong_top1 += 0
        elif not t1:
            wrong_top1 += 1
        rank = next((i + 1 for i, cid in enumerate(ids) if cid in acceptable), None)
        mrr_sum += (1.0 / rank) if rank else 0.0
        kind = "multi" if row.get("multi_concept") else "single"
        by_type[kind]["n"] += 1
        by_type[kind]["top1"] += int(t1)
        by_type[kind]["top3"] += int(t3)
        subject = str(row.get("subject") or "unknown").strip().lower() or "unknown"
        by_subject[subject]["n"] += 1
        by_subject[subject]["top1"] += int(t1)
        by_subject[subject]["top3"] += int(t3)
        opt_detail = {}
        for opt, opt_gold in (row.get("option_gold") or {}).items():
            opt_text = f"{row.get('stem','')} {opt}. {opt_gold}"  # fallback if option text missing
            # Parse actual option text from row options if possible.
            import re
            m = re.search(rf"(?:^|\s){re.escape(opt)}\s*[.．、:：]\s*(.*?)(?=(?:\s+[A-D]\s*[.．、:：])|$)", row.get("options", ""))
            if m:
                opt_text = m.group(1).strip()
            oh = search(f"{row.get('stem','')} {opt_text}", cards=cards, top_k=5)
            oids = [str((c or {}).get("id") or "") for c, _ in oh]
            oset = set(opt_gold)
            ok = any(cid in oset for cid in oids[:3])
            if ok:
                option_ok += 1
            option_total += 1
            opt_detail[opt] = {"ok": ok, "top": oids[:3], "expected": list(opt_gold)[:3]}
        details.append({
            "id": row.get("id"), "subject": row.get("subject") or "unknown",
            "top1_ok": t1, "top3_ok": t3, "ids": ids[:3],
            "acceptable": sorted(acceptable), "abstain": not hits,
            "option_matches": opt_detail,
        })
    n = len(rows)
    summary = {
        "matcher": matcher_name,
        "total": n,
        "cards": len(cards),
        "elapsed_s": round(time.time() - started, 2),
        "top1_acceptable": f"{top1_ok}/{n}",
        "top1_rate": round(top1_ok / max(1, n), 4),
        "top3_acceptable": f"{top3_ok}/{n}",
        "top3_rate": round(top3_ok / max(1, n), 4),
        "mrr": round(mrr_sum / max(1, n), 4),
        "abstain": int(abstain),
        "wrong_top1": int(wrong_top1),
        "wrong_top1_rate": round(wrong_top1 / max(1, n), 4),
        "option_recall_top3": f"{option_ok}/{option_total}",
        "by_type": {
            k: {"n": int(v["n"]), "top1": int(v["top1"]), "top3": int(v["top3"])}
            for k, v in by_type.items()
        },
        "by_subject": {
            k: {
                "n": int(v["n"]),
                "top1": int(v["top1"]),
                "top3": int(v["top3"]),
                "top1_rate": round(v["top1"] / max(1, v["n"]), 4),
                "top3_rate": round(v["top3"] / max(1, v["n"]), 4),
            }
            for k, v in sorted(by_subject.items())
        },
    }
    return {"summary": summary, "details": details}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bench", type=Path, default=DEFAULT_BENCH)
    ap.add_argument("--cards-dir", type=Path, default=None)
    ap.add_argument("--base", default=DEFAULT_BASE)
    ap.add_argument("--local", action="store_true", help="use local 689 cards only")
    ap.add_argument("--matcher", choices=("legacy", "hybrid"), default="legacy")
    ap.add_argument("--json", type=Path, default=None)
    args = ap.parse_args(argv)
    rows = load_bench(args.bench)
    cards = load_cards(args.cards_dir, args.base, args.local)
    result = evaluate(rows, cards, args.matcher)
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    for d in result["details"]:
        mark = "OK " if d["top1_ok"] else ("T3 " if d["top3_ok"] else "MISS")
        print(f"[{mark}] {d['id']}: {d['ids']}")
        for opt, info in (d.get("option_matches") or {}).items():
            print(f"      option {opt}: {'OK' if info['ok'] else 'MISS'} {info['top']}")
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
