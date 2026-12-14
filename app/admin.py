"""老師、池（課程）、座號設定的讀寫：建立、調整、領取、登入、重置。"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone  # noqa: F401  (timedelta 用於個人密碼鎖定)

import bcrypt

from . import db

TZ = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class Pool:
    id: int
    teacher_id: int
    slug: str
    name: str
    client_kind: str            # 課程類型，'chat'＝網頁聊天課
    budget_micro: int
    per_seat_micro: int
    allowed_models: tuple[str, ...]
    fallback_model: str
    effort: str | None
    output_cap: int
    hours: tuple[dict, ...]
    code_exec: bool
    web_search: bool
    web_search_max_uses: int
    audit: bool
    retention_days: int
    upload_limit_mb: int
    status: str

    @classmethod
    def from_row(cls, r) -> "Pool":
        return cls(id=r["id"], teacher_id=r["teacher_id"], slug=r["slug"], name=r["name"],
                   client_kind=r["client_kind"], budget_micro=r["budget_micro"], per_seat_micro=r["per_seat_micro"],
                   allowed_models=tuple(json.loads(r["allowed_models"])), fallback_model=r["fallback_model"],
                   effort=r["effort"], output_cap=r["output_cap"], hours=tuple(json.loads(r["hours"])),
                   code_exec=bool(r["code_exec"]), web_search=bool(r["web_search"]),
                   web_search_max_uses=r["web_search_max_uses"], audit=bool(r["audit"]),
                   retention_days=r["retention_days"], upload_limit_mb=r["upload_limit_mb"], status=r["status"])


@dataclass(frozen=True)
class SeatCtx:
    pool: Pool
    seat_no: int               # 池內流水號（帳本、用量紀錄的鍵）；學生看到的是 student_id
    paused: bool
    student_id: str | None = None


# 班級密碼字元：排除 0/O、1/I/L 等容易看錯的字
_PW_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
_STUDENT_ID_OK = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_")


def generate_class_password(n: int = 6) -> str:
    return "".join(secrets.choice(_PW_ALPHABET) for _ in range(n))


def normalize_student_id(raw: str) -> str:
    """學號由學生自行輸入，只做格式整理：去頭尾空白、英文轉大寫；只接受英數與 - _，1～30 字。"""
    s = (raw or "").strip().upper()
    if not (1 <= len(s) <= 30) or not set(s) <= _STUDENT_ID_OK:
        raise ClaimError("學號格式不正確：只能用英文字母、數字、- 或 _，最多 30 個字。")
    return s


def token_hash(token: str) -> str:
    """學生憑證是高熵亂數，用 SHA-256 存雜湊即可（不是密碼）。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def get_pool(pool_id: int) -> Pool:
    r = db.connect().execute("SELECT * FROM pools WHERE id = ?", (pool_id,)).fetchone()
    if r is None:
        raise KeyError(f"pool {pool_id} not found")
    return Pool.from_row(r)


def seat_by_token(token: str) -> SeatCtx | None:
    if not token:
        return None
    r = db.connect().execute(
        "SELECT s.pool_id, s.seat_no, s.paused, s.student_id FROM seat_tokens t "
        "JOIN seats s ON s.pool_id = t.pool_id AND s.seat_no = t.seat_no "
        "WHERE t.token_hash = ? AND s.deleted_at IS NULL", (token_hash(token),)).fetchone()
    if r is None:
        return None
    return SeatCtx(pool=get_pool(r["pool_id"]), seat_no=r["seat_no"], paused=bool(r["paused"]),
                   student_id=r["student_id"])


def usd_twd_rate(teacher_id: int) -> float:
    r = db.connect().execute("SELECT usd_twd_rate FROM teachers WHERE id = ?", (teacher_id,)).fetchone()
    return float(r["usd_twd_rate"]) if r else 32.0


def create_teacher(username: str, password: str, usd_twd_rate: float = 32.0) -> int:
    pw = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("ascii")
    with db.transaction() as conn:
        cur = conn.execute("INSERT INTO teachers(username, password_hash, usd_twd_rate) VALUES (?,?,?)",
                           (username, pw, usd_twd_rate))
        return cur.lastrowid


