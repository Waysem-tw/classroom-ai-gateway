"""聊天頁：對話歷史、組 Messages 請求並交給同一個 gateway.handle_call。

送出流程：歷史＋新訊息 → handle_call（預扣、規則、轉送、結算都在那裡）→ 串流原樣轉給瀏覽器，同時重組回覆內容
→ 正常結束才把「使用者訊息＋助理回覆」一起存檔（失敗不留半截，下一輪才不會出現連續兩則 user）
→ 登記沙箱產出的檔案 → 送出自訂事件 gw_done（檔案清單、剩餘額度）。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import AsyncIterator

from fastapi.responses import StreamingResponse

from . import admin, db, files, gateway, ledger
from .admin import SeatCtx

TZ = timezone(timedelta(hours=8))
MAX_CONTINUES = 3      # pause_turn 最多自動續接幾次
SYSTEM_PROMPT = ("你是課堂上的 AI 助教，學生正在上課實作。一律用繁體中文回答，說明清楚、步驟具體。"
                 "需要產出檔案（圖表、Word、PPT、Excel 等）時，用程式執行工具在容器裡建立檔案；"
                 "建立的檔案會自動提供給學生下載，不需要把檔案內容貼在回覆裡。"
                 "學生附上的圖片你可以直接看到；看圖就能回答時直接回答，不需要用程式讀取圖片。")
# 圖片除了放進容器，也附 image 區塊讓 AI 直接看。超過 5 MB 的不附（API 單張圖片上限；
# 聊天頁上傳前已縮到長邊 1568 像素轉 JPEG，正常不會碰到），只放容器
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".gif", ".webp")
IMAGE_MAX_BYTES = 5 * 1024 * 1024


class ChatError(Exception):
    def __init__(self, message_zh: str):
        super().__init__(message_zh)
        self.message_zh = message_zh


def _now() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def sse_event(name: str, data: dict) -> bytes:
    return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")


# ---------------------------------------------------------------- 對話

def create(seat: SeatCtx, model: str | None) -> int:
    pool = seat.pool
    model = model if model in pool.allowed_models else pool.fallback_model
    with db.transaction() as conn:
        cur = conn.execute("INSERT INTO conversations(pool_id, seat_no, title, created_at, model) VALUES (?,?,?,?,?)",
                           (pool.id, seat.seat_no, None, _now(), model))
        return cur.lastrowid


def _conv(seat: SeatCtx, conv_id: int):
    r = db.connect().execute("SELECT * FROM conversations WHERE id=? AND pool_id=? AND seat_no=?",
                             (conv_id, seat.pool.id, seat.seat_no)).fetchone()
    if r is None:
        raise ChatError("找不到這個對話。")
    return r


def list_for(seat: SeatCtx) -> list[dict]:
    rows = db.connect().execute("SELECT id, title, created_at, model FROM conversations WHERE pool_id=? AND seat_no=?"
                                " ORDER BY id DESC", (seat.pool.id, seat.seat_no)).fetchall()
    return [dict(r) for r in rows]


def history(conv_id: int) -> list[dict]:
    return [{"role": r["role"], "content": json.loads(r["content_json"])} for r in db.connect().execute(
        "SELECT role, content_json FROM messages WHERE conv_id=? ORDER BY id", (conv_id,))]


def _file_ids_in(blocks: list[dict]) -> list[str]:
    """回覆裡沙箱產出的檔案 ID（bash_code_execution_output / text_editor 的檔案輸出）。"""
    found = []
    for b in blocks:
        if not str(b.get("type", "")).endswith("_tool_result"):
            continue
        cont = b.get("content")
        items = cont.get("content") if isinstance(cont, dict) else None
        for it in items or []:
            if isinstance(it, dict) and it.get("file_id"):
                found.append(it["file_id"])
    return found


def _search_sources(blocks: list) -> list[dict]:
    """網頁搜尋結果的標題與網址，依出現順序去重；只收 http(s) 網址。"""
    out, seen = [], set()
    for b in blocks:
        if b.get("type") != "web_search_tool_result" or not isinstance(b.get("content"), list):
            continue
        for it in b["content"]:
            url = it.get("url") if isinstance(it, dict) else None
            if not isinstance(url, str) or not url.startswith(("http://", "https://")) or url in seen:
                continue
            seen.add(url)
            out.append({"title": str(it.get("title") or ""), "url": url})
    return out


def view(seat: SeatCtx, conv_id: int) -> dict:
    """給聊天頁顯示用：文字、附檔名稱、程式執行次數、網頁搜尋次數與來源、可下載的產出檔案。

    有網頁搜尋的回覆改顯示「上網搜尋了 N 次」、不顯示程式執行：搜尋工具會自己跑程式過濾結果，
    學生沒叫它跑程式。產出檔案照常顯示。
    """
    conv = _conv(seat, conv_id)
    by_anthropic = {f["anthropic_file_id"]: f for f in files.list_for_conv(seat, conv_id)}
    msgs = []
    seen: set[str] = set()       # 每個檔案只在第一次出現時顯示；容器過期後重新掛回的不再顯示成學生附檔
    for m in history(conv_id):
        parts = []
        blocks = m["content"] if isinstance(m["content"], list) else [{"type": "text", "text": m["content"]}]
        searches = sum(1 for b in blocks if b.get("type") == "server_tool_use" and b.get("name") == "web_search")
        if searches:
            parts.append({"t": "search", "n": searches})
        for b in blocks:
            t = b.get("type")
            if t == "text" and b.get("text") and not is_system_note(b["text"]):
                parts.append({"t": "text", "text": b["text"]})
            elif t == "container_upload" and b.get("file_id") not in seen:
                seen.add(b.get("file_id"))
                f = by_anthropic.get(b.get("file_id"))
                parts.append({"t": "attach", "name": f["filename"] if f else "（檔案）"})
            elif t == "server_tool_use" and b.get("name") == "bash_code_execution" and not searches:
                parts.append({"t": "tool"})
        sources = _search_sources(blocks)
        if sources:
            parts.append({"t": "sources", "items": sources})
        for fid in _file_ids_in(m["content"] if isinstance(m["content"], list) else []):
            f = by_anthropic.get(fid)
            if f:
                seen.add(fid)
                parts.append({"t": "file", "id": f["id"], "name": f["filename"]})
        msgs.append({"role": m["role"], "parts": parts})
    return {"id": conv["id"], "title": conv["title"], "model": conv["model"], "messages": msgs}


def me(seat: SeatCtx) -> dict:
    pool = seat.pool
    rate = admin.usd_twd_rate(pool.teacher_id)
    rem = ledger.remaining(pool.id, seat.seat_no)
    return {"pool_name": pool.name, "student_id": seat.student_id, "remaining_twd": rem.usable / 1e6 * rate,
            "per_seat_twd": pool.per_seat_micro / 1e6 * rate, "models": list(pool.allowed_models),
            "default_model": pool.fallback_model, "upload_limit_mb": pool.upload_limit_mb,
            "code_exec": pool.code_exec, "audit": pool.audit}


# ---------------------------------------------------------------- 串流重組

class Accumulator:
    """把 Anthropic SSE 事件重組回完整的 content blocks（存檔與下一輪送回都要原樣）。"""

    def __init__(self) -> None:
        self.blocks: dict[int, dict] = {}
        self._json: dict[int, str] = {}
        self.stop_reason: str | None = None
        self.container: dict | None = None
        self._buf = b""

    def feed(self, chunk: bytes) -> None:
        self._buf += chunk
        while b"\n\n" in self._buf:
            block, self._buf = self._buf.split(b"\n\n", 1)
            for line in block.split(b"\n"):
                if line.startswith(b"data:"):
                    try:
                        self._event(json.loads(line[5:].strip()))
                    except ValueError:
                        pass

    def _event(self, ev: dict) -> None:
        t = ev.get("type")
        if t == "message_start":
            self.container = (ev.get("message") or {}).get("container") or self.container
        elif t == "content_block_start":
            b = dict(ev.get("content_block") or {})
            if b.get("type") in ("server_tool_use", "tool_use"):
                self._json[ev["index"]] = ""
            self.blocks[ev["index"]] = b
        elif t == "content_block_delta":
            b, d = self.blocks.get(ev["index"]), ev.get("delta") or {}
            if b is None:
                return
            dt = d.get("type")
            if dt == "text_delta":
                b["text"] = b.get("text", "") + d.get("text", "")
            elif dt == "thinking_delta":
                b["thinking"] = b.get("thinking", "") + d.get("thinking", "")
            elif dt == "signature_delta":
                b["signature"] = d.get("signature", "")
            elif dt == "input_json_delta":
                self._json[ev["index"]] = self._json.get(ev["index"], "") + d.get("partial_json", "")
            elif dt == "citations_delta":
                b.setdefault("citations", []).append(d.get("citation"))
        elif t == "content_block_stop":
            i = ev["index"]
            if i in self._json:
                raw = self._json.pop(i)
                try:
                    self.blocks[i]["input"] = json.loads(raw) if raw else {}
                except ValueError:
                    self.blocks[i]["input"] = {}
        elif t == "message_delta":
            d = ev.get("delta") or {}
            self.stop_reason = d.get("stop_reason") or self.stop_reason
            self.container = d.get("container") or ev.get("container") or self.container

    def content(self) -> list[dict]:
        return [self.blocks[i] for i in sorted(self.blocks)]


# ---------------------------------------------------------------- 送出

def _container_usable(conv) -> str | None:
    cid, exp = conv["container_id"], conv["container_expires_at"]
    if not cid or not exp:
        return None
    try:
        if datetime.fromisoformat(exp.replace("Z", "+00:00")) <= datetime.now(timezone.utc) + timedelta(minutes=2):
            return None
    except ValueError:
        return None
    return cid


BUSY_TEXT = "目前使用的人比較多，請等幾秒再送一次。"   # Anthropic 限速時給學生看得懂的中文


async def _error_text(resp) -> str:
    if getattr(resp, "status_code", 0) in (429, 529):
        if not hasattr(resp, "body"):           # 串流回應要把內容讀完，連線才會釋放、帳本才會結算
            async for _ in resp.body_iterator:
                pass
        return BUSY_TEXT
    raw = getattr(resp, "body", None)
    if raw is None:
        raw = b""
        async for c in resp.body_iterator:
            raw += c if isinstance(c, bytes) else c.encode()
    try:
        err = json.loads(raw)
        return err.get("error", {}).get("message") or "請求失敗"
    except ValueError:
        return "請求失敗"


SYSTEM_NOTE_MARK = "［系統說明］"   # 這種文字是給 AI 看的，聊天頁不顯示、稽核不記成學生輸入
MAX_REATTACH = 20


def is_system_note(text: str) -> bool:
    return (text or "").startswith(SYSTEM_NOTE_MARK)


def _reattach_files(seat: SeatCtx, conv_id: int, user_content: list[dict]) -> None:
    """容器過期後新容器是空的，上一輪的檔案不會自動回來。把這個對話仍在保存期限內的檔案
    （學生上傳＋AI 產出，實測產出檔也能再掛）重新以 container_upload 掛進新容器，並附一段系統說明。"""
    already = {b.get("file_id") for b in user_content if b.get("type") == "container_upload"}
    rows = [f for f in files.list_for_conv(seat, conv_id) if f["anthropic_file_id"] not in already][-MAX_REATTACH:]
    if not rows:
        return
    names = "、".join(f["filename"] for f in rows)
    user_content.insert(0, {"type": "text", "text": f"{SYSTEM_NOTE_MARK}先前的程式執行環境已過期，"
                            f"這個對話先前的檔案已重新放到 /files/input/ 底下：{names}。請直接使用這些檔案，不要憑記憶重建資料。"})
    for f in rows:
        user_content.append({"type": "container_upload", "file_id": f["anthropic_file_id"]})


async def send(seat: SeatCtx, conv_id: int, text: str, file_ids: list[int], headers: dict[str, str]
               ) -> AsyncIterator[bytes]:
    conv = _conv(seat, conv_id)
    if not text.strip() and not file_ids:
        yield sse_event("gw_error", {"message": "請輸入訊息。"})
        return
    user_content: list[dict] = []
    rows = [files.get_owned(seat, fid) for fid in file_ids]
    for r in rows:      # 圖片放在文字前面（Anthropic 建議圖先文後）；舊回合的圖照舊隨歷史重送
        if r["filename"].lower().endswith(IMAGE_EXT) and (r["size"] or 0) <= IMAGE_MAX_BYTES:
            user_content.append({"type": "image", "source": {"type": "file", "file_id": r["anthropic_file_id"]}})
    if text.strip():
        user_content.append({"type": "text", "text": text})
    for r in rows:
        user_content.append({"type": "container_upload", "file_id": r["anthropic_file_id"]})
    with db.transaction() as conn:     # 上傳時還沒有對話的檔案，掛到這個對話
        conn.execute(f"UPDATE files SET conv_id=? WHERE conv_id IS NULL AND pool_id=? AND seat_no=? AND id IN "
                     f"({','.join('?' * len(file_ids)) or 'NULL'})", (conv_id, seat.pool.id, seat.seat_no, *file_ids))

    container_id = _container_usable(conv)
    if conv["container_id"] and container_id is None:
        _reattach_files(seat, conv_id, user_content)

    base = history(conv_id) + [{"role": "user", "content": user_content}]
    messages = base
    assistant: list[dict] = []
    container_info = None
    hdrs = {k: v for k, v in headers.items() if k.lower() in ("anthropic-version",)}

    for attempt in range(MAX_CONTINUES + 1):
        body = {"model": conv["model"] or seat.pool.fallback_model, "max_tokens": seat.pool.output_cap,
                "stream": True, "system": SYSTEM_PROMPT, "messages": messages}
        if container_id:
            body["container"] = container_id
        resp = await gateway.handle_call(seat, "/v1/messages", json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                         hdrs, "chat")
        if not isinstance(resp, StreamingResponse) or resp.status_code != 200:
            yield sse_event("gw_error", {"message": await _error_text(resp)})
            return
        acc = Accumulator()
        async for chunk in resp.body_iterator:
            chunk = chunk if isinstance(chunk, bytes) else chunk.encode()
            acc.feed(chunk)
            yield chunk
        if acc.stop_reason is None:
            yield sse_event("gw_error", {"message": "回覆中斷了，這一則沒有存下來，請再送一次。"})
            return
        assistant.extend(acc.content())
        container_info = acc.container or container_info
        if container_info and container_info.get("id"):
            container_id = container_info["id"]
        if acc.stop_reason != "pause_turn":
            break
        # 伺服器端工具跑太久時回 pause_turn：把目前為止的回覆當成最後一則 assistant 送回去，Claude 會接著做
        messages = base + [{"role": "assistant", "content": list(assistant)}]

    title = conv["title"] or (text.strip()[:30] if text.strip() else "檔案分析")
    with db.transaction() as conn:
        conn.execute("INSERT INTO messages(conv_id, role, content_json, created_at) VALUES (?,?,?,?)",
                     (conv_id, "user", json.dumps(user_content, ensure_ascii=False), _now()))
        conn.execute("INSERT INTO messages(conv_id, role, content_json, created_at) VALUES (?,?,?,?)",
                     (conv_id, "assistant", json.dumps(assistant, ensure_ascii=False), _now()))
        conn.execute("UPDATE conversations SET title=?, container_id=?, container_expires_at=? WHERE id=?",
                     (title, container_id, (container_info or {}).get("expires_at") or conv["container_expires_at"],
                      conv_id))
    produced = [await files.register_generated(seat, conv_id, fid) for fid in _file_ids_in(assistant)]
    yield sse_event("gw_done", {"files": produced, "remaining_twd": me(seat)["remaining_twd"], "title": title})
