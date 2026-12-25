# 外部平台與 API 申請步驟手冊（Threads / Meta / Gemini / Telegram）

> [!WARNING]
> **流程時效與版本聲明**
> - **本文件最後實測與驗證日期：2026 年 12 月 9 日**
> - Meta（Threads / Facebook Developer Console）、Google AI Studio 與 Telegram 的後台介面、選單名稱、金鑰格式與免費／計費規則**會隨時間不定期改版**。
> - 若你閱讀本文件時發現後台按鈕名稱或路徑與下方步驟不完全一致，請以各節附上的**官方最新文件連結**為準，並對應相同的核心目標（拿取 Token / 開啟權限 / 設費用上限）。

---

## 總覽：你需要準備什麼？

- **只跑沙盒測試（`DRY_RUN=true`，不發真文）**：完成 **一（Gemini）** + **二（Telegram）** 即可。
- **正式自動發到 Threads（`DRY_RUN=false`）**：再補完 **三（Threads & Meta Developer App）** + **四（自動化收尾）**。

---

## 一、Google AI Studio（取得 `GEMINI_API_KEY` 與設定費用硬上限）

> 流程驗證日期：**2026 年 12 月 9 日** ｜ 官方入口：[Google AI Studio](https://aistudio.google.com/) ｜ [Gemini API 官方文件](https://ai.google.dev/gemini-api/docs)

### 1. 建立 API Key
- [ ] 前往 [aistudio.google.com/apikey](https://aistudio.google.com/apikey) 並登入 Google 帳號
- [ ] 點 **Create API key** → 選擇建立新專案（建議獨立一個專案給本機器人）
- [ ] 複製生成的 API Key → 貼入 `.env` 的 `GEMINI_API_KEY=`
  - *2026 年實測註記*：Google AI Studio 新生成的 API Key 已全面改為 **`AQ.` 開頭**（Authorization Key，取代舊版 `AIza...`），本專案使用的官方 `google-genai` SDK 原生完全相容。

### 2. 防止超支的兩種設定（二選一）
- **方案 A｜完全免費（Free Tier，保證 NT\$0）**
  - 在左側 **Billing** 頁面只要狀態維持 **`• Free`**、**不要點 `Set up prepay`**，就鎖死在免費層，當日額度用完只會回 `429` 不會扣款。
- **方案 B｜已啟用付費或使用 Google AI Pro 抵用金（設硬封頂）**
  - 若你在 **Billing** 頁面啟用了 Prepay（或領取 Google AI Pro 附贈的每月 US\$10 Credits），務必到左側 **`Spend`** → 選擇專案 → **Edit spend cap** 設定 **Monthly spend cap**（例如 US\$8，留緩衝給約 10 分鐘帳務同步延遲）。
  - 建議同步在 `.env` 調低程式端每日呼叫硬熔斷（例如 `MAX_DAILY_LLM_CALLS=5` 或 `20`）。

---

## 二、Telegram Bot（取得 `TELEGRAM_BOT_TOKEN` 與 `ALLOWED_TELEGRAM_USER_ID`）

> 流程驗證日期：**2026 年 12 月 9 日** ｜ 官方文件：[Telegram Bots 官方說明](https://core.telegram.org/bots)

### 1. 建立審核用 Bot
- [ ] 打開 Telegram 搜尋 **`@BotFather`**（認明官方藍勾）→ 按 **Start**
- [ ] 傳送 `/newbot`
- [ ] 輸入 Bot **顯示名稱**（例：`我的 Threads 小編`）
- [ ] 輸入 Bot **帳號名稱**（必須英文且以 `bot` 結尾，例：`my_curator_bot`）
- [ ] 複製回傳的 Token（格式 `1234567890:ABC...`）→ 貼入 `.env` 的 `TELEGRAM_BOT_TOKEN=`
- [ ] **重要**：點開你新建立的 Bot 連結並按下 **Start**，否則 Bot 無法主動推播訊息給你

### 2. 取得個人純數字 User ID（白名單防呆）
- [ ] 在 Telegram 搜尋 **`@userinfobot`**（或 `@RawDataBot`）→ 按 **Start**
- [ ] 複製 **`Id:`** 後面的純數字 → 貼入 `.env` 的 `ALLOWED_TELEGRAM_USER_ID=`

---

## 三、Threads 帳號與 Meta Developer App（正式發文用）

> 流程驗證日期：**2026 年 12 月 9 日** ｜ 官方文件：[Meta Threads API 官方文件](https://developers.facebook.com/docs/threads)

### 階段 1：準備 Threads 帳號（手機 App）
- [ ] 建議獨立建立一個新的 **Instagram** 帳號
- [ ] 登入 **Threads App** 開通對應的 Threads 檔案
- [ ] 將帳號設為 **公開（Public）**，並填寫頭貼與個人簡介

### 階段 2：建立 Meta 開發者應用程式（電腦瀏覽器）
- [ ] 前往 [developers.facebook.com](https://developers.facebook.com/) 登入 Facebook
- [ ] 首次使用按 **開始使用（Get Started）** 完成開發者帳號手機驗證
- [ ] 點右上角 **我的應用程式（My Apps）** → **建立應用程式（Create App）**
- [ ] 填寫應用程式名稱（例：`curator-robot`）→ 下一步
- [ ] 使用案例（Use cases）勾選 **存取 Threads API（Access the Threads API）** → 完成建立

### 階段 3：開啟權限與複製 App 憑證
- [ ] 左側點 **使用案例（Use cases）** → **存取 Threads API** → **自訂（Customize）**
- [ ] 點 **權限（Permissions）**，加入以下 5 項：
  - [ ] `threads_basic`（必要：基本帳號資訊）
  - [ ] `threads_content_publish`（必要：發文與串文發布）
  - [ ] `threads_read_replies`（Phase 2 留言讀取用）
  - [ ] `threads_manage_replies`（Phase 2 自動回覆用）
  - [ ] `threads_manage_insights`（Phase 3 每週成效分析用）
- [ ] 左側點 **設定（Settings）**（位於 Threads API 底下），對照中英文欄位填入 `.env`：
  - **Threads 應用程式編號（Threads App ID）** → `THREADS_APP_ID=`
  - **Threads 應用程式密鑰（Threads App Secret）** → `THREADS_APP_SECRET=`
  - *（Threads 顯示名稱不需填入 `.env`）*

### 階段 4：加入 Threads 測試人員（未完成此步會無法授權）
- [ ] 左側點 **應用程式角色（App roles）** → **角色（Roles）** → **新增人員（Add People）**
- [ ] 選擇 **Threads 測試人員（Threads Tester）** → 輸入你的 Threads 帳號 → **新增（Add）**
- [ ] 打開手機 **Threads App** → **設定（Settings）** → **帳號（Account）** → **網站權限（Website permissions）** → **邀請（Invitations）**
- [ ] 找到你的 App 邀請 → 按 **接受（Accept）**

### 階段 5：產生 Long-lived Access Token
- [ ] 回到電腦 Meta 後台：**使用案例** → **存取 Threads API** → **自訂** → **設定（Settings）**
- [ ] 往下滑找到 **使用者權杖產生器（User Token Generator）**
- [ ] 在你的帳號旁按 **產生權杖（Generate Token）** → 登入授權 → 複製整串 Token
- [ ] 貼入 `.env` 的 `THREADS_ACCESS_TOKEN=`
  - *備註*：此 Token 預設 60 天效期，本系統排程會在到期前 10 天自動呼叫 Meta 官方 `/refresh_access_token` 換發並更新資料庫。

---

## 四、自動取得 `THREADS_USER_ID` 與資料庫加密金鑰

填好 `THREADS_ACCESS_TOKEN` 後，在專案根目錄執行以下兩行指令即可取得剩餘兩個欄位：

```powershell
# 1. 透過官方 API 查詢你的 THREADS_USER_ID 與帳號名稱
.\.venv\Scripts\python.exe -c "import httpx; from curator_robot.config import get_settings; s = get_settings(); r = httpx.get(f'{s.threads_api_base_url}/me', params={'fields':'id,username','access_token':s.threads_access_token}); print(r.json())"

# 2. 產生一組全新的 Fernet 加密金鑰（貼到 TOKEN_ENCRYPTION_KEY=）
.\.venv\Scripts\python.exe -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

將查到的 `id` 填入 `.env` 的 `THREADS_USER_ID=`、產生的金鑰填入 `TOKEN_ENCRYPTION_KEY=`，確認測試無誤後把 `DRY_RUN=false` 並重啟機器人，即可開始正式自動排程發布！
