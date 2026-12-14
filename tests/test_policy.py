from datetime import datetime, timedelta, timezone

import pytest

from app import admin, db, ledger, policy, upstream
from conftest import make_pool, seat_ctx

TZ = timezone(timedelta(hours=8))
THU_9AM = datetime(2026, 12, 3, 9, 0, tzinfo=TZ)    # 週四 = weekday 3；要晚於單價表生效日
BODY = {"model": "claude-sonnet-5-5", "max_tokens": 128000, "stream": True,
        "messages": [{"role": "user", "content": "hi"}]}


@pytest.fixture
def count_calls(monkeypatch):
    calls = []

    async def fake(body, headers, teacher_id):
        calls.append(body)
        return 50

    monkeypatch.setattr(upstream, "count_input_tokens", fake)
    return calls


pytestmark = pytest.mark.anyio


async def test_out_of_hours_denied_with_next_open(teacher, count_calls):
    pid = make_pool(teacher, hours=[{"days": [3], "start": "10:00", "end": "12:00"}])
    r = await policy.admit(seat_ctx(pid), BODY, "chat", THU_9AM)
    assert isinstance(r, policy.Denial) and r.reason == "out_of_hours"
    assert "12/03 10:00" in r.message_zh
    ok = await policy.admit(seat_ctx(pid, 2), BODY, "chat", THU_9AM.replace(hour=10))
    assert isinstance(ok, policy.ApprovedCall)


async def test_paused_seat_and_pool(teacher, count_calls):
    pid = make_pool(teacher)
    tok = admin.issue_seat_token(pid, 1)
    with db.transaction() as conn:
        conn.execute("UPDATE seats SET paused=1 WHERE pool_id=? AND seat_no=1", (pid,))
    r = await policy.admit(admin.seat_by_token(tok), BODY, "chat", THU_9AM)
    assert r.reason == "seat_paused"
    with db.transaction() as conn:
        conn.execute("UPDATE pools SET status='paused' WHERE id=?", (pid,))
    r = await policy.admit(seat_ctx(pid, 2), BODY, "chat", THU_9AM)
    assert r.reason == "pool_paused"


async def test_model_rewrite_and_effort(teacher, count_calls):
    pid = make_pool(teacher, allowed_models=["claude-haiku-5-5"], fallback_model="claude-haiku-5-5", effort="low")
    r = await policy.admit(seat_ctx(pid), BODY, "chat", THU_9AM)
    assert r.model == "claude-haiku-5-5" and r.body["model"] == "claude-haiku-5-5"
    assert r.body["output_config"]["effort"] == "low"
    assert BODY["model"] == "claude-sonnet-5-5"   # 不改到呼叫端的原始 body


async def test_output_cap_is_min_of_three(teacher, count_calls):
    pid = make_pool(teacher, per_seat_micro=2_000_000, output_cap=32000)
    r = await policy.admit(seat_ctx(pid), BODY, "chat", THU_9AM)
    assert r.body["max_tokens"] == 32000 and not r.exact_count and not count_calls
    small = {**BODY, "max_tokens": 500 + 4000}
    r = await policy.admit(seat_ctx(pid, 2), small, "chat", THU_9AM)
    assert r.body["max_tokens"] == 4500
    # 額度只夠一點點：Sonnet 輸出 $10/M → 0.02 美元約 2,000 token
    pid2 = make_pool(teacher, per_seat_micro=20_000)
    r = await policy.admit(seat_ctx(pid2), BODY, "chat", THU_9AM)
    assert isinstance(r, policy.ApprovedCall) and 1024 <= r.body["max_tokens"] < 2000
    assert r.max_cost_micro <= 20_000


async def test_small_requested_max_tokens_is_allowed(teacher, count_calls):
    # 曾經的 bug：客戶端只要 200 token 時被誤判為付不起
    pid = make_pool(teacher)
    r = await policy.admit(seat_ctx(pid), {**BODY, "max_tokens": 200}, "chat", THU_9AM)
    assert isinstance(r, policy.ApprovedCall) and r.body["max_tokens"] == 200 and not count_calls
    # 額度只夠 300 token 輸出時，要 200 可以、要 2,000 不行
    pid2 = make_pool(teacher, per_seat_micro=3_000 + 1_000)   # 輸入估算約 0.0x 分 + 300 token × $10/M
    small = await policy.admit(seat_ctx(pid2), {**BODY, "max_tokens": 200}, "chat", THU_9AM)
    assert isinstance(small, policy.ApprovedCall)
    big = await policy.admit(seat_ctx(pid2, 2), {**BODY, "max_tokens": 2000}, "chat", THU_9AM)
    assert isinstance(big, policy.Denial)


async def test_tiny_quota_triggers_exact_count_then_denies(teacher, count_calls):
    pid = make_pool(teacher, per_seat_micro=12_000)
    big = {**BODY, "system": "x" * 6000}             # 字元估算約 7,100 token，付不起 1,024 輸出
    r = await policy.admit(seat_ctx(pid), big, "chat", THU_9AM)
    assert len(count_calls) == 1                     # 第二段：精確值 50 token → 付得起
    assert isinstance(r, policy.ApprovedCall) and r.exact_count
    pid2 = make_pool(teacher, per_seat_micro=5_000)
    r = await policy.admit(seat_ctx(pid2), big, "chat", THU_9AM)
    assert isinstance(r, policy.Denial) and r.reason == "quota"


async def test_budget_is_binding_reason(teacher, count_calls):
    pid = make_pool(teacher, per_seat_micro=2_000_000, budget_micro=5_000)
    r = await policy.admit(seat_ctx(pid), BODY, "chat", THU_9AM)
    assert isinstance(r, policy.Denial) and r.reason == "budget"


async def test_chat_pool_injects_tools(teacher, count_calls):
    pid = make_pool(teacher, client_kind="chat", code_exec=True, web_search=True)
    r = await policy.admit(seat_ctx(pid), BODY, "chat", THU_9AM)
    types = [t["type"] for t in r.body["tools"]]
    assert types == [policy.CODE_EXEC_TOOL["type"], policy.WEB_SEARCH_TYPE]
    pid2 = make_pool(teacher, client_kind="chat", code_exec=False, web_search=False)
    r = await policy.admit(seat_ctx(pid2), BODY, "chat", THU_9AM)
    assert "tools" not in r.body
