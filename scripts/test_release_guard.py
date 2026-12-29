import json
from zipfile import ZipFile

import pytest

from scripts.release_guard import check_file, check_zip, copy_public_knowledge, web_bytes
from scripts.make_installer import _omit_base


@pytest.mark.parametrize("payload", [
    b"ark-" + b"x" * 30, b"sk-" + b"b" * 32,
    b'{"api_key":"' + b"z" * 23 + b'"}',
    b"-----BEGIN " + b"PRIVATE KEY-----", rb"C:\Users\student\work",
])
def test_deny_without_echoing_secret(payload):
    with pytest.raises(SystemExit) as err:
        check_file("web/config.js", payload)
    assert payload.decode() not in str(err.value)


def test_zip_checked_even_when_reused(tmp_path):
    p = tmp_path / "cache.zip"
    with ZipFile(p, "w") as z:
        z.writestr("python/.env.local", b"")
    with pytest.raises(SystemExit):
        check_zip(p, True)
    assert _omit_base("python/foo.dist-info/direct_url.json")


def test_knowledge_copy_preserves_source(tmp_path):
    p = tmp_path / "input/textbook/structure.json"
    p.parent.mkdir(parents=True)
    raw = json.dumps({"source_md": r"D:\linktutor\data\book.md"})
    p.write_text(raw)
    copy_public_knowledge(tmp_path / "input", tmp_path / "public")
    assert p.read_text() == raw
    assert json.loads((tmp_path / "public/textbook/structure.json").read_text()) == {"source_md": r"data\book.md"}


def test_web_manifest_keys_remain_consistent():
    path = r"D:\linktutor\vendor\DeepTutor\web\component.js"
    data = json.dumps({path: path}).encode()
    public = web_bytes("web/page.js", data)
    check_file("web/page.js", public)
    [(key, value)] = json.loads(public).items()
    assert key == value and key.endswith("component.js")


def test_only_runtime_graph_ships(tmp_path):
    source = tmp_path / "input"
    target = tmp_path / "output"
    public = {"extra_nodes.json", "nodes.json", "edges.json", "prereq-lookup.json"}
    private = {"candidates/card_qa/grounded_qa.jsonl", "pilot/review.md",
               "edge-review-queue.md", "new-internal.json"}
    for name in public | private:
        path = source / "kgraph" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"[]")
    copy_public_knowledge(source, target)
    assert {p.name for p in target.rglob("*") if p.is_file()} == public
    assert all((source / "kgraph" / name).exists() for name in private)


def test_only_rejections_are_retained(tmp_path):
    graph = tmp_path / "input/kgraph"
    graph.mkdir(parents=True)
    raw = {"edges": {"x->y": {"drop": True, "reason": "internal"}, "z->y": {"review": "pending"}}}
    (graph / "overrides.json").write_text(json.dumps(raw))
    copy_public_knowledge(graph.parent, tmp_path / "output")
    assert json.loads((tmp_path / "output/kgraph/overrides.json").read_text()) == {
        "edges": {"x->y": {"drop": True}}}
