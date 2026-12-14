"""唯一的呼叫入口 handle_call：admit → reserve → upstream → settle → record。

不變量：
  1. 任何送往 Anthropic 的 /v1/messages 呼叫之前都有一筆預扣（count_tokens 不計費，不預扣）。
  2. 不論成功、上游錯誤、串流中斷、客戶端斷線，預扣都會在 finally 結算。
  3. 串流沒有正常結束（收不到 message_stop）時，以預扣金額結算（寧可多算不少算，與 recover_stale 一致）。
"""
from __future__ import annotations

import json
import time
from datetime import date, datetime, timedelta, timezone

import httpx
from fastapi.responses import JSONResponse, Response, StreamingResponse

from . import admin, ledger, policy, pricing, records, upstream
from .admin import SeatCtx

TZ = timezone(timedelta(hours=8))


def anthropic_error(status: int, err_type: str, message: str) -> JSONResponse:
    """Anthropic 的錯誤格式，訊息用中文。"""
    return JSONResponse(status_code=status,
                        content={"type": "error", "error": {"type": err_type, "message": message}})


def _deny_response(seat: SeatCtx, kind: str, reason: str, message: str, model: str | None) -> JSONResponse:
    records.log_usage(seat, kind, model, {}, 0, admin.usd_twd_rate(seat.pool.teacher_id), f"denied:{reason}")
    return anthropic_error(403, "permission_error", message)


def _code_exec_free(body: dict) -> bool:
    """同一請求帶有 web_search／web_fetch（20260209 起）時，程式執行免費。"""
    return any(str(t.get("type", "")).startswith(("web_search_2026", "web_fetch_2026")) for t in body.get("tools") or [])


def _container_runs(body: dict, runs: int) -> list[float]:
    """usage 沒有容器時間（2026-11-27 實測），以執行次數 × 最低計費時間估算；免費時回空清單。"""
    if runs <= 0 or _code_exec_free(body):
        return []
    return [0.0] * runs   # pricing 會把每次補到最低 300 秒


def _actual_cost(model: str, usage: dict, today: date, runs: list[float] | None = None) -> int:
    """容器時間依 prices.toml 的 charge_container 決定是否計入（目前不扣、只記錄 container_seconds）。"""
    if not usage:
        return 0
    return pricing.cost_micro(model, usage, today, container_runs=runs if pricing.charge_container(today) else None)


async def handle_call(seat: SeatCtx, path: str, raw_body: bytes, headers: dict[str, str], kind: str,
                      now: datetime | None = None):
    now = now or datetime.now(TZ)
    try:
        body = json.loads(raw_body or b"{}")
    except ValueError:
        return anthropic_error(400, "invalid_request_error", "請求格式不是有效的 JSON")

    tid = seat.pool.teacher_id
    try:
        approved = await policy.admit(seat, body, kind, now, headers)
    except upstream.KeyMissing:
        message = "老師還沒有設定 API key，請找老師。"
        return anthropic_error(403, "permission_error", message)
    if isinstance(approved, policy.Denial):
        return _deny_response(seat, kind, approved.reason, approved.message_zh, body.get("model"))

    res = ledger.reserve(seat.pool.id, seat.seat_no, approved.max_cost_micro)
    if isinstance(res, str):
        return _deny_response(seat, kind, res, policy._DENY_TEXT[res], approved.model)

    rate = admin.usd_twd_rate(seat.pool.teacher_id)
    today = now.date()
    send_body = json.dumps(approved.body, ensure_ascii=False).encode("utf-8")
    t0 = time.monotonic()
    detail = {"requested_model": body.get("model"), "max_tokens": approved.body.get("max_tokens"),
              "reserved_micro": res.amount_micro, "exact_count": approved.exact_count}

    def finish(usage: dict, status_label: str, actual: int, model: str | None, runs: list[float] | None = None) -> None:
        settled = ledger.settle(res, actual)
        detail["ms"] = round((time.monotonic() - t0) * 1000)
        if runs:
            detail["code_runs"] = len(runs)
        uid = records.log_usage(seat, kind, model or approved.model, usage, settled, rate, status_label,
                                container_seconds=300.0 * len(runs or []), detail=detail)
        if seat.pool.audit:
            records.log_audit(seat, uid, records.user_input_text(body))

    if not approved.body.get("stream"):
        try:
            status, out_h, content = await upstream.send_once(path, send_body, headers, tid)
        except (httpx.HTTPError, upstream.KeyMissing) as e:
            finish({}, "upstream_error", 0, None)
            return anthropic_error(502, "api_error", f"連不到 Anthropic（{type(e).__name__}），請稍後再試")
        usage: dict = {}
        runs: list[float] = []
        if status == 200:
            try:
                parsed = json.loads(content)
                usage = parsed.get("usage") or {}
                n = sum(1 for b in parsed.get("content") or [] if upstream.count_code_run(b))
                runs = _container_runs(approved.body, n)
            except ValueError:
                pass
        finish(usage, "ok" if status == 200 else f"upstream_{status}",
               _actual_cost(approved.model, usage, today, runs), approved.model, runs)
        return Response(content=content, status_code=status, headers=out_h)

    tap = upstream.SSEUsageTap()
    try:
        status, out_h, stream = await upstream.send_stream(path, send_body, headers, tap, tid)
    except (httpx.HTTPError, upstream.KeyMissing) as e:
        finish({}, "upstream_error", 0, None)
        return anthropic_error(502, "api_error", f"連不到 Anthropic（{type(e).__name__}），請稍後再試")

    async def relay():
        completed = False
        try:
            async for chunk in stream:
                yield chunk
            completed = True
        finally:
            usage = tap.usage.raw
            runs = _container_runs(approved.body, tap.code_runs)
            if status != 200:
                finish(usage, f"upstream_{status}", _actual_cost(approved.model, usage, today), tap.model)
            elif completed and tap.stop_reason is not None:
                finish(usage, "ok", _actual_cost(tap.model or approved.model, usage, today, runs), tap.model, runs)
            else:
                finish(usage, "interrupted", res.amount_micro, tap.model, runs)   # 不變量 3

    return StreamingResponse(relay(), status_code=status, headers=out_h,
                             media_type=out_h.get("content-type", "text/event-stream"))
