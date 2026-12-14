"""聊天頁與檔案。假的 Anthropic 回應，不花錢。"""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import chat, db, main, pricing
from conftest import make_pool

USAGE = {"input_tokens": 11000, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 500}


def sse(events):
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def code_exec_reply(container_id="container_A"):
    return sse([
        {"type": "message_start", "message": {"model": "claude-haiku-5-5", "usage": {**USAGE, "output_tokens": 1},
                                              "container": None}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "想一下"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig123"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "server_tool_use", "id": "srv_1",
                                                                      "name": "bash_code_execution", "input": {}}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"command":'}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '"python a.py"}'}},
        {"type": "content_block_stop", "index": 1},
        {"type": "content_block_start", "index": 2, "content_block": {
            "type": "bash_code_execution_tool_result", "tool_use_id": "srv_1",
            "content": {"type": "bash_code_execution_result", "stdout": "", "stderr": "", "return_code": 0,
                        "content": [{"type": "bash_code_execution_output", "file_id": "file_OUT1"}]}}},
        {"type": "content_block_stop", "index": 2},
        {"type": "content_block_start", "index": 3, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 3, "delta": {"type": "text_delta", "text": "圖表做好了"}},
        {"type": "content_block_stop", "index": 3},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn", "container": {
            "id": container_id, "expires_at": "2099-01-01T00:00:00Z"}}, "usage": USAGE},
        {"type": "message_stop"}])


@pytest.fixture
def anth(mock_anthropic):
    state = {"messages": [], "uploads": [], "deleted": [], "counts": 0}

    def handler(req: httpx.Request):
        p = req.url.path
        if p == "/v1/messages/count_tokens":
            state["counts"] += 1
            return httpx.Response(200, json={"input_tokens": 12000})
        if p == "/v1/messages":
            state["messages"].append(json.loads(req.content))
            return httpx.Response(200, content=code_exec_reply(), headers={"content-type": "text/event-stream"})
        if p == "/v1/files" and req.method == "POST":
            state["uploads"].append(req.content)
            return httpx.Response(200, json={"id": f"file_UP{len(state['uploads'])}", "filename": "x"})
        if p == "/v1/files/file_OUT1" and req.method == "GET":
            return httpx.Response(200, json={"id": "file_OUT1", "filename": "chart.png", "size_bytes": 1234})
        if p == "/v1/files/file_OUT1/content":
            return httpx.Response(200, content=b"PNGDATA")
        if req.method == "DELETE":
            state["deleted"].append(p)
            return httpx.Response(200, json={})
        return httpx.Response(404, json={})

    mock_anthropic(handler)
    return state


@pytest.fixture
def student(teacher, monkeypatch):
    monkeypatch.delenv("DEV_SEED", raising=False)
    pid = make_pool(teacher, client_kind="chat", per_seat_micro=2_000_000)
    with TestClient(main.app) as c:
        slug = db.connect().execute("SELECT slug FROM pools WHERE id=?", (pid,)).fetchone()["slug"]
        r = c.post(f"/c/{slug}/claim", json={"class_password": "pw", "student_id": "A001", "pin": "1234"})
        assert r.status_code == 200
        c.pid = pid
        yield c


def read_events(resp_text):
    evs = []
    for raw in resp_text.split("\n\n"):
        ev = next((l[7:] for l in raw.split("\n") if l.startswith("event: ")), None)
        data = next((l[6:] for l in raw.split("\n") if l.startswith("data: ")), None)
        if data:
            evs.append((ev, json.loads(data)))
    return evs