def _password_fields(plain: str) -> tuple[str, str]:
    """班級密碼存兩份：bcrypt 雜湊（舊路徑相容）與可還原加密（老師後台顯示）。一律轉大寫。"""
    from .upstream import fernet
    p = plain.strip().upper()
    return (bcrypt.hashpw(p.encode("utf-8"), bcrypt.gensalt()).decode("ascii"),
            fernet().encrypt(p.encode("utf-8")).decode("ascii"))


def class_password_of(pool_id: int) -> str | None:
    from .upstream import fernet
    r = db.connect().execute("SELECT class_password_enc FROM pools WHERE id=?", (pool_id,)).fetchone()
    if not r or not r["class_password_enc"]:
        return None   # 早期建的池只有雜湊，看不到原文
    return fernet().decrypt(r["class_password_enc"].encode("ascii")).decode("utf-8")


def create_pool(teacher_id: int, *, name: str, client_kind: str, budget_micro: int, per_seat_micro: int,
                allowed_models: list[str], fallback_model: str, class_password: str | None = None,
                effort: str | None = None, output_cap: int = 32000, hours: list[dict] | None = None,
                code_exec: bool = True, web_search: bool = False, audit: bool = False, retention_days: int = 30,
                max_students: int = 60, slug: str | None = None) -> int:
    """建池。不再預先建立座號（學生領取時才建立）；班級密碼沒給就自動產生。"""
    if fallback_model not in allowed_models:
        raise ValueError("fallback_model must be one of allowed_models")
    pw_hash, pw_enc = _password_fields(class_password or generate_class_password())
    slug = slug or secrets.token_urlsafe(6)
    with db.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO pools(teacher_id, slug, name, client_kind, budget_micro, per_seat_micro, allowed_models,"
            " fallback_model, effort, output_cap, hours, code_exec, web_search, audit, retention_days,"
            " max_students, password_hash, class_password_enc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (teacher_id, slug, name, client_kind, budget_micro, per_seat_micro, json.dumps(allowed_models),
             fallback_model, effort, output_cap, json.dumps(hours or []), int(code_exec), int(web_search),
             int(audit), retention_days, max_students, pw_hash, pw_enc))
        return cur.lastrowid


def _new_seat(conn, pool_id: int, student_id: str) -> int:
    n = conn.execute("SELECT COALESCE(MAX(seat_no), 0) + 1 FROM seats WHERE pool_id=?", (pool_id,)).fetchone()[0]
    conn.execute("INSERT INTO seats(pool_id, seat_no, student_id) VALUES (?,?,?)", (pool_id, n, student_id))
    return n


def issue_seat_token(pool_id: int, seat_no: int, token: str | None = None, student_id: str | None = None) -> str:
    """直接發憑證給某個內部編號（測試與開發種子用；學生走 claim）。座號不存在就建立。"""
    sid = student_id or f"S{seat_no:03d}"
    with db.transaction() as conn:
        conn.execute("INSERT OR IGNORE INTO seats(pool_id, seat_no, student_id) VALUES (?,?,?)", (pool_id, seat_no, sid))
        return _add_token(conn, pool_id, seat_no, token)


def _add_token(conn, pool_id: int, seat_no: int, token: str | None = None) -> str:
    """發一個新的登入憑證（同一學號可以有多個，對應多台裝置）。"""
    token = token or "cls-" + secrets.token_urlsafe(24)
    now = datetime.now(TZ).isoformat(timespec="seconds")
    conn.execute("INSERT INTO seat_tokens(token_hash, pool_id, seat_no, created_at) VALUES (?,?,?,?)",
                 (token_hash(token), pool_id, seat_no, now))
    conn.execute("UPDATE seats SET claimed_at=COALESCE(claimed_at, ?) WHERE pool_id=? AND seat_no=?", (now, pool_id, seat_no))
    return token


# ---------------------------------------------------------------- 老師帳號與 key

def login(username: str, password: str) -> int | None:
    # 帳號不分大小寫：手機輸入法常把首字或整串轉小寫
    r = db.connect().execute("SELECT id, password_hash FROM teachers WHERE username = ? COLLATE NOCASE",
                             (username.strip(),)).fetchone()
    if r and bcrypt.checkpw(password.encode("utf-8"), r["password_hash"].encode("ascii")):
        return r["id"]
    return None


