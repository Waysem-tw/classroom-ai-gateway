"""FastAPI 進入點。

本機啟動（在專案根目錄）：
    python -m uvicorn app.main:app --host 127.0.0.1 --port 8787
老師帳號用 scripts/create_teacher.py 建立（不開放網頁註冊）。
"""
from __future__ import annotations

import asyncio
import os
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.datastructures import MutableHeaders

from . import admin, auth, backup, chat, db, files, gateway, ledger, reports, retention, upstream

load_dotenv(Path(__file__).resolve().parent.parent / ".env")
WEB = Path(__file__).resolve().parent / "web"




@asynccontextmanager
async def lifespan(app: FastAPI):
    upstream.check_secret()      # 主密鑰沒設或格式不對就不啟動：空的主密鑰會讓登入憑證可以偽造
    db.connect()
    n = ledger.recover_stale(timedelta(minutes=30))
    if n:
        print(f"recovered {n} stale reservations")
    task = asyncio.create_task(retention.loop()) if os.environ.get("RETENTION_LOOP", "1") == "1" else None
    btask = asyncio.create_task(backup.loop()) if backup.backup_dir() else None
    yield
    for t in (task, btask):
        if t:
            t.cancel()


app = FastAPI(title="classroom-ai-gateway", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=WEB / "static"), name="static")

# 頁面只載入自己的腳本與樣式；樣式有行內寫法所以放行 style
SECURITY_HEADERS = {
    "content-security-policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                               "img-src 'self' data: blob:; object-src 'none'; base-uri 'none'; "
                               "form-action 'self'; frame-ancestors 'none'",
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "same-origin",
}


class SecurityHeaders:
    """替每個回應補安全標頭。直接寫成 ASGI 包裝，串流回覆不會被緩衝。"""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.inner(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers.setdefault(name, value)
            await send(message)

        await self.inner(scope, receive, send_with_headers)


app.add_middleware(SecurityHeaders)


@app.exception_handler(HTTPException)
async def http_error(req: Request, exc: HTTPException):
    return JSONResponse(status_code=exc.status_code, content={"error": exc.detail})


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/")
async def root():
    return RedirectResponse("/admin")


# ======================================================================== 老師後台

@app.get("/admin")
async def admin_page():
    return FileResponse(WEB / "admin.html")


class LoginIn(BaseModel):
    username: str
    password: str


TEACHER_MAX_FAILS = 10          # 放在公開網路上，老師帳號會被掃描猜密碼
TEACHER_LOCK_SECONDS = 15 * 60
_teacher_fails: dict[str, list[float]] = {}   # 帳號 → [連錯次數, 鎖到何時]（單一行程記憶體）


@app.post("/admin/api/login")
async def api_login(body: LoginIn, req: Request):
    TEACHER_LOGIN_LIMIT.check(auth.client_ip(req))
    user = body.username.strip().lower()
    fails, until = _teacher_fails.get(user, [0, 0.0])
    if until > time.monotonic():
        raise HTTPException(429, "密碼錯太多次，請 15 分鐘後再試。")
    tid = await asyncio.to_thread(admin.login, body.username, body.password)   # bcrypt 在慢 CPU 上不卡住服務
    if tid is None:
        fails += 1
        _teacher_fails[user] = [0, time.monotonic() + TEACHER_LOCK_SECONDS] if fails >= TEACHER_MAX_FAILS \
            else [fails, 0.0]
        raise HTTPException(401, "帳號或密碼不正確")
    _teacher_fails.pop(user, None)
    resp = JSONResponse({"ok": True})
    resp.set_cookie(auth.TEACHER_COOKIE, auth.teacher_cookie_value(tid), max_age=auth.SESSION_MAX_AGE,
                    httponly=True, samesite="strict", secure=auth.cookies_secure())
    return resp


@app.post("/admin/api/logout")
async def api_logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.TEACHER_COOKIE)
    return resp


@app.get("/admin/api/me")
async def api_me(tid: int = Depends(auth.current_teacher)):
    return admin.teacher_info(tid)


