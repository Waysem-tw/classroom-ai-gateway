"""保存期限。

規則：池結束（status=ended，ended_at 有值）後經過 retention_days，刪除該池的學生內容：
稽核紀錄、對話與訊息、上傳檔與沙箱產出檔（兩端都刪）。用量紀錄（不含內容）保留到老師刪除整個池。
到期前 3 天由後台顯示提醒（admin.pool_public 帶 expires_at／days_left）。

刪除順序：先刪檔案（Anthropic 端暫時失敗就留到下一輪重試，本輪不標記 purged），再刪資料庫內容，最後標記 purged_at。
老師刪了 key 或 key 失效時，Anthropic 端的檔案系統已碰不到，不再因此卡住——本地內容照常刪除，
那些檔案記 remote_orphan（留在老師自己的 Anthropic 帳號，後台池頁面顯示數量）。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from . import db, files

TZ = timezone(timedelta(hours=8))
CHECK_INTERVAL_SECONDS = 3600
REMIND_DAYS = 3


def expiry(ended_at: str | None, retention_days: int) -> datetime | None:
    if not ended_at:
        return None
    return datetime.fromisoformat(ended_at) + timedelta(days=retention_days)


async def purge_pool(pool_id: int, teacher_id: int) -> bool:
    """刪除一個池的學生內容。全部成功回傳 True 並標記 purged_at。"""
    conn = db.connect()
    rows = conn.execute("SELECT * FROM files WHERE pool_id=? AND deleted_at IS NULL", (pool_id,)).fetchall()
    all_ok = True
    for r in rows:
        all_ok = await files.delete(teacher_id, r) and all_ok
    if not all_ok:
        return False
    with db.transaction() as conn:
        conn.execute("DELETE FROM audit_entries WHERE usage_id IN (SELECT id FROM usage_records WHERE pool_id=?)",
                     (pool_id,))
        conn.execute("DELETE FROM messages WHERE conv_id IN (SELECT id FROM conversations WHERE pool_id=?)", (pool_id,))
        conn.execute("DELETE FROM conversations WHERE pool_id=?", (pool_id,))
        conn.execute("UPDATE pools SET purged_at=? WHERE id=?",
                     (datetime.now(TZ).isoformat(timespec="seconds"), pool_id))
    return True


async def run_once(now: datetime | None = None) -> dict:
    now = now or datetime.now(TZ)
    done, failed = [], []
    for p in db.connect().execute("SELECT id, teacher_id, ended_at, retention_days FROM pools "
                                  "WHERE status='ended' AND purged_at IS NULL").fetchall():
        exp = expiry(p["ended_at"], p["retention_days"])
        if exp and now >= exp:
            (done if await purge_pool(p["id"], p["teacher_id"]) else failed).append(p["id"])
    return {"purged": done, "failed": failed}


async def loop() -> None:
    while True:
        try:
            result = await run_once()
            if result["purged"] or result["failed"]:
                print(f"retention: {result}")
        except Exception as e:  # 排程不能因單次失敗停掉；錯誤印出、下一輪重試
            print(f"retention error: {type(e).__name__}")
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)
