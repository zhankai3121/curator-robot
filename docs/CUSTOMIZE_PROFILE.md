# 自訂 AI 小編指南（模組化 Profile 參考範本）

這套系統把「程式引擎」與「小編靈魂（人設、口氣、領域知識、合規紅線）」完全切開。
未來想把機器人變身成**任何領域、任何風格的 Threads 小編**，完全不需要改 Python 程式碼，只要建一個資料夾並改 `.env` 一行設定即可。

---

## 30 秒快速建立新小編（Checklist）

- [ ] **步驟 1**：複製整個 `profiles/_template/` 資料夾，改名為你的小編代號（僅用英文小寫與底線，例如 `profiles/coffee_notes/`）
- [ ] **步驟 2**：編輯 `profiles/coffee_notes/profile.json`（改名稱、emoji、合規開關、信任網站）
- [ ] **步驟 3**：編輯 `profiles/coffee_notes/prompts/system_persona.md`（寫入你的人設、語氣、紅線）
- [ ] **步驟 4**：編輯 `profiles/coffee_notes/curriculum.json`（填入你的主題清單與參考來源）
- [ ] **步驟 5**：在 `.env` 設定：
  ```env
  BOT_PROFILE=coffee_notes
  # 建議每個不同帳號/小編用獨立資料庫檔案，避免課綱進度與記憶混在一起
  DATABASE_URL=sqlite:///./data/coffee_notes.db
  SCHEDULER_JOBSTORE_URL=sqlite:///./data/coffee_notes_jobs.db
  DRY_RUN=true
  ```
- [ ] **步驟 6**：重啟 `.\.venv\Scripts\python.exe -m curator_robot.main`，到 Telegram 傳 `/status` 確認已載入新角色，再傳 `/generate` 試跑！

---

## 每個檔案怎麼改？（完整欄位對照）

一個完整的 Profile 資料夾固定長這樣：

```text
profiles/<你的小編代號>/
├── profile.json                 # 1. 角色識別與安全開關
├── curriculum.json              # 2. 主題排程庫（每天要寫什麼）
└── prompts/
    ├── system_persona.md        # 3. 靈魂：人設、口氣、禁用詞、領域紅線
    ├── content_evergreen.md     # 4. 生成格式與輸出規則（通常不用大改）
    └── safety_classifier.md     # 5. 留言審查規則（防 Prompt Injection / 危機熔斷）
```

### 1. `profile.json` 欄位說明

```json
{
  "profile_id": "coffee_notes",
  "display_name": "手沖咖啡實驗室 AI 小編",
  "domain_description": "上班族下班手沖咖啡的沖煮變因與豆單筆記",
  "badge_emoji": "☕",
  "card_title": "咖啡筆記草稿審核",
  "cheat_sheet_title": "今日沖煮重點",
  "trusted_domains": [],
  "enable_security_exploit_guard": false,
  "banned_style_phrases": [
    "總而言之",
    "這不僅是",
    "希望對你有幫助",
    "乾貨",
    "必看"
  ]
}
```

| 欄位 | 說明 |
| :--- | :--- |
| `profile_id` | 必須與資料夾名稱一致（例如 `coffee_notes`）。 |
| `display_name` | Telegram `/start` 與 `/status` 顯示的小編名稱。 |
| `badge_emoji` / `card_title` / `cheat_sheet_title` | 控制 Telegram 審核卡片的標頭與小抄標題（不限於「資安」或「學習小抄」）。 |
| `trusted_domains` | **權威來源網域白名單**。<br>• 填特定網域（如 `["owasp.org", "developer.mozilla.org"]`）：系統只會抓取並允許引用名單內的網站。<br>• 填 `[]`（空陣列）：系統信任你自己寫進 `curriculum.json` 的任何 `https://` 網址。 |
| `enable_security_exploit_guard` | `true` = 開啟資安專用惡意攻擊語法攔截（SQLi/XSS payload 等）；非資安領域設 `false` 即可。<br>*(註：外洩 API Key 與未去識別化公開 IP 檢查為全域安全保護，所有 Profile 皆強制開啟。)* |
| `banned_style_phrases` | 風格警示清單：若 LLM 不小心寫出這些詞，Telegram 卡片底部會亮黃燈提醒你。 |
| `rss_feeds` / `news_keywords` / `news_ratio` | **支線最新時事評論開關**。<br>• `rss_feeds`：填入該領域可信媒體的 RSS/Atom 網址（`[{"name": "...", "url": "..."}]`），即可在 Telegram 使用 `/news` 手動抓新聞寫評論。<br>• `news_keywords`：本地零成本過濾關鍵字，只挑相關新聞給 LLM。<br>• `news_ratio`：每日自動備課時抽取時事新聞的機率（預設 `0.2`＝20% 時事 / 80% 主線主題）。 |

