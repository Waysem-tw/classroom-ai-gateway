import os
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from cryptography.fernet import Fernet  # noqa: E402

FAKE_KEY = "sk-ant-test-FAKEKEY-0123456789"   # 測試用假 key，絕不用真 key
os.environ["GATEWAY_SECRET"] = Fernet.generate_key().decode()   # 測試專用主密鑰，蓋掉 .env 的值
os.environ.pop("ANTHROPIC_API_KEY", None)
os.environ["RETENTION_LOOP"] = "0"   # 測試裡直接呼叫 retention.run_once，不開背景排程
os.environ.pop("GATEWAY_BACKUP_DIR", None)   # 每日備份只在個別測試裡指定暫存資料夾

from app import admin, db, upstream  # noqa: E402


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def fresh_db(tmp_path):
    db.connect(tmp_path / "test.db")
    from app import main   # 速率限制計數在測試之間歸零
    main.LOOKUP_LIMIT.hits.clear()
    main.LOGIN_LIMIT.hits.clear()
    main.TEACHER_LOGIN_LIMIT.hits.clear()
    main._teacher_fails.clear()
    yield


@pytest.fixture
def teacher():
    tid = admin.create_teacher("t1", "pw-12345678", usd_twd_rate=32.5)
    admin.store_key(tid, FAKE_KEY)
    return tid


def make_pool(teacher_id, **kw):
    args = dict(name="測試池", client_kind="chat", budget_micro=10_000_000, per_seat_micro=2_000_000,
                allowed_models=["claude-haiku-5-5", "claude-sonnet-5-5"], fallback_model="claude-haiku-5-5",
                class_password="pw", max_students=5)
    args.update(kw)
    pid = admin.create_pool(teacher_id, **args)
    return pid


def seat_ctx(pool_id, seat_no=1, token=None):
    tok = admin.issue_seat_token(pool_id, seat_no, token)
    return admin.seat_by_token(tok)


@pytest.fixture
def mock_anthropic(monkeypatch):
    """把 upstream 的 httpx client 換成 MockTransport；handler 由測試指定。"""
    holder = {}

    def install(handler):
        holder["calls"] = []

        def wrapped(request: httpx.Request):
            holder["calls"].append(request)
            return handler(request)

        client = httpx.AsyncClient(transport=httpx.MockTransport(wrapped), base_url=upstream.ANTHROPIC_BASE)
        monkeypatch.setattr(upstream, "_client", client)
        return holder

    return install
