"""Lightweight localhost-only HTTP server serving the interactive Post Status Table UI."""

from __future__ import annotations

import json
import logging
import re
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from curator_robot.config import Settings
from curator_robot.dashboard.service import (
    build_dashboard_payload,
    expedite_post_by_id,
    pause_post_by_id,
    skip_post_by_id,
)
from curator_robot.profile import BotProfile
from curator_robot.threads.rate_limiter import RateLimiter

logger = logging.getLogger(__name__)

SKIP_ROUTE = re.compile(r"^/api/posts/(\d+)/skip$")
EXPEDITE_ROUTE = re.compile(r"^/api/posts/(\d+)/expedite$")
PAUSE_ROUTE = re.compile(r"^/api/posts/(\d+)/pause$")

DASHBOARD_HTML = """<!doctype html>
<html lang="zh-Hant">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Threads AI 小編狀態總表</title>
  <style>
    :root {
      --bg: #0f1117;
      --panel: #171b24;
      --panel-hover: #1e2431;
      --border: #2a3142;
      --text: #eef2f9;
      --muted: #9aa7bf;
      --accent: #4f8cff;
      --green: #22c55e;
      --yellow: #f59e0b;
      --red: #ef4444;
      --orange: #f97316;
      --gray: #64748b;
    }
    * { box-sizing: border-box; }
    html { font-size: 16px; }
    body {
      margin: 0;
      padding: clamp(16px, 2.5vw, 32px);
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Noto Sans TC", sans-serif;
      line-height: 1.65;
      overflow-x: hidden;
    }
    .container { max-width: 1440px; width: 100%; margin: 0 auto; }
    header {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 14px;
      margin-bottom: 24px;
    }
    h1 {
      margin: 0;
      font-size: clamp(1.35rem, 2.4vw, 1.85rem);
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 12px;
      line-height: 1.3;
    }
    .mode-pill {
      font-size: 0.9rem;
      padding: 5px 14px;
      border-radius: 999px;
      font-weight: 600;
      letter-spacing: 0.03em;
      white-space: nowrap;
    }
    .mode-LIVE { background: rgba(34,197,94,.18); color: #86efac; border: 1px solid rgba(34,197,94,.4); }
    .mode-DRY_RUN { background: rgba(245,158,11,.18); color: #fcd34d; border: 1px solid rgba(245,158,11,.4); }
    .cards {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
      gap: 16px;
      margin-bottom: 24px;
    }
    .card {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 18px 20px;
    }
    .card-label { color: var(--muted); font-size: 0.95rem; margin-bottom: 6px; }
    .card-value { font-size: 1.75rem; font-weight: 700; line-height: 1.25; }
    .card-sub { color: var(--muted); font-size: 0.88rem; margin-top: 6px; }
    .toolbar {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      margin-bottom: 18px;
    }
    .filters { display: flex; flex-wrap: wrap; gap: 8px; }
    button {
      background: var(--panel);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 10px 16px;
      min-height: 42px;
      font-size: 0.95rem;
      cursor: pointer;
      transition: background 0.15s, border-color 0.15s;
      white-space: nowrap;
    }
    button:hover { background: var(--panel-hover); border-color: #3d4861; }
    button.active { background: var(--accent); border-color: var(--accent); color: #fff; font-weight: 600; }
    button.danger:hover { border-color: var(--red); color: #fca5a5; }
    button.primary { background: #2563eb; border-color: #2563eb; color: #fff; }
    .controls { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
    input[type="search"] {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      color: var(--text);
      padding: 10px 14px;
      min-height: 42px;
      font-size: 0.98rem;
      width: min(300px, 100%);
    }
    .table-wrap {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 14px;
      overflow: hidden;
    }
    table { width: 100%; border-collapse: collapse; }
    th, td {
      text-align: left;
      padding: 16px 18px;
      border-bottom: 1px solid var(--border);
      vertical-align: middle;
      font-size: 1rem;
    }
    th {
      color: var(--muted);
      font-weight: 600;
      font-size: 0.9rem;
      letter-spacing: 0.03em;
      background: rgba(255,255,255,.03);
      white-space: nowrap;
    }
    tr.summary-row { cursor: pointer; }
    tr.summary-row:hover { background: var(--panel-hover); }
    tr.detail-row { background: #121620; }
    tr.detail-row.hidden { display: none; }
    .badge {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 5px 12px;
      border-radius: 999px;
      font-size: 0.9rem;
      font-weight: 600;
      white-space: nowrap;
    }
    .st-published { background: rgba(34,197,94,.16); color: #86efac; }
    .st-scheduled { background: rgba(245,158,11,.18); color: #fcd34d; }
    .st-draft { background: rgba(148,163,184,.16); color: #cbd5e1; }
    .st-expired { background: rgba(249,115,22,.18); color: #fdba74; }
    .st-failed { background: rgba(239,68,68,.18); color: #fca5a5; }
    .st-skipped { background: rgba(100,116,139,.18); color: #94a3b8; }
    .track-pill {
      display: inline-block;
      font-size: 0.88rem;
      color: #93c5fd;
      background: rgba(59,130,246,.14);
      padding: 4px 10px;
      border-radius: 8px;
      max-width: 240px;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .title-cell { font-weight: 600; font-size: 1.05rem; min-width: 220px; word-break: break-word; }
    .muted { color: var(--muted); font-size: 0.92rem; }
    .nowrap { white-space: nowrap; }
    .detail-box { padding: 14px 6px; display: grid; gap: 16px; }
    .detail-grid { display: grid; grid-template-columns: minmax(0, 1.7fr) minmax(0, 1fr); gap: 20px; }
    .post-body {
      background: #0c0f15;
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 18px 20px;
      margin-top: 8px;
      white-space: pre-wrap;
      word-break: break-word;
      font-size: 1.08rem;
      line-height: 1.8;
    }
    .meta-panel {
      background: #0c0f15;
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 18px;
      font-size: 0.96rem;
      display: flex;
      flex-direction: column;
      gap: 14px;
    }
    .meta-panel h4 { margin: 0 0 6px 0; font-size: 0.95rem; color: var(--muted); }
    .meta-panel ul { margin: 0; padding-left: 20px; display: grid; gap: 6px; }
    .meta-panel a { color: #60a5fa; word-break: break-all; }
    .actions { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 12px; }
    .error-box {
      background: rgba(239,68,68,.12);
      border: 1px solid rgba(239,68,68,.35);
      color: #fecaca;
      border-radius: 10px;
      padding: 12px 14px;
      font-size: 0.95rem;
      word-break: break-word;
    }
    .empty { padding: 48px 20px; text-align: center; color: var(--muted); font-size: 1.05rem; }

    /* Tablet RWD */
    @media (max-width: 1024px) {
      .detail-grid { grid-template-columns: 1fr; }
      input[type="search"] { width: 100%; }
      .toolbar { align-items: stretch; }
      th, td { padding: 13px 12px; }
    }

    /* Mobile RWD: convert table rows into stacked cards (zero horizontal overflow) */
    @media (max-width: 768px) {
      .table-wrap { background: transparent; border: none; overflow: visible; }
      table, thead, tbody, tr, td { display: block; width: 100%; }
      thead { display: none; }
      tr.summary-row {
        background: var(--panel);
        border: 1px solid var(--border);
        border-radius: 14px;
        padding: 14px 16px;
        margin-bottom: 12px;
      }
      tr.summary-row td {
        border: none;
        padding: 5px 0;
        display: flex;
        justify-content: space-between;
        align-items: center;
        gap: 10px;
        min-width: 0;
      }
      tr.summary-row td::before {
        content: attr(data-label);
        color: var(--muted);
        font-size: 0.86rem;
        font-weight: 600;
        flex-shrink: 0;
      }
      tr.summary-row td.title-cell {
        display: block;
        padding: 10px 0;
        border-top: 1px solid var(--border);
        border-bottom: 1px solid var(--border);
        margin: 6px 0;
      }
      tr.summary-row td.title-cell::before { display: none; }
      tr.detail-row {
        border: 1px solid var(--border);
        border-radius: 14px;
        margin-top: -6px;
        margin-bottom: 14px;
        padding: 8px 12px;
      }
      tr.detail-row td { border: none; padding: 4px 0; }
      .track-pill { max-width: 65vw; }
      .post-body { font-size: 1.02rem; padding: 14px; }
      .controls { width: 100%; justify-content: space-between; }
    }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <h1>
        <span id="profileBadge">🛡️</span>
        <span id="profileName">Threads AI 小編狀態總表</span>
        <span id="modePill" class="mode-pill">...</span>
      </h1>
      <div class="controls">
        <span class="muted" id="updatedAt">載入中...</span>
        <button id="sortBtn" type="button">順序：最新在前</button>
        <button id="refreshBtn" type="button">🔄 重新整理</button>
      </div>
    </header>

    <section class="cards" id="summaryCards"></section>

    <div class="toolbar">
      <div class="filters" id="filterBar">
        <button data-filter="all" class="active">全部</button>
        <button data-filter="draft">⚪ 未發文</button>
        <button data-filter="scheduled">🟡 排程中</button>
        <button data-filter="published">🟢 已發文</button>
        <button data-filter="expired">⌛ 新聞過期</button>
        <button data-filter="skipped">⏭️ 已跳過</button>
        <button data-filter="EVERGREEN">📘 只看課綱</button>
        <button data-filter="NEWS">📰 只看新聞</button>
      </div>
      <input type="search" id="searchInput" placeholder="搜尋標題或內文..." />
    </div>

    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th style="width:78px;">順序</th>
            <th style="width:150px;">狀態</th>
            <th style="width:200px;">類型</th>
            <th>標題（點擊展開全文）</th>
            <th style="width:165px;">生成時間</th>
            <th style="width:180px;">排程 / 發文時間</th>
            <th style="width:105px;">字數</th>
          </tr>
        </thead>
        <tbody id="tableBody"></tbody>
      </table>
    </div>
  </div>

  <script>
    let state = { data: null, filter: "all", search: "", sortAsc: false, expanded: new Set() };

    function el(tag, className, text) {
      const node = document.createElement(tag);
      if (className) node.className = className;
      if (text !== undefined && text !== null) node.textContent = String(text);
      return node;
    }

    async function fetchData() {
      const resp = await fetch("/api/dashboard");
      state.data = await resp.json();
      render();
    }

    async function postAction(url) {
      const resp = await fetch(url, {
        method: "POST",
        headers: { "X-Requested-With": "curator-dashboard" },
      });
      const res = await resp.json();
      if (!resp.ok) {
        alert(res.error || "操作失敗");
        return;
      }
      await fetchData();
    }

    function renderSummary(d) {
      document.getElementById("profileBadge").textContent = d.profile.badge_emoji;
      document.getElementById("profileName").textContent = d.profile.display_name + " — 文章總表";
      const pill = document.getElementById("modePill");
      pill.textContent = d.mode === "LIVE" ? "🚀 LIVE 正式" : "🧪 DRY_RUN 沙盒";
      pill.className = "mode-pill mode-" + d.mode;
      document.getElementById("updatedAt").textContent = "更新：" + d.generated_at;

      const s = d.summary;
      const cards = document.getElementById("summaryCards");
      cards.replaceChildren();
      const items = [
        ["已發文 / 總草稿", `${s.counts.published} / ${s.total_posts}`, `未發文 ${s.counts.draft} · 排程中 ${s.counts.scheduled} · 過期 ${s.counts.expired}`],
        ["主線課綱進度", `${s.curriculum_published} / ${s.curriculum_total} 天`, `新聞過期門檻：${d.news_expire_hours} 小時`],
        ["今日 LLM 額度", s.llm_usage, s.llm_ok ? "額度正常" : "⚠️ 已達熔斷上限"],
        ["Threads Token", s.token_days_left !== null ? `剩餘 ${s.token_days_left} 天` : "未設定", `發文配額：${s.post_quota}`],
      ];
      for (const [label, val, sub] of items) {
        const card = el("div", "card");
        card.append(el("div", "card-label", label), el("div", "card-value", val), el("div", "card-sub", sub));
        cards.append(card);
      }
    }

    function matchesFilter(post) {
      if (state.filter === "EVERGREEN" || state.filter === "NEWS") {
        if (post.track !== state.filter) return false;
      } else if (state.filter !== "all" && post.status !== state.filter) {
        return false;
      }
      if (state.search) {
        const q = state.search.toLowerCase();
        const hay = `${post.display_title} ${post.source_title} ${post.full_text} ${post.track_badge}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    }

    function renderTable(d) {
      const tbody = document.getElementById("tableBody");
      tbody.replaceChildren();

      let posts = d.posts.filter(matchesFilter);
      if (state.sortAsc) posts = [...posts].reverse();

      if (posts.length === 0) {
        const tr = el("tr");
        const td = el("td", "empty", "目前沒有符合條件的文章紀錄。");
        td.colSpan = 7;
        tr.append(td);
        tbody.append(tr);
        return;
      }

      for (const p of posts) {
        const isOpen = state.expanded.has(p.id);
        const tr = el("tr", "summary-row");
        tr.addEventListener("click", () => {
          if (state.expanded.has(p.id)) state.expanded.delete(p.id);
          else state.expanded.add(p.id);
          renderTable(state.data);
        });

        const idTd = el("td", "nowrap", `#${p.id}`);
        idTd.dataset.label = "順序";
        tr.append(idTd);

        const stTd = el("td");
        stTd.dataset.label = "狀態";
        stTd.append(el("span", `badge st-${p.status}`, `${p.status_emoji} ${p.status_label}`));
        tr.append(stTd);

        const trackTd = el("td");
        trackTd.dataset.label = "類型";
        const pill = el("span", "track-pill", p.track_badge);
        pill.title = p.track_badge;
        trackTd.append(pill);
        tr.append(trackTd);

        const titleTd = el("td", "title-cell");
        titleTd.append(el("div", "", `${isOpen ? "▾ " : "▸ "}${p.display_title}`));
        tr.append(titleTd);

        const createdTd = el("td", "muted nowrap", p.created_at);
        createdTd.dataset.label = "生成時間";
        tr.append(createdTd);

        const timeText = p.status === "published" ? p.published_at : (p.status === "scheduled" ? `預計 ${p.scheduled_for}` : "—");
        const pubTd = el("td", "muted nowrap", timeText);
        pubTd.dataset.label = "排程 / 發文";
        tr.append(pubTd);

        const charWarn = p.max_segment_chars > 490 ? " ⚠️" : "";
        const charTd = el("td", "muted nowrap", `${p.max_segment_chars} / 500${charWarn}`);
        charTd.dataset.label = "字數";
        tr.append(charTd);
        tbody.append(tr);

        // Expandable full-content row
        const dtr = el("tr", "detail-row" + (isOpen ? "" : " hidden"));
        const dtd = el("td");
        dtd.colSpan = 7;
        const box = el("div", "detail-box");

        if (p.last_error) {
          box.append(el("div", "error-box", `❌ 錯誤紀錄：${p.last_error}`));
        }

        const grid = el("div", "detail-grid");
        const left = el("div");
        left.append(el("div", "muted", `完整內文預覽（${p.segments.length} 則 · ${p.post_format}）`));
        left.append(el("div", "post-body", p.full_text || "(尚無正文)"));

        const actions = el("div", "actions");
        const copyBtn = el("button", "", "📋 複製全文");
        copyBtn.addEventListener("click", (e) => {
          e.stopPropagation();
          navigator.clipboard.writeText(p.full_text).then(() => {
            copyBtn.textContent = "✅ 已複製";
            setTimeout(() => (copyBtn.textContent = "📋 複製全文"), 1500);
          });
        });
        actions.append(copyBtn);

        if (p.status === "scheduled") {
          const expBtn = el("button", "primary", "🚀 立即加速發布");
          expBtn.addEventListener("click", (e) => {
            e.stopPropagation();
            if (confirm(`確定要立即將 Post #${p.id} 排程提前到現在發布嗎？`)) {
              postAction(`/api/posts/${p.id}/expedite`);
            }
          });
          actions.append(expBtn);

          const pauseBtn = el("button", "", "⏸️ 暫停排程");
          pauseBtn.addEventListener("click", (e) => {
            e.stopPropagation();
            if (confirm(`確定要暫停 Post #${p.id} 的排程並退回草稿嗎？`)) {
              postAction(`/api/posts/${p.id}/pause`);
            }
          });
          actions.append(pauseBtn);
        }

        if (["draft", "expired", "failed", "scheduled"].includes(p.status)) {
          const skipBtn = el("button", "danger", "⏭️ 標記跳過/作廢");
          skipBtn.addEventListener("click", (e) => {
            e.stopPropagation();
            if (confirm(`確定要將 Post #${p.id} 標記為已跳過嗎？`)) {
              postAction(`/api/posts/${p.id}/skip`);
            }
          });
          actions.append(skipBtn);
        }
        left.append(actions);

        const right = el("div", "meta-panel");
        if (p.root_threads_post_id) {
          const sec = el("div");
          sec.append(el("h4", "", "Threads Post ID"), el("div", "", p.root_threads_post_id));
          right.append(sec);
        }

        if (p.cheat_sheet && p.cheat_sheet.length) {
          const sec = el("div");
          sec.append(el("h4", "", "重點小抄"));
          const ul = el("ul");
          for (const pt of p.cheat_sheet) ul.append(el("li", "", pt));
          sec.append(ul);
          right.append(sec);
        }

        if (p.references && p.references.length) {
          const sec = el("div");
          sec.append(el("h4", "", "參考來源"));
          const ul = el("ul");
          for (const ref of p.references) {
            const li = el("li");
            const rawUrl = String(ref.url || "");
            if (/^https?:\\/\\//i.test(rawUrl)) {
              const a = el("a", "", ref.title || rawUrl);
              a.href = rawUrl;
              a.target = "_blank";
              a.rel = "noopener noreferrer";
              li.append(a);
            } else {
              li.append(el("span", "", ref.title || rawUrl));
            }
            ul.append(li);
          }
          sec.append(ul);
          right.append(sec);
        }

        if (p.hook_options && p.hook_options.length) {
          const sec = el("div");
          sec.append(el("h4", "", "3 個候選標題"));
          const ul = el("ul");
          p.hook_options.forEach((h, i) => {
            const mark = p.selected_hook_index === i ? "✅ " : "";
            ul.append(el("li", "", `${mark}${h}`));
          });
          sec.append(ul);
          right.append(sec);
        }

        grid.append(left, right);
        box.append(grid);
        dtd.append(box);
        dtr.append(dtd);
        tbody.append(dtr);
      }
    }

    function render() {
      if (!state.data) return;
      renderSummary(state.data);
      renderTable(state.data);
    }

    document.getElementById("filterBar").addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-filter]");
      if (!btn) return;
      document.querySelectorAll("#filterBar button").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.filter = btn.dataset.filter;
      render();
    });

    document.getElementById("searchInput").addEventListener("input", (e) => {
      state.search = e.target.value.trim();
      render();
    });

    document.getElementById("sortBtn").addEventListener("click", (e) => {
      state.sortAsc = !state.sortAsc;
      e.target.textContent = state.sortAsc ? "順序：最舊在前" : "順序：最新在前";
      render();
    });

    document.getElementById("refreshBtn").addEventListener("click", fetchData);

    fetchData();
    setInterval(fetchData, 30000);
  </script>
</body>
</html>
"""