class TeacherPwIn(BaseModel):
    old_password: str = Field(max_length=200)
    new_password: str = Field(max_length=200)


@app.put("/admin/api/account/password")
async def api_change_password(body: TeacherPwIn, req: Request, tid: int = Depends(auth.current_teacher)):
    """老師自行改登入密碼。驗舊密碼也是猜密碼的入口，與登入共用速率限制；
    成功後換發本裝置的 cookie，其他裝置的登入失效。"""
    TEACHER_LOGIN_LIMIT.check(auth.client_ip(req))
    try:
        await asyncio.to_thread(admin.change_teacher_password, tid, body.old_password, body.new_password)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    resp = JSONResponse({"ok": True})
    resp.set_cookie(auth.TEACHER_COOKIE, auth.teacher_cookie_value(tid), max_age=auth.SESSION_MAX_AGE,
                    httponly=True, samesite="strict", secure=auth.cookies_secure())
    return resp


class KeyIn(BaseModel):
    key: str = Field(min_length=20, max_length=300)


@app.put("/admin/api/key")
async def api_key(body: KeyIn, tid: int = Depends(auth.current_teacher)):
    key = body.key.strip()
    if not await upstream.verify_key(key):
        raise HTTPException(400, "這把 API key 無效（Anthropic 拒絕），沒有儲存。")
    admin.store_key(tid, key)
    return {"ok": True}


@app.delete("/admin/api/key")
async def api_delete_key(tid: int = Depends(auth.current_teacher)):
    admin.clear_key(tid)
    return {"ok": True}


class RateIn(BaseModel):
    usd_twd_rate: float


@app.put("/admin/api/rate")
async def api_rate(body: RateIn, tid: int = Depends(auth.current_teacher)):
    try:
        admin.set_rate(tid, body.usd_twd_rate)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    return {"ok": True}


COURSE_KINDS = ["chat"]


class PoolIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    client_kind: str
    budget_twd: float = Field(gt=0)
    per_seat_twd: float = Field(gt=0)
    allowed_models: list[str] = Field(min_length=1)
    fallback_model: str
    effort: str | None = None
    output_cap: int = Field(default=32000, ge=1024, le=128000)
    hours: list[dict] = []
    code_exec: bool = True
    web_search: bool = False
    audit: bool = False
    retention_days: int = Field(default=30, ge=7, le=90)
    max_students: int = Field(default=60, ge=1, le=500)
    class_password: str | None = Field(default=None, min_length=3, max_length=20)   # 不給就自動產生


@app.get("/admin/api/pools")
async def api_pools(tid: int = Depends(auth.current_teacher)):
    rate = admin.usd_twd_rate(tid)
    return [admin.pool_public(p, rate) for p in admin.list_pools(tid)]


@app.post("/admin/api/pools")
async def api_create_pool(body: PoolIn, tid: int = Depends(auth.current_teacher)):
    if body.client_kind not in COURSE_KINDS:
        raise HTTPException(400, "客戶端類型不正確")
    rate = admin.usd_twd_rate(tid)
    try:
        pid = await asyncio.to_thread(
            admin.create_pool, tid, name=body.name, client_kind=body.client_kind, budget_micro=admin.twd_to_micro(body.budget_twd, rate),
            per_seat_micro=admin.twd_to_micro(body.per_seat_twd, rate), allowed_models=body.allowed_models,
            fallback_model=body.fallback_model, class_password=body.class_password, effort=body.effort or None,
            output_cap=body.output_cap, hours=body.hours, code_exec=body.code_exec, web_search=body.web_search,
            audit=body.audit, retention_days=body.retention_days, max_students=body.max_students)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    return admin.pool_public(admin.get_pool(pid), rate)


class PoolPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=60)
    status: str | None = None
    budget_twd: float | None = Field(default=None, gt=0)
    per_seat_twd: float | None = Field(default=None, gt=0)
    effort: str | None = None
    output_cap: int | None = Field(default=None, ge=1024, le=128000)
    hours: list[dict] | None = None
    code_exec: bool | None = None
    web_search: bool | None = None
    audit: bool | None = None
    max_students: int | None = Field(default=None, ge=1, le=500)


