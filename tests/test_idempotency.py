"""Unit tests for Post state machine, thread crash-recovery idempotency, and DB constraints."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from curator_robot.db.models import (
    CurriculumTopic,
    IncomingReply,
    Post,
    PostFormat,
    PostSegment,
    PostStatus,
    SegmentStatus,
)
from curator_robot.db.seed import seed_curriculum
from curator_robot.threads.client import ThreadsClient
from curator_robot.threads.rate_limiter import RateLimiter

TAIPEI = ZoneInfo("Asia/Taipei")


def test_curriculum_seed_is_idempotent_with_30_days(db_session, test_settings) -> None:
    count_before = db_session.scalar(select(func.count(CurriculumTopic.id)))
    assert count_before == 30

    inserted_again = seed_curriculum(db_session, test_settings.seed_curriculum_path)
    assert inserted_again == 0
    assert db_session.scalar(select(func.count(CurriculumTopic.id))) == 30


def test_post_state_machine_rejects_invalid_transitions() -> None:
    post = Post(idempotency_key="sm-test-1", status=PostStatus.DRAFT.value)
    with pytest.raises(ValueError):
        post.transition_to(PostStatus.PUBLISHED)

    post.transition_to(PostStatus.APPROVED)
    post.transition_to(PostStatus.SCHEDULED)
    post.transition_to(PostStatus.PUBLISHING)
    post.transition_to(PostStatus.PUBLISHED)

    with pytest.raises(ValueError):
        post.transition_to(PostStatus.DRAFT)


def test_incoming_reply_external_id_is_unique(db_session) -> None:
    r1 = IncomingReply(
        external_reply_id="threads_reply_001",
        threads_user_id="u1",
        comment_text="好文推推",
    )
    db_session.add(r1)
    db_session.commit()

    r2 = IncomingReply(
        external_reply_id="threads_reply_001",
        threads_user_id="u1",
        comment_text="好文推推",
    )
    db_session.add(r2)
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


@pytest.mark.asyncio
async def test_thread_publish_idempotent_crash_recovery(db_session, test_settings) -> None:
    """If segment 2 fails mid-thread, retrying MUST resume at segment 2 and never double-post segment 1."""
    limiter = RateLimiter(test_settings)
    client = ThreadsClient(
        settings=test_settings,
        rate_limiter=limiter,
        container_poll_delay_seconds=0.0,
        segment_gap_seconds=0.0,
    )

    post = Post(
        idempotency_key="idem-thread-crash-1",
        post_format=PostFormat.THREAD.value,
        status=PostStatus.SCHEDULED.value,
        hook_options_json=["開頭一", "開頭二", "開頭三"],
        selected_hook_index=0,
    )
    db_session.add(post)
    db_session.flush()
    for idx in range(1, 4):
        db_session.add(
            PostSegment(
                post_id=post.id,
                seq_order=idx,
                body_text=f"第 {idx} 則學習筆記正文",
                status=SegmentStatus.PENDING.value,
            )
        )
    db_session.commit()

    # Inject a transient failure on the 2nd container creation call
    original_create = client.create_text_container
    create_calls: list[tuple[str, str | None]] = []
    fail_once = {"triggered": False}

    async def flaky_create(*, text: str, reply_to_id: str | None = None, access_token=None) -> str:
        create_calls.append((text, reply_to_id))
        if len(create_calls) == 2 and not fail_once["triggered"]:
            fail_once["triggered"] = True
            raise RuntimeError("Simulated transient network timeout on segment 2")
        return await original_create(text=text, reply_to_id=reply_to_id, access_token=access_token)

    client.create_text_container = flaky_create  # type: ignore[method-assign]
    daytime_utc = datetime(2026, 5, 10, 14, 0, tzinfo=TAIPEI).astimezone(UTC)

    with pytest.raises(RuntimeError, match="Simulated transient network timeout"):
        await client.publish_post_idempotent(db_session, post, now_utc=daytime_utc)

    db_session.refresh(post)
    assert post.status == PostStatus.FAILED.value
    assert post.segments[0].status == SegmentStatus.PUBLISHED.value
    seg1_post_id = post.segments[0].threads_post_id
    assert seg1_post_id is not None
    assert post.segments[1].status == SegmentStatus.PENDING.value

    # Retry: must NOT recreate segment 1, and segment 2 MUST chain onto seg1_post_id
    outcome = await client.publish_post_idempotent(db_session, post, now_utc=daytime_utc)
    assert outcome.status == PostStatus.PUBLISHED
    assert len(outcome.published_segment_ids) == 3
    assert outcome.published_segment_ids[0] == seg1_post_id
    # Total create_text_container calls: seg1 (ok), seg2 (failed), seg2 (retry ok), seg3 (ok) = 4
    assert len(create_calls) == 4
    assert create_calls[2][1] == seg1_post_id

    # Calling publish again on PUBLISHED post must be a pure no-op (zero additional API calls)
    outcome_again = await client.publish_post_idempotent(db_session, post, now_utc=daytime_utc)
    assert outcome_again.was_already_published is True
    assert len(create_calls) == 4
