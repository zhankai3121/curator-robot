"""SQLAlchemy 2.0 ORM models and state machine enums."""

from __future__ import annotations

import enum
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    """Return timezone-aware UTC timestamp."""
    return datetime.now(UTC)


class Base(DeclarativeBase):
    """Declarative base for all ORM models."""


class TopicStatus(enum.StrEnum):
    PENDING = "PENDING"
    DRAFTED = "DRAFTED"
    PUBLISHED = "PUBLISHED"
    SKIPPED = "SKIPPED"


class PostTrack(enum.StrEnum):
    EVERGREEN = "EVERGREEN"
    NEWS = "NEWS"


class PostFormat(enum.StrEnum):
    SINGLE = "SINGLE"
    THREAD = "THREAD"


class PostStatus(enum.StrEnum):
    DRAFT = "DRAFT"
    APPROVED = "APPROVED"
    SCHEDULED = "SCHEDULED"
    PUBLISHING = "PUBLISHING"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


# Valid state transitions for Post state machine
VALID_POST_TRANSITIONS: dict[PostStatus, set[PostStatus]] = {
    PostStatus.DRAFT: {PostStatus.DRAFT, PostStatus.APPROVED, PostStatus.SKIPPED},
    PostStatus.APPROVED: {PostStatus.DRAFT, PostStatus.SCHEDULED, PostStatus.SKIPPED},
    PostStatus.SCHEDULED: {PostStatus.DRAFT, PostStatus.PUBLISHING, PostStatus.SKIPPED},
    PostStatus.PUBLISHING: {PostStatus.PUBLISHED, PostStatus.FAILED},
    PostStatus.FAILED: {PostStatus.DRAFT, PostStatus.SCHEDULED, PostStatus.SKIPPED},
    PostStatus.PUBLISHED: set(),
    PostStatus.SKIPPED: set(),
}


class SegmentStatus(enum.StrEnum):
    PENDING = "PENDING"
    CONTAINER_CREATED = "CONTAINER_CREATED"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"


class TokenStatus(enum.StrEnum):
    ACTIVE = "ACTIVE"
    EXPIRING_SOON = "EXPIRING_SOON"
    REFRESH_FAILED = "REFRESH_FAILED"


class RateLimitAction(enum.StrEnum):
    POST_PUBLISH = "POST_PUBLISH"
    NEWS_POST_PUBLISH = "NEWS_POST_PUBLISH"
    REPLY_PUBLISH = "REPLY_PUBLISH"
    LLM_GENERATION = "LLM_GENERATION"
    LLM_SAFETY_CHECK = "LLM_SAFETY_CHECK"


class CurriculumTopic(Base):
    """30-day structured security learning roadmap (Phase 1 seeds Day 1-14)."""

    __tablename__ = "curriculum_topics"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    day_number: Mapped[int] = mapped_column(Integer, unique=True, nullable=False, index=True)
    phase: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    angle_hint: Mapped[str] = mapped_column(Text, nullable=False)
    target_format: Mapped[str] = mapped_column(String(20), nullable=False, default=PostFormat.SINGLE.value)
    authoritative_urls: Mapped[list[dict[str, str]]] = mapped_column(JSON, nullable=False, default=list)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=TopicStatus.PENDING.value)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    posts: Mapped[list[Post]] = relationship("Post", back_populates="curriculum_topic")


class NewsItem(Base):
    """[Phase 2] Curated RSS security news items (TWCERT/CC, iThome, CVE)."""

    __tablename__ = "news_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_name: Mapped[str] = mapped_column(String(100), nullable=False)
    guid: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    url: Mapped[str] = mapped_column(String(500), nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    relevance_score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="NEW")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    posts: Mapped[list[Post]] = relationship("Post", back_populates="news_item")


