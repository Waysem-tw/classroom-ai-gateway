"""老師後台 API、學號領取流程、班級密碼、即時用量。"""
import json

import pytest
from fastapi.testclient import TestClient

from app import admin, db, ledger, main, upstream
from conftest import FAKE_KEY


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("DEV_SEED", raising=False)
    with TestClient(main.app) as c:
        yield c


def login(client, teacher):
    r = client.post("/admin/api/login", json={"username": "t1", "password": "pw-12345678"})
    assert r.status_code == 200


POOL = {"name": "週四實作", "client_kind": "chat", "budget_twd": 325, "per_seat_twd": 32.5,
        "allowed_models": ["claude-haiku-5-5"], "fallback_model": "claude-haiku-5-5", "max_students": 3}


def new_pool(client, **kw):
    p = client.post("/admin/api/pools", json={**POOL, **kw}).json()
    return p, p["class_password"]


def claim(client, slug, pw, sid, pin="1234", **kw):
    return client.post(f"/c/{slug}/claim", json={"class_password": pw, "student_id": sid, "pin": pin, **kw})


def token_of(resp):
    return resp.cookies["cls_token"]


def test_admin_requires_login(client):
    assert client.get("/admin/api/me").status_code == 401
    assert client.get("/admin/api/pools").status_code == 401


def test_wrong_password(client, teacher):
    r = client.post("/admin/api/login", json={"username": "t1", "password": "nope"})
    assert r.status_code == 401 and "不正確" in r.json()["error"]


def test_create_pool_converts_twd_with_rate(client, teacher):
    login(client, teacher)
    r = client.post("/admin/api/pools", json=POOL)
    assert r.status_code == 200, r.text
    p = r.json()
    assert p["per_seat_twd"] == pytest.approx(32.5) and p["budget_twd"] == pytest.approx(325)
    row = db.connect().execute("SELECT budget_micro, per_seat_micro FROM pools WHERE id=?", (p["id"],)).fetchone()
    assert (row["budget_micro"], row["per_seat_micro"]) == (10_000_000, 1_000_000)   # 匯率 32.5


def test_class_password_autogen_visible_and_regenerate(client, teacher):
    login(client, teacher)
    p, pw = new_pool(client)
    assert len(pw) == 6 and not set(pw) & set("0O1IL")                       # 排除易混淆字元
    assert client.get("/admin/api/pools").json()[0]["class_password"] == pw   # 老師隨時看得到
    assert "class_password" not in client.get(f"/c/{p['slug']}/info").json()  # 學生端看不到
    tok = token_of(claim(client, p["slug"], pw.lower(), "s1"))
    new_pw = client.post(f"/admin/api/pools/{p['id']}/password", json={}).json()["class_password"]
    assert new_pw != pw
    assert claim(client, p["slug"], pw, "s2").status_code == 400            # 舊密碼不能再領
    assert claim(client, p["slug"], new_pw, "s2").status_code == 200
    assert admin.seat_by_token(tok) is not None                              # 已領取的不受影響
    r = client.post(f"/admin/api/pools/{p['id']}/password", json={"class_password": "ai2026"})
    assert r.json()["class_password"] == "AI2026"


def test_invalid_key_not_stored(client, teacher, monkeypatch):
    login(client, teacher)

    async def bad(key):
        return False
    monkeypatch.setattr(upstream, "verify_key", bad)
    before = db.connect().execute("SELECT key_enc FROM teachers WHERE id=?", (teacher,)).fetchone()["key_enc"]
    r = client.put("/admin/api/key", json={"key": "sk-ant-test-FAKEKEY-invalid"})
    assert r.status_code == 400
    after = db.connect().execute("SELECT key_enc FROM teachers WHERE id=?", (teacher,)).fetchone()["key_enc"]
    assert before == after