TEACHER_PW_MIN = 8


def password_version(teacher_id: int) -> int | None:
    r = db.connect().execute("SELECT pw_ver FROM teachers WHERE id=?", (teacher_id,)).fetchone()
    return None if r is None else r["pw_ver"]


def reset_teacher_password(username: str, new: str) -> bool:
    """部署者替忘記密碼的老師重設（不需舊密碼，只能在伺服器上執行，沒有網頁入口）。其他裝置的登入一併失效。"""
    if len(new) < TEACHER_PW_MIN:
        raise ValueError(f"新密碼至少 {TEACHER_PW_MIN} 個字")
    pw = bcrypt.hashpw(new.encode("utf-8"), bcrypt.gensalt()).decode("ascii")
    with db.transaction() as conn:
        cur = conn.execute("UPDATE teachers SET password_hash=?, pw_ver=pw_ver+1 WHERE username=? COLLATE NOCASE",
                           (pw, username.strip()))
        return cur.rowcount == 1


def change_teacher_password(teacher_id: int, old: str, new: str) -> int:
    """老師自行改登入密碼。舊密碼錯或新密碼太短拋 ValueError（中文訊息）；成功回傳新的 pw_ver，
    其他裝置上的登入 cookie 因版本不符而失效。"""
    r = db.connect().execute("SELECT password_hash FROM teachers WHERE id=?", (teacher_id,)).fetchone()
    if r is None or not bcrypt.checkpw(old.encode("utf-8"), r["password_hash"].encode("ascii")):
        raise ValueError("目前的密碼不正確")
    if len(new) < TEACHER_PW_MIN:
        raise ValueError(f"新密碼至少 {TEACHER_PW_MIN} 個字")
    if new == old:
        raise ValueError("新密碼不能跟目前的密碼相同")
    pw = bcrypt.hashpw(new.encode("utf-8"), bcrypt.gensalt()).decode("ascii")
    with db.transaction() as conn:
        conn.execute("UPDATE teachers SET password_hash=?, pw_ver=pw_ver+1 WHERE id=?", (pw, teacher_id))
        return conn.execute("SELECT pw_ver FROM teachers WHERE id=?", (teacher_id,)).fetchone()[0]


def teacher_info(teacher_id: int) -> dict:
    conn = db.connect()
    r = conn.execute("SELECT username, key_enc, key_verified_at, usd_twd_rate FROM teachers WHERE id=?",
                     (teacher_id,)).fetchone()
    # 還存在 Anthropic 端、系統之後要用這把 key 去刪的檔案數（刪除 key 的確認視窗用）
    files_left = conn.execute(
        "SELECT COUNT(*) FROM files f JOIN pools p ON p.id=f.pool_id WHERE p.teacher_id=? "
        "AND f.anthropic_file_id IS NOT NULL AND f.deleted_at IS NULL", (teacher_id,)).fetchone()[0]
    return {"username": r["username"], "has_key": bool(r["key_enc"]), "key_verified_at": r["key_verified_at"],
            "usd_twd_rate": r["usd_twd_rate"], "anthropic_files_left": files_left}


def clear_key(teacher_id: int) -> None:
    """老師自行刪除 key。之後學生請求會收到「老師還沒有設定 API key」，
    到期刪除碰不到的 Anthropic 端檔案記為 remote_orphan。"""
    with db.transaction() as conn:
        conn.execute("UPDATE teachers SET key_enc=NULL, key_verified_at=NULL WHERE id=?", (teacher_id,))


def store_key(teacher_id: int, key: str) -> None:
    """只寫入加密後的值；驗證由呼叫端先做（upstream.verify_key）。解密只在 upstream。"""
    from .upstream import fernet  # 主密鑰的讀取集中在 upstream
    enc = fernet().encrypt(key.encode("utf-8")).decode("ascii")
    with db.transaction() as conn:
        conn.execute("UPDATE teachers SET key_enc=?, key_verified_at=? WHERE id=?",
                     (enc, datetime.now(TZ).isoformat(timespec="seconds"), teacher_id))


