import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app import db, gateway, ledger, pricing
from conftest import FAKE_KEY, make_pool, seat_ctx

TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 11, 27, 10, 0, tzinfo=TZ)
pytestmark = pytest.mark.anyio

USAGE_START = {"input_tokens": 20, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 1}
USAGE_END = {"input_tokens": 20, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 300}


def sse(events):
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


FULL = sse([{"type": "message_start", "message": {"model": "claude-haiku-5-5", "usage": USAGE_START}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hi"}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": USAGE_END},
            {"type": "message_stop"}])
CUT = sse([{"type": "message_start", "message": {"model": "claude-haiku-5-5", "usage": USAGE_START}},
           {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hi"}}])

BODY = json.dumps({"model": "claude-haiku-5-5", "max_tokens": 128000, "stream": True,
                   "messages": [{"role": "user", "content": "說 hi"}]}).encode()
HEADERS = {"authorization": "Bearer student-token", "anthropic-beta": "files-api-2025-04-14",
           "anthropic-version": "2023-06-01", "user-agent": "browser"}


async def drain(resp):
    out = b""
    async for chunk in resp.body_iterator:
        out += chunk if isinstance(chunk, bytes) else chunk.encode()
    return out


def last_usage():
    return db.connect().execute("SELECT * FROM usage_records ORDER BY id DESC LIMIT 1").fetchone()


async def test_normal_stream_settles_actual_cost(teacher, mock_anthropic):
    h = mock_anthropic(lambda req: httpx.Response(200, content=FULL, headers={"content-type": "text/event-stream"}))
    pid = make_pool(teacher)
    seat = seat_ctx(pid)
    resp = await gateway.handle_call(seat, "/v1/messages", BODY, HEADERS, "chat", NOW)
    assert b"hi" in await drain(resp)
    sent = h["calls"][0]
    assert sent.headers["x-api-key"] == FAKE_KEY                        # 用老師 key
    assert "authorization" not in sent.headers                         # 學生憑證不送給 Anthropic
    assert sent.headers["anthropic-beta"] == "files-api-2025-04-14"    # beta 原樣轉送
    assert json.loads(sent.content)["max_tokens"] == 32000              # 改寫成池的輸出上限
    expected = pricing.cost_micro("claude-haiku-5-5", USAGE_END, NOW.date())
    row = last_usage()
    assert (row["status"], row["cost_micro"], row["client_kind"]) == ("ok", expected, "chat")
    assert row["usd_twd_rate"] == 32.5
    rem = ledger.remaining(pid, 1)
    assert rem.seat_micro == 2_000_000 - expected                       # 預扣已換成實際費用


async def test_interrupted_stream_charges_reserved(teacher, mock_anthropic):
    mock_anthropic(lambda req: httpx.Response(200, content=CUT, headers={"content-type": "text/event-stream"}))
    pid = make_pool(teacher)
    resp = await gateway.handle_call(seat_ctx(pid), "/v1/messages", BODY, HEADERS, "chat", NOW)
    await drain(resp)
    row = last_usage()
    reserved = json.loads(row["detail"])["reserved_micro"]
    assert row["status"] == "interrupted" and row["cost_micro"] == reserved


async def test_upstream_error_refunds(teacher, mock_anthropic):
    mock_anthropic(lambda req: httpx.Response(500, json={"type": "error", "error": {"type": "api_error", "message": "x"}}))
    pid = make_pool(teacher)
    resp = await gateway.handle_call(seat_ctx(pid), "/v1/messages", BODY, HEADERS, "chat", NOW)
    await drain(resp)
    assert resp.status_code == 500
    row = last_usage()
    assert (row["status"], row["cost_micro"]) == ("upstream_500", 0)
    assert ledger.remaining(pid, 1).seat_micro == 2_000_000


async def test_network_failure_refunds(teacher, mock_anthropic):
    def boom(req):
        raise httpx.ConnectError("down")
    mock_anthropic(boom)
    pid = make_pool(teacher)
    resp = await gateway.handle_call(seat_ctx(pid), "/v1/messages", BODY, HEADERS, "chat", NOW)
    assert resp.status_code == 502
    assert ledger.remaining(pid, 1).seat_micro == 2_000_000


async def test_quota_denial_is_403_and_no_upstream_call(teacher, mock_anthropic):
    h = mock_anthropic(lambda req: httpx.Response(200, json={"input_tokens": 50}))   # 只給 count_tokens 用
    pid = make_pool(teacher, per_seat_micro=100)
    resp = await gateway.handle_call(seat_ctx(pid), "/v1/messages", BODY, HEADERS, "chat", NOW)
    assert resp.status_code == 403
    err = json.loads(resp.body)["error"]
    assert err["type"] == "permission_error" and "額度已用完" in err["message"]
    assert all("count_tokens" in str(c.url) for c in h["calls"])        # 沒有送出 /v1/messages
    assert last_usage()["status"] == "denied:quota"


async def test_audit_logs_input_when_enabled(teacher, mock_anthropic):
    mock_anthropic(lambda req: httpx.Response(200, content=FULL, headers={"content-type": "text/event-stream"}))
    pid = make_pool(teacher, audit=True)
    resp = await gateway.handle_call(seat_ctx(pid), "/v1/messages", BODY, HEADERS, "chat", NOW)
    await drain(resp)
    row = db.connect().execute("SELECT input_text FROM audit_entries").fetchone()
    assert row["input_text"] == "說 hi"


async def test_key_never_in_records(teacher, mock_anthropic):
    mock_anthropic(lambda req: httpx.Response(200, content=FULL, headers={"content-type": "text/event-stream"}))
    pid = make_pool(teacher, audit=True)
    resp = await gateway.handle_call(seat_ctx(pid), "/v1/messages", BODY, HEADERS, "chat", NOW)
    await drain(resp)
    dump = "\n".join(str(tuple(r)) for t in ("usage_records", "audit_entries", "reservations")
                     for r in db.connect().execute(f"SELECT * FROM {t}"))
    assert FAKE_KEY[:20] not in dump
