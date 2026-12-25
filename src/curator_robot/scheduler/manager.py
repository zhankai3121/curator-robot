"""APScheduler manager with persistent SQLAlchemyJobStore and DB-backed publish dispatch."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

from apscheduler.jobstores.memory import MemoryJobStore
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from curator_robot.config import Settings
from curator_robot.db.models import Post, PostStatus
from curator_robot.threads.client import DryRunNotifyCallback, ThreadsClient
from curator_robot.threads.token_manager import AlertCallback, TokenManager

logger = logging.getLogger(__name__)

# Process-wide active manager reference so picklable top-level jobs in SQLAlchemyJobStore
# can invoke the live async runtime cleanly across restarts.
_ACTIVE_MANAGER: SchedulerManager | None = None


async def execute_scheduled_post_job(post_id: int) -> None:
    """Picklable top-level entrypoint stored in SQLAlchemyJobStore for one-shot post publishing."""
    if _ACTIVE_MANAGER is None:
        logger.warning("SchedulerManager not active when job for post %d fired.", post_id)
        return
    await _ACTIVE_MANAGER.publish_single_post(post_id)


def _ensure_jobstore_dir(url: str) -> None:
    if url.startswith("sqlite:///") and ":memory:" not in url:
        raw_path = url.replace("sqlite:///", "", 1)
        Path(raw_path).parent.mkdir(parents=True, exist_ok=True)


class SchedulerManager:
    """Coordinates daily generation, persistent scheduled post jobs, and token refresh."""

    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: sessionmaker[Session],
        threads_client: ThreadsClient,
        token_manager: TokenManager,
        on_daily_generate: Callable[[], Awaitable[None]],
        on_dry_run_notify: DryRunNotifyCallback | None = None,
        on_alert: AlertCallback | None = None,
        use_persistent_jobstore: bool = True,
    ) -> None:
        self._settings = settings
        self._session_factory = session_factory
        self._threads_client = threads_client
        self._token_manager = token_manager
        self._on_daily_generate = on_daily_generate
        self._on_dry_run_notify = on_dry_run_notify
        self._on_alert = on_alert
        self._use_persistent = use_persistent_jobstore

        jobstores: dict[str, object] = {"default": MemoryJobStore()}
        if use_persistent_jobstore:
            _ensure_jobstore_dir(settings.scheduler_jobstore_url)
            jobstores["persistent"] = SQLAlchemyJobStore(url=settings.scheduler_jobstore_url)

        self._scheduler = AsyncIOScheduler(
            jobstores=jobstores,
            timezone=settings.tzinfo,
        )

    def schedule_post_publish(self, post_id: int, run_at_utc: datetime) -> str:
        """Schedule a persistent one-shot publish job for a specific post."""
        job_id = f"publish_post_{post_id}"
        jobstore = "persistent" if self._use_persistent else "default"
        self._scheduler.add_job(
            execute_scheduled_post_job,
            trigger=DateTrigger(run_date=run_at_utc),
            args=[post_id],
            id=job_id,
            jobstore=jobstore,
            replace_existing=True,
            misfire_grace_time=3600,
        )
        return job_id

    def cancel_post_publish(self, post_id: int) -> None:
        """Remove any pending one-shot publish job for a paused/skipped post."""
        job_id = f"publish_post_{post_id}"
        jobstore = "persistent" if self._use_persistent else "default"
        try:
            self._scheduler.remove_job(job_id, jobstore=jobstore)
        except Exception:
            pass

    async def publish_single_post(self, post_id: int) -> bool:
        """Idempotently publish a single scheduled post by ID."""
        now_utc = datetime.now(UTC)
        with self._session_factory() as session:
            post = session.get(Post, post_id)
            if post is None or PostStatus(post.status) != PostStatus.SCHEDULED:
                return False
            active_token = self._token_manager.get_active_token(session)
            try:
                outcome = await self._threads_client.publish_post_idempotent(
                    session,
                    post,
                    access_token=active_token,
                    now_utc=now_utc,
                    on_dry_run_notify=self._on_dry_run_notify,
                )
                if outcome.deferred_until:
                    self.schedule_post_publish(post.id, outcome.deferred_until)
                    if self._on_alert:
                        local_time = outcome.deferred_until.astimezone(self._settings.tzinfo)
                        await self._on_alert(
                            f"🌙 休眠時段保護：貼文 #{post.id} 已自動順延至 {local_time:%Y-%m-%d %H:%M} 發布。"
                        )
                elif (
                    outcome.status == PostStatus.PUBLISHED
                    and not outcome.dry_run
                    and not outcome.was_already_published
                    and self._on_alert
                ):
                    await self._on_alert(
                        f"🚀 Post #{post.id} 已正式發布至 Threads！\n"
                        f"Threads Post ID：{outcome.root_threads_post_id}"
                    )
                return True
            except Exception as exc:
                logger.exception("Error publishing scheduled Post %d", post.id)
                if self._on_alert:
                    await self._on_alert(f"❌ 排程發布貼文 #{post.id} 失敗：{exc}")
                return False

    async def dispatch_due_posts(self) -> int:
        """Safety sweep: find any SCHEDULED posts due now and publish them idempotently."""
        now_utc = datetime.now(UTC)
        processed = 0
        with self._session_factory() as session:
            due_ids = list(
                session.scalars(
                    select(Post.id)
                    .where(
                        Post.status == PostStatus.SCHEDULED.value,
                        Post.scheduled_for.is_not(None),
                        Post.scheduled_for <= now_utc,
                    )
                    .order_by(Post.scheduled_for.asc())
                ).all()
            )
        for post_id in due_ids:
            if await self.publish_single_post(post_id):
                processed += 1
        return processed

    async def _run_token_refresh(self) -> None:
        with self._session_factory() as session:
            await self._token_manager.refresh_if_needed(session, on_alert=self._on_alert)

    def start(self) -> None:
        global _ACTIVE_MANAGER
        _ACTIVE_MANAGER = self

        hour, minute = self._settings.daily_generate_hour_minute
        if self._settings.daily_auto_generate_enabled:
            self._scheduler.add_job(
                self._on_daily_generate,
                trigger=CronTrigger(hour=hour, minute=minute, timezone=self._settings.tzinfo),
                id="daily_content_generation",
                jobstore="default",
                replace_existing=True,
                misfire_grace_time=3600,
            )
        else:
            logger.info("Daily automatic draft generation is paused (DAILY_AUTO_GENERATE_ENABLED=false).")
        self._scheduler.add_job(
            self.dispatch_due_posts,
            trigger=IntervalTrigger(seconds=60),
            id="dispatch_due_posts",
            jobstore="default",
            replace_existing=True,
            max_instances=1,
        )
        self._scheduler.add_job(
            self._run_token_refresh,
            trigger=CronTrigger(hour=10, minute=0, timezone=self._settings.tzinfo),
            id="daily_token_refresh_check",
            jobstore="default",
            replace_existing=True,
            misfire_grace_time=3600,
        )
        self._scheduler.start()
        logger.info(
            "Scheduler started (daily_generate=%02d:%02d %s, dry_run=%s)",
            hour,
            minute,
            self._settings.timezone,
            self._settings.dry_run,
        )

    def shutdown(self) -> None:
        global _ACTIVE_MANAGER
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)
        if _ACTIVE_MANAGER is self:
            _ACTIVE_MANAGER = None
