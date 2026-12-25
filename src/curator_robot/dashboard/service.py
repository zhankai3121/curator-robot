"""Dashboard data aggregation, news expiration logic, and safe post actions."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from curator_robot.config import Settings
from curator_robot.db.models import (
    CurriculumTopic,
    Post,
    PostStatus,
    PostTrack,
    SystemToken,
    TopicStatus,
)
from curator_robot.profile import BotProfile
from curator_robot.threads.client import compose_final_segment_texts
from curator_robot.threads.rate_limiter import RateLimiter

STATUS_META: dict[str, tuple[str, str]] = {
    "published": ("🟢", "已發文"),
    "scheduled": ("🟡", "排程中"),
    "draft": ("⚪", "未發文"),
    "expired": ("⌛", "新聞過期"),
    "failed": ("🔴", "發布失敗"),
    "skipped": ("⏭️", "已跳過"),
}


def ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def compute_effective_status(
    post: Post,
    *,
    now_utc: datetime | None = None,
    news_expire_hours: int = 48,
    source_expire_hours: int = 72,
) -> str:
    """Compute human-facing dashboard status including automatic news draft expiration."""
    raw = PostStatus(post.status)
    if raw == PostStatus.PUBLISHED:
        return "published"
    if raw in {PostStatus.SCHEDULED, PostStatus.APPROVED, PostStatus.PUBLISHING}:
        return "scheduled"
    if raw == PostStatus.FAILED:
        return "failed"
    if raw == PostStatus.SKIPPED:
        return "skipped"

    # DRAFT status: check if a NEWS draft has gone stale
    if post.track == PostTrack.NEWS.value:
        now = now_utc or datetime.now(UTC)
        created = ensure_utc(post.created_at)
        if created is not None and (now - created) > timedelta(hours=news_expire_hours):
            return "expired"
        if post.news_item is not None and post.news_item.published_at is not None:
            news_pub = ensure_utc(post.news_item.published_at)
            if news_pub is not None and (now - news_pub) > timedelta(hours=source_expire_hours):
                return "expired"
    return "draft"


def format_local_ts(dt: datetime | None, settings: Settings) -> str:
    aware = ensure_utc(dt)
    if aware is None:
        return "—"
    return aware.astimezone(settings.tzinfo).strftime("%Y-%m-%d %H:%M")


def serialize_post(
    post: Post,
    *,
    settings: Settings,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Serialize a Post with effective status, assembled preview text, char counts, and sources."""
    now = now_utc or datetime.now(UTC)
    effective_status = compute_effective_status(
        post,
        now_utc=now,
        news_expire_hours=settings.news_expire_hours,
    )
    emoji, status_label = STATUS_META[effective_status]

    assembled_segments = compose_final_segment_texts(post)
    full_text = "\n\n---\n\n".join(assembled_segments)
    max_seg_chars = max((len(seg) for seg in assembled_segments), default=0)

    if post.track == PostTrack.NEWS.value and post.news_item is not None:
        track_badge = f"📰 {post.news_item.source_name}"
        source_title = post.news_item.title
        day_number = None
    elif post.curriculum_topic is not None:
        track_badge = f"📘 課綱 Day {post.curriculum_topic.day_number}"
        source_title = post.curriculum_topic.title
        day_number = post.curriculum_topic.day_number
    else:
        track_badge = "📰 時事新聞" if post.track == PostTrack.NEWS.value else "📘 主線筆記"
        source_title = f"Post #{post.id}"
        day_number = None

    selected_hook = None
    if post.selected_hook_index is not None and 0 <= post.selected_hook_index < len(post.hook_options_json):
        selected_hook = post.hook_options_json[post.selected_hook_index]
    display_title = selected_hook or (post.hook_options_json[0] if post.hook_options_json else source_title)

    return {
        "id": post.id,
        "track": post.track,
        "track_badge": track_badge,
        "day_number": day_number,
        "source_title": source_title,
        "display_title": display_title,
        "post_format": post.post_format,
        "raw_status": post.status,
        "status": effective_status,
        "status_emoji": emoji,
        "status_label": status_label,
        "created_at": format_local_ts(post.created_at, settings),
        "created_at_ts": (ensure_utc(post.created_at).timestamp() if post.created_at else 0.0),
        "scheduled_for": format_local_ts(post.scheduled_for, settings),
        "published_at": format_local_ts(post.published_at, settings),
        "root_threads_post_id": post.root_threads_post_id,
        "hook_options": post.hook_options_json,
        "selected_hook_index": post.selected_hook_index,
        "segments": assembled_segments,
        "full_text": full_text,
        "max_segment_chars": max_seg_chars,
        "cheat_sheet": post.cheat_sheet_json,
        "references": post.references_json,
        "last_error": post.last_error,
    }


