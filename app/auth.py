"""老師登入與學生憑證解析。

老師：簽章 cookie `t_sess`（itsdangerous，用 GATEWAY_SECRET 簽，12 小時過期，HttpOnly、SameSite=Strict）。
學生：聊天頁走 cookie `cls_token`（HttpOnly、SameSite=Lax）。
"""
from __future__ import annotations

import ipaddress
import os

from fastapi import HTTPException, Request
from itsdangerous import BadSignature, URLSafeTimedSerializer

from . import admin
from .admin import SeatCtx

TEACHER_COOKIE = "t_sess"
STUDENT_COOKIE = "cls_token"
SESSION_MAX_AGE = 12 * 3600


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(os.environ["GATEWAY_SECRET"], salt="teacher-session")


def teacher_cookie_value(teacher_id: int) -> str:
    """cookie 帶密碼版本：老師改密碼後 pw_ver 加一，其他裝置上的舊 cookie 就不再有效。"""
    return _serializer().dumps({"tid": teacher_id, "pv": admin.password_version(teacher_id) or 0})


def current_teacher(req: Request) -> int:
    raw = req.cookies.get(TEACHER_COOKIE)
    if not raw:
        raise HTTPException(401, "請先登入")
    try:
        data = _serializer().loads(raw, max_age=SESSION_MAX_AGE)
        tid = int(data["tid"])
    except (BadSignature, KeyError, ValueError, TypeError):
        raise HTTPException(401, "登入已過期，請重新登入") from None
    if admin.password_version(tid) != data.get("pv", 0):
        raise HTTPException(401, "密碼已變更，請重新登入")
    return tid


def _is_proxy(host: str | None) -> bool:
    """反向代理通常在同一台主機或同一個內網（容器看到的是 docker 閘道，私有位址）。"""
    try:
        ip = ipaddress.ip_address(host or "")
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private


def client_ip(req: Request) -> str:
    """真實來源位址，登入次數限制用。

    標頭誰都能自己加，所以只採用部署者在 GATEWAY_CLIENT_IP_HEADER 指定的那一個（例：CF-Connecting-IP、
    X-Forwarded-For），而且連線要來自內網。沒設定就一律用連線端位址：在反向代理後面時全部使用者會算成
    同一個來源，限制變嚴但不會被繞過。X-Forwarded-For 取最後一個，那是最靠近的代理自己加上去的。"""
    host = req.client.host if req.client else ""
    header = os.environ.get("GATEWAY_CLIENT_IP_HEADER", "").strip()
    if header and _is_proxy(host):
        given = req.headers.get(header, "").split(",")[-1].strip()
        if given:
            return given
    return host or "unknown"


def public_base(req: Request) -> str:
    """學生要連的對外網址。部署時設 GATEWAY_PUBLIC_URL（例：https://class.example.edu）；
    沒設（本機開發）才用請求本身的位址——經代理時那會是內部的 http 位址，不能給學生。"""
    return (os.environ.get("GATEWAY_PUBLIC_URL") or str(req.base_url)).rstrip("/")


def cookies_secure() -> bool:
    return os.environ.get("GATEWAY_PUBLIC_URL", "").startswith("https://")


def student_from_cookie(req: Request) -> SeatCtx | None:
    tok = req.cookies.get(STUDENT_COOKIE)
    return admin.seat_by_token(tok) if tok else None
