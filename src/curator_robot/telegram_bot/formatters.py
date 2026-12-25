"""Message formatters and InlineKeyboard builders for Telegram HITL review cards."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from curator_robot.db.models import CurriculumTopic, NewsItem, Post

MAX_TELEGRAM_MESSAGE_LEN = 3800


def split_telegram_text(text: str, max_len: int = MAX_TELEGRAM_MESSAGE_LEN) -> list[str]:
    """Split long messages cleanly along newline boundaries to respect Telegram's 4096-char cap."""
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    remaining = text
    while len(remaining) > max_len:
        split_at = remaining.rfind("\n", 0, max_len)
        if split_at <= 0:
            split_at = max_len
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip("\n")
    if remaining:
        chunks.append(remaining)
    return chunks


def format_review_card(
    post: Post,
    topic: CurriculumTopic | None,
    *,
    news_item: NewsItem | None = None,
    dry_run: bool,
    style_warnings: list[str] | None = None,
    fact_check_summary: str | None = None,
    badge_emoji: str = "🛡️",
    card_title: str = "貼文草稿審核",
    cheat_sheet_title: str = "今日學習小抄",
) -> str:
    """Format the HITL review card containing cheat sheet, verified URLs, 3 hooks, and draft body."""
    mode_badge = "🧪 DRY_RUN 沙盒" if dry_run else "🚀 LIVE 正式"
    format_label = "長串文 (Thread)" if post.post_format == "THREAD" else "單篇短筆記"
    if news_item is not None:
        header_line = f"📰 時事評論｜{news_item.source_name}：{news_item.title}"
    elif topic is not None:
        header_line = f"📌 Day {topic.day_number}｜{topic.title}（{format_label}）"
    else:
        header_line = f"📌 Post #{post.id}（{format_label}）"

    lines: list[str] = [
        f"{badge_emoji} {card_title} #{post.id} [{mode_badge}]",
        header_line,
        "",
        f"【{cheat_sheet_title}】",
    ]
    for idx, point in enumerate(post.cheat_sheet_json, start=1):
        lines.append(f"{idx}. {point}")

    lines.append("")
    lines.append("【參考來源連結】")
    for ref in post.references_json:
        title = ref.get("title", "參考連結")
        url = ref.get("url", "")
        lines.append(f"• {title}\n  {url}")

    lines.append("")
    lines.append("【候選破題標題（發布時放第一行，請點下方按鈕擇一）】")
    for idx, hook in enumerate(post.hook_options_json, start=1):
        lines.append(f"{idx}) {hook}")

    lines.append("")
    lines.append("【草稿正文（實際發文只發標題＋以下內容，不含編號）】")
    ordered_segments = sorted(post.segments, key=lambda s: s.seq_order)
    if len(ordered_segments) == 1:
        lines.append(ordered_segments[0].body_text)
    else:
        for seg in ordered_segments:
            lines.append(f"--- [{seg.seq_order}/{len(ordered_segments)}] ---")
            lines.append(seg.body_text)

    if fact_check_summary:
        lines.append("")
        lines.append(f"【技術正確性與防幻覺查核】\n{fact_check_summary}")

    if style_warnings:
        lines.append("")
        lines.append("⚠️ 審核提醒：")
        for warn in style_warnings:
            lines.append(f"- {warn}")

    return "\n".join(lines)


def build_review_keyboard(post_id: int) -> InlineKeyboardMarkup:
    """Build inline buttons for picking hooks 1-3, regenerating, manual override, or skipping."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("選開頭 1", callback_data=f"pick:{post_id}:0"),
                InlineKeyboardButton("選開頭 2", callback_data=f"pick:{post_id}:1"),
                InlineKeyboardButton("選開頭 3", callback_data=f"pick:{post_id}:2"),
            ],
            [
                InlineKeyboardButton("🔄 重新生成", callback_data=f"regen:{post_id}"),
                InlineKeyboardButton("✏️ 手動文字覆蓋", callback_data=f"override:{post_id}"),
            ],
            [
                InlineKeyboardButton("⏭️ 跳過今日", callback_data=f"skip:{post_id}"),
            ],
        ]
    )


def build_post_action_keyboard(post_id: int) -> InlineKeyboardMarkup:
    """Build action buttons right after selecting a hook or submitting manual override text."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🚀 立即貼文", callback_data=f"pubnow:{post_id}"),
                InlineKeyboardButton("⏰ 列入隨機排程", callback_data=f"sched:{post_id}"),
            ],
            [
                InlineKeyboardButton("⏸️ 暫停（先留存草稿）", callback_data=f"pause:{post_id}"),
                InlineKeyboardButton("⏭️ 跳過", callback_data=f"skip:{post_id}"),
            ],
        ]
    )


def build_scheduled_control_keyboard(post_id: int) -> InlineKeyboardMarkup:
    """Build quick control buttons under a scheduled-post confirmation message."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🚀 改為立即貼文", callback_data=f"pubnow:{post_id}"),
                InlineKeyboardButton("⏸️ 暫停排程（退回草稿）", callback_data=f"pause:{post_id}"),
            ]
        ]
    )


def build_override_confirm_keyboard(post_id: int) -> InlineKeyboardMarkup:
    """Build confirmation buttons after the user sends manual override text."""
    return build_post_action_keyboard(post_id)


def format_dry_run_report(post: Post, final_segments: list[str], tz: ZoneInfo) -> str:
    """Format the Telegram acceptance notification sent when a DRY_RUN publish completes."""
    now_local = datetime.now(tz)
    lines = [
        f"🧪 [DRY_RUN 沙盒模擬發布完成] Post #{post.id}",
        f"模擬時間：{now_local:%Y-%m-%d %H:%M:%S %Z}",
        f"模擬 Root Post ID：{post.root_threads_post_id}",
        "（DRY_RUN=true，完全未呼叫真實 Threads 寫入端點）",
        "",
        "【預計發布內容】",
    ]
    for idx, text in enumerate(final_segments, start=1):
        if len(final_segments) > 1:
            lines.append(f"--- [{idx}/{len(final_segments)}] ---")
        lines.append(text)
    return "\n".join(lines)