@app.patch("/admin/api/pools/{pool_id}")
async def api_patch_pool(pool_id: int, body: PoolPatch, tid: int = Depends(auth.current_teacher)):
    rate = admin.usd_twd_rate(tid)
    fields = body.model_dump(exclude_none=True)
    if "budget_twd" in fields:
        fields["budget_micro"] = admin.twd_to_micro(fields.pop("budget_twd"), rate)
    if "per_seat_twd" in fields:
        fields["per_seat_micro"] = admin.twd_to_micro(fields.pop("per_seat_twd"), rate)
    try:
        return admin.pool_public(admin.update_pool(tid, pool_id, **fields), rate)
    except PermissionError:
        raise HTTPException(404, "找不到這個池") from None
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@app.get("/admin/api/pools/{pool_id}/live")
async def api_live(pool_id: int, tid: int = Depends(auth.current_teacher)):
    try:
        return admin.live(tid, pool_id)
    except (PermissionError, KeyError):
        raise HTTPException(404, "找不到這個池") from None


class SeatPatch(BaseModel):
    paused: bool | None = None
    adjust_twd: float | None = Field(default=None, ge=-100000, le=100000)   # 這次要加（正）或減（負）多少台幣


@app.patch("/admin/api/pools/{pool_id}/seats/{seat_no}")
async def api_seat(pool_id: int, seat_no: int, body: SeatPatch, tid: int = Depends(auth.current_teacher)):
    try:
        if body.paused is not None:
            admin.set_seat_paused(tid, pool_id, seat_no, body.paused)
        if body.adjust_twd:
            admin.set_seat_adjust(tid, pool_id, seat_no, admin.twd_to_micro(body.adjust_twd, admin.usd_twd_rate(tid)))
    except (PermissionError, KeyError):
        raise HTTPException(404, "找不到這個池或學號") from None
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    return {"ok": True}


@app.post("/admin/api/pools/{pool_id}/seats/{seat_no}/reset")
async def api_seat_reset(pool_id: int, seat_no: int, tid: int = Depends(auth.current_teacher)):
    try:
        admin.reset_seat(tid, pool_id, seat_no)
    except (PermissionError, KeyError):
        raise HTTPException(404, "找不到這個池") from None
    return {"ok": True}


@app.delete("/admin/api/pools/{pool_id}/seats/{seat_no}")
async def api_seat_delete(pool_id: int, seat_no: int, tid: int = Depends(auth.current_teacher)):
    try:
        admin.delete_seat(tid, pool_id, seat_no)
    except (PermissionError, KeyError):
        raise HTTPException(404, "找不到這個池") from None
    return {"ok": True}


class PasswordIn(BaseModel):
    class_password: str | None = None      # 不給 = 換一組自動產生的


@app.post("/admin/api/pools/{pool_id}/password")
async def api_pool_password(pool_id: int, body: PasswordIn, tid: int = Depends(auth.current_teacher)):
    try:
        return {"class_password": await asyncio.to_thread(admin.set_class_password, tid, pool_id, body.class_password)}
    except (PermissionError, KeyError):
        raise HTTPException(404, "找不到這個池") from None
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


# ------------------------------------------------------------------------ 報告、匯出、稽核

def _report_call(fn, *args):
    try:
        return fn(*args)
    except (PermissionError, KeyError):
        raise HTTPException(404, "找不到這個池") from None
    except reports.ReportError as e:
        raise HTTPException(e.status, e.message_zh) from None


def _download(data: bytes, filename: str, media: str) -> Response:
    from urllib.parse import quote
    return Response(content=data, media_type=media,
                    headers={"content-disposition": f"attachment; filename*=UTF-8''{quote(filename)}"})


@app.get("/admin/api/pools/{pool_id}/report")
async def api_report(pool_id: int, tid: int = Depends(auth.current_teacher)):
    return _report_call(reports.report, tid, pool_id)


