"""check_prereq_lookup.py — 先修回溯链路零依赖自检（与 test_prereq_lookup.py 同契约）。

运行：仓库根  python -I scripts/check_prereq_lookup.py
覆盖 docs/plan-2026-12-20-prereq-lookup-wiring.md 测试计划全部断言。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from prereq_lookup import build_lookup, load_prereq_lookup, merge_prereq_into_view  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, info: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[PASS] {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name}  {info}")


N1 = {"id": "m1", "name": "一元二次方程", "card_id": "math-100", "subject": "math",
      "grade": "九年级上", "grade_order": 9}
N2 = {"id": "m2", "name": "二次函数图象", "card_id": "math-101", "subject": "math",
      "grade": "九年级上", "grade_order": 9}
N3 = {"id": "m3", "name": "因式分解", "card_id": "math-102", "subject": "math",
      "grade": "八年级上", "grade_order": 8}
N4 = {"id": "m4", "name": "配方法", "card_id": "math-103", "subject": "math",
      "grade": "九年级上", "grade_order": 9}
NEXT = {"id": "ext1", "name": "外部参照节点", "card_id": "ext-1", "subject": "math"}
CARD_IDS = {"math-100", "math-101", "math-102", "math-103"}

# canonical 边方向（与 build_kgraph/card.prerequisites/curriculum_context 一致）：
# source/topicId = 主题节点，target/prerequisiteId = 它的先修
E_HARD = {"id": "e1", "type": "prerequisites_for", "source": "m1", "target": "m3",
          "strength": "hard", "review": "human_reviewed", "reason": "解方程需先会因式分解"}
E_SOFT = {"id": "e2", "type": "prerequisites_for", "source": "m1", "target": "m2",
          "strength": "unreviewed", "review": "seed", "reason": "图象辅助理解求根"}
E_EXT = {"id": "e3", "type": "prerequisites_for", "source": "m2", "target": "ext1",
         "strength": "unreviewed", "review": "seed", "reason": "外部节点无卡"}
E_WRONG_TYPE = {"id": "e4", "type": "illustrates", "source": "m2", "target": "m3",
                "strength": "hard", "review": "human_reviewed", "reason": "图示边"}
E_CAP_HUMAN = {"id": "c1", "type": "prerequisites_for", "source": "m2", "target": "m4",
               "strength": "unreviewed", "review": "human_reviewed", "reason": "人审过的边"}
E_CAP_A = {"id": "c2", "type": "prerequisites_for", "source": "m2", "target": "m3",
           "strength": "hard", "review": "seed", "reason": "硬门槛 A"}
E_CAP_B = {"id": "c3", "type": "prerequisites_for", "source": "m2", "target": "m1",
           "strength": "unreviewed", "review": "seed", "reason": "排序垫底样本"}
E_CAP_D = {"id": "c4", "type": "prerequisites_for", "source": "m2", "target": "m2",
           "strength": "unreviewed", "review": "seed", "reason": "第四条被截断"}


def _nodes() -> list[dict]:
    return [dict(N1), dict(N2), dict(N3), dict(N4), dict(NEXT)]


def main() -> int:
    # ---- build：主题卡收条目（key=topic）+ hard 在前 ------------------------ #
    out = build_lookup(_nodes(), [dict(E_HARD), dict(E_SOFT)], CARD_IDS)
    entries = out.get("entries", {})
    check("build topic card entries", set(entries.keys()) == {"math-100"}, str(entries)[:120])
    pr = entries.get("math-100", [])
    check("build hard first", len(pr) == 2 and pr[0]["id"] == "math-102" and pr[1]["id"] == "math-101",
          json.dumps(pr, ensure_ascii=False)[:150])
    check("entry fields complete", pr and pr[0].get("name") == "因式分解"
          and pr[0].get("strength") == "hard" and pr[0].get("review") == "human_reviewed"
          and pr[0].get("reason") == "解方程需先会因式分解", str(pr[0]))

    # ---- 跳过规则 ----------------------------------------------------------- #
    out2 = build_lookup(_nodes(), [dict(E_EXT), dict(E_WRONG_TYPE)], CARD_IDS)
    check("skip unbacked/wrong-type", out2.get("entries") == {}, str(out2)[:120])

    # ---- 排序与上限 ---------------------------------------------------------- #
    out3 = build_lookup(_nodes(), [dict(E_CAP_HUMAN), dict(E_CAP_A), dict(E_CAP_B), dict(E_CAP_D)],
                        CARD_IDS)
    pr2 = out3.get("entries", {}).get("math-101", [])
    check("cap three entries", len(pr2) == 3, str(len(pr2)))
    check("human_reviewed ranked first", pr2 and pr2[0]["id"] == "math-103"
          and pr2[1]["id"] == "math-102", json.dumps(pr2, ensure_ascii=False)[:150])
    # c3/c4 同级时按先修卡 id 字典序兜底：math-100 留下，math-101 被截断
    check("tie-break by id, fourth truncated", len(pr2) == 3 and pr2[2]["id"] == "math-100"
          and all(e["id"] != "math-101" for e in pr2), json.dumps(pr2, ensure_ascii=False)[:150])

    # ---- 确定性 -------------------------------------------------------------- #
    edges = [dict(E_HARD), dict(E_SOFT), dict(E_CAP_HUMAN), dict(E_CAP_A), dict(E_CAP_D)]
    a = json.dumps(build_lookup(_nodes(), edges, CARD_IDS), sort_keys=True)
    b = json.dumps(build_lookup(list(reversed(_nodes())), list(reversed(edges)), CARD_IDS),
                   sort_keys=True)
    check("deterministic build", a == b, "")

    # ---- meta ---------------------------------------------------------------- #
    outm = build_lookup(_nodes(), [dict(E_HARD)], CARD_IDS, now="2026-12-20T00:00:00")
    check("meta version/generated_at/source", outm.get("version") == 1
          and outm.get("generated_at") == "2026-12-20T00:00:00"
          and "prerequisites_for" in str(outm.get("source")), str(outm.get("source")))

    # ---- merge ---------------------------------------------------------------- #
    lookup = build_lookup(_nodes(), [dict(E_HARD), dict(E_SOFT)], CARD_IDS)
    v1 = merge_prereq_into_view({"id": "math-100", "prerequisites": []}, "math-100", lookup)
    check("merge hit overrides", len(v1["prerequisites"]) == 2
          and v1["prerequisites"][0]["strength"] == "hard", "")
    v2 = merge_prereq_into_view({"id": "math-999", "prerequisites": [{"id": "authored-1"}]},
                                "math-999", lookup)
    check("merge miss keeps original", v2["prerequisites"] == [{"id": "authored-1"}], "")
    v3 = merge_prereq_into_view({"id": "math-100", "prerequisites": []}, "math-100", {})
    check("merge empty lookup noop", v3["prerequisites"] == [], "")
    before = json.dumps(lookup, sort_keys=True)
    merge_prereq_into_view({"id": "math-100", "prerequisites": []}, "math-100", lookup)
    check("merge no lookup mutation", json.dumps(lookup, sort_keys=True) == before, "")

    # ---- fail-open ------------------------------------------------------------ #
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        check("load missing file -> {}", load_prereq_lookup(tdp / "nope.json") == {}, "")
        bad = tdp / "prereq-lookup.json"
        bad.write_text("{not json", encoding="utf-8")
        check("load bad json -> {}", load_prereq_lookup(bad) == {}, "")
        good = tdp / "prereq-lookup.json"
        good.write_text(json.dumps({"version": 1, "entries": {"math-100": [{"id": "x"}]}}),
                        encoding="utf-8")
        outg = load_prereq_lookup(good)
        check("load good json roundtrip", outg.get("entries", {}).get("math-100", [{}])[0].get("id") == "x", "")

    # ---- 防御 ------------------------------------------------------------------ #
    for bad_nodes in (None, "not-a-dict", {"entries": "oops"}, [1, 2, 3]):
        check(f"build rejects bad nodes {str(bad_nodes)[:12]}",
              build_lookup(bad_nodes, [], CARD_IDS) == {}, "")

    # ---- 真实仓库数据一致性（kgraph → prereq-lookup） ------------------------- #
    root = Path(__file__).resolve().parent.parent
    kg = root / "knowledge" / "kgraph"
    real_lookup = load_prereq_lookup(kg / "prereq-lookup.json")
    real_entries = real_lookup.get("entries", {})
    check("real lookup loaded", isinstance(real_entries, dict) and len(real_entries) > 0,
          f"entries={len(real_entries)}")
    check("real lookup meta", real_lookup.get("version") == 1
          and "prerequisites_for" in str(real_lookup.get("source") or ""), "")

    if real_entries and (kg / "nodes.json").is_file() and (kg / "edges.json").is_file():
        cards_dir = root / "knowledge" / "cards"
        real_card_ids = {path.stem for path in cards_dir.glob("*/*.json") if path.name != "index.json"}
        nodes = json.loads((kg / "nodes.json").read_text(encoding="utf-8"))
        edges = json.loads((kg / "edges.json").read_text(encoding="utf-8"))
        nodes_by_card: dict[str, set[str]] = {}
        for node in nodes:
            if not isinstance(node, dict):
                continue
            nid = str(node.get("id") or "")
            cid = str(node.get("card_id") or nid)
            if nid and cid in real_card_ids:
                nodes_by_card.setdefault(cid, set()).add(nid)
        edge_tuples: set[tuple[str, str, str, str]] = set()
        for edge in edges:
            if not isinstance(edge, dict) or str(edge.get("type") or "") != "prerequisites_for":
                continue
            src = str(edge.get("source") or edge.get("topicId") or "")
            dst = str(edge.get("target") or edge.get("prerequisiteId") or "")
            edge_tuples.add((src, dst, str(edge.get("strength") or ""), str(edge.get("review") or "")))

        bad_refs = 0
        bad_edges = 0
        over_cap = 0
        for cid, arr in real_entries.items():
            if cid not in real_card_ids or not isinstance(arr, list):
                bad_refs += 1
                continue
            if len(arr) > 3:
                over_cap += 1
            for item in arr:
                pid = str(item.get("id") or "")
                if not pid or pid not in real_card_ids or not str(item.get("name") or "").strip():
                    bad_refs += 1
                    continue
                matched = any(
                    (src, dst, str(item.get("strength") or ""), str(item.get("review") or "")) in edge_tuples
                    for src in nodes_by_card.get(cid, set())
                    for dst in nodes_by_card.get(pid, set())
                )
                if not matched:
                    bad_edges += 1
        check("real lookup references valid cards", bad_refs == 0, f"bad_refs={bad_refs}")
        check("real lookup cap <= 3", over_cap == 0, f"over_cap={over_cap}")
        check("real lookup entries backed by kgraph edges", bad_edges == 0, f"bad_edges={bad_edges}")
        check("real lookup non-empty cards", len(real_entries) >= 50, f"cards={len(real_entries)}")
        expected_entries = build_lookup(nodes, edges, real_card_ids, now="check").get("entries", {})
        stale = sorted(
            cid for cid in set(expected_entries) | set(real_entries)
            if expected_entries.get(cid) != real_entries.get(cid)
        )
        check(
            "real lookup matches current kgraph edges (no stale/missing topics)",
            not stale,
            f"stale_or_missing={len(stale)} sample={stale[:5]}",
        )

    print(f"\n{PASS} passed, {FAIL} failed")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