def test_key_is_encrypted_and_never_returned(client, teacher):
    login(client, teacher)
    enc = db.connect().execute("SELECT key_enc FROM teachers WHERE id=?", (teacher,)).fetchone()["key_enc"]
    assert FAKE_KEY not in enc
    me = client.get("/admin/api/me").json()
    assert me["has_key"] and FAKE_KEY not in json.dumps(me)
    pools = client.get("/admin/api/pools").text
    assert FAKE_KEY[:12] not in pools


def test_claim_flow(client, teacher):
    login(client, teacher)
    p, pw = new_pool(client)
    info = client.get(f"/c/{p['slug']}/info").json()
    assert info["client_kind"] == "chat" and "password" not in json.dumps(info)
    assert claim(client, p["slug"], "WRONG9", "B111").status_code == 400
    r = claim(client, p["slug"], pw, " b111 ")
    assert r.status_code == 200 and r.json()["student_id"] == "B111"           # 去空白、轉大寫
    assert admin.seat_by_token(token_of(r)).student_id == "B111"
    r2 = claim(client, p["slug"], pw, "B111")                                # 同一學號（不分大小寫）不能再領
    assert r2.status_code == 400 and "已經領取過" in r2.json()["error"]
    assert claim(client, p["slug"], pw, "B999", pin="12").status_code == 400  # 個人密碼格式不對
    assert claim(client, p["slug"], pw, "B1 11").status_code == 400          # 格式不對
    assert claim(client, p["slug"], pw, "B222").status_code == 200
    assert claim(client, p["slug"], pw, "B333").status_code == 200
    r4 = claim(client, p["slug"], pw, "B444")                                # 人數上限 3
    assert r4.status_code == 400 and "人數已滿" in r4.json()["error"]


def test_lookup_then_login_on_second_device(client, teacher):
    """兩步驟；之後用學號＋個人密碼登入，可多台裝置同時使用，不需班級密碼。"""
    login(client, teacher)
    p, pw = new_pool(client)
    assert client.post(f"/c/{p['slug']}/lookup", json={"student_id": " c01 "}).json() == \
        {"student_id": "C01", "registered": False}
    tok1 = token_of(claim(client, p["slug"], pw, "C01", pin="2468"))
    assert client.post(f"/c/{p['slug']}/lookup", json={"student_id": "C01"}).json()["registered"] is True
    client.post(f"/admin/api/pools/{p['id']}/password", json={})            # 老師換了班級密碼也不影響
    r = client.post(f"/c/{p['slug']}/login", json={"student_id": "c01", "pin": "2468"})
    tok2 = token_of(r)
    assert tok1 != tok2 and admin.seat_by_token(tok1).seat_no == admin.seat_by_token(tok2).seat_no
    live = client.get(f"/admin/api/pools/{p['id']}/live").json()
    assert live["seats"][0]["devices"] == 2
    r = client.post(f"/c/{p['slug']}/login", json={"student_id": "NOBODY", "pin": "2468"})
    assert r.status_code == 400 and "還沒有領取" in r.json()["error"]


def test_wrong_pin_locks_after_five(client, teacher):
    login(client, teacher)
    p, pw = new_pool(client)
    claim(client, p["slug"], pw, "D01", pin="1357")
    for i in range(5):
        r = client.post(f"/c/{p['slug']}/login", json={"student_id": "D01", "pin": "0000"})
        assert r.status_code == 400
    assert "鎖定" in r.json()["error"]
    r = client.post(f"/c/{p['slug']}/login", json={"student_id": "D01", "pin": "1357"})   # 正確也進不去
    assert r.status_code == 400 and "10 分鐘" in r.json()["error"]


