#!/usr/bin/env python3
"""Minimal Baidu AIP OCR client for textbook pages.

Reuses the credentials already saved by the desktop app:
  - dev app:  %APPDATA%/app.linkey.desktop/data/user/settings/baidu_ocr.json
  - runtime:  %DEEPTUTOR_HOME%/data/user/settings/baidu_ocr.json
  - env:      BAIDU_OCR_API_KEY / BAIDU_OCR_SECRET_KEY

Only the AIP ``accurate`` endpoint (printed text + word boxes) is used here.
Baidu OCR is a paid cloud API; callers should cache page results.
"""

from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

TOKEN_URL = "https://aip.baidubce.com/oauth/2.0/token"
ACCURATE_URL = "https://aip.baidubce.com/rest/2.0/ocr/v1/accurate"
QIANFAN_URL = "https://qianfan.baidubce.com/v2/chat/completions"
QIANFAN_MODEL = "unlimited-ocr-2"
_BLOCK_RE = re.compile(
    r"<BLOCK>\s*([a-zA-Z_]+)(?:\s*<LEVEL(\d+)>)?\s*\[\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\]\s*<FORK>?"
)


def load_baidu_settings(path: str | os.PathLike | None = None) -> dict[str, Any]:
    """Load settings without printing or mutating secrets."""
    candidates: list[Path] = []
    if path:
        candidates.append(Path(path))
    env_path = os.environ.get("BAIDU_OCR_SETTINGS", "").strip()
    if env_path:
        candidates.append(Path(env_path))
    appdata = os.environ.get("APPDATA", "")
    if appdata:
        candidates.append(
            Path(appdata) / "app.linkey.desktop" / "data" / "user" / "settings" / "baidu_ocr.json"
        )
    home = os.environ.get("DEEPTUTOR_HOME", "")
    if home:
        candidates.append(Path(home) / "data" / "user" / "settings" / "baidu_ocr.json")
    candidates.append(Path(__file__).resolve().parent.parent / "vendor" / "DeepTutor" / "data" / "user" / "settings" / "baidu_ocr.json")
    data: dict[str, Any] = {}
    for candidate in candidates:
        if candidate.is_file():
            try:
                loaded = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
                    break
            except (OSError, ValueError):
                continue
    merged = {
        "api_key": str(os.environ.get("BAIDU_OCR_API_KEY", "") or data.get("api_key") or "").strip(),
        "secret_key": str(os.environ.get("BAIDU_OCR_SECRET_KEY", "") or data.get("secret_key") or "").strip(),
        "timeout_s": float(data.get("timeout_s") or 30.0),
        "source": str(next((str(c) for c in candidates if c.is_file()), "")),
    }
    return merged


class BaiduOcrError(RuntimeError):
    pass


def load_qianfan_api_key(path: str | os.PathLike | None = None) -> str:
    """Find an already-configured Qianfan bearer key without logging it."""
    env_key = (
        os.environ.get("QIANFAN_API_KEY", "").strip()
        or os.environ.get("BAIDU_QIANFAN_API_KEY", "").strip()
        or os.environ.get("BAIDU_OCR_API_KEY", "").strip()
    )
    if env_key.startswith("bce-v3/"):
        return env_key
    candidates: list[Path] = []
    if path:
        candidates.append(Path(path))
    if os.environ.get("DEEPTUTOR_HOME"):
        candidates.append(Path(os.environ["DEEPTUTOR_HOME"]) / "data" / "user" / "settings" / "baidu_ocr.json")
        candidates.append(Path(os.environ["DEEPTUTOR_HOME"]) / "data" / "user" / "settings" / "model_catalog.json")
    appdata = os.environ.get("APPDATA", "")
    if appdata:
        base = Path(appdata) / "app.linkey.desktop" / "data" / "user" / "settings"
        candidates.extend([base / "baidu_ocr.json", base / "model_catalog.json"])
    root = Path(__file__).resolve().parent.parent
    for rel in ("data-home", "data-dev-home", "vendor/DeepTutor/data"):
        base = root / rel / "data" / "user" / "settings"
        candidates.extend([base / "baidu_ocr.json", base / "model_catalog.json"])
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if candidate.name == "baidu_ocr.json":
            key = str(data.get("api_key") or "").strip() if isinstance(data, dict) else ""
            if key.startswith("bce-v3/"):
                return key
            continue
        if not isinstance(data, dict):
            continue
        connections = data.get("connections")
        if isinstance(connections, list):
            for conn in connections:
                if not isinstance(conn, dict):
                    continue
                key = str(conn.get("api_key") or conn.get("apiKey") or "").strip()
                if key.startswith("bce-v3/"):
                    provider = str(conn.get("provider") or conn.get("name") or "").lower()
                    if "qianfan" in provider or "baidu" in provider or provider in ("", "auto"):
                        return key
        services = data.get("services")
        if isinstance(services, dict):
            for svc in services.values():
                if not isinstance(svc, dict):
                    continue
                for prof in svc.get("profiles") or []:
                    if not isinstance(prof, dict):
                        continue
                    key = str(prof.get("api_key") or "").strip()
                    name = (str(prof.get("name") or "") + str(prof.get("binding") or "")).lower()
                    if key.startswith("bce-v3/") and ("qianfan" in name or "baidu" in name):
                        return key
    return ""


