# 安裝說明

給負責架設的人（學校資訊人員，或會用 Docker 的老師）。一份可以給校內多位老師共用，每位老師用自己的帳號和自己的 API key。

## 準備

- 一台能跑 Docker（含 Docker Compose）的主機，需要連得到 `api.anthropic.com`。
- 一個 https 網址。學生會輸入密碼，正式使用一定要有 https；第 5 步說明怎麼做。
- 老師各自準備一把 Anthropic API key，架設的人不需要。

## 1. 下載

```bash
git clone https://github.com/Waysem-tw/classroom-ai-gateway.git
cd classroom-ai-gateway
cp .env.example .env
mkdir -p data backup
docker compose build
```

## 2. 產生主密鑰

```bash
docker compose run --rm --no-deps gateway python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

把印出來的那一串填到 `.env` 的 `GATEWAY_SECRET=` 後面。

> **主密鑰要保管好。** 它用來加密老師的 API key、簽登入憑證。遺失或換掉之後，所有老師都要重新輸入 key；
> 外流的話，拿到資料庫的人就解得開 key。沒有設定主密鑰，系統不會啟動。

## 3. 填其他設定

編輯 `.env`：

| 設定 | 說明 |
|---|---|
| `GATEWAY_PUBLIC_URL` | 學生與老師實際連的網址，例如 `https://class.example.edu`，結尾不要斜線 |
| `GATEWAY_CLIENT_IP_HEADER` | 前面的代理用哪個標頭轉交使用者的真實位址，見第 5 步。沒有代理就留空 |
| `GATEWAY_BIND`、`GATEWAY_PORT` | 主機上的位址與連接埠，預設 `127.0.0.1:8093`，只有主機本身連得到 |
| `GATEWAY_UID`、`GATEWAY_GID` | Linux 填 `id -u`、`id -g` 的結果，`data` 和 `backup` 才寫得進去 |

Linux 上把 `.env` 的權限設成只有自己能讀：`chmod 600 .env`。

## 4. 啟動並建立老師帳號

```bash
docker compose up -d
docker compose exec gateway python scripts/create_teacher.py teacher1
```

密碼會要你輸入兩次，至少 8 個字。把帳號和密碼交給老師，請老師第一次登入後自己改掉。

確認有起來：在主機上執行 `curl http://127.0.0.1:8093/health`，會回 `{"ok":true}`。

> **只想先在自己電腦上試**：把 `GATEWAY_PUBLIC_URL` 改成 `http://127.0.0.1:8093`，
> 瀏覽器開 `http://127.0.0.1:8093/admin` 就能登入。

## 5. 接上 https

讓反向代理或通道把 https 網址轉到 `http://127.0.0.1:8093`。三種常見做法擇一：

**Caddy**（自動申請憑證，主機要有固定的對外位址）：

```
class.example.edu {
    reverse_proxy 127.0.0.1:8093
}
```

`.env` 填 `GATEWAY_CLIENT_IP_HEADER=X-Forwarded-For`。

**Nginx**：

```nginx
location / {
    proxy_pass http://127.0.0.1:8093;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_buffering off;          # AI 的回答要逐字顯示，不能等全部收完
    proxy_read_timeout 600s;      # 產生檔案可能要好幾分鐘
    client_max_body_size 12m;     # 學生單一檔案上限 10 MB
}
```

`.env` 填 `GATEWAY_CLIENT_IP_HEADER=X-Forwarded-For`。

**Cloudflare Tunnel**（主機不用固定的對外位址，也不用開連接埠）：通道的服務位址填 `http://127.0.0.1:8093`，
`.env` 填 `GATEWAY_CLIENT_IP_HEADER=CF-Connecting-IP`。

> `GATEWAY_CLIENT_IP_HEADER` 只影響登入次數限制。有代理卻沒填，所有人會被算成同一個來源，
> 很多人同時登入時可能被擋下；沒有代理卻填了，別人可以偽造來源、繞過次數限制。

改完 `.env` 要重新建立容器才會生效：`docker compose up -d`。

## 平常維護

| 要做的事 | 指令 |
|---|---|
| 老師忘記密碼 | `docker compose exec gateway python scripts/create_teacher.py teacher1 --reset` |
| 看紀錄 | `docker compose logs -f gateway` |
| 停止 | `docker compose down`（資料在 `data/`，不會消失） |
| 更新 | 先做備份，再 `git pull`、`docker compose up -d --build` |

更新或重新啟動時，正在進行的對話會中斷，請避開上課時間。

### 核對單價

`app/prices.toml` 是計算額度用的單價表。Anthropic 調整價格或推出新模型時不會自動更新，
請對照[官方價格頁](https://claude.com/pricing)修改，再執行 `docker compose up -d --build`。
系統算的是估計值，實際費用以老師的 Anthropic 帳單為準。

### 備份與還原

系統每天把資料庫寫一份到 `backup/`，保留 30 份，還原步驟寫在裡面的 `README.txt`。

- `backup/` 和資料在同一台主機，**硬碟壞掉會一起不見，請再複製到別的地方**。
- `backup/` 裡有主密鑰，拿到整個資料夾的人就解得開老師的 API key，請限制誰能讀。
- 不要直接複製運作中的 `data/gateway.db`，最新的資料可能還在旁邊的 `-wal` 檔裡。
- 系統到期刪除學生內容後，舊備份裡還會留到該份備份被輪替掉為止。

## 管理者該知道的事

- **能進這台主機的人，技術上拿得到老師的 API key，也看得到所有學生的對話**，即使老師沒開稽核。
  請限制誰能登入主機，並告訴老師這件事。
- 請老師使用專用的 key，並在 Anthropic Console 設花費上限，萬一外流，損失才有上限。
- 只能開一個容器、一個行程。額度與次數限制在同一個行程裡處理，開多份會算錯。
- 時區固定為 UTC+8。
- 給未成年學生使用前，請和老師一起看[老師使用說明的第六節](guides/teacher_guide.md#六給未成年學生使用前)。

## 常見問題

| 狀況 | 處理 |
|---|---|
| 容器一直重啟，紀錄寫 `GATEWAY_SECRET 沒有設定或格式不對` | 回到第 2 步產生主密鑰；整串貼上，前後不要有引號或空白 |
| 紀錄寫 `unable to open database file` 或 `Permission denied` | `data`、`backup` 資料夾的擁有者和 `GATEWAY_UID`、`GATEWAY_GID` 不一致 |
| 登入成功後又跳回登入頁 | `GATEWAY_PUBLIC_URL` 是 https，卻用 http 開。改用 https 網址開，或試用時把設定改成 http |
| AI 的回答等很久才一次出現 | 代理把回應緩衝起來了，Nginx 要加 `proxy_buffering off` |
| 很多人同時登入時出現「次數太多」 | 前面有代理但沒填 `GATEWAY_CLIENT_IP_HEADER` |
| 上傳檔案失敗，代理回 413 | 調高代理的上傳大小限制（Nginx 是 `client_max_body_size`） |
