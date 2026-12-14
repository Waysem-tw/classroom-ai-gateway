"""錢：學生額度與池預算的預扣、結算、退回、殘留回收。

唯一寫 balances 與 reservations 的模組。
不變量：
  1. 學生「已結算＋預扣中」≤ 每人額度；池「已結算＋預扣中」≤ 總預算（預扣當下檢查，原子操作）。
  2. 每筆預扣最後一定變成 settled 或 recovered；recovered 以預扣金額結算（寧可多算不少算）。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from . import db

TZ = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class Reservation:
    id: int
    pool_id: int
    seat_no: int
    amount_micro: int


@dataclass(frozen=True)
class Remaining:
    seat_micro: int
    pool_micro: int

    @property
    def usable(self) -> int:
        return min(self.seat_micro, self.pool_micro)


def _now() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def _ensure(conn, pool_id: int, seat_no: int) -> None:
    conn.execute("INSERT OR IGNORE INTO balances(pool_id, seat_no) VALUES (?, ?)", (pool_id, seat_no))


def _limits(conn, pool_id: int) -> tuple[int, int]:
    row = conn.execute("SELECT budget_micro, per_seat_micro FROM pools WHERE id = ?", (pool_id,)).fetchone()
    if row is None:
        raise KeyError(f"pool {pool_id} not found")
    return row["budget_micro"], row["per_seat_micro"]


def _remaining(conn, pool_id: int, seat_no: int) -> Remaining:
    budget, per_seat = _limits(conn, pool_id)
    adj = conn.execute("SELECT quota_adjust_micro FROM seats WHERE pool_id=? AND seat_no=?", (pool_id, seat_no)).fetchone()
    per_seat = max(0, per_seat + (adj["quota_adjust_micro"] if adj else 0))   # 個別學生加減
    s = conn.execute("SELECT spent_micro, reserved_micro FROM balances WHERE pool_id=? AND seat_no=?",
                     (pool_id, seat_no)).fetchone()
    p = conn.execute("SELECT spent_micro, reserved_micro FROM balances WHERE pool_id=? AND seat_no=0",
                     (pool_id,)).fetchone()
    s_used = (s["spent_micro"] + s["reserved_micro"]) if s else 0
    p_used = (p["spent_micro"] + p["reserved_micro"]) if p else 0
    return Remaining(seat_micro=max(0, per_seat - s_used), pool_micro=max(0, budget - p_used))


def remaining(pool_id: int, seat_no: int) -> Remaining:
    """唯讀：policy 用來算付得起的輸出量；後台用來顯示剩餘額度。"""
    return _remaining(db.connect(), pool_id, seat_no)


def reserve(pool_id: int, seat_no: int, amount_micro: int) -> Reservation | str:
    """原子地同時預扣學生額度與池預算。不夠時回傳拒絕原因字串 'quota' 或 'budget'。"""
    if amount_micro < 0:
        raise ValueError("amount must be non-negative")
    with db.transaction() as conn:
        rem = _remaining(conn, pool_id, seat_no)
        if amount_micro > rem.seat_micro:
            return "quota"
        if amount_micro > rem.pool_micro:
            return "budget"
        _ensure(conn, pool_id, seat_no)
        _ensure(conn, pool_id, 0)
        for s in (seat_no, 0):
            conn.execute("UPDATE balances SET reserved_micro = reserved_micro + ? WHERE pool_id=? AND seat_no=?",
                         (amount_micro, pool_id, s))
        cur = conn.execute("INSERT INTO reservations(pool_id, seat_no, amount_micro, created_at) VALUES (?,?,?,?)",
                           (pool_id, seat_no, amount_micro, _now()))
        return Reservation(cur.lastrowid, pool_id, seat_no, amount_micro)


def _close(conn, res_id: int, actual_micro: int, status: str) -> int:
    row = conn.execute("SELECT * FROM reservations WHERE id = ?", (res_id,)).fetchone()
    if row is None:
        raise KeyError(f"reservation {res_id} not found")
    if row["status"] != "open":
        return row["settled_micro"]  # 重複結算是 no-op（跑兩次也安全）
    for s in (row["seat_no"], 0):
        conn.execute("UPDATE balances SET reserved_micro = reserved_micro - ?, spent_micro = spent_micro + ? "
                     "WHERE pool_id=? AND seat_no=?", (row["amount_micro"], actual_micro, row["pool_id"], s))
    conn.execute("UPDATE reservations SET status=?, settled_micro=? WHERE id=?", (status, actual_micro, res_id))
    return actual_micro


def settle(res: Reservation, actual_micro: int) -> int:
    """把預扣換成實際費用並退回差額。actual 超過預扣時照實記錄（代表估算有漏洞，紀錄可追查）。"""
    if actual_micro < 0:
        raise ValueError("actual must be non-negative")
    with db.transaction() as conn:
        return _close(conn, res.id, actual_micro, "settled")


def recover_stale(older_than: timedelta) -> int:
    """啟動時呼叫：處理程式當掉留下的預扣，以預扣金額結算（寧可多算不少算）。回傳處理筆數。"""
    cutoff = (datetime.now(TZ) - older_than).isoformat(timespec="seconds")
    with db.transaction() as conn:
        rows = conn.execute("SELECT id, amount_micro FROM reservations WHERE status='open' AND created_at < ?",
                            (cutoff,)).fetchall()
        for r in rows:
            _close(conn, r["id"], r["amount_micro"], "recovered")
        return len(rows)