def set_rate(teacher_id: int, rate: float) -> None:
    if not (1 <= rate <= 1000):
        raise ValueError("匯率不合理")
    with db.transaction() as conn:
        conn.execute("UPDATE teachers SET usd_twd_rate=? WHERE id=?", (rate, teacher_id))


# ---------------------------------------------------------------- 池管理

_EDITABLE = {"name", "budget_micro", "per_seat_micro", "status", "effort", "output_cap", "hours", "code_exec",
             "web_search", "audit", "retention_days", "allowed_models", "fallback_model", "max_students"}


def owned_pool(teacher_id: int, pool_id: int) -> Pool:
    p = get_pool(pool_id)
    if p.teacher_id != teacher_id:
        raise PermissionError("not your pool")
    return p


def list_pools(teacher_id: int) -> list[Pool]:
    rows = db.connect().execute("SELECT * FROM pools WHERE teacher_id=? ORDER BY id DESC", (teacher_id,)).fetchall()
    return [Pool.from_row(r) for r in rows]


def update_pool(teacher_id: int, pool_id: int, **fields) -> Pool:
    current = owned_pool(teacher_id, pool_id)
    if current.status == "ended" and fields:
        raise ValueError("已結束的池不能再修改")
    bad = set(fields) - _EDITABLE
    if bad:
        raise ValueError(f"不能修改的欄位：{bad}")
    if fields.get("status") not in (None, "open", "paused", "ended"):
        raise ValueError("狀態不正確")
    for k in ("hours", "allowed_models"):
        if k in fields:
            fields[k] = json.dumps(fields[k])
    for k in ("code_exec", "web_search", "audit"):
        if k in fields:
            fields[k] = int(bool(fields[k]))
    if fields.get("status") == "ended":
        fields["ended_at"] = datetime.now(TZ).isoformat(timespec="seconds")
    if fields:
        cols = ", ".join(f"{k}=?" for k in fields)
        with db.transaction() as conn:
            conn.execute(f"UPDATE pools SET {cols} WHERE id=?", (*fields.values(), pool_id))
    return get_pool(pool_id)


def set_seat_paused(teacher_id: int, pool_id: int, seat_no: int, paused: bool) -> None:
    owned_pool(teacher_id, pool_id)
    with db.transaction() as conn:
        conn.execute("UPDATE seats SET paused=? WHERE pool_id=? AND seat_no=?", (int(paused), pool_id, seat_no))


def set_seat_adjust(teacher_id: int, pool_id: int, seat_no: int, delta_micro: int) -> int:
    """在全班每人額度之外，對單一學生累加增減（正數多給、負數少給）。調整後的額度不得低於 0。回傳新的累計調整值。"""
    pool = owned_pool(teacher_id, pool_id)
    with db.transaction() as conn:
        r = conn.execute("SELECT quota_adjust_micro FROM seats WHERE pool_id=? AND seat_no=? AND deleted_at IS NULL",
                         (pool_id, seat_no)).fetchone()
        if r is None:
            raise KeyError("seat not found")
        new = r["quota_adjust_micro"] + delta_micro
        if pool.per_seat_micro + new < 0:
            raise ValueError("調整後的額度不能低於 0。")
        conn.execute("UPDATE seats SET quota_adjust_micro=? WHERE pool_id=? AND seat_no=?", (new, pool_id, seat_no))
        return new


def reset_seat(teacher_id: int, pool_id: int, seat_no: int) -> None:
    """忘記個人密碼或被冒領時用。清掉個人密碼、所有裝置的憑證立即失效；
    同一學號再用班級密碼重新領取即可，已用額度與對話延續。"""
    owned_pool(teacher_id, pool_id)
    with db.transaction() as conn:
        conn.execute("DELETE FROM seat_tokens WHERE pool_id=? AND seat_no=?", (pool_id, seat_no))
        conn.execute("UPDATE seats SET pin_hash=NULL, pin_fails=0, pin_locked_until=NULL, claimed_at=NULL, "
                     "audit_ack_at=NULL WHERE pool_id=? AND seat_no=?", (pool_id, seat_no))


