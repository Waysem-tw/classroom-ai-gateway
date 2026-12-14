"""每日備份：把資料庫的一致副本與主密鑰寫到備份資料夾。

- GATEWAY_BACKUP_DIR 指定資料夾，沒設就不做。備份留在同一台主機擋不住硬碟損壞，部署者要再把它複製到別台。
- 每小時檢查一次，當天還沒有備份就做一份 `gateway-YYYYMMDD.db`，保留最近 KEEP 份。
- 用 sqlite3 的 backup API：系統運作中也拿得到一致、完整的單一檔案（資料還在 WAL 裡也包含在內），
  不能直接複製 gateway.db——主檔可能只有幾 KB，資料都在 -wal。
- 主密鑰寫成 `gateway_secret.env`（權限 600），內容變了才重寫。沒有它，備份裡老師的 API key 解不開。
  備份防的是遺失、不是外洩，所以主密鑰跟著備份走；拿到整個備份資料夾的人就解得開老師的 API key，權限要管好。
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import db

TZ = timezone(timedelta(hours=8))
KEEP = 30
CHECK_INTERVAL_SECONDS = 3600
SECRET_FILE = "gateway_secret.env"
README = """課堂 AI gateway 備份（系統每天自動產生，保留最近 {keep} 份）

gateway-YYYYMMDD.db   資料庫的完整副本（老師帳號、加密後的 API key、池、學生、用量、對話紀錄）
gateway_secret.env    主密鑰。沒有它，資料庫裡老師的 API key 解不開；請與資料庫一起保管

學生上傳與 AI 產出的檔案不在這裡：它們存在各老師自己的 Anthropic 帳號。

還原：
1. 停掉服務（容器）。
2. 把要還原的 gateway-YYYYMMDD.db 複製到資料庫的位置，蓋掉原本的 {db_name}
   （同一個資料夾若有 {db_name}-wal、{db_name}-shm，先移走）。
3. .env 遺失時，把 gateway_secret.env 那一行放回 .env（權限設成只有自己能讀）。
4. 重新啟動服務。
"""


def backup_dir() -> Path | None:
    d = os.environ.get("GATEWAY_BACKUP_DIR")
    return Path(d) if d else None


def run_once(now: datetime | None = None) -> Path | None:
    """當天還沒有備份就做一份；回傳新備份路徑（已有或未啟用回 None）。"""
    d = backup_dir()
    if d is None:
        return None
    now = now or datetime.now(TZ)
    d.mkdir(parents=True, exist_ok=True)
    _write_secret(d)
    (d / "README.txt").write_text(README.format(keep=KEEP, db_name=db.db_path().name), encoding="utf-8")
    target = d / f"gateway-{now:%Y%m%d}.db"
    made = None
    if not target.exists():
        tmp = target.with_suffix(".db.tmp")
        dst = sqlite3.connect(tmp)
        try:
            with db._lock:                       # 與應用程式共用連線，備份期間不讓別的寫入插進來
                db.connect().backup(dst)
        finally:
            dst.close()
        os.replace(tmp, target)                  # 寫完才換名，同步軟體不會抓到寫一半的檔
        made = target
    for old in sorted(d.glob("gateway-*.db"))[:-KEEP]:
        old.unlink()
    return made


def _write_secret(d: Path) -> None:
    secret = os.environ.get("GATEWAY_SECRET", "")
    if not secret:
        return
    p = d / SECRET_FILE
    content = f"GATEWAY_SECRET={secret}\n"
    if p.exists() and p.read_text(encoding="utf-8") == content:
        return
    p.write_text(content, encoding="utf-8")
    os.chmod(p, 0o600)


async def loop() -> None:
    while True:
        try:
            made = await asyncio.to_thread(run_once)
            if made:
                print(f"backup: {made.name}")
        except Exception as e:  # 排程不能因單次失敗停掉；只印型別（不印內容，避免路徑以外的資訊外洩）
            print(f"backup error: {type(e).__name__}")
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)
