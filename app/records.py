"""用量紀錄與稽核內容。只新增、不修改；刪除稽核內容只由 retention 負責。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from . import db
from .admin import SeatCtx

TZ = timezone(timedelta(hours=8))


def log_usage(seat: SeatCtx, kind: str, model: str | None, usage: dict, cost_micro: int, usd_twd_rate: float,
              status: str, container_seconds: float = 0.0, detail: dict | None = None) -> int:
    cc = usage.get("cache_creation") or {}
    w5 = cc.get("ephemeral_5m_input_tokens", usage.get("cache_creation_input_tokens", 0) if not cc else 0) or 0
    w1 = cc.get("ephemeral_1h_input_tokens", 0) or 0
    searches = (usage.get("server_tool_use") or {}).get("web_search_requests", 0) or 0
    with db.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO usage_records(ts, pool_id, seat_no, client_kind, model, input_tokens, cache_write_5m,"
            " cache_write_1h, cache_read, output_tokens, container_seconds, web_searches, cost_micro, usd_twd_rate,"
            " status, detail) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (datetime.now(TZ).isoformat(timespec="seconds"), seat.pool.id, seat.seat_no, kind, model,
             usage.get("input_tokens", 0) or 0, w5, w1, usage.get("cache_read_input_tokens", 0) or 0,
             usage.get("output_tokens", 0) or 0, container_seconds, searches, cost_micro, usd_twd_rate, status,
             json.dumps(detail, ensure_ascii=False) if detail else None))
        return cur.lastrowid


def user_input_text(body: dict) -> str | None:
    """取最後一則 user 訊息裡學生打的文字（略過 tool_result 等工具回傳內容）。"""
    for msg in reversed(body.get("messages") or []):
        if msg.get("role") != "user":
            continue
        c = msg.get("content")
        if isinstance(c, str):
            return c
        texts = [b.get("text", "") for b in (c or []) if isinstance(b, dict) and b.get("type") == "text"]
        # 「［系統說明］」開頭的是 gateway 給 AI 的說明（例如容器過期重新掛檔），不是學生輸入
        return "\n".join(t for t in texts if t and not t.startswith("［系統說明］")) or None
    return None


def log_audit(seat: SeatCtx, usage_id: int, input_text: str | None, reply_text: str | None = None) -> None:
    if input_text is None and reply_text is None:
        return
    # 保存期限從「池結束」起算；池還沒結束時先留空，由 retention 在池結束時補上
    with db.transaction() as conn:
        conn.execute("INSERT INTO audit_entries(usage_id, input_text, reply_text, expires_at) VALUES (?,?,?,NULL)",
                     (usage_id, input_text, reply_text))
