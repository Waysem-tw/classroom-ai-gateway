"""課後報告、匯出、稽核檢視。全部唯讀。

隱私：學生內容（輸入、AI 回覆、檔案）只在「稽核開關為開」的池提供給老師，與學生領取時看到的告知一致。
用量數字（不含內容）不受稽核開關限制。
"""
from __future__ import annotations

import csv
import io
import json
import re
import zipfile

from . import admin, db, upstream


class ReportError(Exception):
    def __init__(self, message_zh: str, status: int = 400):
        super().__init__(message_zh)
        self.message_zh = message_zh
        self.status = status


def _need_audit(pool) -> None:
    if not pool.audit:
        raise ReportError("這個池沒有開啟稽核，看不到學生的輸入內容。", 403)


def _labels(pool_id: int) -> dict[int, str]:
    """內部流水號 → 顯示用學號；已刪除的帳號加註，用量仍保留在報告裡。"""
    return {r["seat_no"]: (r["student_id"] or f"#{r['seat_no']}") + ("（已刪除）" if r["deleted_at"] else "")
            for r in db.connect().execute("SELECT seat_no, student_id, deleted_at FROM seats WHERE pool_id=?", (pool_id,))}


def _texts(content) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text"
                     and b.get("text") and not b["text"].startswith("［系統說明］"))   # gateway 給 AI 的說明不算學生內容


def report(teacher_id: int, pool_id: int) -> dict:
    pool = admin.owned_pool(teacher_id, pool_id)
    rate = admin.usd_twd_rate(teacher_id)
    conn = db.connect()
    # 每筆紀錄用自己的當時匯率換台幣
    seats = [dict(r) | {"cost_twd": r["cost_twd"] or 0.0} for r in conn.execute(
        "SELECT seat_no, COUNT(*) AS requests, SUM(status='ok') AS ok, SUM(status LIKE 'denied:%') AS denied, "
        "SUM(status LIKE 'upstream_%' OR status='interrupted') AS errors, "
        "SUM(input_tokens + cache_write_5m + cache_write_1h + cache_read) AS tokens_in, SUM(output_tokens) AS tokens_out,"
        " SUM(cost_micro) AS cost_micro, SUM(cost_micro * usd_twd_rate) / 1e6 AS cost_twd, "
        "SUM(container_seconds) / 3600.0 AS container_hours, MIN(ts) AS first_ts, MAX(ts) AS last_ts "
        "FROM usage_records WHERE pool_id=? GROUP BY seat_no ORDER BY seat_no", (pool_id,))]
    labels = _labels(pool_id)
    for s in seats:
        s["student_id"] = labels.get(s["seat_no"], f"#{s['seat_no']}")
    models = [dict(r) for r in conn.execute(
        "SELECT model, COUNT(*) AS requests, SUM(cost_micro * usd_twd_rate) / 1e6 AS cost_twd "
        "FROM usage_records WHERE pool_id=? AND status='ok' GROUP BY model ORDER BY cost_twd DESC", (pool_id,))]
    bal = conn.execute("SELECT spent_micro FROM balances WHERE pool_id=? AND seat_no=0", (pool_id,)).fetchone()
    total_micro = sum(s["cost_micro"] or 0 for s in seats)
    ledger_micro = bal["spent_micro"] if bal else 0
    return {"pool": admin.pool_public(pool, rate), "seats": seats, "models": models,
            "totals": {"requests": sum(s["requests"] for s in seats), "cost_twd": sum(s["cost_twd"] for s in seats),
                       "active_seats": len(seats), "container_hours": sum(s["container_hours"] or 0 for s in seats),
                       # 逐筆紀錄加總應等於帳本已結算金額
                       "records_micro": total_micro, "ledger_micro": ledger_micro,
                       "consistent": total_micro == ledger_micro}}


def _cell(v):
    """學生輸入的文字若以公式符號開頭，Excel 開啟時會當成公式執行；前面加單引號讓它只是文字。"""
    return "'" + v if isinstance(v, str) and v.startswith(("=", "+", "-", "@", "\t", "\r")) else v