def build_dashboard_payload(
    session: Session,
    *,
    settings: Settings,
    profile: BotProfile | None = None,
    rate_limiter: RateLimiter | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Assemble full JSON payload for the local web dashboard."""
    now = now_utc or datetime.now(UTC)
    posts = list(session.scalars(select(Post).order_by(desc(Post.id))).all())
    serialized = [serialize_post(p, settings=settings, now_utc=now) for p in posts]

    counts = {key: 0 for key in STATUS_META}
    for item in serialized:
        counts[item["status"]] += 1

    total_topics = int(session.scalar(select(func.count(CurriculumTopic.id))) or 0)
    published_topics = int(
        session.scalar(
            select(func.count(CurriculumTopic.id)).where(
                CurriculumTopic.status == TopicStatus.PUBLISHED.value
            )
        )
        or 0
    )

    limiter = rate_limiter or RateLimiter(settings)
    llm_ok, llm_usage = limiter.check_llm_daily_quota(session, now_utc=now)
    post_ok, _ = limiter.check_post_quota(session, now_utc=now)
    post_quota = limiter.get_daily_post_summary(session, now_utc=now)

    token_row = session.scalar(select(SystemToken).where(SystemToken.provider == "threads"))
    token_days_left: int | None = None
    if token_row is not None and token_row.expires_at is not None:
        exp = ensure_utc(token_row.expires_at)
        if exp is not None:
            token_days_left = max(int((exp - now).total_seconds() // 86400), 0)

    return {
        "generated_at": format_local_ts(now, settings),
        "profile": {
            "id": profile.profile_id if profile else settings.bot_profile,
            "display_name": profile.display_name if profile else "Threads AI 小編",
            "badge_emoji": profile.badge_emoji if profile else "🛡️",
        },
        "mode": "DRY_RUN" if settings.dry_run else "LIVE",
        "news_expire_hours": settings.news_expire_hours,
        "summary": {
            "total_posts": len(serialized),
            "counts": counts,
            "curriculum_published": published_topics,
            "curriculum_total": total_topics,
            "llm_usage": llm_usage,
            "llm_ok": llm_ok,
            "post_quota": post_quota,
            "post_ok": post_ok,
            "token_days_left": token_days_left,
        },
        "posts": serialized,
    }


def skip_post_by_id(session: Session, post_id: int) -> dict[str, Any]:
    """Mark a non-published post as SKIPPED from the dashboard."""
    post = session.get(Post, post_id)
    if post is None:
        raise KeyError(f"Post #{post_id} not found")
    if PostStatus(post.status) == PostStatus.PUBLISHED:
        raise ValueError(f"Post #{post_id} is already PUBLISHED and cannot be skipped")
    if PostStatus(post.status) != PostStatus.SKIPPED:
        post.status = PostStatus.SKIPPED.value
        post.scheduled_for = None
        if post.curriculum_topic is not None and post.curriculum_topic.status != TopicStatus.PUBLISHED.value:
            post.curriculum_topic.status = TopicStatus.SKIPPED.value
        session.commit()
    return {"ok": True, "post_id": post.id, "status": post.status}


def expedite_post_by_id(session: Session, post_id: int) -> dict[str, Any]:
    """Set a SCHEDULED post's scheduled_for to now_utc for immediate dispatch."""
    post = session.get(Post, post_id)
    if post is None:
        raise KeyError(f"Post #{post_id} not found")
    if PostStatus(post.status) != PostStatus.SCHEDULED:
        raise ValueError(f"Only SCHEDULED posts can be expedited (current: {post.status})")
    post.scheduled_for = datetime.now(UTC)
    session.commit()
    return {"ok": True, "post_id": post.id, "scheduled_for": post.scheduled_for.isoformat()}


def pause_post_by_id(session: Session, post_id: int) -> dict[str, Any]:
    """Pause a SCHEDULED/APPROVED post back to DRAFT without losing its chosen hook."""
    post = session.get(Post, post_id)
    if post is None:
        raise KeyError(f"Post #{post_id} not found")
    if PostStatus(post.status) == PostStatus.PUBLISHED:
        raise ValueError(f"Post #{post_id} is already PUBLISHED and cannot be paused")
    if PostStatus(post.status) != PostStatus.DRAFT:
        post.transition_to(PostStatus.DRAFT)
    post.scheduled_for = None
    session.commit()
    return {"ok": True, "post_id": post.id, "status": post.status}