def test_accumulator_rebuilds_blocks():
    acc = chat.Accumulator()
    acc.feed(code_exec_reply()[:50])      # 切成碎片餵也要正確
    acc.feed(code_exec_reply()[50:])
    blocks = acc.content()
    assert [b["type"] for b in blocks] == ["thinking", "server_tool_use", "bash_code_execution_tool_result", "text"]
    assert blocks[0]["thinking"] == "想一下" and blocks[0]["signature"] == "sig123"
    assert blocks[1]["input"] == {"command": "python a.py"}
    assert blocks[3]["text"] == "圖表做好了"
    assert acc.stop_reason == "end_turn" and acc.container["id"] == "container_A"
    assert chat._file_ids_in(blocks) == ["file_OUT1"]


def test_send_persists_registers_file_and_charges_container(student, anth):
    c = student
    conv = c.post("/chat/api/conversations", json={"model": "claude-haiku-5-5"}).json()["id"]
    r = c.post(f"/chat/api/conversations/{conv}/send", json={"text": "畫圖"})
    evs = read_events(r.text)
    done = [d for e, d in evs if e == "gw_done"][0]
    assert done["files"][0]["filename"] == "chart.png" and done["title"] == "畫圖"
    sent = anth["messages"][0]
    assert sent["system"].startswith("你是課堂上的 AI 助教")
    assert [t["type"] for t in sent["tools"]] == ["code_execution_20260521"]          # 依池開關注入
    v = c.get(f"/chat/api/conversations/{conv}").json()
    assert [m["role"] for m in v["messages"]] == ["user", "assistant"]
    parts = v["messages"][1]["parts"]
    assert {"t": "tool"} in parts and any(p["t"] == "file" and p["name"] == "chart.png" for p in parts)
    row = db.connect().execute("SELECT cost_micro, container_seconds, client_kind FROM usage_records").fetchone()
    # 容器時間只記錄、不扣款（prices.toml charge_container = false）
    expected = pricing.cost_micro("claude-haiku-5-5", USAGE, __import__("datetime").date.today())
    assert (row["client_kind"], row["container_seconds"], row["cost_micro"]) == ("chat", 300.0, expected)
    # 下載：自己的檔案可以
    fid = done["files"][0]["id"]
    d = c.get(f"/chat/api/files/{fid}")
    assert d.status_code == 200 and d.content == b"PNGDATA" and "chart.png" in d.headers["content-disposition"]


def test_second_turn_reuses_container_and_sends_history(student, anth):
    c = student
    conv = c.post("/chat/api/conversations", json={}).json()["id"]
    c.post(f"/chat/api/conversations/{conv}/send", json={"text": "第一輪"})
    c.post(f"/chat/api/conversations/{conv}/send", json={"text": "第二輪"})
    second = anth["messages"][1]
    assert second["container"] == "container_A"
    assert [m["role"] for m in second["messages"]] == ["user", "assistant", "user"]
    assert second["messages"][1]["content"][0]["signature"] == "sig123"      # thinking 原樣送回


def test_expired_container_reattaches_files(student, anth):
    """容器過期後新容器是空的，要把對話先前的檔案（上傳＋產出）重新掛回去。"""
    c = student
    up = c.post("/chat/api/files", files={"file": ("data.csv", b"a,b\n1,2\n", "text/csv")}).json()
    conv = c.post("/chat/api/conversations", json={}).json()["id"]
    c.post(f"/chat/api/conversations/{conv}/send", json={"text": "畫圖", "file_ids": [up["id"]]})
    with db.transaction() as conn:            # 模擬一週後：容器已過期
        conn.execute("UPDATE conversations SET container_expires_at='2000-01-01T00:00:00Z' WHERE id=?", (conv,))
    c.post(f"/chat/api/conversations/{conv}/send", json={"text": "改成橘色"})
    sent = anth["messages"][-1]
    assert "container" not in sent                                            # 不帶過期的容器
    last = sent["messages"][-1]["content"]
    assert last[0]["type"] == "text" and last[0]["text"].startswith(chat.SYSTEM_NOTE_MARK)
    ids = {b["file_id"] for b in last if b["type"] == "container_upload"}
    assert ids == {"file_UP1", "file_OUT1"}                                   # 上傳＋產出都掛回去
    assert last[1] == {"type": "text", "text": "改成橘色"}
    v = c.get(f"/chat/api/conversations/{conv}").json()
    shown = v["messages"][2]["parts"]                                         # 第二輪的學生訊息
    assert shown == [{"t": "text", "text": "改成橘色"}]                         # 不顯示系統說明，也不重複顯示附檔
    row = db.connect().execute("SELECT input_text FROM audit_entries ORDER BY id DESC LIMIT 1").fetchone()
    assert row is None or "系統說明" not in (row["input_text"] or "")