def test_reset_clears_pin_and_all_devices_then_reclaim_keeps_account(client, teacher):
    login(client, teacher)
    p, pw = new_pool(client)
    tok1 = token_of(claim(client, p["slug"], pw, "E01", pin="1111"))
    tok2 = token_of(client.post(f"/c/{p['slug']}/login", json={"student_id": "E01", "pin": "1111"}))
    seat_no = admin.seat_by_token(tok1).seat_no
    assert client.post(f"/admin/api/pools/{p['id']}/seats/{seat_no}/reset").status_code == 200
    assert admin.seat_by_token(tok1) is None and admin.seat_by_token(tok2) is None     # 所有裝置失效
    assert client.post(f"/c/{p['slug']}/lookup", json={"student_id": "E01"}).json()["registered"] is False
    tok3 = token_of(claim(client, p["slug"], pw, "E01", pin="2222"))
    assert admin.seat_by_token(tok3).seat_no == seat_no                      # 同一個帳號，額度與對話延續
    assert client.post(f"/c/{p['slug']}/login", json={"student_id": "E01", "pin": "1111"}).status_code == 400


def test_lookup_rate_limited_per_ip_and_class(client, teacher):
    """按「IP＋班級」計次、每分鐘 120 次。校園共用 IP 下一班 60 人同時查學號不會被擋，隔壁班各算各的。"""
    login(client, teacher)
    p, _ = new_pool(client)
    q, _ = new_pool(client)
    codes = [client.post(f"/c/{p['slug']}/lookup", json={"student_id": f"X{i}"}).status_code for i in range(121)]
    assert codes[:120] == [200] * 120 and codes[120] == 429
    assert client.post(f"/c/{q['slug']}/lookup", json={"student_id": "X1"}).status_code == 200   # 別班不受影響


def test_chat_cookie_lasts_semester(client, teacher):
    login(client, teacher)
    p, pw = new_pool(client, client_kind="chat")
    r = claim(client, p["slug"], pw, "F01")
    assert f"Max-Age={180 * 86400}" in r.headers["set-cookie"]


def test_delete_seat_frees_slot_and_keeps_usage(client, teacher):
    login(client, teacher)
    p, pw = new_pool(client, max_students=1)
    tok = token_of(claim(client, p["slug"], pw, "TYPO1"))
    seat_no = admin.seat_by_token(tok).seat_no
    r = ledger.reserve(p["id"], seat_no, 100_000)
    ledger.settle(r, 50_000)
    assert claim(client, p["slug"], pw, "REAL1").status_code == 400          # 名額已滿
    assert client.delete(f"/admin/api/pools/{p['id']}/seats/{seat_no}").status_code == 200
    assert admin.seat_by_token(tok) is None                                  # 憑證失效
    assert claim(client, p["slug"], pw, "REAL1").status_code == 200          # 名額釋出
    live = client.get(f"/admin/api/pools/{p['id']}/live").json()
    assert [s["student_id"] for s in live["seats"]] == ["REAL1"]
    assert live["totals"]["spent_twd"] == pytest.approx(0.05 * 32.5)         # 打錯學號用掉的錢仍算在池裡
    from app import reports
    assert reports._labels(p["id"])[seat_no] == "TYPO1（已刪除）"          # 報告與匯出裡會這樣標示


def test_per_student_quota_adjust(client, teacher):
    """老師對個別學生加減額度；累加；全班額度調整時加給保留；不能調到 0 以下。"""
    login(client, teacher)
    p, pw = new_pool(client)                              # 每人 32.5 台幣＝1 美元
    tok = token_of(claim(client, p["slug"], pw, "H1"))
    seat_no = admin.seat_by_token(tok).seat_no
    url = f"/admin/api/pools/{p['id']}/seats/{seat_no}"
    assert client.patch(url, json={"adjust_twd": 32.5}).status_code == 200
    assert ledger.remaining(p["id"], seat_no).seat_micro == 2_000_000
    assert ledger.reserve(p["id"], seat_no, 1_500_000) != "quota"            # 超過原本 1 美元也能預扣
    client.patch(url, json={"adjust_twd": -16.25})                            # 累加：+1 − 0.5 美元
    s = client.get(f"/admin/api/pools/{p['id']}/live").json()["seats"][0]
    assert s["adjust_twd"] == pytest.approx(16.25) and s["limit_twd"] == pytest.approx(48.75)
    client.patch(f"/admin/api/pools/{p['id']}", json={"per_seat_twd": 65})    # 全班改成 2 美元，加給保留
    s = client.get(f"/admin/api/pools/{p['id']}/live").json()["seats"][0]
    assert s["limit_twd"] == pytest.approx(81.25)
    r = client.patch(url, json={"adjust_twd": -1000})
    assert r.status_code == 400 and "低於 0" in r.json()["error"]
    claim(client, p["slug"], pw, "H2")                                        # 其他學生不受影響
    other = [x for x in client.get(f"/admin/api/pools/{p['id']}/live").json()["seats"] if x["student_id"] == "H2"][0]
    assert other["limit_twd"] == pytest.approx(65) and other["adjust_twd"] == 0