def delete_seat(teacher_id: int, pool_id: int, seat_no: int) -> None:
    """學號打錯時刪除帳號。憑證立即失效、釋出人數名額；用量紀錄與帳本保留（帳才對得起來）。"""
    owned_pool(teacher_id, pool_id)
    with db.transaction() as conn:
        conn.execute("DELETE FROM seat_tokens WHERE pool_id=? AND seat_no=?", (pool_id, seat_no))
        conn.execute("UPDATE seats SET deleted_at=? WHERE pool_id=? AND seat_no=? AND deleted_at IS NULL",
                     (datetime.now(TZ).isoformat(timespec="seconds"), pool_id, seat_no))


def set_class_password(teacher_id: int, pool_id: int, new_password: str | None = None) -> str:
    """換一組（不給參數）或自訂。已領取的學生不受影響（他們用的是各自的憑證）。"""
    owned_pool(teacher_id, pool_id)
    p = (new_password or generate_class_password()).strip().upper()
    if not (3 <= len(p) <= 20):
        raise ValueError("班級密碼要 3～20 個字。")
    pw_hash, pw_enc = _password_fields(p)
    with db.transaction() as conn:
        conn.execute("UPDATE pools SET password_hash=?, class_password_enc=? WHERE id=?", (pw_hash, pw_enc, pool_id))
    return p


# ---------------------------------------------------------------- 學生領取

class ClaimError(Exception):
    def __init__(self, message_zh: str):
        super().__init__(message_zh)
        self.message_zh = message_zh


def pool_by_slug(slug: str) -> Pool:
    r = db.connect().execute("SELECT * FROM pools WHERE slug=?", (slug,)).fetchone()
    if r is None:
        raise ClaimError("找不到這個領取連結，請向老師確認網址。")
    return Pool.from_row(r)


def _password_ok(pool_id: int, given: str) -> bool:
    g = (given or "").strip().upper()
    plain = class_password_of(pool_id)
    if plain is not None:
        return hmac.compare_digest(g.encode("utf-8"), plain.encode("utf-8"))
    h = db.connect().execute("SELECT password_hash FROM pools WHERE id=?", (pool_id,)).fetchone()["password_hash"]
    return bcrypt.checkpw(g.encode("utf-8"), h.encode("ascii"))


PIN_MAX_FAILS = 5
PIN_LOCK_MINUTES = 10
# 個人密碼的 bcrypt 強度取 10（預設 12）：全班同時領取時，小型主機的 CPU 會被 bcrypt 吃滿、要等十秒上下。
# 個人密碼只有 4 碼以上數字，資料庫外洩時強度 12 也擋不住窮舉；線上猜測靠連錯鎖定，與強度無關。
# 已存的雜湊自帶強度，比對照舊；老師密碼維持預設 12（登入次數少）。
PIN_BCRYPT_ROUNDS = 10


def _check_pin_format(pin: str) -> str:
    p = (pin or "").strip()
    if not (4 <= len(p) <= 6 and p.isdigit()):
        raise ClaimError("個人密碼要是 4～6 位數字。")
    return p


def lookup(slug: str, student_id: str) -> dict:
    """兩步驟領取的第一步：這個學號在這堂課有沒有設定過個人密碼。只回傳是否已領取，不含任何內容。"""
    pool = pool_by_slug(slug)
    sid = normalize_student_id(student_id)
    r = db.connect().execute("SELECT pin_hash FROM seats WHERE pool_id=? AND student_id=? AND deleted_at IS NULL",
                             (pool.id, sid)).fetchone()
    return {"student_id": sid, "registered": bool(r and r["pin_hash"])}


