"""建立老師帳號，或替忘記密碼的老師重設（部署者用；網頁不開放註冊）。

用法（在專案根目錄或容器內 /srv）：
    python scripts/create_teacher.py <帳號>            建立
    python scripts/create_teacher.py <帳號> --reset    重設密碼（其他裝置的登入一併失效）
密碼會在終端機互動輸入，不出現在指令列與歷史紀錄。資料庫位置同 app（GATEWAY_DB 或 data/gateway.db）。
"""
import getpass
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parent.parent / ".env")
from app import admin, db  # noqa: E402


def main() -> int:
    args = [a for a in sys.argv[1:] if a != "--reset"]
    reset = "--reset" in sys.argv[1:]
    if len(args) != 1 or args[0] in ("-h", "--help"):
        print(__doc__)
        return 2
    username = args[0]
    exists = db.connect().execute("SELECT 1 FROM teachers WHERE username=? COLLATE NOCASE", (username,)).fetchone()
    if reset and not exists:
        print(f"帳號 {username} 不存在")
        return 1
    if not reset and exists:
        print(f"帳號 {username} 已存在（要重設密碼請加 --reset）")
        return 1
    pw = getpass.getpass("密碼：")
    if len(pw) < admin.TEACHER_PW_MIN or pw != getpass.getpass("再輸入一次："):
        print(f"密碼至少 {admin.TEACHER_PW_MIN} 個字，且兩次要相同")
        return 1
    if reset:
        admin.reset_teacher_password(username, pw)
        print(f"已重設老師 {username} 的密碼，其他裝置上的登入已失效")
    else:
        tid = admin.create_teacher(username, pw)
        print(f"已建立老師 {username}（id={tid}），請到 /admin 登入並設定 API key 與匯率")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
