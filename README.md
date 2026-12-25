# Threads AI Curator Robot（模組化人機共學社群小編系統）

這是一套運行於 **Threads** 的半自動化 AI 社群小編框架：
- **AI 負責**：按主題庫備課、抓取權威來源防幻覺、套用指定語氣產出草稿（單篇短筆記或 2–3 則短串文）、執行獨立二次技術事實查核與避開深夜時段的排程發布。
- **人類負責**：透過 **Telegram Bot** 收到「重點小抄 + 參考連結 + 3 個候選開頭 + 草稿預覽」，審核並一鍵核准、重新生成、手動覆蓋或跳過，同步學習也做好最後把關。
- **平台合規底線**：100% 僅使用 **Meta 官方 Threads API**，內建 `DRY_RUN=true` 沙盒模式、每日強制休眠時段（`01:00–08:00`）、隨機排程延遲、發文配額與每日 LLM 呼叫次數硬熔斷。
- **高度模組化（Profile 化）**：不改任何 Python 程式碼，只需複製一份 `profiles/_template/` 並切換 `.env` 的 `BOT_PROFILE`，就能變身為任意領域與風格的小編（資安、程式開發、咖啡、健身、理財、語言學習等）。

---

## 文件導覽

| 文件 | 適合對象 / 用途 |
| :--- | :--- |
| [docs/CUSTOMIZE_PROFILE.md](docs/CUSTOMIZE_PROFILE.md) | **打造你自己的 AI 小編指南**：逐一說明如何複製 `profiles/_template/`、設定人設、語氣、主題庫、來源白名單與多帳號切換。 |
| [docs/SETUP_PLATFORMS.md](docs/SETUP_PLATFORMS.md) | **外部平台申請步驟手冊**（Threads / Meta Developer App、Google AI Studio Gemini API、Telegram Bot），含中英介面欄位對照與流程實測日期標註。 |

---

## 目錄結構一覽

```text
curator-robot/
├── profiles/                      # 【核心模組化區】每個資料夾就是一位獨立人設的小編
│   ├── _template/                 # 空白參考範本（複製這個來建新小編）
│   │   ├── profile.json           # 小編名稱、徽章、合規開關、信任網域與 RSS 來源
│   │   ├── curriculum.json        # 主題排程庫（單篇 / 長串文 + 參考連結）
│   │   └── prompts/
│   │       ├── system_persona.md  # 人設、口氣、去 AI 味規則、領域紅線
│   │       ├── content_evergreen.md
│   │       └── safety_classifier.md
│   └── security_learner/          # 內建範例：前後端工程師斜槓學資安小編
├── docs/
│   ├── CUSTOMIZE_PROFILE.md       # 自訂小編完整參考手冊
│   └── SETUP_PLATFORMS.md         # Meta / Threads / Gemini / Telegram 申請步驟
├── src/curator_robot/             # 核心引擎程式碼（領域無關，不需修改）
├── migrations/                    # Alembic 資料庫遷移
├── tests/                         # pytest 單元與端對端測試
├── .env.example                   # 環境變數範本
└── pyproject.toml
```

---

## 5 分鐘快速啟動

1. **建立虛擬環境並安裝依賴**（Python 3.11+）：
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -e ".[dev]"
   ```
2. **初始化資料庫**：
   ```powershell
   .\.venv\Scripts\python.exe -m alembic upgrade head
   ```
3. **設定環境變數**：
   - 複製 `.env.example` 為 `.env`
   - 依 [docs/SETUP_PLATFORMS.md](docs/SETUP_PLATFORMS.md) 填入 `GEMINI_API_KEY`、`TELEGRAM_BOT_TOKEN`、`ALLOWED_TELEGRAM_USER_ID`
   - 指定要啟動的小編：`BOT_PROFILE=security_learner`（或你自建的 profile 名稱）
   - 先保持 `DRY_RUN=true` 測試
4. **啟動機器人**：
   ```powershell
   .\.venv\Scripts\python.exe -m curator_robot.main
   ```
5. 到 Telegram Bot 傳送 `/status` 與 `/generate` 測試審核流程；確認沒問題並填好 Threads 憑證後，再改 `DRY_RUN=false` 重啟即可正式發布。

---

## 常用開發測試指令

```powershell
# 執行全部單元與端對端測試
.\.venv\Scripts\python.exe -m pytest -v

# 靜態程式碼檢查
.\.venv\Scripts\python.exe -m ruff check src tests
```

---

## 授權與公開說明

本儲存庫為整理後的公開展示版本（移除個人環境設定後一次發布），僅供個人作品集檢視與面試評估；詳見 [LICENSE](LICENSE)。
