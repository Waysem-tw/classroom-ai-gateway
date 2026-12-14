"""池的規則：時段、暫停、模型與 effort 改寫、工具注入、輸出上限、預扣上限估算。

產出 ApprovedCall（可以送出）或 Denial（拒絕與中文原因）。只有本模組建立 ApprovedCall。
admit 是 async，因為第二段估算可能要呼叫 count_tokens。
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx

from . import ledger, pricing, upstream
from .admin import Pool, SeatCtx

MIN_OUTPUT_TOKENS = 1024            # 付得起的輸出低於這個量就拒絕
CODE_EXEC_TOOL = {"type": "code_execution_20260521", "name": "code_execution"}
WEB_SEARCH_TYPE = "web_search_20260209"

_DENY_TEXT = {
    "quota": "你本堂課的額度已用完，請找老師。",
    "budget": "本堂課的總預算已用完，請找老師。",
    "seat_paused": "你的使用已被老師暫停，請找老師。",
    "pool_paused": "本堂課目前暫停使用，請等老師恢復。",
    "pool_ended": "本堂課已結束。",
    "model": "本堂課沒有開放可用的模型，請找老師。",
}


@dataclass(frozen=True)
class ApprovedCall:
    seat: SeatCtx
    body: dict                 # 已改寫 model、effort、max_tokens、工具
    model: str
    max_cost_micro: int        # 預扣金額
    exact_count: bool          # 是否走了第二段 count_tokens（測試與紀錄用）


@dataclass(frozen=True)
class Denial:
    reason: str                # quota / budget / out_of_hours / seat_paused / pool_paused / pool_ended / model
    message_zh: str


def _deny(reason: str, extra: str = "") -> Denial:
    return Denial(reason, _DENY_TEXT.get(reason, "") + extra)


def _hhmm(s: str) -> tuple[int, int]:
    h, m = s.split(":")
    return int(h), int(m)


def in_hours(hours: tuple[dict, ...], now: datetime) -> bool:
    """hours 空 = 不限。每段 {"days":[0..6 週一=0], "start":"HH:MM", "end":"HH:MM"}，含 start 不含 end。"""
    if not hours:
        return True
    t = (now.hour, now.minute)
    return any(now.weekday() in w.get("days", range(7)) and _hhmm(w["start"]) <= t < _hhmm(w["end"]) for w in hours)


def next_open(hours: tuple[dict, ...], now: datetime) -> datetime | None:
    for d in range(8):
        day = (now + timedelta(days=d)).replace(second=0, microsecond=0)
        starts = sorted(_hhmm(w["start"]) for w in hours if day.weekday() in w.get("days", range(7)))
        for h, m in starts:
            cand = day.replace(hour=h, minute=m)
            if cand > now:
                return cand
    return None


def rewrite_model(pool: Pool, requested: str | None) -> str:
    """請求的模型不在允許清單就改成替代模型。"""
    req = requested or ""
    if any(req == a or req.startswith(a) for a in pool.allowed_models):
        return req
    return pool.fallback_model


def inject_tools(pool: Pool, body: dict) -> None:
    """依開關注入伺服器端工具。客戶端自己帶的同類工具一律先拿掉。"""
    tools = [t for t in (body.get("tools") or [])
             if not str(t.get("type", "")).startswith(("code_execution", "web_search"))]
    if pool.code_exec:
        tools.append(dict(CODE_EXEC_TOOL))
    if pool.web_search:
        tools.append({"type": WEB_SEARCH_TYPE, "name": "web_search", "max_uses": pool.web_search_max_uses})
    if tools:
        body["tools"] = tools
    else:
        body.pop("tools", None)


async def admit(seat: SeatCtx, body: dict, kind: str, now: datetime,
                headers: dict[str, str] | None = None) -> ApprovedCall | Denial:
    pool = seat.pool
    if pool.status == "ended":
        return _deny("pool_ended")
    if pool.status == "paused":
        return _deny("pool_paused")
    if seat.paused:
        return _deny("seat_paused")
    if not in_hours(pool.hours, now):
        nxt = next_open(pool.hours, now)
        return Denial("out_of_hours", "現在不在開放時段" + (f"，下次開放：{nxt:%m/%d %H:%M}。" if nxt else "。"))

    body = copy.deepcopy(body)
    model = rewrite_model(pool, body.get("model"))
    body["model"] = model
    if pool.effort:
        body.setdefault("output_config", {})["effort"] = pool.effort
    inject_tools(pool, body)

    today = now.date()
    extras = pricing.tool_extras_micro(body, today)
    rem = ledger.remaining(pool.id, seat.seat_no)
    binding = "quota" if rem.seat_micro <= rem.pool_micro else "budget"
    requested_out = int(body.get("max_tokens") or pool.output_cap)

    async def exact_count() -> int | None:
        """第二段：向 Anthropic 取精確值；失敗時回 None，退回第一段估算（寧可擋下，不讓學生看到伺服器錯誤）。"""
        try:
            return await upstream.count_input_tokens(body, headers or {}, pool.teacher_id)
        except (RuntimeError, httpx.HTTPError):
            return None

    exact = False
    in_tok = pricing.input_tokens_upper(body)
    if pricing.needs_exact_count(body):
        n = await exact_count()
        if n is not None:
            in_tok, exact = n, True
    # 「付得起的量」不到 1,024 才拒絕；客戶端自己要的量本來就小於 1,024 時，付得起它要的量即可
    need = min(requested_out, pool.output_cap, MIN_OUTPUT_TOKENS)
    afford = pricing.affordable_output(model, in_tok, extras, rem.usable, today)
    if afford < need and not exact:
        # 第二段：字元估算太保守時，問 Anthropic 精確的輸入量再算一次
        n = await exact_count()
        if n is not None:
            in_tok, exact = n, True
            afford = pricing.affordable_output(model, in_tok, extras, rem.usable, today)
    if afford < need:
        return _deny(binding)
    cap = min(requested_out, pool.output_cap, afford)

    body["max_tokens"] = cap
    th = body.get("thinking") or {}
    if th.get("type") == "enabled" and int(th.get("budget_tokens") or 0) >= cap:
        th["budget_tokens"] = cap - 1  # 思考預算必須小於 max_tokens

    return ApprovedCall(seat=seat, body=body, model=model,
                        max_cost_micro=pricing.max_cost_micro(model, in_tok, cap, extras, today), exact_count=exact)
