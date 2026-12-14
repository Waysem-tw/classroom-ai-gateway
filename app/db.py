"""SQLite 連線與資料表。金額一律存整數微美元（1 美元 = 1,000,000）。

balances／reservations 只有 ledger 寫。
"""
from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
_lock = threading.RLock()        # 寫入交易在行程內排隊（ledger 的原子性）
# 每個執行緒各自一條連線（全行程共用一條的話，bcrypt 丟到背景執行緒後
# 多個執行緒同時用同一條連線 → sqlite3.InterfaceError、讀到錯亂資料）。WAL 讓多條連線同時讀，寫入靠 transaction。
_local = threading.local()
_path: str | None = None
_gen = 0                         # 換資料庫（測試）時遞增，各執行緒的舊連線下次取用時重開
BUSY_TIMEOUT_MS = 10000

SCHEMA = """
CREATE TABLE IF NOT EXISTS teachers (
    id INTEGER PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    key_enc TEXT,
    key_verified_at TEXT,
    usd_twd_rate REAL NOT NULL DEFAULT 32.0
);
CREATE TABLE IF NOT EXISTS pools (
    id INTEGER PRIMARY KEY,
    teacher_id INTEGER NOT NULL REFERENCES teachers(id),
    slug TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    client_kind TEXT NOT NULL,             -- 課程類型，'chat'＝網頁聊天課
    budget_micro INTEGER NOT NULL,
    per_seat_micro INTEGER NOT NULL,
    allowed_models TEXT NOT NULL,          -- JSON 陣列
    fallback_model TEXT NOT NULL,
    effort TEXT,                           -- NULL = 不改寫
    output_cap INTEGER NOT NULL DEFAULT 32000,
    hours TEXT NOT NULL DEFAULT '[]',      -- JSON：[{"days":[0..6],"start":"HH:MM","end":"HH:MM"}]，空陣列 = 不限
    code_exec INTEGER NOT NULL DEFAULT 1,
    web_search INTEGER NOT NULL DEFAULT 0,
    web_search_max_uses INTEGER NOT NULL DEFAULT 5,
    audit INTEGER NOT NULL DEFAULT 0,
    retention_days INTEGER NOT NULL DEFAULT 30,
    upload_limit_mb INTEGER NOT NULL DEFAULT 10,
    seat_from INTEGER NOT NULL DEFAULT 1,
    seat_to INTEGER NOT NULL DEFAULT 60,
    password_hash TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'paused', 'ended')),
    ended_at TEXT
);
CREATE TABLE IF NOT EXISTS seats (
    pool_id INTEGER NOT NULL REFERENCES pools(id),
    seat_no INTEGER NOT NULL,
    token_hash TEXT UNIQUE,
    claimed_at TEXT,
    paused INTEGER NOT NULL DEFAULT 0,
    audit_ack_at TEXT,
    PRIMARY KEY (pool_id, seat_no)
);
CREATE TABLE IF NOT EXISTS balances (
    pool_id INTEGER NOT NULL,
    seat_no INTEGER NOT NULL,              -- 0 = 整池
    spent_micro INTEGER NOT NULL DEFAULT 0,
    reserved_micro INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (pool_id, seat_no)
);
CREATE TABLE IF NOT EXISTS reservations (
    id INTEGER PRIMARY KEY,
    pool_id INTEGER NOT NULL,
    seat_no INTEGER NOT NULL,
    amount_micro INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'settled', 'recovered')),
    settled_micro INTEGER
);
CREATE TABLE IF NOT EXISTS usage_records (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    pool_id INTEGER NOT NULL,
    seat_no INTEGER NOT NULL,
    client_kind TEXT NOT NULL,
    model TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_5m INTEGER NOT NULL DEFAULT 0,
    cache_write_1h INTEGER NOT NULL DEFAULT 0,
    cache_read INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    container_seconds REAL NOT NULL DEFAULT 0,
    web_searches INTEGER NOT NULL DEFAULT 0,
    cost_micro INTEGER NOT NULL DEFAULT 0,
    usd_twd_rate REAL NOT NULL,
    status TEXT NOT NULL,                  -- ok / denied:<原因> / upstream_error / interrupted
    detail TEXT
);
CREATE TABLE IF NOT EXISTS audit_entries (
    id INTEGER PRIMARY KEY,
    usage_id INTEGER NOT NULL REFERENCES usage_records(id),
    input_text TEXT,
    reply_text TEXT,
    expires_at TEXT
);
CREATE TABLE IF NOT EXISTS conversations (
    id INTEGER PRIMARY KEY,
    pool_id INTEGER NOT NULL,
    seat_no INTEGER NOT NULL,
    title TEXT,
    created_at TEXT NOT NULL,
    model TEXT,
    container_id TEXT,                     -- 程式執行容器，跨回合沿用（檔案與變數保留）
    container_expires_at TEXT
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    conv_id INTEGER NOT NULL REFERENCES conversations(id),
    role TEXT NOT NULL,
    content_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    pool_id INTEGER NOT NULL,
    seat_no INTEGER NOT NULL,
    conv_id INTEGER,
    source TEXT NOT NULL CHECK (source IN ('upload', 'generated')),
    filename TEXT NOT NULL,
    size INTEGER,
    anthropic_file_id TEXT,
    expires_at TEXT,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_usage_pool ON usage_records(pool_id, seat_no, ts);
CREATE INDEX IF NOT EXISTS ix_res_open ON reservations(status, created_at);
"""