def test_audit_pool_requires_ack(client, teacher):
    login(client, teacher)
    p, pw = new_pool(client, audit=True)
    assert client.get(f"/c/{p['slug']}/info").json()["audit"] is True
    r = claim(client, p["slug"], pw, "D1")
    assert r.status_code == 400 and "稽核告知" in r.json()["error"]
    assert claim(client, p["slug"], pw, "D1", audit_ack=True).status_code == 200
    ack = db.connect().execute("SELECT audit_ack_at FROM seats WHERE pool_id=? AND student_id='D1'", (p["id"],)).fetchone()
    assert ack["audit_ack_at"] is not None


def test_chat_claim_sets_cookie(client, teacher):
    login(client, teacher)
    p, pw = new_pool(client, client_kind="chat")
    r = claim(client, p["slug"], pw, "E1")
    assert r.json()["redirect"] == "/chat" and "cls_token" in r.cookies
    assert client.get("/chat").status_code == 200
    assert client.get("/chat/api/me").json()["student_id"] == "E1"



def test_pause_and_quota_update_and_live(client, teacher):
    login(client, teacher)
    p, pw = new_pool(client)
    pid = p["id"]
    tok = token_of(claim(client, p["slug"], pw, "G1"))
    seat_no = admin.seat_by_token(tok).seat_no
    r = ledger.reserve(pid, seat_no, 500_000)
    ledger.settle(r, 200_000)                      # 0.2 美元 = 6.5 台幣
    live = client.get(f"/admin/api/pools/{pid}/live").json()
    s1 = live["seats"][0]
    assert s1["student_id"] == "G1"
    assert s1["spent_twd"] == pytest.approx(6.5) and s1["remaining_twd"] == pytest.approx(26.0)
    assert live["totals"]["spent_twd"] == pytest.approx(6.5)
    client.patch(f"/admin/api/pools/{pid}/seats/{seat_no}", json={"paused": True})
    assert client.get(f"/admin/api/pools/{pid}/live").json()["seats"][0]["paused"] is True
    client.patch(f"/admin/api/pools/{pid}", json={"per_seat_twd": 65})
    assert client.get(f"/admin/api/pools/{pid}/live").json()["seats"][0]["remaining_twd"] == pytest.approx(58.5)
    client.patch(f"/admin/api/pools/{pid}", json={"status": "ended"})
    r = client.patch(f"/admin/api/pools/{pid}", json={"status": "open"})
    assert r.status_code == 400                    # 已結束不能重開


def test_other_teacher_cannot_see_pool(client, teacher):
    login(client, teacher)
    pid = client.post("/admin/api/pools", json=POOL).json()["id"]
    admin.create_teacher("t2", "pw-87654321")
    client.post("/admin/api/login", json={"username": "t2", "password": "pw-87654321"})
    assert client.get(f"/admin/api/pools/{pid}/live").status_code == 404
    assert client.patch(f"/admin/api/pools/{pid}", json={"status": "paused"}).status_code == 404
    assert client.post(f"/admin/api/pools/{pid}/password", json={}).status_code == 404
    assert client.delete(f"/admin/api/pools/{pid}/seats/1").status_code == 404
