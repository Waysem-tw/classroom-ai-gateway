"""Anthropic 協定：唯一會解密老師 API key 的模組。

key 由 admin 以 GATEWAY_SECRET 加密後存在 teachers.key_enc，只有本模組解密使用。
不變量：key 不出現在任何回應、紀錄檔或例外訊息中。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import AsyncIterator

import httpx
from cryptography.fernet import Fernet, InvalidToken

from . import db

ANTHROPIC_BASE = "https://api.anthropic.com"
DEFAULT_VERSION = "2023-06-01"

# 只轉送這些客戶端標頭；認證相關標頭一律丟掉
_PASS_HEADERS = ("anthropic-version", "anthropic-beta", "content-type", "accept")

_client: httpx.AsyncClient | None = None


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(base_url=ANTHROPIC_BASE, timeout=httpx.Timeout(600.0, connect=15.0))
    return _client


class KeyMissing(RuntimeError):
    """老師還沒設定 key，或主密鑰換過導致解不開。訊息不含 key。"""


def fernet() -> Fernet:
    secret = os.environ.get("GATEWAY_SECRET", "")
    if not secret:
        raise RuntimeError("GATEWAY_SECRET is not configured")
    return Fernet(secret.encode("ascii"))


def check_secret() -> None:
    try:
        fernet()
    except (RuntimeError, ValueError):
        raise RuntimeError("GATEWAY_SECRET 沒有設定或格式不對，請照安裝說明重新產生") from None


def _teacher_key(teacher_id: int) -> str:
    row = db.connect().execute("SELECT key_enc FROM teachers WHERE id = ?", (teacher_id,)).fetchone()
    if row is None or not row["key_enc"]:
        raise KeyMissing("teacher has no API key")
    try:
        return fernet().decrypt(row["key_enc"].encode("ascii")).decode("utf-8")
    except InvalidToken:
        raise KeyMissing("stored key cannot be decrypted (GATEWAY_SECRET changed?)") from None


def build_headers(client_headers: dict[str, str], teacher_id: int) -> dict[str, str]:
    h = {k: v for k, v in client_headers.items() if k.lower() in _PASS_HEADERS}
    h.setdefault("anthropic-version", DEFAULT_VERSION)
    h.setdefault("content-type", "application/json")
    # 要求不壓縮：串流要原樣轉送並即時解析 usage（httpx 預設會要 gzip）
    h["accept-encoding"] = "identity"
    h["x-api-key"] = _teacher_key(teacher_id)
    return h


async def verify_key(key: str) -> bool:
    """用 GET /v1/models 驗證 key（不計費）。只回傳是否有效，不回傳任何上游內容。"""
    try:
        resp = await _get_client().get("/v1/models", headers={"x-api-key": key, "anthropic-version": DEFAULT_VERSION})
    except httpx.HTTPError:
        return False
    return resp.status_code == 200


@dataclass
class Usage:
    """計費要的 usage，原樣記錄；計價在 pricing。"""
    input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    output_tokens: int = 0
    web_search_requests: int = 0
    raw: dict = field(default_factory=dict)  # 原始 usage 物件，供實測比對

    def absorb(self, u: dict) -> None:
        if not u:
            return
        self.raw.update(u)
        for name in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"):
            v = u.get(name)
            if isinstance(v, int):
                setattr(self, name, v)  # message_delta 的值是累計值，直接覆蓋
        stu = u.get("server_tool_use") or {}
        if isinstance(stu.get("web_search_requests"), int):
            self.web_search_requests = stu["web_search_requests"]


class SSEUsageTap:
    """邊轉送邊解析 SSE，從 message_start／message_delta 取出 usage。"""

    def __init__(self) -> None:
        self.usage = Usage()
        self.model: str | None = None
        self.stop_reason: str | None = None
        self.error: dict | None = None
        self.code_runs = 0          # bash_code_execution 次數（usage 沒有容器時間）
        self.container: dict | None = None
        self._buf = b""

    def feed(self, chunk: bytes) -> None:
        self._buf += chunk
        while b"\n\n" in self._buf:
            block, self._buf = self._buf.split(b"\n\n", 1)
            for line in block.split(b"\n"):
                if line.startswith(b"data:"):
                    self._handle(line[5:].strip())

    def _handle(self, data: bytes) -> None:
        try:
            ev = json.loads(data)
        except ValueError:
            return
        t = ev.get("type")
        if t == "message_start":
            msg = ev.get("message") or {}
            self.model = msg.get("model")
            self.usage.absorb(msg.get("usage") or {})
            self.container = msg.get("container") or self.container
        elif t == "content_block_start":
            if count_code_run(ev.get("content_block") or {}):
                self.code_runs += 1
        elif t == "message_delta":
            self.usage.absorb(ev.get("usage") or {})
            delta = ev.get("delta") or {}
            self.stop_reason = delta.get("stop_reason") or self.stop_reason
            self.container = delta.get("container") or ev.get("container") or self.container
        elif t == "error":
            self.error = ev.get("error")


def count_code_run(block: dict) -> bool:
    return block.get("type") == "server_tool_use" and block.get("name") == "bash_code_execution"


async def send_stream(path: str, body: bytes, client_headers: dict[str, str], tap: SSEUsageTap, teacher_id: int
                      ) -> tuple[int, dict[str, str], AsyncIterator[bytes]]:
    """串流轉送。回傳 (狀態碼, 回應標頭, 位元組迭代器)；迭代過程中把資料餵給 tap。"""
    client = _get_client()
    req = client.build_request("POST", path, content=body, headers=build_headers(client_headers, teacher_id))
    resp = await client.send(req, stream=True)

    async def iterate() -> AsyncIterator[bytes]:
        try:
            # aiter_bytes 而非 aiter_raw：上游若仍回 gzip 會自動解壓（我們不轉送 content-encoding 標頭）
            async for chunk in resp.aiter_bytes():
                tap.feed(chunk)
                yield chunk
        finally:
            await resp.aclose()

    out_headers = {k: v for k, v in resp.headers.items()
                   if k.lower() in ("content-type", "request-id", "anthropic-organization-id")}
    out_headers.pop("anthropic-organization-id", None)  # 不讓學生看到老師的組織 ID
    return resp.status_code, out_headers, iterate()


async def count_input_tokens(body: dict, client_headers: dict[str, str], teacher_id: int) -> int:
    """第二段估算：向 Anthropic 取精確的輸入 token 數。count_tokens 不計費。"""
    keep = {k: body[k] for k in ("model", "system", "messages", "tools", "tool_choice", "thinking") if k in body}
    status, _, content = await send_once("/v1/messages/count_tokens", json.dumps(keep).encode("utf-8"),
                                         client_headers, teacher_id)
    if status != 200:
        raise RuntimeError(f"count_tokens failed with status {status}")
    return int(json.loads(content)["input_tokens"])


# ---------------------------------------------------------------- Files API

FILES_MAX_EXPIRES = 7_776_000   # 90 天，Files API 上限


async def upload_file(teacher_id: int, filename: str, data: bytes, mime: str, expires_seconds: int) -> dict:
    """上傳到老師的 Files API。回傳 Anthropic 的檔案物件（id、filename、size_bytes、expires_at）。"""
    h = build_headers({}, teacher_id)
    h.pop("content-type", None)      # 讓 httpx 自己產生 multipart 邊界
    expires = max(3600, min(expires_seconds, FILES_MAX_EXPIRES))
    resp = await _get_client().post("/v1/files", headers=h, files={"file": (filename, data, mime)},
                                    data={"expires_in_seconds": str(expires)})
    if resp.status_code != 200:
        raise RuntimeError(f"file upload failed with status {resp.status_code}")
    return resp.json()


async def file_metadata(teacher_id: int, file_id: str) -> dict:
    resp = await _get_client().get(f"/v1/files/{file_id}", headers=build_headers({}, teacher_id))
    if resp.status_code != 200:
        raise RuntimeError(f"file metadata failed with status {resp.status_code}")
    return resp.json()


async def download_file(teacher_id: int, file_id: str) -> tuple[int, AsyncIterator[bytes]]:
    client = _get_client()
    req = client.build_request("GET", f"/v1/files/{file_id}/content", headers=build_headers({}, teacher_id))
    resp = await client.send(req, stream=True)

    async def it() -> AsyncIterator[bytes]:
        try:
            async for chunk in resp.aiter_bytes():
                yield chunk
        finally:
            await resp.aclose()

    return resp.status_code, it()


async def delete_file(teacher_id: int, file_id: str) -> str:
    """刪除老師帳號下的檔案。回傳：
    "deleted"   成功，或已經不存在（404）；
    "no_access" 系統沒辦法再碰到這個檔案——老師刪了 key、key 被停用（401/403），重試也不會好；
    "failed"    暫時性失敗（網路、5xx、限速），下次重試。"""
    try:
        resp = await _get_client().delete(f"/v1/files/{file_id}", headers=build_headers({}, teacher_id))
    except KeyMissing:
        return "no_access"
    except httpx.HTTPError:
        return "failed"
    if resp.status_code in (200, 204, 404):
        return "deleted"
    return "no_access" if resp.status_code in (401, 403) else "failed"


async def send_once(path: str, body: bytes, client_headers: dict[str, str], teacher_id: int
                    ) -> tuple[int, dict[str, str], bytes]:
    """非串流轉送（count_tokens 與 stream=false 的請求）。"""
    client = _get_client()
    resp = await client.post(path, content=body, headers=build_headers(client_headers, teacher_id))
    out_headers = {k: v for k, v in resp.headers.items() if k.lower() in ("content-type", "request-id")}
    return resp.status_code, out_headers, resp.content
