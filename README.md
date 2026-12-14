# 課堂 AI Gateway

**AI 教學輔助系統：老師用自己的 API key，帶全班在課堂上動手用 AI，費用和額度都看得到、管得住。**

目前支援 Anthropic 的 Claude。

學生打開老師給的連結，輸入學號就能開始問問題、分析資料、做圖表和簡報，不用註冊、不用付費、不用安裝。老師在後台設定每人額度、開放時段與可用模型，上課時即時看每位學生用了多少。適合學校裡會用 Docker 的人架一份，給校內老師共用。

*A self-hosted teaching-support system for hands-on AI lessons: teachers bring their own API key, set per-student budgets and opening hours, and follow usage live; students work with AI in the browser with just a student ID. Currently supports Anthropic's Claude. Runs as a single Docker container. The interface is in Traditional Chinese.*

![學生操作頁](docs/images/student_chat.png)

![老師後台](docs/images/teacher_pool.png)

（畫面內容是示範資料）

## 能做什麼

**老師**

- 一門課開一個「點數池」：設定總預算、每人額度、可用模型、人數上限與每週開放時段。
- 即時看每位學生的花費、剩餘額度與請求數；可以暫停個人或全班、調整額度。
- 可以選擇開啟稽核，看學生的對話；開了之後，學生領取前一定會看到告知。
- 課後報告，匯出用量與稽核紀錄。
- 學期結束後，依設定的天數自動刪除學生內容。

**學生**

- 手機或電腦的瀏覽器就能用，換裝置用學號加個人密碼登入，對話都還在。
- 上傳 CSV、Excel、Word、PDF、圖片，請 AI 分析、畫圖，做成 Word、PPT、Excel 下載。
- 隨時看得到自己剩多少額度；額度用完就停，不會讓老師的帳單失控。

## 架設

需要一台能跑 Docker 的主機，和一個 https 網址。最短的流程：

```bash
git clone https://github.com/Waysem-tw/classroom-ai-gateway.git
cd classroom-ai-gateway
cp .env.example .env          # 照說明填主密鑰與網址
mkdir -p data backup
docker compose up -d --build
docker compose exec gateway python scripts/create_teacher.py <老師帳號>
```

完整步驟、https 設定、備份、更新與疑難排解，看[安裝說明](docs/install_guide.md)。

老師怎麼用看[老師使用說明](docs/guides/teacher_guide.md)，學生怎麼用看[學生使用說明](docs/guides/student_guide.md)。

## 使用前要知道

**費用與 API key**

- 費用由每位老師自己的 Anthropic 帳號支付。**請用專用的 key，並在 Anthropic Console 設花費上限**。
- 系統依 `app/prices.toml` 的單價計算額度。Anthropic 調整價格時不會自動更新，請架設的人自行核對。
- key 加密保存，學生與網頁都看不到。但系統要代老師發出請求，所以**能進到主機的人，技術上拿得到 key，也看得到學生的對話**。

**資料放在哪裡**

| 資料 | 位置 |
|---|---|
| 帳號、用量、對話 | 架設的主機（`data/`），每日備份在 `backup/` |
| 學生上傳與 AI 產出的檔案 | 該老師的 Anthropic 帳號 |
| 學生輸入的內容 | 每次提問都會送到 Anthropic 產生回答；學號不會送出 |

專案沒有收集使用資料的功能，不會把任何資料傳給我們。

**給未成年學生使用**

Anthropic、教育部與個資法都有相關要求。這套系統提供班級密碼、時段、額度、稽核告知與到期刪除，但**不做年齡驗證、內容過濾與家長同意**。是否符合規定，由架設的學校與開課的老師負責。開課前請先看[老師使用說明的「給未成年學生使用前」](docs/guides/teacher_guide.md#六給未成年學生使用前)。

**目前的限制**

- 模型只支援 Anthropic 的 Claude，其他公司的 API key（例如 OpenAI、Google）還不能用。
- 建立老師帳號、重設老師密碼要用指令，還沒有網頁的管理者介面（下一版規劃中）。
- 時區固定為 UTC+8，幣別固定為新台幣。
- 在一台一般規格的小型伺服器上測過 150 人同時使用，更大規模沒有測過。

## 開發

需要 Python 3.12 以上：

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r tests/requirements.txt
python -m pytest tests
```

測試全部用模擬的 Anthropic 回應，不需要 API key，也不會產生費用。

| 資料夾 | 內容 |
|---|---|
| `app/` | 後端（FastAPI＋SQLite）；`app/web/` 是前端，沒有建置步驟 |
| `scripts/` | 建立老師帳號 |
| `tests/` | 測試 |
| `docs/` | 安裝與使用說明 |

## 授權

[Apache License 2.0](LICENSE)，可以自由使用、修改與散布，商業用途也可以。用到的第三方套件見 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

這是獨立開發的專案，與 Anthropic 沒有隸屬或合作關係，也沒有經過 Anthropic 認可。Claude 與 Anthropic 是 Anthropic 的商標。使用時請遵守 [Anthropic 的條款](https://www.anthropic.com/legal/commercial-terms)與[使用政策](https://www.anthropic.com/legal/aup)。
