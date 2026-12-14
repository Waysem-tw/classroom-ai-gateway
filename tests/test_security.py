"""部署安全：主密鑰檢查、安全標頭、匯出檔。"""
import csv
import io
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import main, reports

WEB = Path(__file__).resolve().parents[1] / "app" / "web"


@pytest.mark.parametrize("secret", [None, "", "too-short"])
def test_refuses_to_start_without_valid_secret(monkeypatch, secret):
    """主密鑰是空的時候登入憑證可以偽造，所以不能只是警告。"""
    if secret is None:
        monkeypatch.delenv("GATEWAY_SECRET")
    else:
        monkeypatch.setenv("GATEWAY_SECRET", secret)
    with pytest.raises(RuntimeError, match="GATEWAY_SECRET"):
        with TestClient(main.app):
            pass


def test_security_headers_on_pages_and_errors(teacher):
    with TestClient(main.app) as c:
        for path in ("/admin", "/static/admin.js", "/admin/api/me"):
            h = c.get(path).headers
            assert "script-src 'self'" in h["content-security-policy"]
            assert h["x-frame-options"] == "DENY" and h["x-content-type-options"] == "nosniff"


def test_pages_have_no_inline_script():
    """安全標頭不放行行內腳本，頁面裡有的話功能會直接失效。"""
    for page in WEB.glob("*.html"):
        html = page.read_text(encoding="utf-8")
        assert not re.search(r"<script(?![^>]*\bsrc=)", html), page.name
        assert not re.search(r"\son[a-z]+=", html), page.name
    for js in (WEB / "static").glob("*.js"):
        assert not re.search(r"<[^>]*\son[a-z]+=[\"']", js.read_text(encoding="utf-8")), js.name


def test_csv_neutralises_formulas():
    out = reports._csv([["=HYPERLINK(1)", "@x", "一般文字", 3, "0.5"]], ["a", "b", "c", "d", "e"])
    row = list(csv.reader(io.StringIO(out.decode("utf-8-sig"))))[1]
    assert row == ["'=HYPERLINK(1)", "'@x", "一般文字", "3", "0.5"]