---

### 2. `curriculum.json` 主題排程庫格式

系統每天會依 `day_number` 由小到大挑出下一個 `PENDING` 主題來備課。你隨時可以往後加第 15、16、30 天，重啟後會自動增量匯入，不會覆蓋已發過的紀錄。

```json
[
  {
    "day_number": 1,
    "phase": "basics",
    "title": "水溫差 3 度真的喝得出來嗎？淺焙手沖水溫實測",
    "angle_hint": "以前都照包裝寫的 92 度硬沖，結果一直喝到尖酸或苦澀，分享改成 88～90 度後的體感差異，結尾問大家淺焙都用幾度。",
    "target_format": "SINGLE",
    "authoritative_urls": [
      {
        "title": "SCA Coffee Brewing Standards",
        "url": "https://sca.coffee/research/coffee-standards"
      }
    ]
  },
  {
    "day_number": 2,
    "phase": "gear",
    "title": "新手買磨豆機最常後悔的三個坑",
    "angle_hint": "以過來人視角拆解砍豆機 vs 錐刀平刀的細粉差異，拆成 3～4 則串文。",
    "target_format": "THREAD",
    "authoritative_urls": [
      {
        "title": "範例來源標題",
        "url": "https://example.com/grinder-guide"
      }
    ]
  }
]
```

- `target_format`：
  - `"SINGLE"`：單篇短筆記（1 則，< 450 字）
  - `"THREAD"`：長串文（3～5 則連發，自動用 `reply_to_id` 串接）
- `angle_hint`：**決定文章像不像真人的關鍵！** 寫得越像你的親身經歷或吐槽切入點，生成出來就越自然、越沒有 AI 味。

---

### 3. `prompts/system_persona.md` 調教心法

修改完 `prompts/*.md` **不需要重啟機器人**，下一次在 Telegram 按 `/generate` 或「🔄 重新生成」就會立刻生效！

調整語氣最有效的 4 個開關：
1. **寫清楚「不要用的翻譯腔 / 口頭禪」**：直接把你不喜歡的詞列進禁用清單（例如把「關鍵旗標」改成直接講 `flag`）。
2. **控制專業英文比例（晶晶體濃度）**：明確告訴模型哪些詞用英文、其餘維持自然中文。
3. **強制分段節奏**：指定「每 2～3 句空一行」能瞬間擺脫 AI 文字牆。
4. **保持純文字禁 Markdown**：Threads 不渲染反引號與 `**粗體**`，保留此規則可避免出現奇怪符號（系統後處理也會自動剝除）。

---

### 4. 多帳號 / 多領域並行部署建議

如果你想同時跑兩個不同領域的小編（例如一個資安帳號 + 一個咖啡帳號）：
- 建立兩份獨立的 `.env`（或在兩個目錄執行），各自設定不同的：
  - `BOT_PROFILE`
  - `DATABASE_URL` 與 `SCHEDULER_JOBSTORE_URL`
  - `TELEGRAM_BOT_TOKEN`（每個小編各自向 `@BotFather` 建一支 Bot，才不會互搶訊息）
  - `THREADS_APP_ID` / `THREADS_APP_SECRET` / `THREADS_USER_ID` / `THREADS_ACCESS_TOKEN`
