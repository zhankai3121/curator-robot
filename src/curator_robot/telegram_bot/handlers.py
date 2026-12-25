"""Telegram Bot handlers for HITL draft review, manual overrides, and system status."""

from __future__ import annotations

import asyncio
import logging
import random
from datetime import UTC, datetime

from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session, sessionmaker
from telegram import Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from curator_robot.config import Settings
from curator_robot.content.engine import ContentEngine, GeneratedDraftBundle
from curator_robot.dashboard.service import serialize_post
from curator_robot.db.models import CurriculumTopic, Post, PostStatus, TopicStatus
from curator_robot.profile import BotProfile
from curator_robot.scheduler.manager import SchedulerManager
from curator_robot.scheduler.timing import compute_random_publish_time, is_in_sleep_window
from curator_robot.telegram_bot.auth import require_allowed_user
from curator_robot.telegram_bot.formatters import (
    build_override_confirm_keyboard,
    build_post_action_keyboard,
    build_review_keyboard,
    build_scheduled_control_keyboard,
    format_dry_run_report,
    format_review_card,
    split_telegram_text,
)
from curator_robot.threads.rate_limiter import RateLimiter, RateLimitExceededError

logger = logging.getLogger(__name__)


class TelegramReviewBot:
    """Encapsulates all Telegram HITL review commands, callbacks, and proactive notifications."""

    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: sessionmaker[Session],
        content_engine: ContentEngine,
        rate_limiter: RateLimiter,
        profile: BotProfile | None = None,
    ) -> None:
        self._settings = settings
        self._session_factory = session_factory
        self._content_engine = content_engine
        self._rate_limiter = rate_limiter
        self._profile = profile
        self._scheduler: SchedulerManager | None = None
        self._app: Application | None = None
        # Tracks post_id currently awaiting manual override text from the authorized user
        self._pending_override_post_id: int | None = None

    def attach_scheduler(self, scheduler: SchedulerManager) -> None:
        self._scheduler = scheduler

    def build_application(self) -> Application:
        if not self._settings.telegram_bot_token or self._settings.telegram_bot_token == "YOUR_TELEGRAM_BOT_TOKEN":
            raise ValueError("TELEGRAM_BOT_TOKEN must be configured before starting TelegramReviewBot.")

        app = Application.builder().token(self._settings.telegram_bot_token).build()
        guard = require_allowed_user(self._settings.allowed_telegram_user_id, self._session_factory)

        app.add_handler(CommandHandler("start", guard(self.cmd_start)))
        app.add_handler(CommandHandler("help", guard(self.cmd_start)))
        app.add_handler(CommandHandler("generate", guard(self.cmd_generate)))
        app.add_handler(CommandHandler("news", guard(self.cmd_news)))
        app.add_handler(CommandHandler("list", guard(self.cmd_list)))
        app.add_handler(CommandHandler("status", guard(self.cmd_status)))
        app.add_handler(CommandHandler("queue", guard(self.cmd_queue)))
        app.add_handler(CallbackQueryHandler(guard(self.on_callback)))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, guard(self.on_text_message)))

        self._app = app
        return app

    async def send_alert(self, message: str) -> None:
        """Send a proactive notification/alert to the authorized owner."""
        if self._app is None or self._settings.allowed_telegram_user_id <= 0:
            logger.info("[Telegram alert skipped - bot/user not configured] %s", message)
            return
        for chunk in split_telegram_text(message):
            await self._app.bot.send_message(
                chat_id=self._settings.allowed_telegram_user_id,
                text=chunk,
            )

    async def notify_dry_run_publish(self, post: Post, final_segments: list[str]) -> None:
        """Send DRY_RUN simulated publish content to Telegram for human acceptance."""
        report = format_dry_run_report(post, final_segments, self._settings.tzinfo)
        await self.send_alert(report)

    async def push_review_card(self, bundle: GeneratedDraftBundle, chat_id: int | None = None) -> None:
        """Send the structured review card with InlineKeyboard to Telegram."""
        if self._app is None:
            raise RuntimeError("Telegram Application not built yet.")
        target_chat_id = chat_id or self._settings.allowed_telegram_user_id
        card_text = format_review_card(
            bundle.post,
            bundle.topic,
            news_item=bundle.news_item,
            dry_run=self._settings.dry_run,
            style_warnings=bundle.style_warnings,
            fact_check_summary=bundle.fact_check_summary,
            badge_emoji=self._profile.badge_emoji if self._profile else "🛡️",
            card_title=self._profile.card_title if self._profile else "貼文草稿審核",
            cheat_sheet_title=self._profile.cheat_sheet_title if self._profile else "今日學習小抄",
        )
        chunks = split_telegram_text(card_text)
        keyboard = build_review_keyboard(bundle.post.id)

        last_msg = None
        for idx, chunk in enumerate(chunks):
            reply_markup = keyboard if idx == len(chunks) - 1 else None
            last_msg = await self._app.bot.send_message(
                chat_id=target_chat_id,
                text=chunk,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )

        if last_msg is not None:
            with self._session_factory() as session:
                post = session.get(Post, bundle.post.id)
                if post is not None:
                    post.telegram_message_id = last_msg.message_id
                    session.commit()

    async def run_daily_generation(self) -> None:
        """Scheduled entrypoint: generate daily evergreen (default 1) + news (default 1-3 random) drafts."""
        ev_target = max(0, self._settings.daily_evergreen_count)
        news_min = max(0, self._settings.daily_news_min_count)
        news_max = max(news_min, self._settings.daily_news_max_count)
        news_target = random.randint(news_min, news_max)

        generated_ev = 0
        generated_news = 0

        for _ in range(ev_target):
            try:
                with self._session_factory() as session:
                    bundle = await self._content_engine.generate_evergreen_draft(session)
                await self.push_review_card(bundle)
                generated_ev += 1
                if not self._settings.dry_run:
                    await asyncio.sleep(random.uniform(8.0, 14.0))
            except RateLimitExceededError as exc:
                await self.send_alert(f"🛑 今日 LLM 呼叫已達熔斷上限，暫停後續自動備課：\n{exc}")
                return
            except ValueError as exc:
                logger.info("Skipping daily evergreen draft: %s", exc)
                break
            except Exception as exc:
                logger.exception("Daily evergreen draft generation failed")
                await self.send_alert(f"❌ 每日課綱自動備課失敗：{exc}")
                break

        for idx in range(news_target):
            try:
                with self._session_factory() as session:
                    bundle = await self._content_engine.generate_news_draft(
                        session, sync_rss=(idx == 0)
                    )
                await self.push_review_card(bundle)
                generated_news += 1
                if not self._settings.dry_run and idx + 1 < news_target:
                    await asyncio.sleep(random.uniform(8.0, 14.0))
            except RateLimitExceededError as exc:
                await self.send_alert(f"🛑 今日 LLM 呼叫已達熔斷上限，暫停後續新聞備課：\n{exc}")
                return
            except ValueError as exc:
                logger.info("Stopping daily news drafts (%d/%d): %s", generated_news, news_target, exc)
                break
            except Exception as exc:
                logger.exception("Daily news draft generation failed")
                is_transient_503 = "503" in str(exc) or "UNAVAILABLE" in str(exc)
                if generated_ev > 0 or generated_news > 0:
                    reason = "Gemini 暫時高負載" if is_transient_503 else str(exc)[:120]
                    await self.send_alert(
                        f"ℹ️ 今日已產出 {generated_ev} 篇課綱＋{generated_news} 篇新聞；"
                        f"第 {idx + 1} 篇新聞因 {reason} 已略過，不影響已送出的草稿。"
                    )
                else:
                    await self.send_alert(f"❌ 每日新聞自動備課失敗：{exc}")
                break

        if generated_ev == 0 and generated_news == 0:
            await self.send_alert("ℹ️ 今日自動備課未產出新草稿（無待處理課綱或新資安消息）。")

    async def cmd_start(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        mode = "🧪 DRY_RUN 沙盒模式" if self._settings.dry_run else "🚀 LIVE 正式模式"
        emoji = self._profile.badge_emoji if self._profile else "🛡️"
        name = self._profile.display_name if self._profile else "Threads AI 小編"
        dashboard_hint = (
            f"\n🌐 本機狀態總表：http://{self._settings.dashboard_host}:{self._settings.dashboard_port}"
            if self._settings.dashboard_enabled
            else ""
        )
        text = (
            f"{emoji} {name} 已就緒（{mode}）\n\n"
            "可用指令：\n"
            "• /generate — 立即按主線主題庫備課產出草稿\n"
            "• /news — 抓取最新時事 RSS 並產出轉述評論草稿\n"
            "• /list — 查看最近 10 篇文章狀態總表（已發/未發/新聞過期）\n"
            "• /status — 查看系統狀態、角色 Profile、今日額度與進度\n"
            "• /queue — 查看待發布排程清單"
            f"{dashboard_hint}"
        )
        if update.effective_message:
            await update.effective_message.reply_text(text)

    async def cmd_status(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        now_utc = datetime.now(UTC)
        now_local = now_utc.astimezone(self._settings.tzinfo)
        sleeping = is_in_sleep_window(
            now_utc,
            tz=self._settings.tzinfo,
            sleep_start_hour=self._settings.sleep_start_hour,
            sleep_end_hour=self._settings.sleep_end_hour,
        )
        with self._session_factory() as session:
            total_topics = session.scalar(select(func.count(CurriculumTopic.id))) or 0
            published_topics = (
                session.scalar(
                    select(func.count(CurriculumTopic.id)).where(
                        CurriculumTopic.status == TopicStatus.PUBLISHED.value
                    )
                )
                or 0
            )
            scheduled_posts = (
                session.scalar(
                    select(func.count(Post.id)).where(Post.status == PostStatus.SCHEDULED.value)
                )
                or 0
            )
            llm_ok, llm_usage = self._rate_limiter.check_llm_daily_quota(session, now_utc=now_utc)
            post_ok, _ = self._rate_limiter.check_post_quota(session, now_utc=now_utc)
            post_quota = self._rate_limiter.get_daily_post_summary(session, now_utc=now_utc)

        profile_label = (
            f"{self._profile.display_name} ({self._profile.profile_id})"
            if self._profile
            else self._settings.bot_profile
        )
        mode = "DRY_RUN（絕不呼叫真實 Threads 寫入）" if self._settings.dry_run else "LIVE"
        sleep_str = "🌙 休眠時段中（禁止發文/回覆）" if sleeping else "☀️ 活動時段"
        text = (
            "📊 系統狀態總覽\n"
            f"• 角色 Profile：{profile_label}\n"
            f"• 執行模式：{mode}\n"
            f"• 本地時間：{now_local:%Y-%m-%d %H:%M %Z}（{sleep_str}）\n"
            f"• LLM：{self._settings.llm_provider} / {self._settings.llm_model}\n"
            f"• 今日 LLM 呼叫：{llm_usage}（{'正常' if llm_ok else '已熔斷'}）\n"
            f"• 發文配額狀態：{post_quota}（{'正常' if post_ok else '達上限'}）\n"
            f"• 主題庫進度：已完成 {published_topics} / {total_topics} 天\n"
            f"• 待發排程數：{scheduled_posts} 篇"
        )
        if update.effective_message:
            await update.effective_message.reply_text(text)

    def _format_local_dt(self, dt: datetime | None) -> str:
        if dt is None:
            return "未排程"
        aware = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt
        return aware.astimezone(self._settings.tzinfo).strftime("%Y-%m-%d %H:%M")

    async def cmd_queue(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        with self._session_factory() as session:
            posts = list(
                session.scalars(
                    select(Post)
                    .where(Post.status.in_([PostStatus.SCHEDULED.value, PostStatus.FAILED.value]))
                    .order_by(Post.scheduled_for.asc(), Post.id.asc())
                ).all()
            )
        if not posts:
            msg = "📭 目前沒有排程中或失敗的貼文。"
        else:
            lines = ["🗓️ 目前排程與異常清單："]
            for post in posts:
                when = self._format_local_dt(post.scheduled_for)
                lines.append(f"• Post #{post.id} [{post.status}] — 預計 {when} ({post.post_format})")
                if post.last_error:
                    lines.append(f"  錯誤：{post.last_error[:120]}")
            msg = "\n".join(lines)

        if update.effective_message:
            await update.effective_message.reply_text(msg)

    async def cmd_list(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        """Show the latest 10 generated posts with unified status badges (incl. expired news)."""
        with self._session_factory() as session:
            posts = list(session.scalars(select(Post).order_by(desc(Post.id)).limit(10)).all())
            items = [serialize_post(p, settings=self._settings) for p in posts]

        if not items:
            msg = "📭 目前還沒有任何生成的文章紀錄。"
        else:
            lines = ["📋 最近 10 篇文章狀態總表："]
            for it in items:
                title = it["display_title"]
                short_title = title if len(title) <= 28 else title[:27] + "…"
                time_info = (
                    f"發於 {it['published_at']}"
                    if it["status"] == "published"
                    else (
                        f"預計 {it['scheduled_for']}"
                        if it["status"] == "scheduled"
                        else f"建於 {it['created_at']}"
                    )
                )
                lines.append(
                    f"• #{it['id']} {it['status_emoji']} {it['status_label']}｜{it['track_badge']}\n"
                    f"  {short_title}（{time_info}）"
                )
            if self._settings.dashboard_enabled:
                lines.append(
                    f"\n🌐 展開全文與篩選請開本機總表：http://{self._settings.dashboard_host}:{self._settings.dashboard_port}"
                )
            msg = "\n".join(lines)

        if update.effective_message:
            await update.effective_message.reply_text(msg, disable_web_page_preview=True)

    async def cmd_generate(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_message:
            await update.effective_message.reply_text("⏳ 正在查證權威資料並備課生成今日草稿，請稍候...")
        try:
            with self._session_factory() as session:
                bundle = await self._content_engine.generate_evergreen_draft(session)
            chat_id = update.effective_chat.id if update.effective_chat else None
            await self.push_review_card(bundle, chat_id=chat_id)
        except RateLimitExceededError as exc:
            if update.effective_message:
                await update.effective_message.reply_text(f"🛑 今日 LLM 額度已熔斷：{exc}")
        except Exception as exc:
            logger.exception("Manual /generate failed")
            if update.effective_message:
                if "503" in str(exc) or "UNAVAILABLE" in str(exc):
                    await update.effective_message.reply_text(
                        "⏳ Gemini 伺服器暫時高負載（503），已自動重試 3 次仍忙碌，請過 1～2 分鐘再按一次 /generate。"
                    )
                else:
                    await update.effective_message.reply_text(f"❌ 生成草稿失敗：{exc}")

    async def cmd_news(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_message:
            await update.effective_message.reply_text("📰 正在抓取最新資安 RSS 新聞並撰寫評論草稿，請稍候...")
        try:
            with self._session_factory() as session:
                bundle = await self._content_engine.generate_news_draft(session, sync_rss=True)
            chat_id = update.effective_chat.id if update.effective_chat else None
            await self.push_review_card(bundle, chat_id=chat_id)
        except RateLimitExceededError as exc:
            if update.effective_message:
                await update.effective_message.reply_text(f"🛑 今日 LLM 額度已熔斷：{exc}")
        except Exception as exc:
            logger.exception("Manual /news failed")
            if update.effective_message:
                if "503" in str(exc) or "UNAVAILABLE" in str(exc):
                    await update.effective_message.reply_text(
                        "⏳ Gemini 伺服器暫時高負載（503），已自動重試 3 次仍忙碌，請過 1～2 分鐘再按一次 /news。"
                    )
                else:
                    await update.effective_message.reply_text(f"❌ 生成時事評論草稿失敗：{exc}")

    async def on_callback(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None or not query.data:
            return
        await query.answer()

        parts = query.data.split(":")
        action = parts[0]

        if action == "pick" and len(parts) == 3:
            post_id = int(parts[1])
            hook_idx = int(parts[2])
            await self._handle_hook_selected(query, post_id=post_id, hook_idx=hook_idx)
        elif action in {"sched", "confirm_override"} and len(parts) == 2:
            post_id = int(parts[1])
            await self._handle_schedule_approval(query, post_id=post_id)
        elif action == "pubnow" and len(parts) == 2:
            post_id = int(parts[1])
            await self._handle_publish_now(query, post_id=post_id)
        elif action == "pause" and len(parts) == 2:
            post_id = int(parts[1])
            await self._handle_pause_post(query, post_id=post_id)
        elif action == "regen" and len(parts) == 2:
            post_id = int(parts[1])
            await query.message.reply_text(f"🔄 正在重新生成 Post #{post_id}，請稍候...")
            try:
                with self._session_factory() as session:
                    bundle = await self._content_engine.regenerate_draft(session, post_id=post_id)
                await self.push_review_card(bundle, chat_id=query.message.chat_id)
            except Exception as exc:
                await query.message.reply_text(f"❌ 重新生成失敗：{exc}")
        elif action == "override" and len(parts) == 2:
            post_id = int(parts[1])
            self._pending_override_post_id = post_id
            await query.message.reply_text(
                f"✏️ 請直接傳送你要覆蓋 Post #{post_id} 的完整內文。\n"
                "（如果是長串文，請在各則之間獨立一行輸入 `---` 分隔）"
            )
        elif action == "skip" and len(parts) == 2:
            post_id = int(parts[1])
            with self._session_factory() as session:
                post = session.get(Post, post_id)
                if post is None:
                    await query.message.reply_text(f"找不到 Post #{post_id}")
                    return
                if PostStatus(post.status) not in {PostStatus.PUBLISHED, PostStatus.SKIPPED}:
                    post.scheduled_for = None
                    post.transition_to(PostStatus.SKIPPED)
                    if post.curriculum_topic is not None:
                        post.curriculum_topic.status = TopicStatus.SKIPPED.value
                    session.commit()
            if self._scheduler is not None:
                self._scheduler.cancel_post_publish(post_id)
            self._pending_override_post_id = None
            await query.message.reply_text(f"⏭️ 已跳過 Post #{post_id}。")

    async def _replace_markup_safely(self, query: object, reply_markup: object) -> None:
        """Remove stale action buttons (like '列入隨機排程') in-place without failing on unchanged markup."""
        edit_fn = getattr(query, "edit_message_reply_markup", None)
        if edit_fn is None:
            return
        try:
            await edit_fn(reply_markup=reply_markup)
        except Exception:
            pass

    async def _handle_hook_selected(
        self,
        query: object,
        *,
        post_id: int,
        hook_idx: int,
    ) -> None:
        with self._session_factory() as session:
            post = session.get(Post, post_id)
            if post is None:
                await query.message.reply_text(f"找不到 Post #{post_id}")
                return
            current_status = PostStatus(post.status)
            if current_status == PostStatus.PUBLISHED:
                await query.message.reply_text(f"ℹ️ Post #{post_id} 已經發布過了。")
                return
            if current_status == PostStatus.SKIPPED:
                await query.message.reply_text(f"⏭️ Post #{post_id} 已標記跳過。")
                return
            if not (0 <= hook_idx < len(post.hook_options_json)):
                await query.message.reply_text("開頭索引無效，請重新點選。")
                return
            post.selected_hook_index = hook_idx
            post.custom_override_text = None
            session.commit()
            chosen_hook = post.hook_options_json[hook_idx]
            is_scheduled = current_status == PostStatus.SCHEDULED
            local_when = self._format_local_dt(post.scheduled_for) if is_scheduled else ""

        if is_scheduled:
            await query.message.reply_text(
                f"📌 Post #{post_id} 已改用開頭 #{hook_idx + 1}：\n「{chosen_hook}」\n\n"
                f"ℹ️ 此篇已經進入排程（預計 {local_when}），不會重複加入排程。",
                reply_markup=build_scheduled_control_keyboard(post_id),
            )
            return

        await query.message.reply_text(
            f"📌 Post #{post_id} 已選開頭 #{hook_idx + 1}：\n「{chosen_hook}」\n\n"
            "請選擇接下來要怎麼處理：",
            reply_markup=build_post_action_keyboard(post_id),
        )

    async def _handle_schedule_approval(
        self,
        query: object,
        *,
        post_id: int,
    ) -> None:
        with self._session_factory() as session:
            post = session.get(Post, post_id)
            if post is None:
                await query.message.reply_text(f"找不到 Post #{post_id}")
                return
            if PostStatus(post.status) == PostStatus.PUBLISHED:
                await self._replace_markup_safely(query, None)
                await query.message.reply_text(f"ℹ️ Post #{post_id} 已發布過，略過重複排程。")
                return
            if PostStatus(post.status) == PostStatus.SCHEDULED:
                local_when = self._format_local_dt(post.scheduled_for)
                scheduled_kb = build_scheduled_control_keyboard(post_id)
                await self._replace_markup_safely(query, scheduled_kb)
                await query.message.reply_text(
                    f"ℹ️ Post #{post_id} 已經進入排程（預計 {local_when}），無需重複列入排程。",
                    reply_markup=scheduled_kb,
                )
                return

            if PostStatus(post.status) == PostStatus.DRAFT:
                post.transition_to(PostStatus.APPROVED)

            scheduled_utc = compute_random_publish_time(
                tz=self._settings.tzinfo,
                min_delay_minutes=self._settings.publish_delay_min_minutes,
                max_delay_minutes=self._settings.publish_delay_max_minutes,
                sleep_start_hour=self._settings.sleep_start_hour,
                sleep_end_hour=self._settings.sleep_end_hour,
            )
            post.scheduled_for = scheduled_utc
            post.transition_to(PostStatus.SCHEDULED)
            hook_idx = post.selected_hook_index
            session.commit()

        if self._scheduler is not None:
            self._scheduler.schedule_post_publish(post_id, scheduled_utc)

        self._pending_override_post_id = None
        local_time = scheduled_utc.astimezone(self._settings.tzinfo)
        mode_hint = "（DRY_RUN 沙盒模擬）" if self._settings.dry_run else ""
        hook_note = f"開頭 #{hook_idx + 1}" if hook_idx is not None else "手動覆蓋版本"
        scheduled_kb = build_scheduled_control_keyboard(post_id)
        await self._replace_markup_safely(query, scheduled_kb)
        await query.message.reply_text(
            f"✅ Post #{post_id}（{hook_note}）已列入隨機排程！\n"
            f"⏰ 預計 {local_time:%Y-%m-%d %H:%M %Z} 發布{mode_hint}。",
            reply_markup=scheduled_kb,
        )

    async def _handle_publish_now(
        self,
        query: object,
        *,
        post_id: int,
    ) -> None:
        now_utc = datetime.now(UTC)
        with self._session_factory() as session:
            post = session.get(Post, post_id)
            if post is None:
                await query.message.reply_text(f"找不到 Post #{post_id}")
                return
            if PostStatus(post.status) == PostStatus.PUBLISHED:
                await query.message.reply_text(f"ℹ️ Post #{post_id} 已經發布過了。")
                return
            if PostStatus(post.status) == PostStatus.DRAFT:
                post.transition_to(PostStatus.APPROVED)
            if PostStatus(post.status) in {PostStatus.APPROVED, PostStatus.FAILED}:
                post.transition_to(PostStatus.SCHEDULED)
            post.scheduled_for = now_utc
            session.commit()

        self._pending_override_post_id = None
        if self._scheduler is None:
            await query.message.reply_text("❌ 排程器未啟動，無法立即發布。")
            return

        self._scheduler.cancel_post_publish(post_id)
        await query.message.reply_text(f"🚀 正在立即發布 Post #{post_id}，請稍候...")
        await self._scheduler.publish_single_post(post_id)

    async def _handle_pause_post(
        self,
        query: object,
        *,
        post_id: int,
    ) -> None:
        with self._session_factory() as session:
            post = session.get(Post, post_id)
            if post is None:
                await query.message.reply_text(f"找不到 Post #{post_id}")
                return
            if PostStatus(post.status) == PostStatus.PUBLISHED:
                await query.message.reply_text(f"ℹ️ Post #{post_id} 已經發布，無法暫停。")
                return
            if PostStatus(post.status) != PostStatus.DRAFT:
                post.transition_to(PostStatus.DRAFT)
            post.scheduled_for = None
            session.commit()

        if self._scheduler is not None:
            self._scheduler.cancel_post_publish(post_id)
        self._pending_override_post_id = None
        await query.message.reply_text(
            f"⏸️ Post #{post_id} 已暫停排程並留存為草稿（已選開頭仍保留）。\n"
            "隨時可點下方按鈕重新啟動：",
            reply_markup=build_post_action_keyboard(post_id),
        )

    async def on_text_message(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        if self._pending_override_post_id is None or not update.effective_message:
            return
        new_text = (update.effective_message.text or "").strip()
        if not new_text:
            return

        post_id = self._pending_override_post_id
        with self._session_factory() as session:
            post = session.get(Post, post_id)
            if post is None:
                self._pending_override_post_id = None
                await update.effective_message.reply_text(f"找不到 Post #{post_id}，已取消覆蓋。")
                return
            post.custom_override_text = new_text
            post.selected_hook_index = None
            is_scheduled = PostStatus(post.status) == PostStatus.SCHEDULED
            local_when = self._format_local_dt(post.scheduled_for) if is_scheduled else ""
            session.commit()

        self._pending_override_post_id = None
        parts = [p.strip() for p in new_text.split("\n---\n") if p.strip()]
        if is_scheduled:
            preview = (
                f"📝 已更新 Post #{post_id} 手動覆蓋內文（共 {len(parts)} 則）：\n\n"
                f"{new_text}\n\n"
                f"ℹ️ 此篇已經進入排程（預計 {local_when}），將直接採用最新覆蓋內容發布。"
            )
            markup = build_scheduled_control_keyboard(post_id)
        else:
            preview = (
                f"📝 已更新 Post #{post_id} 手動覆蓋內文（共 {len(parts)} 則）：\n\n"
                f"{new_text}\n\n"
                "確認沒問題請點下方按鈕排程發布："
            )
            markup = build_override_confirm_keyboard(post_id)
        await update.effective_message.reply_text(
            preview[:MAX_TELEGRAM_PREVIEW_LEN],
            reply_markup=markup,
        )


MAX_TELEGRAM_PREVIEW_LEN = 3900