def db_path() -> Path:
    return Path(os.environ.get("GATEWAY_DB", PROJECT / "data" / "gateway.db"))


def _open(p: str) -> sqlite3.Connection:
    # check_same_thread 保持預設 True：連線若被誤傳到別的執行緒會立刻報錯，而不是靜默錯亂
    conn = sqlite3.connect(p, isolation_level=None, timeout=BUSY_TIMEOUT_MS / 1000)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    return conn


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    """取得目前執行緒的連線（沒有就開）。傳 path（測試用暫存檔）會換資料庫並初始化資料表。
    不支援 ':memory:'：每個執行緒各自連線，記憶體資料庫無法共用。"""
    global _path, _gen
    with _lock:
        if path is not None or _path is None:
            p = str(path or db_path())
            if p == ":memory:":
                raise ValueError("需要檔案資料庫（每個執行緒各自連線，':memory:' 無法共用）")
            Path(p).parent.mkdir(parents=True, exist_ok=True)
            init = _open(p)
            init.execute("PRAGMA journal_mode = WAL")
            init.executescript(SCHEMA)
            _migrate(init)
            init.close()
            _path, _gen = p, _gen + 1
        gen, p = _gen, _path
    conn = getattr(_local, "conn", None)
    if conn is None or getattr(_local, "gen", None) != gen:
        if conn is not None:
            conn.close()
        conn = _open(p)
        _local.conn, _local.gen = conn, gen
    return conn


_ADDED_COLUMNS = {   # 後來新增的欄位；舊資料庫啟動時補上
    "teachers": [("pw_ver", "INTEGER NOT NULL DEFAULT 0")],   # 改密碼時 +1，舊的登入 cookie 隨之失效
    "conversations": [("model", "TEXT"), ("container_id", "TEXT"), ("container_expires_at", "TEXT")],
    "files": [("conv_id", "INTEGER"),
              ("remote_orphan", "INTEGER NOT NULL DEFAULT 0")],   # 本地已刪、Anthropic 端因無 key 刪不掉
    "pools": [("purged_at", "TEXT"),       # 學生內容已依保存期限刪除的時間
              ("max_students", "INTEGER NOT NULL DEFAULT 60"),   # 取代座號範圍
              ("class_password_enc", "TEXT")],                   # 可還原加密，老師後台看得到
    "seats": [("student_id", "TEXT"),      # 學生自行輸入的學號（seat_no 改為池內流水號）
              ("deleted_at", "TEXT"),
              ("pin_hash", "TEXT"),         # 學生自設個人密碼（bcrypt），跨週、跨裝置登入用
              ("pin_fails", "INTEGER NOT NULL DEFAULT 0"),
              ("pin_locked_until", "TEXT"),
              ("quota_adjust_micro", "INTEGER NOT NULL DEFAULT 0")],   # 老師對個別學生的額度加減
}


def _migrate(conn: sqlite3.Connection) -> None:
    for table, cols in _ADDED_COLUMNS.items():
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, typ in cols:
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {typ}")
    # 同一池內，未刪除的學號不可重複（大小寫已在寫入前統一）
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_seat_student ON seats(pool_id, student_id) "
                 "WHERE deleted_at IS NULL AND student_id IS NOT NULL")
    # 一個學號可有多個登入憑證（多台裝置）；舊的 seats.token_hash 搬過來後不再使用
    conn.execute("CREATE TABLE IF NOT EXISTS seat_tokens (token_hash TEXT PRIMARY KEY, pool_id INTEGER NOT NULL, "
                 "seat_no INTEGER NOT NULL, created_at TEXT NOT NULL)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_seat_tokens_seat ON seat_tokens(pool_id, seat_no)")
    conn.execute("INSERT OR IGNORE INTO seat_tokens(token_hash, pool_id, seat_no, created_at) "
                 "SELECT token_hash, pool_id, seat_no, COALESCE(claimed_at, '') FROM seats WHERE token_hash IS NOT NULL")
    conn.execute("UPDATE seats SET token_hash = NULL WHERE token_hash IS NOT NULL")


class transaction:
    """BEGIN IMMEDIATE … COMMIT；同一行程內再加 RLock，避免並行請求交錯（ledger 的原子性靠這個）。"""

    def __enter__(self) -> sqlite3.Connection:
        _lock.acquire()
        self.conn = connect()
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            self.conn.execute("ROLLBACK" if exc_type else "COMMIT")
        finally:
            _lock.release()