@app.get("/admin/api/pools/{pool_id}/seats/{seat_no}/audit")
async def api_seat_audit(pool_id: int, seat_no: int, tid: int = Depends(auth.current_teacher)):
    return _report_call(reports.seat_audit, tid, pool_id, seat_no)


@app.get("/admin/api/pools/{pool_id}/export/usage.csv")
async def api_export_usage(pool_id: int, tid: int = Depends(auth.current_teacher)):
    return _download(_report_call(reports.usage_csv, tid, pool_id), f"用量_{pool_id}.csv", "text/csv")


@app.get("/admin/api/pools/{pool_id}/export/audit.csv")
async def api_export_audit(pool_id: int, tid: int = Depends(auth.current_teacher)):
    return _download(_report_call(reports.audit_csv, tid, pool_id), f"稽核紀錄_{pool_id}.csv", "text/csv")


@app.get("/admin/api/pools/{pool_id}/export/files.zip")
async def api_export_files(pool_id: int, tid: int = Depends(auth.current_teacher)):
    try:
        data = await reports.files_zip(tid, pool_id)
    except (PermissionError, KeyError):
        raise HTTPException(404, "找不到這個池") from None
    except reports.ReportError as e:
        raise HTTPException(e.status, e.message_zh) from None
    return _download(data, f"學生檔案_{pool_id}.zip", "application/zip")


# ======================================================================== 學生領取

@app.get("/c/{slug}")
async def claim_page(slug: str):
    return FileResponse(WEB / "claim.html")


@app.get("/c/{slug}/info")
async def claim_info(slug: str):
    try:
        pool = admin.pool_by_slug(slug)
    except admin.ClaimError as e:
        raise HTTPException(404, e.message_zh) from None
    # 學生端：不含密碼、金額、人數等任何老師端資訊
    return {"name": pool.name, "client_kind": pool.client_kind, "audit": pool.audit, "status": pool.status}


STUDENT_COOKIE_DAYS = 180   # 整學期不用重新登入


class _RateLimit:
    """簡單的每來源滑動視窗限制（單一行程有效；多行程部署時要換成共用儲存）。"""

    def __init__(self, limit: int, window_s: float):
        self.limit, self.window, self.hits = limit, window_s, {}

    def check(self, key: str) -> None:
        now = time.monotonic()
        q = [t for t in self.hits.get(key, []) if now - t < self.window]
        if len(q) >= self.limit:
            raise HTTPException(429, "嘗試太多次，請一分鐘後再試。")
        q.append(now)
        self.hits[key] = q


# 學生端按「來源 IP＋班級」計次、每分鐘 120 次。校園整棟共用對外 IP 時，一班 50～60 人同時領取不會被擋，
# 隔壁班也不互相吃次數。放寬後仍有的防線：班級密碼 6 碼英數（約 21 億種）、個人密碼每個學號連錯 5 次鎖 10 分鐘（與 IP 無關）。
LOOKUP_LIMIT = _RateLimit(120, 60)   # 防止大量試探「哪些學號領過」
LOGIN_LIMIT = _RateLimit(120, 60)    # 領取與學號登入共用
TEACHER_LOGIN_LIMIT = _RateLimit(10, 60)   # 老師登入，每來源每分鐘


def _client_key(req: Request, slug: str) -> str:
    # 經代理時用轉交的真實來源（見 auth.client_ip），再加上班級，隔壁班不互相吃次數
    return f"{auth.client_ip(req)}|{slug}"


def _claimed_response(req: Request, pool, token: str, sid: str):
    resp = JSONResponse({"ok": True, "client_kind": "chat", "redirect": "/chat", "student_id": sid})
    resp.set_cookie(auth.STUDENT_COOKIE, token, max_age=STUDENT_COOKIE_DAYS * 86400, httponly=True, samesite="lax",
                    secure=auth.cookies_secure())
    return resp


class LookupIn(BaseModel):
    student_id: str = Field(max_length=60)


@app.post("/c/{slug}/lookup")
async def claim_lookup(slug: str, body: LookupIn, req: Request):
    LOOKUP_LIMIT.check(_client_key(req, slug))
    try:
        return admin.lookup(slug, body.student_id)
    except admin.ClaimError as e:
        raise HTTPException(400, e.message_zh) from None