class DashboardServer:
    """Runs a localhost-only ThreadingHTTPServer in a background daemon thread."""

    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: sessionmaker[Session],
        profile: BotProfile | None = None,
        rate_limiter: RateLimiter | None = None,
    ) -> None:
        self._settings = settings
        self._session_factory = session_factory
        self._profile = profile
        self._rate_limiter = rate_limiter or RateLimiter(settings)
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://{self._settings.dashboard_host}:{self._settings.dashboard_port}"

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        settings = self._settings
        session_factory = self._session_factory
        profile = self._profile
        rate_limiter = self._rate_limiter

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                logger.debug("Dashboard HTTP: " + format, *args)

            def _send_security_headers(self) -> None:
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")

            def _is_authorized_post(self) -> bool:
                if self.headers.get("X-Requested-With") != "curator-dashboard":
                    return False
                origin = self.headers.get("Origin")
                if origin is not None:
                    allowed = {
                        f"http://{settings.dashboard_host}:{settings.dashboard_port}",
                        f"http://127.0.0.1:{settings.dashboard_port}",
                        f"http://localhost:{settings.dashboard_port}",
                    }
                    if origin not in allowed:
                        return False
                return True

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self._send_security_headers()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_html(self, html: str) -> None:
                body = html.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self._send_security_headers()
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'",
                )
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                if path in {"/", "/index.html"}:
                    self._send_html(DASHBOARD_HTML)
                    return
                if path == "/api/dashboard":
                    with session_factory() as session:
                        payload = build_dashboard_payload(
                            session,
                            settings=settings,
                            profile=profile,
                            rate_limiter=rate_limiter,
                        )
                    self._send_json(HTTPStatus.OK, payload)
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

            def do_POST(self) -> None:  # noqa: N802
                if not self._is_authorized_post():
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden"})
                    return

                path = self.path.split("?", 1)[0]
                skip_match = SKIP_ROUTE.match(path)
                if skip_match:
                    post_id = int(skip_match.group(1))
                    try:
                        with session_factory() as session:
                            res = skip_post_by_id(session, post_id)
                        self._send_json(HTTPStatus.OK, res)
                    except KeyError as exc:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return

                exp_match = EXPEDITE_ROUTE.match(path)
                if exp_match:
                    post_id = int(exp_match.group(1))
                    try:
                        with session_factory() as session:
                            res = expedite_post_by_id(session, post_id)
                        self._send_json(HTTPStatus.OK, res)
                    except KeyError as exc:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return

                pause_match = PAUSE_ROUTE.match(path)
                if pause_match:
                    post_id = int(pause_match.group(1))
                    try:
                        with session_factory() as session:
                            res = pause_post_by_id(session, post_id)
                        self._send_json(HTTPStatus.OK, res)
                    except KeyError as exc:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        return _Handler

    def start(self) -> None:
        if self._httpd is not None:
            return
        self._httpd = ThreadingHTTPServer(
            (self._settings.dashboard_host, self._settings.dashboard_port),
            self._make_handler(),
        )
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="curator-dashboard-http",
            daemon=True,
        )
        self._thread.start()
        logger.info("Local dashboard started at %s", self.url)

    def shutdown(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
            self._thread = None