def test_live_container_does_not_reattach(student, anth):
    c = student
    conv = c.post("/chat/api/conversations", json={}).json()["id"]
    c.post(f"/chat/api/conversations/{conv}/send", json={"text": "第一輪"})
    c.post(f"/chat/api/conversations/{conv}/send", json={"text": "第二輪"})
    last = anth["messages"][-1]["messages"][-1]["content"]
    assert last == [{"type": "text", "text": "第二輪"}]                        # 容器還在，不必重掛


def test_denied_request_leaves_no_half_message(student, anth):
    c = student
    with db.transaction() as conn:
        conn.execute("UPDATE pools SET per_seat_micro=10 WHERE id=?", (c.pid,))
    conv = c.post("/chat/api/conversations", json={}).json()["id"]
    r = c.post(f"/chat/api/conversations/{conv}/send", json={"text": "hi"})
    err = [d for e, d in read_events(r.text) if e == "gw_error"][0]
    assert "額度已用完" in err["message"] and not err["message"].startswith("這不是登入問題")   # 聊天頁不加前綴
    assert c.get(f"/chat/api/conversations/{conv}").json()["messages"] == []


def test_rate_limited_shows_chinese_and_no_charge(student, mock_anthropic):
    def handler(req):
        if req.url.path == "/v1/messages":
            return httpx.Response(429, json={"type": "error", "error": {"type": "rate_limit_error",
                                                                        "message": "Number of requests has exceeded"}})
        return httpx.Response(404, json={})
    mock_anthropic(handler)
    c = student
    conv = c.post("/chat/api/conversations", json={}).json()["id"]
    r = c.post(f"/chat/api/conversations/{conv}/send", json={"text": "hi"})
    err = [d for e, d in read_events(r.text) if e == "gw_error"][0]
    assert err["message"] == chat.BUSY_TEXT
    row = db.connect().execute("SELECT status, cost_micro FROM usage_records ORDER BY id DESC LIMIT 1").fetchone()
    assert (row["status"], row["cost_micro"]) == ("upstream_429", 0)
    assert db.connect().execute("SELECT SUM(reserved_micro) FROM balances").fetchone()[0] == 0   # 預扣已退回
    assert c.get(f"/chat/api/conversations/{conv}").json()["messages"] == []


def test_upload_rules(student, anth):
    c = student
    ok = c.post("/chat/api/files", files={"file": ("data.csv", b"a,b\n1,2\n", "text/csv")})
    assert ok.status_code == 200 and len(anth["uploads"]) == 1
    assert b"expires_in_seconds" in anth["uploads"][0]
    bad = c.post("/chat/api/files", files={"file": ("run.exe", b"MZ", "application/octet-stream")})
    assert bad.status_code == 400 and "不支援" in bad.json()["error"]
    big = c.post("/chat/api/files", files={"file": ("big.csv", b"x" * (10 * 1024 * 1024 + 1), "text/csv")})
    assert big.status_code == 400 and "太大" in big.json()["error"]
    # 上傳的檔案送出時變成 container_upload
    conv = c.post("/chat/api/conversations", json={}).json()["id"]
    c.post(f"/chat/api/conversations/{conv}/send", json={"text": "分析", "file_ids": [ok.json()["id"]]})
    content = anth["messages"][-1]["messages"][-1]["content"]
    assert {"type": "container_upload", "file_id": "file_UP1"} in content


