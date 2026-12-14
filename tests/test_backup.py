"""每日備份：一致副本、一天一份、保留 30 份、主密鑰跟著走、沒設資料夾就不做。"""
import os
import sqlite3
from datetime import datetime

from app import admin, backup
from conftest import FAKE_KEY


def test_no_backup_dir_does_nothing(monkeypatch):
    monkeypatch.delenv("GATEWAY_BACKUP_DIR", raising=False)
    assert backup.backup_dir() is None and backup.run_once() is None


def test_daily_backup_is_complete_and_restorable(tmp_path, monkeypatch, teacher):
    d = tmp_path / "bk"
    monkeypatch.setenv("GATEWAY_BACKUP_DIR", str(d))
    day = datetime(2026, 11, 29, 3, 0, tzinfo=backup.TZ)
    made = backup.run_once(day)
    assert made == d / "gateway-20261129.db"
    # 備份是可以單獨打開的完整資料庫（含還在 WAL 裡的資料），老師的加密 key 用主密鑰解得開
    conn = sqlite3.connect(made)
    username, key_enc = conn.execute("SELECT username, key_enc FROM teachers").fetchone()
    conn.close()
    assert username == "t1"
    from app.upstream import fernet
    assert fernet().decrypt(key_enc.encode()).decode() == FAKE_KEY
    secret = (d / "gateway_secret.env").read_text(encoding="utf-8")
    assert secret == f"GATEWAY_SECRET={os.environ['GATEWAY_SECRET']}\n"
    assert (d / "README.txt").exists() and not list(d.glob("*.tmp"))
    assert backup.run_once(day) is None                       # 同一天不重做


def test_keeps_latest_30(tmp_path, monkeypatch, teacher):
    d = tmp_path / "bk"
    d.mkdir()
    monkeypatch.setenv("GATEWAY_BACKUP_DIR", str(d))
    for i in range(1, 32):                                     # 10/01～10/31 共 31 份舊備份
        (d / f"gateway-202610{i:02d}.db").write_bytes(b"old")
    backup.run_once(datetime(2026, 11, 29, tzinfo=backup.TZ))
    names = sorted(p.name for p in d.glob("gateway-*.db"))
    assert len(names) == 30 and names[0] == "gateway-20261003.db" and names[-1] == "gateway-20261129.db"
