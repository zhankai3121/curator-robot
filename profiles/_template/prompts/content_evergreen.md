# 任務：產出今日主題筆記草稿

## 今日主題
- 主題：{{topic_title}}
- 參考切入角度：{{angle_hint}}
- 指定篇幅格式：{{target_format}}
- 格式要求：{{format_instructions}}

## 本篇指定文體與節奏（打破固定 AI 公式）
- **文體指令**：{{writing_style_instructions}}
- **結尾規則**：{{ending_rule}}

## 最近已發布貼文記憶
{{recent_posts_memory}}

## 已查證參考來源（僅可從以下清單引用，不可捏造其他 URL）
{{verified_sources_context}}

## 貼文結構規範
1. **第一行破題標題（`hook_options`）**：3 個 12～22 字直白破題短標題（不要用農場問句製造焦慮）。
2. **正文（`segments`）**：
   - 一次聚焦講透 **1 個具體細節或實測發現**，不要寫成「首先...另外...最後還要記得...」的科普總整理。
   - 嚴禁黑歷史套話（「以前貪圖方便嚇出一身冷汗」）、教科書轉折詞（「標準的做法應該是」「才是正解」）、小編二選一問卷結尾。
   - 絕對不要出現 `Day 1`、`Post #1` 等系統編號。

## 輸出要求（嚴格遵守 JSON Schema）
1. `cheat_sheet`：剛好 3 點精簡重點整理。
2. `references`：列出實際參考到的來源。
3. `hook_options`：剛好 3 個破題短標題，無 Markdown。
4. `segments`：
   - 若為 `SINGLE`：陣列長度為 1，依文體自然控制篇幅（160～420 字）。
   - 若為 `THREAD`：陣列長度為 3～5 則，每則約 220～360 字（總字數 > 650 字）。
5. `memory_summary`：1 句 80 字內核心觀點摘要。
6. `has_open_question`：布林值。