def claim(slug: str, class_password: str, student_id: str, pin: str, audit_ack: bool) -> tuple[Pool, str, str]:
    """第一次領取（或被老師重置後重領）：班級密碼＋學號＋自設個人密碼。回傳 (池, 憑證, 整理後的學號)。"""
    pool = pool_by_slug(slug)
    if not _password_ok(pool.id, class_password):
        raise ClaimError("班級密碼不正確。")
    if pool.status == "ended":
        raise ClaimError("本堂課已結束。")
    sid = normalize_student_id(student_id)
    p = _check_pin_format(pin)
    if pool.audit and not audit_ack:
        raise ClaimError("請先閱讀並確認稽核告知。")
    pin_h = bcrypt.hashpw(p.encode("utf-8"), bcrypt.gensalt(rounds=PIN_BCRYPT_ROUNDS)).decode("ascii")
    now = datetime.now(TZ).isoformat(timespec="seconds")
    with db.transaction() as conn:
        row = conn.execute("SELECT seat_no, pin_hash FROM seats WHERE pool_id=? AND student_id=? AND deleted_at IS NULL",
                           (pool.id, sid)).fetchone()
        if row and row["pin_hash"]:
            raise ClaimError(f"學號 {sid} 已經領取過了，請用你的個人密碼登入。"
                             "如果不是你領的，或忘記個人密碼，請找老師重置。")
        if row is None:
            active = conn.execute("SELECT COUNT(*) FROM seats WHERE pool_id=? AND deleted_at IS NULL",
                                  (pool.id,)).fetchone()[0]
            cap = conn.execute("SELECT max_students FROM pools WHERE id=?", (pool.id,)).fetchone()[0]
            if active >= cap:
                raise ClaimError(f"本堂課人數已滿（上限 {cap} 人），請找老師。")
            seat_no = _new_seat(conn, pool.id, sid)
        else:
            seat_no = row["seat_no"]       # 被重置過的帳號：額度與對話延續
        conn.execute("UPDATE seats SET pin_hash=?, pin_fails=0, pin_locked_until=NULL, audit_ack_at=? "
                     "WHERE pool_id=? AND seat_no=?", (pin_h, now if pool.audit else None, pool.id, seat_no))
        token = _add_token(conn, pool.id, seat_no)
    return pool, token, sid


def student_login(slug: str, student_id: str, pin: str) -> tuple[Pool, str, str]:
    """之後每次登入（任何裝置）：學號＋個人密碼，發一個新憑證，舊裝置的照常可用。連錯 5 次鎖 10 分鐘。"""
    pool = pool_by_slug(slug)
    sid = normalize_student_id(student_id)
    now = datetime.now(TZ)
    conn = db.connect()
    row = conn.execute("SELECT seat_no, pin_hash, pin_fails, pin_locked_until FROM seats WHERE pool_id=? AND "
                       "student_id=? AND deleted_at IS NULL", (pool.id, sid)).fetchone()
    if row is None or not row["pin_hash"]:
        raise ClaimError("這個學號還沒有領取，請先用老師給的班級密碼領取。")
    if row["pin_locked_until"] and datetime.fromisoformat(row["pin_locked_until"]) > now:
        raise ClaimError("個人密碼錯太多次，請 10 分鐘後再試，或找老師重置。")
    ok = bcrypt.checkpw((pin or "").strip().encode("utf-8"), row["pin_hash"].encode("ascii"))
    if not ok:
        fails = row["pin_fails"] + 1
        locked = (now + timedelta(minutes=PIN_LOCK_MINUTES)).isoformat(timespec="seconds") \
            if fails >= PIN_MAX_FAILS else None
        # 錯誤次數要先寫入、離開交易後才丟錯：在交易內丟錯會回滾，鎖定永遠不會生效
        with db.transaction() as conn:
            conn.execute("UPDATE seats SET pin_fails=?, pin_locked_until=? WHERE pool_id=? AND seat_no=?",
                         (0 if locked else fails, locked, pool.id, row["seat_no"]))
        raise ClaimError("個人密碼不正確。" + ("已鎖定 10 分鐘。" if locked else ""))
    with db.transaction() as conn:
        conn.execute("UPDATE seats SET pin_fails=0, pin_locked_until=NULL WHERE pool_id=? AND seat_no=?",
                     (pool.id, row["seat_no"]))
        token = _add_token(conn, pool.id, row["seat_no"])
    return pool, token, sid


# ---------------------------------------------------------------- 即時用量（唯讀）