class QianfanOcr:
    """Qianfan unlimited-ocr-2 client (bearer key, token billed)."""

    def __init__(self, api_key: str, *, model: str = QIANFAN_MODEL, timeout: float = 90.0) -> None:
        if not str(api_key or "").startswith("bce-v3/"):
            raise BaiduOcrError("invalid Qianfan bearer key")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self._request_lock = threading.Lock()
        self._last_request_at = 0.0
        self.min_interval = max(0.0, float(os.environ.get("QIANFAN_OCR_MIN_INTERVAL", "0.05") or 0.05))

    def _pace(self) -> None:
        if self.min_interval <= 0:
            return
        with self._request_lock:
            wait = self.min_interval - (time.monotonic() - self._last_request_at)
            if wait > 0:
                time.sleep(wait)
            self._last_request_at = time.monotonic()

    @staticmethod
    def _image_data_url(image_bytes: bytes) -> str:
        return "data:image/png;base64," + base64.b64encode(image_bytes).decode("ascii")

    def ocr_image(self, image_bytes: bytes, *, retries: int = 4) -> dict[str, Any]:
        payload = json.dumps(
            {
                "model": self.model,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": self._image_data_url(image_bytes)}}
                        ],
                    }
                ],
                "stream": False,
            }
        ).encode("utf-8")
        last_error = ""
        for attempt in range(retries):
            self._pace()
            req = urllib.request.Request(
                QIANFAN_URL,
                data=payload,
                method="POST",
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = json.load(resp)
            except urllib.error.HTTPError as exc:
                body = ""
                try:
                    body = exc.read().decode("utf-8", errors="replace")[:300]
                except Exception:  # noqa: BLE001
                    pass
                last_error = f"HTTP {exc.code} {body}"
                if exc.code in (429, 500, 502, 503, 504):
                    time.sleep(min(20.0, 2.0 * (attempt + 1)))
                    continue
                raise BaiduOcrError(last_error) from exc
            except Exception as exc:  # noqa: BLE001
                last_error = f"{type(exc).__name__}: {exc}"
                time.sleep(min(15.0, 2.0 * (attempt + 1)))
                continue
            if not isinstance(data, dict) or "choices" not in data:
                err = data.get("error") if isinstance(data, dict) else {}
                last_error = f"unexpected response: {str(err or data)[:200]}"
                time.sleep(min(10.0, 1.5 * (attempt + 1)))
                continue
            content = str((data.get("choices") or [{}])[0].get("message", {}).get("content") or "")
            blocks = parse_qianfan_blocks(content)
            if not blocks:
                # Image-only pages return <BLOCK>image... with no text; that is a
                # valid empty page, not an OCR failure.
                if "<BLOCK>" in content or "<PAGE>" in content:
                    return {
                        "blocks": [],
                        "image_only": True,
                        "usage": data.get("usage"),
                        "model": self.model,
                    }
                last_error = f"no blocks parsed (content len={len(content)})"
                time.sleep(min(10.0, 1.5 * (attempt + 1)))
                continue
            return {"blocks": blocks, "usage": data.get("usage"), "model": self.model}
        raise BaiduOcrError(f"Qianfan OCR failed after retries: {last_error}")


def parse_qianfan_blocks(content: str) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for m in _BLOCK_RE.finditer(str(content or "")):
        btype = m.group(1).lower()
        level = int(m.group(2) or 0)
        x1, y1, x2, y2 = (max(0, min(1000, int(m.group(i)))) for i in range(3, 7))
        if x2 <= x1 or y2 <= y1:
            continue
        start = m.end()
        nxt = _BLOCK_RE.search(content, start)
        text = str(content[start:nxt.start() if nxt else len(content)]).replace("<FORK>", "", 1).strip()
        if not text:
            continue
        blocks.append({
            "type": btype,
            **({"level": level} if level else {}),
            "bbox": [round(x1 / 1000, 4), round(y1 / 1000, 4), round((x2 - x1) / 1000, 4), round((y2 - y1) / 1000, 4)],
            "text": text,
        })
    return blocks


class BaiduAipOcr:
    """Thread-safe access_token cache + accurate OCR call."""

    def __init__(self, settings: dict[str, Any], *, timeout: float | None = None) -> None:
        self.api_key = str(settings.get("api_key") or "").strip()
        self.secret_key = str(settings.get("secret_key") or "").strip()
        if not self.api_key or not self.secret_key:
            raise BaiduOcrError("Baidu OCR AK/SK not configured")
        if self.api_key.startswith("bce-v3/"):
            raise BaiduAipError("Qianfan bearer key cannot call AIP accurate endpoint")
        self.timeout = float(timeout or settings.get("timeout_s") or 30.0)
        self._token_value = ""
        self._token_expires = 0.0
        self._lock = threading.Lock()
        self._request_lock = threading.Lock()
        self._last_request_at = 0.0
        self.min_interval = max(0.0, float(os.environ.get("BAIDU_OCR_MIN_INTERVAL", "0.65") or 0.65))

    def _token(self) -> str:
        with self._lock:
            if self._token_value and self._token_expires > time.time() + 300:
                return self._token_value
            query = urllib.parse.urlencode(
                {
                    "grant_type": "client_credentials",
                    "client_id": self.api_key,
                    "client_secret": self.secret_key,
                }
            )
            req = urllib.request.Request(f"{TOKEN_URL}?{query}", method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = json.load(resp)
            except Exception as exc:  # noqa: BLE001
                raise BaiduOcrError(f"access_token request failed: {type(exc).__name__}: {exc}") from exc
            token = str(data.get("access_token") or "")
            if not token:
                raise BaiduOcrError(f"access_token missing: {str(data)[:160]}")
            self._token_value = token
            self._token_expires = time.time() + float(data.get("expires_in") or 2592000)
            return token

    def _drop_token(self) -> None:
        with self._lock:
            self._token_value = ""
            self._token_expires = 0.0

    def _pace(self) -> None:
        if self.min_interval <= 0:
            return
        with self._request_lock:
            now = time.monotonic()
            wait = self.min_interval - (now - self._last_request_at)
            if wait > 0:
                time.sleep(wait)
            self._last_request_at = time.monotonic()

    def ocr_image(self, image_bytes: bytes, *, retries: int = 6) -> dict[str, Any]:
        """Call accurate OCR; retry QPS/token errors with backoff."""
        b64 = base64.b64encode(image_bytes).decode("ascii")
        form = urllib.parse.urlencode(
            {"image": b64, "recognize_granularity": "small"}
        ).encode("utf-8")
        last_error = ""
        for attempt in range(retries):
            self._pace()
            token = self._token()
            req = urllib.request.Request(
                f"{ACCURATE_URL}?access_token={urllib.parse.quote(token)}",
                data=form,
                method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = json.load(resp)
            except urllib.error.HTTPError as exc:
                last_error = f"HTTP {exc.code}"
                if exc.code in (429, 500, 502, 503, 504):
                    time.sleep(min(10.0, 1.0 * (2 ** attempt)))
                    continue
                raise BaiduOcrError(last_error) from exc
            except Exception as exc:  # noqa: BLE001
                last_error = f"{type(exc).__name__}: {exc}"
                time.sleep(min(10.0, 1.0 * (2 ** attempt)))
                continue
            if isinstance(data, dict) and data.get("error_code"):
                code = data.get("error_code")
                msg = str(data.get("error_msg") or "")[:160]
                last_error = f"error_code={code} {msg}"
                if code in (100, 110, 111, 2):
                    self._drop_token()
                    continue
                if code in (17, 18, 19, 3302):
                    time.sleep(min(30.0, 3.0 * (attempt + 1)))
                    continue
                if code == 6:
                    raise BaiduOcrError(f"accurate OCR permission denied (error_code=6): {msg}")
                raise BaiduOcrError(last_error)
            return data if isinstance(data, dict) else {}
        raise BaiduOcrError(f"OCR failed after retries: {last_error}")


class BaiduAipError(BaiduOcrError):
    pass


def lines_from_accurate(data: dict[str, Any]) -> list[dict[str, Any]]:
    lines: list[dict[str, Any]] = []
    for item in data.get("words_result") or []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("words") or "").strip()
        loc = item.get("location") or {}
        if not text:
            continue
        lines.append(
            {
                "text": text,
                "left": float(loc.get("left") or 0),
                "top": float(loc.get("top") or 0),
                "width": float(loc.get("width") or 0),
                "height": float(loc.get("height") or 0),
            }
        )
    return lines


__all__ = [
    "load_baidu_settings",
    "load_qianfan_api_key",
    "BaiduAipOcr",
    "QianfanOcr",
    "BaiduOcrError",
    "lines_from_accurate",
    "parse_qianfan_blocks",
]
