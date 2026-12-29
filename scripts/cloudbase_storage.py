#!/usr/bin/env python3
"""Direct CloudBase Storage HTTP client (stdlib only).

Replaces spawning the `tcb` CLI for every object download/upload/sign operation.
The CloudBase API key is exchanged for temporary credentials via /capi/credential,
then a gateway access token is fetched with TC3-HMAC-SHA256 and used as Bearer
for the CloudBase gateway storage HTTP API.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse


def _quote_key(key: str) -> str:
    return "/".join(quote(part, safe="!~*'()") for part in str(key).split("/"))


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac_sha256(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def _tc3_authorization(
    secret_id: str,
    secret_key: str,
    method: str,
    host: str,
    path: str,
    query: str,
    headers: dict[str, str],
    body: bytes,
    *,
    service: str = "tcb",
    timestamp: int | None = None,
) -> tuple[str, int]:
    ts = int(timestamp if timestamp is not None else time.time() - 1)
    date = time.strftime("%Y-%m-%d", time.gmtime(ts))
    lower = {k.lower().strip(): str(v).strip().lower() for k, v in headers.items()}
    signed_keys = sorted(lower)
    canonical_headers = "".join(f"{k}:{lower[k]}\n" for k in signed_keys)
    signed_headers = ";".join(signed_keys)
    hashed_payload = _sha256_hex(body)
    canonical_request = (
        f"{method.upper()}\n{path}\n{query}\n"
        f"{canonical_headers}\n{signed_headers}\n{hashed_payload}"
    )
    scope = f"{date}/{service}/tc3_request"
    string_to_sign = (
        f"TC3-HMAC-SHA256\n{ts}\n{scope}\n"
        f"{_sha256_hex(canonical_request.encode('utf-8'))}"
    )
    secret_date = _hmac_sha256(("TC3" + secret_key).encode("utf-8"), date)
    secret_service = _hmac_sha256(secret_date, service)
    secret_signing = _hmac_sha256(secret_service, "tc3_request")
    signature = hmac.new(
        secret_signing, string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    authorization = (
        f"TC3-HMAC-SHA256 Credential={secret_id}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return authorization, ts


class CloudBaseDirectStorage:
    """Thread-safe direct client for CloudBase private storage objects."""

    def __init__(
        self,
        *,
        env_id: str,
        api_key: str,
        bucket: str,
        gateway_url: str = "",
        region: str = "",
        timeout: float = 120.0,
    ) -> None:
        self.env_id = str(env_id or "").strip()
        self.api_key = str(api_key or "").strip()
        self.bucket = str(bucket or "").strip()
        self.gateway_url = (
            str(gateway_url or "").strip().rstrip("/")
            or f"https://{self.env_id}.api.tcloudbasegateway.com"
        )
        parsed = urlparse(self.gateway_url)
        self.gateway_host = parsed.hostname or f"{self.env_id}.api.tcloudbasegateway.com"
        self.region = (
            str(region or "").strip()
            or os.environ.get("TCB_REGION", "").strip()
            or "ap-shanghai"
        )
        self.timeout = float(timeout)
        self._lock = threading.RLock()
        self._credentials: dict[str, Any] | None = None
        self._creds_expire = 0.0
        self._token: str = ""
        self._token_expire = 0.0

    def _redact(self, text: str) -> str:
        raw = str(text or "")
        if self.api_key:
            raw = raw.replace(self.api_key, "***")
        return raw

    def _request(
        self,
        method: str,
        host: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout: float | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPSConnection(host, timeout=float(timeout or self.timeout))
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def _exchange_credentials(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            if self._credentials and self._creds_expire > now + 60:
                return self._credentials
        host = f"{self.env_id}.{self.region}.tcb-api.tencentcloudapi.com"
        body = json.dumps({"env": self.env_id}, separators=(",", ":")).encode("utf-8")
        status, _headers, raw = self._request(
            "POST",
            host,
            "/capi/credential",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            body=body,
            timeout=min(20.0, self.timeout),
        )
        if status != 200:
            raise RuntimeError(
                f"credential exchange HTTP {status}: {self._redact(raw.decode('utf-8', 'replace'))[:200]}"
            )
        payload = json.loads(raw.decode("utf-8"))
        if int(payload.get("code") or 0) != 0:
            raise RuntimeError(
                f"credential exchange failed: {self._redact(str(payload.get('message') or payload.get('msg') or ''))[:200]}"
            )
        data = payload.get("data") or {}
        secret_id = str(data.get("TmpSecretId") or "")
        secret_key = str(data.get("TmpSecretKey") or "")
        token = str(data.get("Token") or "")
        if not secret_id or not secret_key or not token:
            raise RuntimeError("credential exchange returned incomplete payload")
        expires = float(data.get("ExpiredTime") or (now + 1800))
        creds = {"secret_id": secret_id, "secret_key": secret_key, "token": token}
        with self._lock:
            self._credentials = creds
            self._creds_expire = expires
        return creds

    def _fetch_access_token(self) -> str:
        with self._lock:
            now = time.time()
            if self._token and self._token_expire > now + 60:
                return self._token
            creds = self._exchange_credentials()
            path = "/auth/v1/token/clientCredential"
            body = json.dumps({"grant_type": "client_credentials"}, separators=(",", ":")).encode("utf-8")
            auth, ts = _tc3_authorization(
                creds["secret_id"],
                creds["secret_key"],
                "POST",
                self.gateway_host,
                path,
                "",
                {"Host": self.gateway_host, "Content-Type": "application/json"},
                body,
                service="tcb",
            )
            status, _headers, raw = self._request(
                "POST",
                self.gateway_host,
                path,
                headers={
                    "Host": self.gateway_host,
                    "Content-Type": "application/json",
                    "Authorization": f"{auth}, Timestamp={ts}, Token={creds['token']}",
                },
                body=body,
                timeout=min(20.0, self.timeout),
            )
            if status != 200:
                raise RuntimeError(
                    f"access token HTTP {status}: {self._redact(raw.decode('utf-8', 'replace'))[:200]}"
                )
            payload = json.loads(raw.decode("utf-8"))
            token = str(payload.get("access_token") or "")
            if not token:
                raise RuntimeError("access token response missing access_token")
            expires_in = float(payload.get("expires_in") or 3600)
            self._token = token
            self._token_expire = now + max(60.0, expires_in)
            return token

    def _invalidate_token(self) -> None:
        with self._lock:
            self._token = ""
            self._token_expire = 0.0

    def _auth_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        token = self._fetch_access_token()
        headers = {"Authorization": f"Bearer {token}"}
        if extra:
            headers.update(extra)
        return headers

    def download(self, key: str, dest: Path) -> bool:
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f"{dest.name}.download.{os.getpid()}.{threading.get_ident()}")
        tmp.unlink(missing_ok=True)
        url_path = (
            f"/v1/storages/object/authenticated/"
            f"{quote(self.bucket, safe='')}/{_quote_key(key)}"
        )
        try:
            for attempt in range(2):
                headers = self._auth_headers()
                conn = http.client.HTTPSConnection(self.gateway_host, timeout=self.timeout)
                try:
                    conn.request("GET", url_path, headers=headers)
                    resp = conn.getresponse()
                    if resp.status == 401 and attempt == 0:
                        resp.read()
                        self._invalidate_token()
                        continue
                    if resp.status in (403, 404):
                        resp.read()
                        return False
                    if resp.status != 200:
                        detail = self._redact(resp.read().decode("utf-8", "replace"))[:300]
                        raise RuntimeError(f"download {key} HTTP {resp.status}: {detail}")
                    with tmp.open("wb") as fh:
                        while True:
                            chunk = resp.read(1024 * 1024)
                            if not chunk:
                                break
                            fh.write(chunk)
                    os.replace(tmp, dest)
                    return True
                finally:
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass
            return False
        except RuntimeError:
            tmp.unlink(missing_ok=True)
            raise
        except Exception as exc:  # noqa: BLE001
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"download {key} failed: {self._redact(str(exc))[:300]}") from exc

    def upload(
        self,
        src: Path,
        key: str,
        *,
        content_type: str = "application/octet-stream",
        cache_control: str | None = None,
    ) -> None:
        src = Path(src)
        if not src.is_file():
            raise FileNotFoundError(src)
        size = src.stat().st_size
        url_path = (
            f"/v1/storages/object/"
            f"{quote(self.bucket, safe='')}/{_quote_key(key)}"
        )
        cache_header = str(cache_control).strip() if cache_control else "max-age=3600"
        last_detail = ""
        for attempt in range(2):
            headers = self._auth_headers(
                {
                    "Content-Type": str(content_type or "application/octet-stream"),
                    "Content-Length": str(size),
                    "Cache-Control": cache_header,
                    "x-upsert": "true",
                }
            )
            conn = http.client.HTTPSConnection(self.gateway_host, timeout=self.timeout)
            try:
                conn.putrequest("POST", url_path)
                for k, v in headers.items():
                    conn.putheader(k, v)
                conn.endheaders()
                with src.open("rb") as fh:
                    while True:
                        chunk = fh.read(1024 * 1024)
                        if not chunk:
                            break
                        conn.send(chunk)
                resp = conn.getresponse()
                raw = resp.read()
                if resp.status == 401 and attempt == 0:
                    self._invalidate_token()
                    continue
                if 200 <= resp.status < 300:
                    return
                last_detail = self._redact(raw.decode("utf-8", "replace"))[:500]
                raise RuntimeError(f"upload {key} failed HTTP {resp.status}: {last_detail}")
            except RuntimeError:
                raise
            except Exception as exc:  # noqa: BLE001
                last_detail = f"{type(exc).__name__}: {self._redact(str(exc))[:300]}"
                if attempt == 1:
                    raise RuntimeError(f"upload {key} failed: {last_detail}") from exc
            finally:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
        raise RuntimeError(f"upload {key} failed: {last_detail}")

    def sign(self, keys: list[str], expires_in: int = 600) -> dict[str, str]:
        out: dict[str, str] = {}
        clean = [str(k) for k in keys if k]
        for i in range(0, len(clean), 100):
            chunk = clean[i : i + 100]
            url_path = f"/v1/storages/object/sign/{quote(self.bucket, safe='')}"
            body = json.dumps(
                {"expiresIn": int(expires_in), "paths": chunk},
                separators=(",", ":"),
            ).encode("utf-8")
            for attempt in range(2):
                headers = self._auth_headers({"Content-Type": "application/json"})
                status, _hdrs, raw = self._request(
                    "POST",
                    self.gateway_host,
                    url_path,
                    headers=headers,
                    body=body,
                )
                if status == 401 and attempt == 0:
                    self._invalidate_token()
                    continue
                if status != 200:
                    raise RuntimeError(
                        f"sign HTTP {status}: {self._redact(raw.decode('utf-8', 'replace'))[:300]}"
                    )
                items = json.loads(raw.decode("utf-8"))
                if not isinstance(items, list):
                    raise RuntimeError("sign response is not a list")
                for item in items:
                    if not isinstance(item, dict) or item.get("error"):
                        continue
                    key = str(item.get("path") or "")
                    url = str(item.get("fullSignedURL") or item.get("signedURL") or "")
                    if not url:
                        continue
                    if not url.startswith(("http://", "https://")):
                        url = self.gateway_url + ("" if url.startswith("/") else "/") + url
                    if key:
                        out[key] = url
                break
        return out


__all__ = ["CloudBaseDirectStorage"]