def test_image_upload_is_visible_to_ai(student, anth):
    """圖片附 image 區塊（圖在文字前）＋照舊放容器；非圖片不附；舊回合的圖隨歷史重送。"""
    c = student
    img = c.post("/chat/api/files", files={"file": ("plane.jpg", b"\xff\xd8\xff" + b"0" * 100, "image/jpeg")}).json()
    csv = c.post("/chat/api/files", files={"file": ("data.csv", b"a,b\n1,2\n", "text/csv")}).json()
    conv = c.post("/chat/api/conversations", json={}).json()["id"]
    c.post(f"/chat/api/conversations/{conv}/send", json={"text": "這是什麼飛行器？", "file_ids": [img["id"], csv["id"]]})
    content = anth["messages"][-1]["messages"][-1]["content"]
    assert content == [{"type": "image", "source": {"type": "file", "file_id": "file_UP1"}},
                       {"type": "text", "text": "這是什麼飛行器？"},
                       {"type": "container_upload", "file_id": "file_UP1"},
                       {"type": "container_upload", "file_id": "file_UP2"}]
    assert "直接看到" in anth["messages"][-1]["system"]
    assert anth["counts"] == 0          # count_tokens 不接受檔案來源（真 API 回 400），圖片走固定上限、不去問
    c.post(f"/chat/api/conversations/{conv}/send", json={"text": "再說一次"})
    first_turn = anth["messages"][-1]["messages"][0]["content"]
    assert first_turn[0]["type"] == "image"                                   # 第二輪仍帶著第一輪的圖
    shown = c.get(f"/chat/api/conversations/{conv}").json()["messages"][0]["parts"]
    assert [p for p in shown if p["t"] == "attach"] == [{"t": "attach", "name": "plane.jpg"},
                                                       {"t": "attach", "name": "data.csv"}]   # 圖不重複顯示


def test_oversized_image_goes_to_container_only(student, anth):
    c = student
    big = c.post("/chat/api/files", files={"file": ("huge.png", b"\x89PNG" + b"0" * (6 * 1024 * 1024), "image/png")})
    assert big.status_code == 200
    conv = c.post("/chat/api/conversations", json={}).json()["id"]
    c.post(f"/chat/api/conversations/{conv}/send", json={"text": "看圖", "file_ids": [big.json()["id"]]})
    content = anth["messages"][-1]["messages"][-1]["content"]
    assert [b["type"] for b in content] == ["text", "container_upload"]


def test_image_mime_fixed_from_extension(student, anth):
    c = student
    r = c.post("/chat/api/files", files={"file": ("photo.JPG", b"\xff\xd8\xff", "application/octet-stream")})
    assert r.status_code == 200
    assert b"Content-Type: image/jpeg" in anth["uploads"][-1]


def test_upload_blocked_when_code_exec_off(student, anth):
    c = student
    with db.transaction() as conn:
        conn.execute("UPDATE pools SET code_exec=0 WHERE id=?", (c.pid,))
    r = c.post("/chat/api/files", files={"file": ("data.csv", b"a", "text/csv")})
    assert r.status_code == 400 and "程式執行" in r.json()["error"]


def test_cannot_touch_other_students_files_or_convs(student, anth):
    c = student
    conv = c.post("/chat/api/conversations", json={}).json()["id"]
    r = c.post(f"/chat/api/conversations/{conv}/send", json={"text": "畫圖"})
    fid = [d for e, d in read_events(r.text) if e == "gw_done"][0]["files"][0]["id"]
    slug = db.connect().execute("SELECT slug FROM pools WHERE id=?", (c.pid,)).fetchone()["slug"]
    with TestClient(main.app) as other:
        other.post(f"/c/{slug}/claim", json={"class_password": "pw", "student_id": "A002", "pin": "5678"})
        assert other.get(f"/chat/api/files/{fid}").status_code == 404
        assert other.get(f"/chat/api/conversations/{conv}").status_code == 404
        assert other.post(f"/chat/api/conversations/{conv}/send", json={"text": "x"}).status_code == 400