def live(teacher_id: int, pool_id: int) -> dict:
    pool = owned_pool(teacher_id, pool_id)
    conn = db.connect()
    rate = usd_twd_rate(teacher_id)
    stats = {r["seat_no"]: r for r in conn.execute(
        "SELECT seat_no, COUNT(*) AS n, SUM(status='ok') AS ok, SUM(status LIKE 'denied:%') AS denied, "
        "SUM(status LIKE 'upstream_%' OR status='interrupted') AS errors, MAX(ts) AS last_ts, "
        "SUM(input_tokens + cache_write_5m + cache_write_1h + cache_read) AS tok_in, SUM(output_tokens) AS tok_out "
        "FROM usage_records WHERE pool_id=? GROUP BY seat_no", (pool_id,))}
    bal = {r["seat_no"]: r for r in conn.execute("SELECT * FROM balances WHERE pool_id=?", (pool_id,))}
    seats = []
    for s in conn.execute("SELECT * FROM seats WHERE pool_id=? AND deleted_at IS NULL ORDER BY student_id", (pool_id,)):
        st, b = stats.get(s["seat_no"]), bal.get(s["seat_no"])
        spent = b["spent_micro"] if b else 0
        reserved = b["reserved_micro"] if b else 0
        devices = conn.execute("SELECT COUNT(*) FROM seat_tokens WHERE pool_id=? AND seat_no=?",
                               (pool_id, s["seat_no"])).fetchone()[0]
        limit = max(0, pool.per_seat_micro + s["quota_adjust_micro"])
        seats.append({"seat_no": s["seat_no"], "student_id": s["student_id"], "claimed": bool(s["pin_hash"]),
                      "devices": devices, "paused": bool(s["paused"]),
                      "adjust_twd": s["quota_adjust_micro"] / 1e6 * rate, "limit_twd": limit / 1e6 * rate,
                      "spent_twd": spent / 1e6 * rate, "reserved_twd": reserved / 1e6 * rate,
                      "remaining_twd": max(0, limit - spent - reserved) / 1e6 * rate,
                      "requests": st["n"] if st else 0, "ok": st["ok"] if st else 0,
                      "denied": st["denied"] if st else 0, "errors": st["errors"] if st else 0,
                      "last_ts": st["last_ts"] if st else None,
                      "tokens_in": st["tok_in"] if st else 0, "tokens_out": st["tok_out"] if st else 0})
    pb = bal.get(0)
    p_spent = pb["spent_micro"] if pb else 0
    p_res = pb["reserved_micro"] if pb else 0
    return {"pool": pool_public(pool, rate), "seats": seats,
            "totals": {"spent_twd": p_spent / 1e6 * rate, "reserved_twd": p_res / 1e6 * rate,
                       "remaining_twd": max(0, pool.budget_micro - p_spent - p_res) / 1e6 * rate}}


def pool_public(p: Pool, rate: float) -> dict:
    """給老師後台看的池資料，金額換成台幣；結束的池附上內容到期時間與剩餘天數。"""
    from .retention import expiry
    r = db.connect().execute("SELECT ended_at, purged_at FROM pools WHERE id=?", (p.id,)).fetchone()
    exp = expiry(r["ended_at"], p.retention_days)
    days_left = None if exp is None else (exp - datetime.now(TZ)).total_seconds() / 86400
    return {"id": p.id, "slug": p.slug, "name": p.name, "client_kind": p.client_kind, "status": p.status,
            "content_expires_at": exp.isoformat(timespec="minutes") if exp else None,
            "content_days_left": days_left, "purged_at": r["purged_at"],
            "budget_twd": p.budget_micro / 1e6 * rate, "per_seat_twd": p.per_seat_micro / 1e6 * rate,
            "allowed_models": list(p.allowed_models), "fallback_model": p.fallback_model, "effort": p.effort,
            "output_cap": p.output_cap, "hours": list(p.hours), "code_exec": p.code_exec, "web_search": p.web_search,
            "audit": p.audit, "retention_days": p.retention_days, "usd_twd_rate": rate,
            "max_students": db.connect().execute("SELECT max_students FROM pools WHERE id=?", (p.id,)).fetchone()[0],
            "orphan_files": db.connect().execute("SELECT COUNT(*) FROM files WHERE pool_id=? AND remote_orphan=1",
                                                 (p.id,)).fetchone()[0],
            "class_password": class_password_of(p.id)}   # 只給老師端 API；學生端的 /c/{slug}/info 不用這個函式


def twd_to_micro(twd: float, rate: float) -> int:
    return int(round(twd / rate * 1e6))