class Post(Base):
    """Master post record with review state machine, long-term memory, and idempotency."""

    __tablename__ = "posts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    track: Mapped[str] = mapped_column(String(20), nullable=False, default=PostTrack.EVERGREEN.value)
    curriculum_topic_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("curriculum_topics.id", ondelete="SET NULL"), nullable=True
    )
    news_item_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("news_items.id", ondelete="SET NULL"), nullable=True
    )
    post_format: Mapped[str] = mapped_column(String(20), nullable=False, default=PostFormat.SINGLE.value)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=PostStatus.DRAFT.value, index=True)

    # HITL review payload
    cheat_sheet_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    references_json: Mapped[list[dict[str, str]]] = mapped_column(JSON, nullable=False, default=list)
    hook_options_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    selected_hook_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    custom_override_text: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Long-term memory summary fed into subsequent drafts
    memory_summary: Mapped[str] = mapped_column(Text, nullable=False, default="")

    # Telegram review card tracking
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # Scheduling & publishing metadata
    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    root_threads_post_id: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    auto_reply_paused: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    curriculum_topic: Mapped[CurriculumTopic | None] = relationship(
        "CurriculumTopic", back_populates="posts", lazy="selectin"
    )
    news_item: Mapped[NewsItem | None] = relationship(
        "NewsItem", back_populates="posts", lazy="selectin"
    )
    segments: Mapped[list[PostSegment]] = relationship(
        "PostSegment",
        back_populates="post",
        cascade="all, delete-orphan",
        order_by="PostSegment.seq_order",
        lazy="selectin",
    )
    incoming_replies: Mapped[list[IncomingReply]] = relationship("IncomingReply", back_populates="post")
    metrics: Mapped[list[PostMetric]] = relationship("PostMetric", back_populates="post")

    def transition_to(self, target_status: PostStatus) -> None:
        """Enforce valid state machine transitions."""
        current = PostStatus(self.status)
        allowed = VALID_POST_TRANSITIONS.get(current, set())
        if target_status not in allowed:
            raise ValueError(f"Invalid Post status transition: {current.value} -> {target_status.value}")
        self.status = target_status.value


class PostSegment(Base):
    """Individual Threads post item (1 for SINGLE, 3-5 for THREAD) for segment-level idempotency."""

    __tablename__ = "post_segments"
    __table_args__ = (UniqueConstraint("post_id", "seq_order", name="uq_post_segments_post_seq"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    post_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("posts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    seq_order: Mapped[int] = mapped_column(Integer, nullable=False)
    body_text: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default=SegmentStatus.PENDING.value)
    threads_container_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    threads_post_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    post: Mapped[Post] = relationship("Post", back_populates="segments")


class IncomingReply(Base):
    """[Phase 2] Incoming Threads comments/mentions with external_reply_id idempotency lock."""

    __tablename__ = "incoming_replies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    external_reply_id: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    post_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("posts.id", ondelete="SET NULL"), nullable=True
    )
    threads_user_id: Mapped[str] = mapped_column(String(100), nullable=False)
    threads_username: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    comment_text: Mapped[str] = mapped_column(Text, nullable=False)
    conversation_depth: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    layer0_result: Mapped[str] = mapped_column(String(30), nullable=False, default="PENDING")
    layer1_verdict_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    reply_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="RECEIVED", index=True)
    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    threads_reply_post_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    post: Mapped[Post | None] = relationship("Post", back_populates="incoming_replies")


class SystemToken(Base):
    """Long-lived Threads OAuth token state and refresh schedule tracking."""

    __tablename__ = "system_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    access_token_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    threads_user_id: Mapped[str] = mapped_column(String(100), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default=TokenStatus.ACTIVE.value)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class RateLimitLog(Base):
    """Action ledger for hourly/daily posting caps and LLM daily circuit breaker."""

    __tablename__ = "rate_limit_logs"
    __table_args__ = (Index("ix_rate_limit_action_created", "action_type", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    action_type: Mapped[str] = mapped_column(String(30), nullable=False)
    target_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    is_dry_run: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class PostMetric(Base):
    """[Phase 3] Weekly Threads Insights snapshots."""

    __tablename__ = "post_metrics"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    post_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("posts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    views: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    likes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    replies: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reposts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    quotes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    post: Mapped[Post] = relationship("Post", back_populates="metrics")


class AuditLog(Base):
    """Security & operational audit trail (unauthorized Telegram access, circuit breaks, token errors)."""

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    actor_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    detail_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