class ClaimIn(BaseModel):
    class_password: str
    student_id: str = Field(max_length=60)
    pin: str = Field(max_length=10)
    audit_ack: bool = False


@app.post("/c/{slug}/claim")
async def claim(slug: str, body: ClaimIn, req: Request):
    LOGIN_LIMIT.check(_client_key(req, slug))
    try:
        pool, token, sid = await asyncio.to_thread(admin.claim, slug, body.class_password, body.student_id, body.pin,
                                                   body.audit_ack)
    except admin.ClaimError as e:
        raise HTTPException(400, e.message_zh) from None
    return _claimed_response(req, pool, token, sid)


class StudentLoginIn(BaseModel):
    student_id: str = Field(max_length=60)
    pin: str = Field(max_length=10)


@app.post("/c/{slug}/login")
async def student_login(slug: str, body: StudentLoginIn, req: Request):
    LOGIN_LIMIT.check(_client_key(req, slug))
    try:
        pool, token, sid = await asyncio.to_thread(admin.student_login, slug, body.student_id, body.pin)
    except admin.ClaimError as e:
        raise HTTPException(400, e.message_zh) from None
    return _claimed_response(req, pool, token, sid)


# ======================================================================== 學生聊天頁

@app.get("/chat")
async def chat_page(req: Request):
    if auth.student_from_cookie(req) is None:
        return JSONResponse(status_code=401, content={"error": "請先用老師給的領取連結領取座號"})
    return FileResponse(WEB / "chat.html")


def chat_seat(req: Request):
    seat = auth.student_from_cookie(req)
    if seat is None:
        raise HTTPException(401, "請先用老師給的領取連結領取座號")
    return seat


@app.get("/chat/api/me")
async def chat_me(seat=Depends(chat_seat)):
    return chat.me(seat)


@app.get("/chat/api/conversations")
async def chat_list(seat=Depends(chat_seat)):
    return chat.list_for(seat)


class ConvIn(BaseModel):
    model: str | None = None


@app.post("/chat/api/conversations")
async def chat_create(body: ConvIn, seat=Depends(chat_seat)):
    return {"id": chat.create(seat, body.model)}


@app.get("/chat/api/conversations/{conv_id}")
async def chat_view(conv_id: int, seat=Depends(chat_seat)):
    try:
        return chat.view(seat, conv_id)
    except chat.ChatError as e:
        raise HTTPException(404, e.message_zh) from None


class SendIn(BaseModel):
    text: str = Field(default="", max_length=20000)
    file_ids: list[int] = Field(default_factory=list, max_length=10)


@app.post("/chat/api/conversations/{conv_id}/send")
async def chat_send(conv_id: int, body: SendIn, req: Request, seat=Depends(chat_seat)):
    try:
        chat._conv(seat, conv_id)
        for fid in body.file_ids:
            files.get_owned(seat, fid)
    except (chat.ChatError, files.FileError) as e:
        raise HTTPException(400, e.message_zh) from None
    return StreamingResponse(chat.send(seat, conv_id, body.text, body.file_ids, dict(req.headers)),
                             media_type="text/event-stream", headers={"cache-control": "no-cache"})


@app.post("/chat/api/files")
async def chat_upload(file: UploadFile, conv_id: int | None = Form(default=None), seat=Depends(chat_seat)):
    data = await file.read(seat.pool.upload_limit_mb * 1024 * 1024 + 1)
    try:
        return await files.upload(seat, conv_id, file.filename or "", data, file.content_type or "")
    except files.FileError as e:
        raise HTTPException(400, e.message_zh) from None
    except (RuntimeError, upstream.KeyMissing):
        raise HTTPException(502, "上傳到 Anthropic 失敗，請稍後再試或找老師。") from None


@app.get("/chat/api/files/{file_id}")
async def chat_download(file_id: int, seat=Depends(chat_seat)):
    try:
        return await files.download(seat, file_id)
    except files.FileError as e:
        raise HTTPException(404, e.message_zh) from None
