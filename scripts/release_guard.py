"""Offline checks on actual release inputs. Never print matched contents."""
from pathlib import Path
import json
import os
import re
import zipfile

_LOCAL = re.compile(rb"(?i)(?:file:/+)?[a-z]:[\\/]+(?:linktutor|users)(?:[\\/]+|$)")
_PROJECT = re.compile(rb"(?i)(?:file:/+)?[a-z]:[\\/]+linktutor[\\/]+")
_METADATA = {"textbook/structure.json", "kgraph/candidates/card_qa/summary.json",
             "kgraph/candidates/visual/figure_links.summary.json"}
_SECRET = re.compile(rb"""(?i)(?:\b(?:ark-|sk-(?:proj-)?|ghp_|github_pat_|xox[baprs]-)[a-z0-9_-]{20,}|-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|["']?(?:api[_-]?key|access[_-]?token|client_secret|secret[_-]?key|password)["']?\s*[:=]\s*["']([a-z0-9._+/=-]{15,})["'])""")
_BAD = {".env", "profiles.json", "lesson-spec.json", "lesson.html", "sessions.json",
        "id_rsa", "direct_url.json", "cloud_lessons_api.txt", ".npmrc"}


_WEB_ROOT = re.compile(rb"(?i)(?:file:/+)?[a-z]:[\\/]+linktutor[\\/]+vendor[\\/]+deeptutor[\\/]+web(?=[\\/]|\"|')")
_EXAMPLE = re.compile(rb"(?i)[a-z]:[\\/]+users[\\/]+(?:name|foo|myusername|john smith|john|\xe5\xbc\xa0\xe4\xb8\x89)(?:[\\/]|" + b"\x60" + rb")")


def web_bytes(name, data):
    if name.startswith("web/") and name.endswith((".js", ".json", ".map")):
        if b"linktutor" in data.lower():
            # RSC keys and references must use exactly the same virtual root.
            data = _WEB_ROOT.sub(b"/linkey-web", data)
    return data


def check_file(name, data, *, dependency=False):
    leaf = name.replace("\\", "/").split("/")[-1].lower()
    if (leaf in _BAD or leaf.startswith(".env.") or
            leaf.endswith((".db", ".sqlite", ".sqlite3", ".key", ".p12", ".pfx", ".log"))):
        raise SystemExit(f"禁止发布本地文件 {name}")
    low = data.lower()
    # Vendor binaries carry upstream debug paths. Match our workspace/profile
    # in them, while rejecting any unrecognised user directory in product files.
    if b"linktutor" in low or b"users" in low:
        if dependency:
            owner = os.environ.get("USERNAME", "").lower().encode()
            local = (b"linktutor" in low and _PROJECT.search(low)) or (
                owner and b"users" in low and owner in low and
                re.search(rb"[a-z]:[\\/]+users[\\/]+" + re.escape(owner) + rb"[\\/]", low))
        else:
            local = _LOCAL.search(_EXAMPLE.sub(b"", data))
    else:
        local = False
    if local:
        raise SystemExit(f"存在本机绝对路径 {name}")
    # Dependency test fixtures include PEM samples. Check product configuration
    # and standalone tokens separately from third-party implementation sources.
    if dependency:
        if not (b"ark-" in low or b"sk-proj-" in low or b"ghp_" in low or b"github_pat_" in low):
            return
        if re.search(rb"\b(?:ark-|sk-proj-|ghp_|github_pat_)[a-zA-Z0-9_-]{24,}", data):
            raise SystemExit(f"疑似服务令牌 {name}")
        return
    if not any(s in low for s in (b"sk-", b"ark-", b"ghp_", b"github_pat_", b"xox",
                                  b"private key", b"key", b"secret", b"password", b"token")):
        return
    for m in _SECRET.finditer(data):
        if m.group(1) in (b"Embedding-API-Key", b"sk-no-key-required"):
            continue
        raise SystemExit(f"疑似凭据 {name}")


def copy_public_knowledge(src: Path, target: Path):
    for p in src.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(src).as_posix()
        # Internal review reports contain local paths and unpublished candidates.
        if rel.casefold().startswith("review/"):
            continue
        # The graph workbench also stores unpublished textbook extracts and
        # review queues. Only ship the compiled runtime graph.
        if rel.casefold().startswith("kgraph/") and rel not in {
            "kgraph/extra_nodes.json", "kgraph/overrides.json", "kgraph/nodes.json", "kgraph/edges.json", "kgraph/prereq-lookup.json",
        }:
            continue
        data = p.read_bytes()
        if rel == "kgraph/overrides.json":
            # kg_diagnosis needs rejected edges to suppress chapter fallback.
            edges = json.loads(data)["edges"]
            data = json.dumps({"edges": {k: {"drop": True} for k, v in edges.items()
                                         if isinstance(v, dict) and v.get("drop")}}).encode()
        if rel in _METADATA:
            data = _PROJECT.sub(b"", data)
        check_file(rel, data)
        dst = target / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)


def check_zip(path: Path, base: bool):
    with zipfile.ZipFile(path) as z:
        for info in z.infolist():
            name = info.filename
            third_party = (base or "/node_modules/" in name) and not name.startswith(
                ("python/Lib/site-packages/deeptutor/", "web/.next/"))
            check_file(name, z.read(info), dependency=third_party)
    print(f"检查通过 {path.name} ({len(z.infolist())})")
