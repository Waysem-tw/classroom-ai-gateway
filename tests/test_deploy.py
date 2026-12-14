"""放上公開網路前必須成立的事：真實來源 IP、對外網址、老師登入防暴力破解。"""
import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from app import auth, main


def req(host, headers=None, base="http://127.0.0.1:8093/"):
    scope = {"type": "http", "method": "GET", "path": "/", "headers": [(k.lower().encode(), v.encode())
             for k, v in (headers or {}).items()], "client": (host, 12345), "server": ("127.0.0.1", 8093),
             "scheme": "http", "root_path": "", "query_string": b""}
    return Request(scope)


def test_client_ip_ignores_headers_by_default(monkeypatch):
    monkeypatch.delenv("GATEWAY_CLIENT_IP_HEADER", raising=False)
    forged = {"CF-Connecting-IP": "203.0.113.7", "X-Forwarded-For": "1.1.1.1", "X-Real-IP": "2.2.2.2"}
    assert auth.client_ip(req("10.0.5.1", forged)) == "10.0.5.1"     # 沒指定就一個都不信，偽造也繞不過次數限制


def test_client_ip_uses_only_the_configured_header(monkeypatch):
    monkeypatch.setenv("GATEWAY_CLIENT_IP_HEADER", "CF-Connecting-IP")
    assert auth.client_ip(req("10.0.5.1", {"CF-Connecting-IP": "203.0.113.7", "X-Forwarded-For": "1.1.1.1"})) == "203.0.113.7"
    assert auth.client_ip(req("10.0.5.1", {"X-Forwarded-For": "1.1.1.1"})) == "10.0.5.1"          # 沒指定的標頭不採用
    assert auth.client_ip(req("8.8.8.8", {"CF-Connecting-IP": "203.0.113.7"})) == "8.8.8.8"      # 公網直連不採用
    monkeypatch.setenv("GATEWAY_CLIENT_IP_HEADER", "X-Forwarded-For")
    # 前面的值是使用者自己帶來的（可偽造），最後一個才是代理加的
    assert auth.client_ip(req("10.0.5.1", {"X-Forwarded-For": "1.1.1.1, 198.51.100.2"})) == "198.51.100.2"


def test_public_base_uses_env(monkeypatch):
    r = req("10.0.5.1")
    monkeypatch.delenv("GATEWAY_PUBLIC_URL", raising=False)
    assert auth.public_base(r) == "http://127.0.0.1:8093" and not auth.cookies_secure()
    monkeypatch.setenv("GATEWAY_PUBLIC_URL", "https://class.example.edu/")
    assert auth.public_base(r) == "https://class.example.edu" and auth.cookies_secure()


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("DEV_SEED", raising=False)
    with TestClient(main.app) as c:
        yield c


def test_teacher_login_locks_after_ten_fails(client, teacher):
    for _ in range(9):
        assert client.post("/admin/api/login", json={"username": "t1", "password": "x"}).status_code == 401
    main.TEACHER_LOGIN_LIMIT.hits.clear()          # 只測帳號鎖定，不讓每分鐘次數限制先觸發
    assert client.post("/admin/api/login", json={"username": "T1", "password": "x"}).status_code == 401   # 第 10 次（帳號不分大小寫）
    r = client.post("/admin/api/login", json={"username": "t1", "password": "pw-12345678"})
    assert r.status_code == 429 and "15 分鐘" in r.json()["error"]          # 鎖定中，正確密碼也進不去


def test_teacher_login_rate_limited_per_ip(client, teacher):
    codes = [client.post("/admin/api/login", json={"username": f"nobody{i}", "password": "x"}).status_code
             for i in range(11)]
    assert codes[:10] == [401] * 10 and codes[10] == 429



def test_teacher_changes_password_and_other_sessions_logged_out(client, teacher):
    """老師自行改登入密碼：要驗舊密碼、新密碼至少 8 字；改完本裝置維持登入，
    其他裝置舊 cookie 失效，舊密碼不能再登入。帳號不分大小寫。"""
    assert client.post("/admin/api/login", json={"username": "T1", "password": "pw-12345678"}).status_code == 200
    with TestClient(main.app) as other:                     # 另一台裝置
        assert other.post("/admin/api/login", json={"username": "t1", "password": "pw-12345678"}).status_code == 200
        url = "/admin/api/account/password"
        assert client.put(url, json={"old_password": "wrong", "new_password": "new-pass-99"}).status_code == 400
        r = client.put(url, json={"old_password": "pw-12345678", "new_password": "short"})
        assert r.status_code == 400 and "8" in r.json()["error"]
        assert client.put(url, json={"old_password": "pw-12345678", "new_password": "new-pass-99"}).status_code == 200
        assert client.get("/admin/api/me").status_code == 200          # 本裝置換發 cookie，仍登入
        r = other.get("/admin/api/me")
        assert r.status_code == 401 and "密碼已變更" in r.json()["error"]
    main.TEACHER_LOGIN_LIMIT.hits.clear()
    assert client.post("/admin/api/login", json={"username": "t1", "password": "pw-12345678"}).status_code == 401
    assert client.post("/admin/api/login", json={"username": "t1", "password": "new-pass-99"}).status_code == 200


def test_deployer_resets_forgotten_password(client, teacher):
    """老師忘記密碼：部署者在伺服器上重設（不需舊密碼），既有登入失效。"""
    from app import admin
    assert client.post("/admin/api/login", json={"username": "t1", "password": "pw-12345678"}).status_code == 200
    assert admin.reset_teacher_password("T1", "reset-pass-77") is True
    assert client.get("/admin/api/me").status_code == 401
    assert client.post("/admin/api/login", json={"username": "t1", "password": "reset-pass-77"}).status_code == 200
    assert admin.reset_teacher_password("nobody", "reset-pass-77") is False


def test_rename_course(client, teacher):
    client.post("/admin/api/login", json={"username": "t1", "password": "pw-12345678"})
    p = client.post("/admin/api/pools", json={"name": "打錯字的課", "client_kind": "chat", "budget_twd": 100,
                                              "per_seat_twd": 10, "allowed_models": ["claude-haiku-5-5"],
                                              "fallback_model": "claude-haiku-5-5"}).json()
    assert client.patch(f"/admin/api/pools/{p['id']}", json={"name": "週四 AI 實作課"}).status_code == 200
    assert client.get(f"/c/{p['slug']}/info").json()["name"] == "週四 AI 實作課"           # 學生端看到新名稱
    assert client.patch(f"/admin/api/pools/{p['id']}", json={"name": ""}).status_code == 422
