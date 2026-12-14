"""檔案：學生上傳、沙箱產出、下載轉送、刪除。

檔案本體存在老師的 Anthropic 帳號（Files API）；本模組只存中繼資料（files 表），是刪除的唯一入口。
上傳可設 expires_in_seconds；沙箱產出的檔案 expires_at 為空、不會自己過期，必須由 retention 刪。
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from fastapi.responses import JSONResponse, StreamingResponse

from . import db, upstream
from .admin import SeatCtx

TZ = timezone(timedelta(hours=8))
ALLOWED_EXT = {".csv", ".xlsx", ".xls", ".json", ".xml", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".txt", ".md",
               ".py", ".js", ".html", ".css", ".pdf", ".docx", ".pptx"}
IMAGE_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif",
              ".webp": "image/webp"}


class FileError(Exception):
    def __init__(self, message_zh: str):
        super().__init__(message_zh)
        self.message_zh = message_zh


def _now() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def safe_name(name: str) -> str:
    base = os.path.basename((name or "").replace("\\", "/")).strip()
    if not base or base in (".", ".."):
        raise FileError("檔名不正確。")
    return base[:120]


async def upload(seat: SeatCtx, conv_id: int | None, filename: str, data: bytes, mime: str) -> dict:
    pool = seat.pool
    if not pool.code_exec:
        raise FileError("這堂課沒有開啟程式執行工具，不能上傳檔案（上傳的檔案要靠它來讀）。")
    name = safe_name(filename)
    ext = os.path.splitext(name)[1].lower()
    if ext not in ALLOWED_EXT:
        raise FileError(f"不支援這種檔案（{ext or '無副檔名'}）。可以上傳：CSV、Excel、JSON、圖片、文字檔、PDF、Word、PPT。")
    if ext in IMAGE_MIME and not (mime or "").startswith("image/"):
        mime = IMAGE_MIME[ext]   # 瀏覽器偶爾送 application/octet-stream；圖片要附 image 區塊，類型必須是圖片
    limit = pool.upload_limit_mb * 1024 * 1024
    if len(data) > limit:
        raise FileError(f"檔案太大（{len(data) / 1048576:.1f} MB），上限是 {pool.upload_limit_mb} MB。")
    # 上傳端先設最長 90 天到期當保險；實際由 retention 在池結束後保存天數到期時刪除
    meta = await upstream.upload_file(pool.teacher_id, name, data, mime or "application/octet-stream",
                                      upstream.FILES_MAX_EXPIRES)
    with db.transaction() as conn:
        cur = conn.execute("INSERT INTO files(pool_id, seat_no, conv_id, source, filename, size, anthropic_file_id,"
                           " expires_at) VALUES (?,?,?,?,?,?,?,NULL)",
                           (pool.id, seat.seat_no, conv_id, "upload", name, len(data), meta["id"]))
        return {"id": cur.lastrowid, "filename": name, "size": len(data)}


async def register_generated(seat: SeatCtx, conv_id: int, anthropic_file_id: str) -> dict:
    """登記沙箱產出的檔案（重複登記回傳既有那筆）。"""
    conn = db.connect()
    r = conn.execute("SELECT id, filename, size FROM files WHERE anthropic_file_id=? AND pool_id=?",
                     (anthropic_file_id, seat.pool.id)).fetchone()
    if r:
        return {"id": r["id"], "filename": r["filename"], "size": r["size"]}
    try:
        meta = await upstream.file_metadata(seat.pool.teacher_id, anthropic_file_id)
        name, size = safe_name(meta.get("filename") or "output"), meta.get("size_bytes")
    except (RuntimeError, FileError):
        name, size = "output", None
    with db.transaction() as conn:
        cur = conn.execute("INSERT INTO files(pool_id, seat_no, conv_id, source, filename, size, anthropic_file_id,"
                           " expires_at) VALUES (?,?,?,?,?,?,?,NULL)",
                           (seat.pool.id, seat.seat_no, conv_id, "generated", name, size, anthropic_file_id))
        return {"id": cur.lastrowid, "filename": name, "size": size}


def get_owned(seat: SeatCtx, file_id: int):
    r = db.connect().execute("SELECT * FROM files WHERE id=? AND pool_id=? AND seat_no=? AND deleted_at IS NULL",
                             (file_id, seat.pool.id, seat.seat_no)).fetchone()
    if r is None:
        raise FileError("找不到這個檔案（可能已過保存期限被刪除）。")
    return r


def anthropic_id_of(seat: SeatCtx, file_id: int) -> str:
    return get_owned(seat, file_id)["anthropic_file_id"]


def list_for_conv(seat: SeatCtx, conv_id: int) -> list[dict]:
    rows = db.connect().execute("SELECT id, source, filename, size, anthropic_file_id FROM files WHERE pool_id=? AND "
                                "seat_no=? AND conv_id=? AND deleted_at IS NULL ORDER BY id",
                                (seat.pool.id, seat.seat_no, conv_id)).fetchall()
    return [dict(r) for r in rows]


async def download(seat: SeatCtx, file_id: int):
    r = get_owned(seat, file_id)
    if r["source"] != "generated":
        raise FileError("上傳的檔案不能從這裡下載（Anthropic 不提供下載）。")
    status, it = await upstream.download_file(seat.pool.teacher_id, r["anthropic_file_id"])
    if status != 200:
        async for _ in it:   # 關閉連線
            pass
        return JSONResponse(status_code=502, content={"error": "下載失敗，請稍後再試。"})
    disp = f"attachment; filename*=UTF-8''{quote(r['filename'])}"
    return StreamingResponse(it, media_type="application/octet-stream", headers={"content-disposition": disp})


async def delete(teacher_id: int, row) -> bool:
    """刪除兩端：先刪 Anthropic，成功才標記本地 deleted_at；暫時性失敗留給下次重試。
    系統已碰不到該檔（老師刪了 key 或 key 失效）時不再卡住——本地照樣標記刪除，
    並記 remote_orphan=1（檔案留在老師自己的 Anthropic 帳號，後台顯示數量）。"""
    orphan = 0
    if row["anthropic_file_id"]:
        result = await upstream.delete_file(teacher_id, row["anthropic_file_id"])
        if result == "failed":
            return False
        orphan = 1 if result == "no_access" else 0
    with db.transaction() as conn:
        conn.execute("UPDATE files SET deleted_at=?, remote_orphan=? WHERE id=?", (_now(), orphan, row["id"]))
    return True
