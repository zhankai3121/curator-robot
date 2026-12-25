"""Hourly/daily publishing rate limiter and daily LLM quota guard."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from curator_robot.config import Settings
from curator_robot.db.models import PostTrack, RateLimitAction, RateLimitLog


class RateLimitExceededError(RuntimeError):
    """Raised when an hourly or daily safety cap is exceeded."""


class RateLimiter:
    """Enforces hard hourly and daily caps backed by the rate_limit_logs table."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._tz = ZoneInfo(settings.timezone)

    def _start_of_local_day_utc(self, now_utc: datetime) -> datetime:
        local_now = now_utc.astimezone(self._tz)
        local_midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        return local_midnight.astimezone(UTC)

    def _count_since(
        self,
        session: Session,
        action_types: list[RateLimitAction],
        since_utc: datetime,
    ) -> int:
        stmt = select(func.count(RateLimitLog.id)).where(
            RateLimitLog.action_type.in_([a.value for a in action_types]),
            RateLimitLog.created_at >= since_utc,
        )
        return int(session.scalar(stmt) or 0)

    def check_post_quota(
        self,
        session: Session,
        *,
        track: PostTrack | str = PostTrack.EVERGREEN,
        now_utc: datetime | None = None,
    ) -> tuple[bool, str]:
        now = now_utc or datetime.now(UTC)
        is_news = str(track) == PostTrack.NEWS.value
        action = RateLimitAction.NEWS_POST_PUBLISH if is_news else RateLimitAction.POST_PUBLISH

        hour_count = self._count_since(session, [action], now - timedelta(hours=1))
        if hour_count >= self._settings.max_posts_per_hour:
            label = "news post" if is_news else "post"
            return (
                False,
                f"Hourly {label} limit reached ({hour_count}/{self._settings.max_posts_per_hour})",
            )

        day_count = self._count_since(session, [action], self._start_of_local_day_utc(now))
        if is_news:
            if day_count >= self._settings.max_news_posts_per_day:
                return (
                    False,
                    f"Daily news post limit reached ({day_count}/{self._settings.max_news_posts_per_day})",
                )
            return True, f"新聞 {day_count}/{self._settings.max_news_posts_per_day}"

        if day_count >= self._settings.max_posts_per_day:
            return (
                False,
                f"Daily post limit reached ({day_count}/{self._settings.max_posts_per_day})",
            )
        return True, f"課綱 {day_count}/{self._settings.max_posts_per_day}"

    def get_daily_post_summary(
        self,
        session: Session,
        *,
        now_utc: datetime | None = None,
    ) -> str:
        """Return compact human-readable daily quota usage for both evergreen and news tracks."""
        now = now_utc or datetime.now(UTC)
        since = self._start_of_local_day_utc(now)
        ev_count = self._count_since(session, [RateLimitAction.POST_PUBLISH], since)
        news_count = self._count_since(session, [RateLimitAction.NEWS_POST_PUBLISH], since)
        return (
            f"課綱 {ev_count}/{self._settings.max_posts_per_day} · "
            f"新聞 {news_count}/{self._settings.max_news_posts_per_day}"
        )

    def check_reply_quota(self, session: Session, now_utc: datetime | None = None) -> tuple[bool, str]:
        now = now_utc or datetime.now(UTC)
        hour_count = self._count_since(
            session, [RateLimitAction.REPLY_PUBLISH], now - timedelta(hours=1)
        )
        if hour_count >= self._settings.max_replies_per_hour:
            return False, f"Hourly reply limit reached ({hour_count}/{self._settings.max_replies_per_hour})"

        day_count = self._count_since(
            session, [RateLimitAction.REPLY_PUBLISH], self._start_of_local_day_utc(now)
        )
        if day_count >= self._settings.max_replies_per_day:
            return False, f"Daily reply limit reached ({day_count}/{self._settings.max_replies_per_day})"
        return True, "OK"

    def check_llm_daily_quota(self, session: Session, now_utc: datetime | None = None) -> tuple[bool, str]:
        now = now_utc or datetime.now(UTC)
        day_count = self._count_since(
            session,
            [RateLimitAction.LLM_GENERATION, RateLimitAction.LLM_SAFETY_CHECK],
            self._start_of_local_day_utc(now),
        )
        if day_count >= self._settings.max_daily_llm_calls:
            return (
                False,
                f"Daily LLM circuit breaker triggered ({day_count}/{self._settings.max_daily_llm_calls})",
            )
        return True, f"{day_count}/{self._settings.max_daily_llm_calls}"

    def record_action(
        self,
        session: Session,
        action: RateLimitAction,
        *,
        target_id: str | None = None,
        is_dry_run: bool = False,
        now_utc: datetime | None = None,
    ) -> RateLimitLog:
        entry = RateLimitLog(
            action_type=action.value,
            target_id=target_id,
            is_dry_run=is_dry_run,
            created_at=now_utc or datetime.now(UTC),
        )
        session.add(entry)
        session.flush()
        return entry
