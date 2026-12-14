"""保存期限、課後報告、匯出、稽核檢視。假的 Anthropic 回應。"""
import asyncio
import csv
import io
import json
import zipfile
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from app import admin, db, main, retention
from conftest import make_pool
from test_chat import code_exec_reply, read_events

TZ = timezone(timedelta(hours=8))


@pytest.fixture
def anth(mock_anthropic):
    state = {"deleted": [], "fail_delete": False}

    def handler(req: httpx.Request):
        p = req.url.path
        if p == "/v1/messages/count_tokens":
            return httpx.Response(200, json={"input_tokens": 12000})
        if p == "/v1/messages":
            return httpx.Response(200, content=code_exec_reply(), headers={"content-type": "text/event-stream"})
        if p == "/v1/files" and req.method == "POST":
            return httpx.Response(200, json={"id": "file_UP1", "filename": "x"})
        if p == "/v1/files/file_OUT1" and req.method == "GET":
            return httpx.Response(200, json={"id": "file_OUT1", "filename": "chart.png", "size_bytes": 7})
        if p == "/v1/files/file_OUT1/content":
            return httpx.Response(200, content=b"PNGDATA")
        if req.method == "DELETE":
            if state["fail_delete"]:
                return httpx.Response(500, json={})
            state["deleted"].append(p)
            return httpx.Response(200, json={})
        return httpx.Response(404, json={})

    mock_anthropic(handler)
    return state


def setup_chat(teacher, audit=True):
    """建聊天池、學生領座號 1、上傳一檔、送一輪（產出 chart.png）。回傳 (teacher client, pool_id)。"""
    pid = make_pool(teacher, client_kind="chat", audit=audit)
    slug = db.connect().execute("SELECT slug FROM pools WHERE id=?", (pid,)).fetchone()["slug"]
    with TestClient(main.app) as s:
        s.post(f"/c/{slug}/claim", json={"class_password": "pw", "student_id": "B001", "pin": "1234", "audit_ack": True})
        up = s.post("/chat/api/files", files={"file": ("d.csv", b"a,b\n1,2", "text/csv")}).json()
        conv = s.post("/chat/api/conversations", json={}).json()["id"]
        r = s.post(f"/chat/api/conversations/{conv}/send", json={"text": "請畫圖", "file_ids": [up["id"]]})
        assert any(e == "gw_done" for e, _ in read_events(r.text))
    t = TestClient(main.app)
    t.__enter__()
    t.post("/admin/api/login", json={"username": "t1", "password": "pw-12345678"})
    return t, pid


def end_pool_at(pid, when):
    with db.transaction() as conn:
        conn.execute("UPDATE pools SET status='ended', ended_at=? WHERE id=?", (when.isoformat(timespec="seconds"), pid))


def counts(pid):
    c = db.connect()
    return {
        "files_live": c.execute("SELECT COUNT(*) FROM files WHERE pool_id=? AND deleted_at IS NULL", (pid,)).fetchone()[0],
        "messages": c.execute("SELECT COUNT(*) FROM messages WHERE conv_id IN (SELECT id FROM conversations WHERE "
                              "pool_id=?)", (pid,)).fetchone()[0],
        "audit": c.execute("SELECT COUNT(*) FROM audit_entries WHERE usage_id IN (SELECT id FROM usage_records WHERE "
                           "pool_id=?)", (pid,)).fetchone()[0],
        "usage": c.execute("SELECT COUNT(*) FROM usage_records WHERE pool_id=?", (pid,)).fetchone()[0],
    }


def test_retention_purges_content_after_expiry_keeps_usage(teacher, anth):
    t, pid = setup_chat(teacher)
    before = counts(pid)
    assert before["files_live"] == 2 and before["messages"] == 2 and before["audit"] >= 1
    # 還沒到期：不刪
    end_pool_at(pid, datetime.now(TZ) - timedelta(days=29))
    assert asyncio.run(retention.run_once())["purged"] == []
    # 到期（預設 30 天）：刪內容、兩端檔案，保留用量
    end_pool_at(pid, datetime.now(TZ) - timedelta(days=31))
    assert asyncio.run(retention.run_once())["purged"] == [pid]
    after = counts(pid)
    assert after == {"files_live": 0, "messages": 0, "audit": 0, "usage": before["usage"]}
    assert sorted(anth["deleted"]) == ["/v1/files/file_OUT1", "/v1/files/file_UP1"]
    p = t.get("/admin/api/pools").json()[0]
    assert p["purged_at"] is not None
    # 已刪過不重跑
    assert asyncio.run(retention.run_once())["purged"] == []


def test_retention_retries_when_anthropic_delete_fails(teacher, anth):
    t, pid = setup_chat(teacher)
    end_pool_at(pid, datetime.now(TZ) - timedelta(days=31))
    anth["fail_delete"] = True
    r = asyncio.run(retention.run_once())
    assert r == {"purged": [], "failed": [pid]}
    assert counts(pid)["messages"] == 2           # 檔案沒刪成功，內容也先不刪
    anth["fail_delete"] = False
    assert asyncio.run(retention.run_once())["purged"] == [pid]