def _csv(rows: list[list], header: list[str]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows([_cell(v) for v in row] for row in rows)
    return ("﻿" + buf.getvalue()).encode("utf-8")   # 加 BOM，Excel 開中文不亂碼


def usage_csv(teacher_id: int, pool_id: int) -> bytes:
    admin.owned_pool(teacher_id, pool_id)
    labels = _labels(pool_id)
    rows = [[r["ts"], labels.get(r["seat_no"], r["seat_no"]), r["client_kind"], r["model"], r["input_tokens"], r["cache_write_5m"],
             r["cache_write_1h"], r["cache_read"], r["output_tokens"], r["web_searches"], r["container_seconds"],
             f"{r['cost_micro'] / 1e6:.6f}", r["usd_twd_rate"], f"{r['cost_micro'] / 1e6 * r['usd_twd_rate']:.4f}",
             r["status"]]
            for r in db.connect().execute("SELECT * FROM usage_records WHERE pool_id=? ORDER BY id", (pool_id,))]
    return _csv(rows, ["時間", "學號", "客戶端", "模型", "輸入token", "快取寫入5分", "快取寫入1時", "快取讀取",
                       "輸出token", "網頁搜尋次數", "容器秒數(估算,未扣款)", "費用(美元)", "當時匯率", "費用(台幣)",
                       "狀態"])


def seat_audit(teacher_id: int, pool_id: int, seat_no: int) -> dict:
    """老師看某位學生的完整對話（提問＋回覆）。"""
    pool = admin.owned_pool(teacher_id, pool_id)
    _need_audit(pool)
    conn = db.connect()
    convs = []
    for c in conn.execute("SELECT id, title, created_at FROM conversations WHERE pool_id=? AND seat_no=? "
                          "ORDER BY id", (pool_id, seat_no)):
        msgs = [{"role": m["role"], "text": _texts(json.loads(m["content_json"])), "ts": m["created_at"]}
                for m in conn.execute("SELECT role, content_json, created_at FROM messages WHERE conv_id=? "
                                      "ORDER BY id", (c["id"],))]
        convs.append({"title": c["title"], "created_at": c["created_at"], "messages": msgs})
    return {"kind": "chat", "conversations": convs}


def audit_csv(teacher_id: int, pool_id: int) -> bytes:
    pool = admin.owned_pool(teacher_id, pool_id)
    _need_audit(pool)
    conn = db.connect()
    labels = _labels(pool_id)
    rows = [[m["created_at"], labels.get(c["seat_no"], c["seat_no"]), c["title"],
             "學生" if m["role"] == "user" else "AI", _texts(json.loads(m["content_json"]))]
            for c in conn.execute("SELECT * FROM conversations WHERE pool_id=? ORDER BY seat_no, id", (pool_id,))
            for m in conn.execute("SELECT * FROM messages WHERE conv_id=? ORDER BY id", (c["id"],))]
    return _csv(rows, ["時間", "學號", "對話標題", "說話者", "內容"])


async def files_zip(teacher_id: int, pool_id: int) -> bytes:
    """把沙箱產出的檔案打包（上傳的檔案 Anthropic 不提供下載，只列在清單裡）。課堂規模小，在記憶體裡組 zip。"""
    pool = admin.owned_pool(teacher_id, pool_id)
    _need_audit(pool)
    rows = db.connect().execute("SELECT * FROM files WHERE pool_id=? AND deleted_at IS NULL ORDER BY seat_no, id",
                                (pool_id,)).fetchall()
    buf = io.BytesIO()
    manifest = []
    labels = _labels(pool_id)
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for r in rows:
            who = str(labels.get(r["seat_no"], r["seat_no"]))
            note = ""
            if r["source"] == "generated":
                status, it = await upstream.download_file(teacher_id, r["anthropic_file_id"])
                data = b""
                async for chunk in it:
                    data += chunk
                if status == 200:
                    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", r["filename"])   # 檔名不能帶出資料夾
                    z.writestr(f"{who}/{r['id']}_{name}", data)
                else:
                    note = f"下載失敗（{status}）"
            else:
                note = "學生上傳的檔案（Anthropic 不提供下載）"
            manifest.append([who, "AI 產出" if r["source"] == "generated" else "學生上傳", r["filename"],
                             r["size"], note])
        z.writestr("清單.csv", _csv(manifest, ["學號", "來源", "檔名", "大小(位元組)", "備註"]))
    return buf.getvalue()
