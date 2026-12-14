"""曾經的 bug：全行程共用一條 SQLite 連線，領取（bcrypt 在背景執行緒）同時發生時
出現 sqlite3.InterfaceError 與錯亂資料。改成每個執行緒各自連線後，多執行緒同時領取＋讀取都要正確。"""
from concurrent.futures import ThreadPoolExecutor

from app import admin, db
from conftest import make_pool


def test_many_threads_claim_at_once_without_errors(teacher):
    pid = make_pool(teacher, max_students=80)
    pool = admin.get_pool(pid)
    pw = admin.class_password_of(pid)

    def one(i):
        # 同一時間還有別的執行緒在讀（模擬後台即時用量、學生查學號）
        admin.lookup(pool.slug, f"R{i:03d}")
        return admin.claim(pool.slug, pw, f"C{i:03d}", "2468", False)[2]

    with ThreadPoolExecutor(max_workers=16) as ex:
        sids = list(ex.map(one, range(60)))
    assert sorted(sids) == [f"C{i:03d}" for i in range(60)]
    n = db.connect().execute("SELECT COUNT(*) FROM seats WHERE pool_id=? AND deleted_at IS NULL", (pid,)).fetchone()[0]
    assert n == 60
    # 個人密碼用較低的 bcrypt 強度（全班同時領取時主機 CPU 才不會被吃滿）
    h = db.connect().execute("SELECT pin_hash FROM seats WHERE pool_id=? LIMIT 1", (pid,)).fetchone()[0]
    assert h.startswith(f"$2b${admin.PIN_BCRYPT_ROUNDS:02d}$")
