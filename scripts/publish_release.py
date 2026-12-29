#!/usr/bin/env python3
"""LinKey 发布脚本：签名安装包 -> 生成 latest.json -> 发布 GitHub Release。

用法（先完成 `npm run tauri build`）:
  python scripts/publish_release.py [--notes "更新说明"] [--draft]

流程:
  1. 读 src-tauri/tauri.conf.json 的 version
  2. 用 .updater-keys/linkey.key 对安装包与基础层包做 minisign 签名（tauri signer sign）
  3. 组装 Tauri updater 兼容的 latest.json（url 指向 GitHub 直连地址，
     应用端负责镜像加速，完整性由内嵌公钥验签保证）。分层发布时额外带：
       layer  —— 基础层指纹，客户端与本地 runtime/base.json 比对决定是否重下 1GB
       base   —— 基础层包地址与签名，按层号命名（LinKey-runtime-<layer>.zip）
  4. 在 zhanglaoweicn/linkey-release 创建 Release（tag: vX.Y.Z）并上传
     Setup.exe / 签名 / latest.json / 基础层包（层号不变则同名同大小、自动跳过）

前置: 本机 git 凭据管理器存有 zhanglaoweicn 的 GitHub token（git credential fill）。
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONF = ROOT / "src-tauri" / "tauri.conf.json"
NSIS_DIR = ROOT / "src-tauri" / "target" / "release" / "bundle" / "nsis"
TWO_PIECE_DIR = ROOT / "out" / "installer"
KEY = ROOT / ".updater-keys" / "linkey.key"
OWNER, REPO = "zhanglaoweicn", "linkey-release"
API = f"https://api.github.com/repos/{OWNER}/{REPO}"
UPLOAD = f"https://uploads.github.com/repos/{OWNER}/{REPO}"
# 基础层跨版本常驻：层号不变时不会随新版本重复上传，所以它的地址不能挂在
# 版本 tag 上（v0.3.9 里没有 v0.3.8 上传的资产）。固定用一个 tag 存放。
BASE_TAG = "runtime-base"
# 增量更新包放在常驻通道，不占版本 Release 的资产列表：
# 新用户从版本页只需要下载一个完整 LinKey-Setup.exe，不会被 Update.exe 干扰。
UPDATE_TAG = "updates"


def check_router_index() -> None:
    """Release gate: vendor lazy-route index must match current router sources."""
    import hashlib

    routers_dir = ROOT / "vendor" / "DeepTutor" / "deeptutor" / "api" / "routers"
    index_path = routers_dir.parent / "router_index.json"
    if not index_path.is_file():
        sys.exit("[错误] 缺少 vendor/DeepTutor/deeptutor/api/router_index.json，先运行 build_router_index.py")
    digest = hashlib.sha256()
    # Git normalizes Python sources to LF. Keep the same digest across checkouts.
    for path in sorted(routers_dir.rglob("*.py"), key=lambda p: p.relative_to(routers_dir).as_posix()):
        digest.update(path.relative_to(routers_dir).as_posix().encode())
        digest.update(path.read_bytes().replace(b"\r\n", b"\n"))
    expected = digest.hexdigest()
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        sys.exit(f"[错误] 路由索引无法读取: {exc}")
    if index.get("fingerprint") != expected:
        sys.exit(
            "[错误] 路由索引已过期（fingerprint 不匹配）；"
            "  先运行: python vendor/DeepTutor/scripts/build_router_index.py"
        )


def _remote_base_signature(gh: "GH", layer: str) -> str:
    """Read an existing base-layer signature from the persistent runtime-base release."""
    name = base_asset_name(layer) + ".sig"
    status, assets = gh.req(f"{API}/releases/tags/{BASE_TAG}")
    if status != 200 or not isinstance(assets, dict):
        return ""
    for asset in assets.get("assets") or []:
        if asset.get("name") != name:
            continue
        url = str(asset.get("browser_download_url") or "")
        if not url:
            continue
        req = urllib.request.Request(url, headers={"User-Agent": "linkey-publish"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read().decode("utf-8").strip()
        except Exception:  # noqa: BLE001
            return ""
    return ""


def gh_token() -> str:
    r = subprocess.run(
        ["git", "credential", "fill"],
        input="protocol=https\nhost=github.com\n\n",
        capture_output=True,
        text=True,
        timeout=20,
    )
    token = next(
        (l.split("=", 1)[1] for l in r.stdout.splitlines() if l.startswith("password=")),
        None,
    )
    if not token:
        sys.exit("[错误] git 凭据管理器中没有 GitHub token，请先 gh auth login 或 git credential approve")
    return token


class GH:
    def __init__(self, token: str):
        self.token = token

    def req(self, url: str, data=None, method=None, content_type=None, raw: bytes | None = None, timeout: int = 60, retries: int = 1):
        body = raw if raw is not None else (json.dumps(data).encode() if data else None)
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "linkey-publish",
            **({"Content-Type": content_type} if content_type else {}),
        }
        last_err: Exception | None = None
        for attempt in range(1 + retries):
            r = urllib.request.Request(url, data=body, method=method, headers=headers)
            try:
                with urllib.request.urlopen(r, timeout=timeout) as resp:
                    text = resp.read()
                    parsed = (
                        json.loads(text)
                        if text and text[:1] in (b"{", b"[")
                        else text
                    )
                    return resp.status, parsed
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode(errors="replace")
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last_err = e
                if attempt < retries:
                    print(f"      网络异常重试 ({attempt + 1}/1)：{e}")
        raise last_err  # type: ignore[misc]

    def upload_file(self, path: Path, url: str, *, timeout: int = 7200) -> tuple[int, str | dict]:
        """Upload a release asset with curl (significantly faster than http.client).

        Honors HTTPS_PROXY / https_proxy or the Windows system proxy so large
        uploads do not silently fall back to a throttled/reset direct route.
        Pass the credential through stdin, never argv or a config file on disk.
        """
        import shutil
        import tempfile

        curl = shutil.which("curl")
        if not curl:
            raise RuntimeError("找不到 curl，无法上传 GitHub Release 资产")
        proxy = _system_proxy()
        if proxy:
            from urllib.parse import urlparse as _urlparse

            pp = _urlparse(proxy if "://" in proxy else "http://" + proxy)
            print(f"      上传经代理 {pp.hostname}:{pp.port or 80}", flush=True)
        with tempfile.TemporaryDirectory(prefix="linkey-publish-") as td:
            if not url.startswith(UPLOAD + "/releases/"):
                raise ValueError("Unexpected release URL")
            out = Path(td) / "resp.json"
            config = f'header = "Authorization: Bearer {self.token}"\n'
            if proxy:
                config += f'proxy = "{proxy if "://" in proxy else "http://" + proxy}"\n'
            else:
                config += 'noproxy = "*"\n'

            cmd = [
                curl, "-sS", "--connect-timeout", "60", "--max-time", str(timeout),
                "-X", "POST", "-K", "-", "--speed-limit", "64", "--speed-time", "75",
                "-H", "Accept: application/vnd.github+json",
                "-H", "Content-Type: application/octet-stream",
                "-H", "Expect:",
                "--data-binary", f"@{path}",
                "-o", str(out), "-w", "%{http_code}",
                url,
            ]
            r = subprocess.run(cmd, input=config, capture_output=True, text=True, timeout=timeout + 60)
            try:
                status = int((r.stdout or "").strip().splitlines()[-1])
            except (ValueError, IndexError):
                status = 0
            body = out.read_text(encoding="utf-8", errors="replace") if out.exists() else r.stderr
            if status not in (200, 201):
                body = f"curl={r.returncode} stderr={r.stderr[:300]} body={body[:300]}"
            return status, json.loads(body) if status in (200,201) else body


def _system_proxy() -> str | None:
    """Return explicit env proxy or the Windows system HTTP(S) proxy."""
    import os

    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        value = str(os.environ.get(key) or "").strip()
        if value:
            return value
    if os.name != "nt":
        return None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        ) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
        return str(server or "").strip() if int(enabled) and server else None
    except Exception:  # noqa: BLE001
        return None


def verify_signature(path: Path, sig: Path) -> None:
    """Verify both minisign signatures with the key embedded in the client."""
    import base64, re
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    rust = (ROOT / "src-tauri/src/updater.rs").read_text("utf-8")
    key = base64.b64decode(re.search(r'PUBKEY_B64: &str = "([^"]+)"', rust)[1])
    public = Ed25519PublicKey.from_public_bytes(key[10:])
    lines = base64.b64decode(sig.read_bytes()).splitlines()
    packet = base64.b64decode(lines[1])
    prefix = b"trusted comment: "
    if packet[:2] != b"ED" or packet[2:10] != key[2:10] or not lines[2].startswith(prefix):
        raise ValueError("Unexpected signature packet")
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "blake2b").digest()
    public.verify(packet[10:], digest)
    public.verify(base64.b64decode(lines[3]), packet[10:] + lines[2][len(prefix):])


def sign_file(path: Path) -> Path:
    sig = path.with_suffix(path.suffix + ".sig")
    if sig.exists():
        sig.unlink()
    print(f"[2/5] minisign 签名 {path.name} ...")
    import os
    import shutil

    env = dict(os.environ)
    env["TAURI_SIGNING_PRIVATE_KEY_PASSWORD"] = ""  # 无密码私钥
    env["TAURI_SIGNING_PRIVATE_KEY_PATH"] = str(KEY)
    npm = shutil.which("npm") or shutil.which("npm.cmd")
    if not npm:
        sys.exit("[错误] 找不到 npm，请确认 Node.js 在 PATH 中")
    r = subprocess.run(
        [npm, "run", "tauri", "--", "signer", "sign", str(path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=180,
        env=env,
    )
    if r.returncode or not sig.exists():
        sys.exit("[错误] 签名失败，请检查本地签名工具和密钥")
    verify_signature(path, sig)
    print(f"      签名 -> {sig.name}")
    return sig


def base_url_of(tag: str) -> str:
    return f"https://github.com/{OWNER}/{REPO}/releases/download/{tag}"


def make_latest(
    ver: str,
    installer: Path,
    sig: Path,
    notes: str,
    layers: dict | None,
    *,
    update_url: str | None = None,
) -> Path:
    tag = f"v{ver}"
    base_url = base_url_of(tag)
    platform = {
        "signature": sig.read_text(encoding="utf-8"),
        "url": update_url or f"{base_url}/{installer.name}",
    }
    if layers:
        # 客户端凭 layer 判断基础层是否过期：与本地 runtime/base.json 一致时
        # 只下 Setup.exe（约 58MB，业务层已内置），省掉 1GB 重传。
        # 地址指向常驻的 BASE_TAG —— 版本 tag 里不一定有这份基础层。
        platform["layer"] = layers["layer"]
        platform["base"] = {
            "url": f"{base_url_of(BASE_TAG)}/{base_asset_name(layers['layer'])}",
            "signature": layers["base_sig"],
        }
    manifest = {
        "version": ver,
        "pub_date": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "notes": notes,
        "platforms": {"windows-x86_64": platform},
    }
    out = ROOT / "out" / "latest.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[3/5] latest.json -> {out}")
    return out


def base_asset_name(layer: str) -> str:
    return f"LinKey-runtime-{layer}.zip"


def ensure_release(
    gh: "GH",
    tag: str,
    name: str,
    body: str,
    *,
    draft: bool = False,
    make_latest: bool = True,
) -> int:
    status, payload = gh.req(
        f"{API}/releases",
        data={
            "tag_name": tag,
            "name": name,
            "body": body,
            "draft": draft,
            "prerelease": False,
            # 基础层 Release 必须显式排除在 latest 之外，否则
            # releases/latest/download/latest.json 会指向它、更新检查 404。
            "make_latest": "true" if make_latest else "false",
        },
    )
    if status == 422:
        # tag/release 已存在 -> 取现有 release 继续补传资产
        status, payload = gh.req(f"{API}/releases/tags/{tag}")
        if status != 200:
            sys.exit(f"[错误] Release {tag} 已存在但读取失败: {status} {payload}")
        print(f"      Release {tag} 已存在，复用")
    elif status not in (200, 201):
        sys.exit(f"[错误] 创建 Release {tag} 失败: {status} {payload}")
    release_id = payload["id"]
    status, _ = gh.req(f"{API}/releases/{release_id}", data={"body": body}, method="PATCH")
    if status not in (200, 201):
        print(f"      [警告] 刷新 Release {tag} 说明失败: {status}")
    return release_id


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()


def upload_assets(gh: "GH", release_id: int, assets: list[tuple[Path, str]]) -> None:
    for f, name in assets:
        fsize = f.stat().st_size
        local_digest = _file_sha256(f)
        for attempt in range(3):
            status, assets_list = gh.req(f"{API}/releases/{release_id}/assets?per_page=100")
            if status != 200 or not isinstance(assets_list, list):
                print(f"      [警告] 资产列表获取失败(status={status})，重试 {attempt + 1}/3")
                continue
            existing = next((a for a in assets_list if a["name"] == name), None)
            if (
                existing
                and existing.get("state") == "uploaded"
                and existing.get("size") == fsize
                and existing.get("digest") == local_digest
            ):
                print(f"      资产已存在且一致，跳过 {name}")
                break
            if existing:
                if existing.get("state") == "uploaded" and not name.endswith(".sig"):
                    raise RuntimeError("Published binary has a different digest: " + name)
                gh.req(f"{API}/releases/assets/{existing['id']}", method="DELETE")
                print(f"      删除旧资产 {name}")
            print(f"      上传 {name} ({fsize/1048576:.1f} MB) ...", flush=True)
            try:
                status, resp = gh.upload_file(
                    f,
                    f"{UPLOAD}/releases/{release_id}/assets?name={urllib.parse.quote(name, safe='')}",
                    timeout=7200,
                )
            except Exception as exc:  # noqa: BLE001
                status, resp = 0, f"{type(exc).__name__}: {exc}"
            if status in (201, 200) and isinstance(resp, dict) and resp.get("digest") == local_digest:
                print(f"      上传完成 {name}")
                break
            # 422 already_exists：多为网络中断后残留，核对大小一致即视为成功
            if status == 422 and "already_exists" in str(resp):
                status2, assets_list2 = gh.req(f"{API}/releases/{release_id}/assets?per_page=100")
                a = next((x for x in assets_list2 if x["name"] == name), None) if status2 == 200 else None
                if a and a.get("size") == fsize and a.get("digest") == local_digest:
                    print(f"      上传冲突但资产完整，视为成功 {name}")
                    break
                if a and a.get("state") != "uploaded":
                    gh.req(f"{API}/releases/assets/{a['id']}", method="DELETE")
            print(
                f"      [警告] 上传 {name} 失败(status={status}: {str(resp)[:200]})，"
                f"重试 {attempt + 1}/3",
                flush=True,
            )
        else:
            sys.exit(f"[错误] 资产 {name} 三次尝试均未成功")


BASE_BODY = (
    "## LinKey 运行环境基础层\n\n"
    "Python / LaTeX / FFmpeg / Node 的预置运行时（约 2.6GB 未压缩），"
    "各版本共用。仅当安装器提示需要时会下载；日常版本更新不会碰它。\n\n"
    "文件按内容指纹命名（`LinKey-runtime-<层号>.zip`），旧层保留以便回滚。"
)


def publish(
    ver: str,
    assets: list[tuple[Path, str]],
    base_assets: list[tuple[Path, str]],
    draft: bool,
    *,
    layers: dict | None = None,
    notes: str = "",
    has_portable: bool = False,
    layered_setup: bool = False,
    update_assets: list[tuple[Path, str]] | None = None,
    download_size_mb: str = "",
    base_size_mb: str = "",
):
    token = gh_token()
    gh = GH(token)
    status, releases = gh.req(f"{API}/releases?per_page=100")
    if status != 200 or any(r["tag_name"] == f"v{ver}" and not r["draft"] for r in releases):
        raise RuntimeError("Release check failed or version already published")

    if update_assets:
        print(f"[4/5] 更新包 -> 常驻 Release「{UPDATE_TAG}」（不占版本页资产）…")
        update_id = ensure_release(
            gh,
            UPDATE_TAG,
            "LinKey 自动更新通道",
            "## LinKey 自动更新通道\n\n仅存放 `LinKey-Update.exe` 增量更新包，"
            "供已安装的 LinKey 自动更新下载。\n\n"
            "**全新安装请到最新版本 Release 下载 `LinKey-Setup.exe`，不要在这里下载。**",
            make_latest=False,
        )
        upload_assets(gh, update_id, update_assets)

    if base_assets:
        print(f"[4/5] 基础层 -> 常驻 Release「{BASE_TAG}」（不参与 latest）…")
        base_id = ensure_release(
            gh, BASE_TAG, "LinKey 运行环境基础层", BASE_BODY, make_latest=False
        )
        upload_assets(gh, base_id, base_assets)

    print(f"[4/5] 发布 Release v{ver} …")
    body = notes_body(
        ver,
        notes,
        (layers or {}).get("layer"),
        has_portable,
        layered_setup=layered_setup,
        download_size_mb=download_size_mb,
    )
    status, releases = gh.req(f"{API}/releases?per_page=100")
    if status != 200:
        raise RuntimeError("Cannot check existing releases")
    old = next((r for r in releases if r["tag_name"] == f"v{ver}" or
                (r["draft"] and r.get("name") == f"LinKey v{ver}" and
                 r["tag_name"].startswith("untagged-"))), None)
    if old and not old["draft"]:
        raise RuntimeError("Refusing to overwrite a published release")
    release_id = old["id"] if old else ensure_release(gh, f"v{ver}", f"LinKey v{ver}", body, draft=True, make_latest=False)
    upload_assets(gh, release_id, assets)
    status, result = gh.req(f"{API}/releases/{release_id}/assets?per_page=100")
    if status != 200 or {a["name"]: a.get("digest") for a in result} != {n: _file_sha256(p) for p,n in assets}:
        raise RuntimeError("Draft asset verification failed")
    # A draft may receive a temporary untagged-* ref until activation.
    status, active = gh.req(f"{API}/releases/{release_id}", method="PATCH",
                            data={"tag_name": f"v{ver}", "draft": False,
                                  "body": body, "make_latest": "true"})
    if status != 200 or active.get("tag_name") != f"v{ver}" or active.get("draft"):
        raise RuntimeError("Release activation failed")
    status, current = gh.req(f"{API}/releases/latest")
    if status != 200 or current.get("id") != release_id:
        raise RuntimeError("Latest release did not switch to the verified build")
    print(f"[5/5] 完成: https://github.com/{OWNER}/{REPO}/releases/tag/v{ver}")


def notes_body(
    ver: str,
    notes: str,
    layer: str | None,
    has_portable: bool,
    *,
    layered_setup: bool = False,
    download_size_mb: str = "",
    base_size_mb: str = "",
) -> str:
    """Release 正文。

    用户第一次装是从 Release 页面进的，所以这里只说一件事：下哪个文件。
    增量更新包放在常驻 ``updates`` Release，版本页只保留一个完整的
    ``LinKey-Setup.exe``，新用户不需要下载两次。
    """
    url = base_url_of(f"v{ver}") + "/LinKey-Setup.exe"
    lines = [
        f"## LinKey v{ver} · Windows 10 / 11 x64",
        f"### [下载 LinKey-Setup.exe（{download_size_mb}）]({url})",
        "只下载这个文件。双击安装，首次启动后在设置中选择模型服务并填写自己的 API 密钥。",
        "安装需要管理员权限、WebView2 和至少 5 GB 可用空间。Python、Node.js 和 FFmpeg 已内置。",
        "生成讲解、语音和插图可能消耗模型套餐额度。试用请使用虚构档案和不含个人信息的题目。",
        "### 以后如何更新",
        "启动时检查新版本，确认后程序会下载并验证更新。运行环境发生变化时会自动补充下载。",
        "下方的 .sig 和 latest.json 供程序使用，无需手动下载。",
        "第三方版权和许可补充材料见 LinKey-Third-Party-Notices.zip，请与发行包一并保留。",
        "### 本版更新",
        notes.strip() or f"LinKey v{ver} 版本更新。",
        "",
    ]
    if has_portable:
        lines += [
            "### 免安装便携版（可选）",
            f"`LinKey-{ver}-portable-win64.zip`：解压即用，数据在程序目录 `data\\` 内，"
            "可放 U 盘运行；更新时下载新版 zip 并把旧目录 `data\\` 拷入\n",
        ]
    lines += [
        "自带 5225 张知识卡与知识图谱（`knowledge\\`），无需联网下载；知识微课仅在云端、本地精简模式默认关闭；本地生成的解题课件由用户决定保留时间。"
        "`.sig` 为各产物的 minisign 签名，公钥内置于应用，供校验来源。\n",
        "LinKey 是基于 [DeepTutor](https://github.com/HKUDS/DeepTutor)（Apache-2.0）内核的社区发行版，"
        "与 HKUDS / DeepTutor 官方无隶属关系。",
    ]
    return "\n".join(lines)


def verify_windows_signatures(folder: Path) -> None:
    """Check trusted, time-stamped Windows signatures before any public upload."""
    command = """
    $ErrorActionPreference = 'Stop'
    $ids = foreach ($name in 'LinKey-Setup.exe','LinKey-Update.exe') {
        $sig = Get-AuthenticodeSignature -LiteralPath (Join-Path $PWD $name)
        if ($sig.Status -ne 'Valid' -or -not $sig.TimeStamperCertificate) {
            throw "$name requires a valid timestamped Authenticode signature"
        }
        $sig.SignerCertificate.Thumbprint
    }
    if ($ids.Count -ne 2 -or $ids[0] -ne $ids[1]) { throw 'Publisher mismatch' }
    if ($env:LINKEY_CERT_THUMBPRINT -and $env:LINKEY_CERT_THUMBPRINT -ne $ids[0]) {
        throw 'Unexpected publisher'
    }
    """
    import shutil
    shell = shutil.which("pwsh.exe") or "powershell.exe"
    subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", command],
                   cwd=folder, check=True)


def verify_release_dir(folder: Path, version: str) -> None:
    """Refuse stale, layered-only or incomplete public release inputs."""
    manifest = json.loads((folder / "layers.json").read_text(encoding="utf-8"))
    if manifest.get("version") != version or manifest.get("layer") in (None, "", "unknown"):
        raise SystemExit("安装包版本或运行层不匹配，请重新构建")
    for name, field in (("LinKey-Setup.exe","full_size"), ("LinKey-runtime.zip","base_size"),
                        ("LinKey-app.zip","app_size"), ("LinKey-Update.exe","update_size")):
        size = (folder / name).stat().st_size
        if size <= 0 or size != manifest.get(field):
            raise SystemExit("产物与清单不符 " + name)
        if _file_sha256(folder / name) != "sha256:" + manifest.get("sha256", {}).get(name, ""):
            raise SystemExit("SHA256 mismatch: " + name)
    if manifest["full_size"] <= manifest["base_size"]:
        raise SystemExit("公开安装包缺少内置环境")
    import zipfile
    if __package__:
        from .make_installer import verify_base_archive
    else:
        from make_installer import verify_base_archive
    try:
        actual, _ = verify_base_archive(folder / "LinKey-runtime.zip")
        with zipfile.ZipFile(folder / "LinKey-app.zip") as app:
            if app.namelist().count("base.json") != 1:
                raise ValueError("Missing or duplicate app layer")
            expected = json.loads(app.read("base.json"))["layer"]
        if actual != expected or actual != manifest["layer"]:
            raise ValueError("Layer identifiers differ")
    except (ValueError, KeyError, TypeError, zipfile.BadZipFile) as exc:
        raise SystemExit("运行时内容与发行层号不匹配") from exc


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--notes", default="", help="更新说明（写入 latest.json 的 notes）")
    ap.add_argument("--draft", action="store_true", help="创建为草稿（不正式发布）")
    ap.add_argument("--no-portable", action="store_true", help="不上传便携版 zip")
    ap.add_argument(
        "--installer-dir",
        default="",
        help="安装包产物目录（默认 out/installer；磁盘紧张时可指向其他盘）",
    )
    ap.add_argument("--portable-zip", default="", help="便携版 zip 路径（默认 out/LinKey-<版本>-portable-win64.zip）")
    ap.add_argument(
        "--skip-base-upload",
        action="store_true",
        help="基础层层号未变时复用远端已有 runtime zip 与签名，不重签/重传",
    )
    ap.add_argument(
        "--layered-setup",
        action="store_true",
        help="Setup 不含内嵌 runtime，发布页改为提示同时下载基础层 zip",
    )
    args = ap.parse_args()
    if args.layered_setup or args.portable_zip:
        ap.error("只允许发布完整单文件安装包")
    args.no_portable = True

    ver = json.loads(CONF.read_text(encoding="utf-8"))["version"]
    check_router_index()

    # 两种产物：
    #   LinKey-Setup.exe  —— 完整包（内嵌运行时，~1.1GB），Release 页面上给用户下的
    #   LinKey-Update.exe —— 增量包（仅业务层，~69MB），latest.json 指向它
    # 混用会出事：latest.json 指完整包 → 每次更新重下 1GB；
    # 用户手动装 Update 包 → 没有运行环境，启动即崩。
    two_piece_dir = Path(args.installer_dir).resolve() if args.installer_dir else TWO_PIECE_DIR
    verify_release_dir(two_piece_dir, ver)
    if __package__:
        from .license_guard import verify_installers as verify_licenses, build_notices
    else:
        from license_guard import verify_installers as verify_licenses, build_notices
    verify_licenses(two_piece_dir, ver)
    notices = build_notices(two_piece_dir, ver)
    if not args.draft:
        verify_windows_signatures(two_piece_dir)
    full_pkg = two_piece_dir / "LinKey-Setup.exe"
    upd_pkg = two_piece_dir / "LinKey-Update.exe"
    runtime_zip: Path | None = two_piece_dir / "LinKey-runtime.zip"
    if not runtime_zip.is_file():
        runtime_zip = None

    download_pkg, update_pkg = full_pkg, upd_pkg
    portable_zip = None
    sig = sign_file(update_pkg)
    download_sig = sign_file(download_pkg) if download_pkg != update_pkg else sig

    # 分层发布：基础层按层号命名，层号不变时资产同名同大小、发布自动跳过上传。
    # 业务层已嵌进 Setup.exe，不单独上传。
    layers: dict | None = None
    base_sig = None
    meta_path = two_piece_dir / "layers.json"
    if runtime_zip is not None and meta_path.is_file():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if args.skip_base_upload:
            prev_path = ROOT / "out" / "latest.json"
            prev = json.loads(prev_path.read_text(encoding="utf-8")) if prev_path.is_file() else {}
            prev_base = (
                ((prev.get("platforms") or {}).get("windows-x86_64") or {}).get("base") or {}
            )
            base_sig = str(prev_base.get("signature") or "").strip()
            if not (
                str(prev_base.get("url") or "").endswith(base_asset_name(meta["layer"]))
                and base_sig
            ):
                # out/ 被清理后仍允许复用远端同层号基础层签名。
                base_sig = _remote_base_signature(GH(gh_token()), meta["layer"])
            if not base_sig:
                sys.exit(
                    "[错误] --skip-base-upload 找不到同层号基础层签名（本地 out/latest.json 与远端 "
                    f"{BASE_TAG} Release 均无 {base_asset_name(meta['layer'])}.sig），"
                    "请确认远端基础层资产与层号一致，或不使用 --skip-base-upload 重新上传基础层"
                )
            layers = {"layer": meta["layer"], "base_sig": base_sig}
            print(f"      分层：复用已有基础层 {meta['layer']}（--skip-base-upload）")
        else:
            base_sig = sign_file(runtime_zip)
            layers = {
                "layer": meta["layer"],
                "base_sig": base_sig.read_text(encoding="utf-8"),
            }
        print(
            f"      分层：基础层 {meta['layer']}（{meta['base_size'] / 1e9:.2f} GB，"
            f"层号不变则跳过重传）"
        )
    elif runtime_zip is not None:
        print("      [提示] 无 layers.json，按整包 runtime.zip 发布（老布局）")

    # latest.json 指向增量包：它是应用内更新实际下载的东西。
    # 更新包单独放常驻 updates Release，版本 Release 只给用户看一个完整 Setup。
    update_name = f"LinKey-Update-{ver}.exe"
    update_url = f"{base_url_of(UPDATE_TAG)}/{update_name}" if download_pkg != update_pkg else None
    latest = make_latest(
        ver,
        update_pkg,
        sig,
        args.notes or f"LinKey v{ver} 版本更新。",
        layers,
        update_url=update_url,
    )
    portable_sig = None
    if portable_zip is not None:
        portable_sig = sign_file(portable_zip)
    if args.draft:
        print("[4/5] --draft 模式请手动在 GitHub 网页上完成发布（latest.json 已生成于 out/）")
        return

    assets: list[tuple[Path, str]] = [(download_pkg, download_pkg.name)]
    if download_sig is not sig:
        assets.append((download_sig, download_sig.name))
    update_assets: list[tuple[Path, str]] | None = None
    if download_pkg != update_pkg:
        update_assets = [(update_pkg, update_name), (sig, update_name + ".sig")]
    assets.append((notices, notices.name))
    assets.append((latest, latest.name))
    base_assets: list[tuple[Path, str]] = []
    if layers is not None and runtime_zip is not None and not args.skip_base_upload:
        base_name = base_asset_name(layers["layer"])
        base_assets = [
            (runtime_zip, base_name),
            (base_sig, base_name + ".sig"),
        ]
    elif runtime_zip is not None and not args.skip_base_upload:
        assets.append((runtime_zip, runtime_zip.name))
    if portable_zip is not None:
        assets += [(portable_zip, portable_zip.name), (portable_sig, portable_zip.name + ".sig")]

    publish(
        ver,
        assets,
        base_assets,
        args.draft,
        layers=layers,
        notes=args.notes,
        has_portable=portable_zip is not None,
        layered_setup=args.layered_setup,
        update_assets=update_assets,
        download_size_mb=f"{download_pkg.stat().st_size / 1e6:.0f} MB",
    )


if __name__ == "__main__":
    main()