def web_search_reply():
    """一輪搜尋兩次（第二次結果有重複網址與非 http 網址）、搜尋工具內部跑程式、回覆不帶來源標註。"""
    def search(i, sid, results):
        return [
            {"type": "content_block_start", "index": i, "content_block": {"type": "server_tool_use", "id": sid,
                                                                          "name": "web_search", "input": {}}},
            {"type": "content_block_stop", "index": i},
            {"type": "content_block_start", "index": i + 1, "content_block": {
                "type": "web_search_tool_result", "tool_use_id": sid,
                "content": [{"type": "web_search_result", "title": t, "url": u, "encrypted_content": "x"}
                            for t, u in results]}},
            {"type": "content_block_stop", "index": i + 1}]
    return sse([
        {"type": "message_start", "message": {"model": "claude-haiku-5-5", "usage": {**USAGE, "output_tokens": 1},
                                              "container": None}},
        *search(0, "srv_s1", [("步道公告", "https://a.example/trail"), ("新聞", "https://b.example/n")]),
        {"type": "content_block_start", "index": 2, "content_block": {"type": "server_tool_use", "id": "srv_c1",
                                                                      "name": "bash_code_execution", "input": {}}},
        {"type": "content_block_stop", "index": 2},
        {"type": "content_block_start", "index": 3, "content_block": {
            "type": "bash_code_execution_tool_result", "tool_use_id": "srv_c1",
            "content": {"type": "bash_code_execution_result", "stdout": "", "stderr": "", "return_code": 0,
                        "content": []}}},
        {"type": "content_block_stop", "index": 3},
        *search(4, "srv_s2", [("步道公告", "https://a.example/trail"), ("壞的", "javascript:alert(1)")]),
        {"type": "content_block_start", "index": 6, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 6, "delta": {"type": "text_delta",
                                                              "text": "來源：https://a.example/trail"}},
        {"type": "content_block_stop", "index": 6},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": USAGE},
        {"type": "message_stop"}])


def test_view_shows_search_count_and_sources_not_tool(student, mock_anthropic):
    def handler(req: httpx.Request):
        if req.url.path == "/v1/messages/count_tokens":
            return httpx.Response(200, json={"input_tokens": 12000})
        if req.url.path == "/v1/messages":
            return httpx.Response(200, content=web_search_reply(), headers={"content-type": "text/event-stream"})
        return httpx.Response(404, json={})
    mock_anthropic(handler)
    c = student
    conv = c.post("/chat/api/conversations", json={"model": "claude-haiku-5-5"}).json()["id"]
    c.post(f"/chat/api/conversations/{conv}/send", json={"text": "步道開放嗎？請附來源"})
    parts = c.get(f"/chat/api/conversations/{conv}").json()["messages"][1]["parts"]
    assert parts[0] == {"t": "search", "n": 2}
    assert {"t": "tool"} not in parts                                   # 搜尋內部的程式不顯示
    assert parts[-1] == {"t": "sources", "items": [{"title": "步道公告", "url": "https://a.example/trail"},
                                                   {"title": "新聞", "url": "https://b.example/n"}]}
    assert [p["t"] for p in parts] == ["search", "text", "sources"]


def test_view_without_search_unchanged(student, anth):
    c = student
    conv = c.post("/chat/api/conversations", json={"model": "claude-haiku-5-5"}).json()["id"]
    c.post(f"/chat/api/conversations/{conv}/send", json={"text": "畫圖"})
    parts = c.get(f"/chat/api/conversations/{conv}").json()["messages"][1]["parts"]
    assert {"t": "tool"} in parts and not any(p["t"] in ("search", "sources") for p in parts)