def test_retention_not_stuck_after_teacher_deletes_key(teacher, anth):
    """老師刪了 key，Anthropic 端檔案系統碰不到——伺服器上的內容照樣到期刪除，檔案記為 orphan、後台顯示數量。"""
    t, pid = setup_chat(teacher)
    assert t.get("/admin/api/me").json()["anthropic_files_left"] == 2          # 刪 key 確認視窗會提醒的數字
    assert t.delete("/admin/api/key").status_code == 200
    me = t.get("/admin/api/me").json()
    assert me["has_key"] is False
    end_pool_at(pid, datetime.now(TZ) - timedelta(days=31))
    assert asyncio.run(retention.run_once())["purged"] == [pid]
    assert counts(pid)["messages"] == 0 and counts(pid)["files_live"] == 0
    assert anth["deleted"] == []                                                # 沒有 key，Anthropic 端沒被呼叫
    assert t.get("/admin/api/pools").json()[0]["orphan_files"] == 2


def test_retention_treats_revoked_key_as_no_access(teacher, anth, mock_anthropic):
    """老師直接在 Console 停用 key（Anthropic 回 401）：同樣不卡住；500 這類暫時錯誤才重試（見上一個測試）。"""
    t, pid = setup_chat(teacher)
    mock_anthropic(lambda req: httpx.Response(401, json={"type": "error", "error": {"type": "authentication_error"}}))
    end_pool_at(pid, datetime.now(TZ) - timedelta(days=31))
    assert asyncio.run(retention.run_once())["purged"] == [pid]
    assert t.get("/admin/api/pools").json()[0]["orphan_files"] == 2


def test_expiry_fields_for_reminder(teacher, anth):
    t, pid = setup_chat(teacher)
    end_pool_at(pid, datetime.now(TZ) - timedelta(days=28))
    p = t.get("/admin/api/pools").json()[0]
    assert p["content_expires_at"] is not None and 1.5 < p["content_days_left"] < 2.5   # 剩約 2 天 → 前端顯示提醒


def test_report_consistent_and_uses_record_rate(teacher, anth):
    t, pid = setup_chat(teacher)
    r1 = t.get(f"/admin/api/pools/{pid}/report").json()
    assert r1["totals"]["consistent"] and r1["totals"]["requests"] >= 1
    assert r1["models"][0]["model"] == "claude-haiku-5-5"
    t.put("/admin/api/rate", json={"usd_twd_rate": 50})
    r2 = t.get(f"/admin/api/pools/{pid}/report").json()
    assert r2["totals"]["cost_twd"] == pytest.approx(r1["totals"]["cost_twd"])   # 改匯率不影響舊紀錄


def test_usage_csv_has_bom_and_rows(teacher, anth):
    t, pid = setup_chat(teacher)
    r = t.get(f"/admin/api/pools/{pid}/export/usage.csv")
    assert r.status_code == 200 and r.content.startswith("﻿".encode())
    rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    assert rows[0][0] == "時間" and len(rows) >= 2


def test_audit_off_hides_content(teacher, anth):
    t, pid = setup_chat(teacher, audit=False)
    assert t.get(f"/admin/api/pools/{pid}/seats/1/audit").status_code == 403
    assert t.get(f"/admin/api/pools/{pid}/export/audit.csv").status_code == 403
    assert t.get(f"/admin/api/pools/{pid}/export/files.zip").status_code == 403
    assert t.get(f"/admin/api/pools/{pid}/export/usage.csv").status_code == 200   # 用量不受稽核開關限制


def test_audit_on_shows_full_conversation_and_files(teacher, anth):
    t, pid = setup_chat(teacher)
    a = t.get(f"/admin/api/pools/{pid}/seats/1/audit").json()
    msgs = a["conversations"][0]["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert msgs[0]["text"] == "請畫圖" and msgs[1]["text"] == "圖表做好了"          # 提問與回覆全文
    rows = list(csv.reader(io.StringIO(t.get(f"/admin/api/pools/{pid}/export/audit.csv").content.decode("utf-8-sig"))))
    assert ["學生", "請畫圖"] == rows[1][3:] and rows[2][3:] == ["AI", "圖表做好了"]
    z = zipfile.ZipFile(io.BytesIO(t.get(f"/admin/api/pools/{pid}/export/files.zip").content))
    names = z.namelist()
    assert any(n.endswith("chart.png") for n in names) and "清單.csv" in names
    assert z.read(next(n for n in names if n.endswith("chart.png"))) == b"PNGDATA"


def test_other_teacher_cannot_export(teacher, anth):
    t, pid = setup_chat(teacher)
    admin.create_teacher("t2", "pw-87654321")
    t.post("/admin/api/login", json={"username": "t2", "password": "pw-87654321"})
    assert t.get(f"/admin/api/pools/{pid}/report").status_code == 404
    assert t.get(f"/admin/api/pools/{pid}/export/usage.csv").status_code == 404
    assert t.get(f"/admin/api/pools/{pid}/seats/1/audit").status_code == 404
