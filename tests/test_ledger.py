from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from app import db, ledger
from conftest import make_pool


def test_reserve_settle_refund(teacher):
    pid = make_pool(teacher, per_seat_micro=1_000_000)
    r = ledger.reserve(pid, 1, 600_000)
    assert isinstance(r, ledger.Reservation)
    assert ledger.remaining(pid, 1).seat_micro == 400_000
    ledger.settle(r, 150_000)
    assert ledger.remaining(pid, 1).seat_micro == 850_000
    # 重複結算不重複扣
    ledger.settle(r, 999_999)
    assert ledger.remaining(pid, 1).seat_micro == 850_000


def test_quota_and_budget_denials(teacher):
    pid = make_pool(teacher, per_seat_micro=1_000_000, budget_micro=1_500_000)
    assert ledger.reserve(pid, 1, 1_000_001) == "quota"
    assert isinstance(ledger.reserve(pid, 1, 1_000_000), ledger.Reservation)
    assert ledger.reserve(pid, 2, 600_000) == "budget"     # 池只剩 500,000
    assert isinstance(ledger.reserve(pid, 2, 500_000), ledger.Reservation)


def test_concurrent_reserves_never_exceed_budget(teacher):
    pid = make_pool(teacher, per_seat_micro=10_000_000, budget_micro=2_500_000, max_students=5)

    def go(i):
        return ledger.reserve(pid, (i % 5) + 1, 100_000)

    with ThreadPoolExecutor(max_workers=16) as ex:
        results = list(ex.map(go, range(50)))
    ok = [r for r in results if isinstance(r, ledger.Reservation)]
    assert len(ok) == 25
    assert ledger.remaining(pid, 1).pool_micro == 0


def test_recover_stale_charges_reserved_amount(teacher):
    pid = make_pool(teacher, per_seat_micro=1_000_000)
    r = ledger.reserve(pid, 1, 300_000)
    with db.transaction() as conn:
        conn.execute("UPDATE reservations SET created_at = '2000-01-01T00:00:00+08:00' WHERE id = ?", (r.id,))
    assert ledger.recover_stale(timedelta(minutes=30)) == 1
    rem = ledger.remaining(pid, 1)
    assert rem.seat_micro == 700_000
    row = db.connect().execute("SELECT status, settled_micro FROM reservations WHERE id=?", (r.id,)).fetchone()
    assert (row["status"], row["settled_micro"]) == ("recovered", 300_000)
