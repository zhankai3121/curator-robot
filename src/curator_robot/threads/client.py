"""Meta Official Threads API client with two-stage publishing, Thread chains, and DRY_RUN sandbox."""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx
from sqlalchemy.orm import Session

from curator_robot.config import Settings
from curator_robot.db.models import (
    Post,
    PostSegment,
    PostStatus,
    PostTrack,
    RateLimitAction,
    SegmentStatus,
    TopicStatus,
    utcnow,
)
from curator_robot.scheduler.timing import defer_if_in_sleep_window, is_in_sleep_window
from curator_robot.threads.rate_limiter import RateLimiter, RateLimitExceededError

logger = logging.getLogger(__name__)

DryRunNotifyCallback = Callable[[Post, list[str]], Awaitable[None]]


class ThreadsAPIError(RuntimeError):
    """Raised when the official Meta Threads API returns an error or unexpected payload."""


@dataclass(slots=True)
class PublishOutcome:
    """Result of attempting to publish a Post."""

    post_id: int
    status: PostStatus
    root_threads_post_id: str | None
    published_segment_ids: list[str]
    was_already_published: bool = False
    deferred_until: datetime | None = None
    dry_run: bool = False


THREADS_MAX_CHARS = 490


def sanitize_threads_plain_text(text: str) -> str:
    """Guarantee zero Markdown backticks or bold markers ever reach Threads API."""
    cleaned = re.sub(r"```[A-Za-z0-9_-]*\n?", "", text)
    cleaned = re.sub(r"`([^`\n]+)`", r"\1", cleaned)
    cleaned = cleaned.replace("`", "")
    cleaned = re.sub(r"\*\*([^\*\n]+)\*\*", r"\1", cleaned)
    return cleaned.strip()


def compose_final_segment_texts(post: Post) -> list[str]:
    """Assemble final segment texts applying custom override, opening hook, and mandatory news source."""
    if post.custom_override_text and post.custom_override_text.strip():
        texts = [
            part.strip()
            for part in post.custom_override_text.strip().split("\n---\n")
            if part.strip()
        ]
    else:
        ordered_segments = sorted(post.segments, key=lambda s: s.seq_order)
        texts = [seg.body_text.strip() for seg in ordered_segments]
        if texts:
            hook_idx = post.selected_hook_index
            if hook_idx is not None and 0 <= hook_idx < len(post.hook_options_json):
                hook = post.hook_options_json[hook_idx].strip()
                if hook and not texts[0].startswith(hook):
                    texts[0] = f"{hook}\n\n{texts[0]}"

    if not texts:
        return []

    # Guarantee every NEWS commentary post includes its verified source & URL
    if post.track == PostTrack.NEWS.value and post.references_json:
        primary_ref = post.references_json[0]
        ref_url = (primary_ref.get("url") or "").strip()
        ref_title = (primary_ref.get("title") or "").strip()
        source_label = ref_title.split("｜", 1)[0].strip() if "｜" in ref_title else ref_title
        source_footer = f"來源：{source_label}\n{ref_url}" if source_label else f"來源：{ref_url}"
        if ref_url and not any(ref_url in seg for seg in texts):
            candidate = f"{texts[-1].rstrip()}\n\n{source_footer}"
            if len(candidate) <= THREADS_MAX_CHARS:
                texts[-1] = candidate
            else:
                texts.append(source_footer)

    # Overflow guard: if adding hook pushed a single news segment over Threads' 500-char limit,
    # move the appended '來源：...' block cleanly into a chained reply segment.
    if len(texts) == 1 and len(texts[0]) > THREADS_MAX_CHARS and "\n\n來源：" in texts[0]:
        body_part, footer_part = texts[0].rsplit("\n\n來源：", 1)
        texts = [body_part.strip(), f"來源：{footer_part.strip()}"]

    # Final publish-time gate: ensure ZERO backticks or Markdown markers ever go out to Threads.
    return [sanitize_threads_plain_text(seg) for seg in texts]


class ThreadsClient:
    """Official Meta Threads API wrapper with strict DRY_RUN isolation and segment-level idempotency."""

    def __init__(
        self,
        *,
        settings: Settings,
        rate_limiter: RateLimiter,
        http_client: httpx.AsyncClient | None = None,
        container_poll_delay_seconds: float = 3.0,
        container_poll_max_attempts: int = 10,
        segment_gap_seconds: float = 2.0,
    ) -> None:
        self._settings = settings
        self._rate_limiter = rate_limiter
        self._http_client = http_client
        self._poll_delay = container_poll_delay_seconds
        self._poll_max_attempts = container_poll_max_attempts
        self._segment_gap = segment_gap_seconds

    @property
    def dry_run(self) -> bool:
        return self._settings.dry_run

    def _resolve_credentials(self, access_token_override: str | None = None) -> tuple[str, str]:
        user_id = self._settings.threads_user_id.strip()
        token = (access_token_override or self._settings.threads_access_token).strip()
        if not user_id or not token:
            raise ThreadsAPIError(
                "THREADS_USER_ID and THREADS_ACCESS_TOKEN are required when DRY_RUN=false."
            )
        return user_id, token

    async def create_text_container(
        self,
        *,
        text: str,
        reply_to_id: str | None = None,
        access_token: str | None = None,
    ) -> str:
        """Stage 1: Create a Threads media container (or simulate in DRY_RUN)."""
        if self._settings.dry_run:
            fake_container = f"dryrun_container_{uuid.uuid4().hex[:10]}"
            logger.info(
                "[DRY_RUN] Simulated Create Media Container %s (reply_to_id=%s, chars=%d)",
                fake_container,
                reply_to_id,
                len(text),
            )
            return fake_container

        user_id, token = self._resolve_credentials(access_token)
        url = f"{self._settings.threads_api_base_url.rstrip('/')}/{user_id}/threads"
        payload: dict[str, str] = {
            "media_type": "TEXT",
            "text": text,
            "access_token": token,
        }
        if reply_to_id:
            payload["reply_to_id"] = reply_to_id

        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(timeout=20.0)
        try:
            resp = await client.post(url, data=payload)
            if resp.status_code >= 400:
                raise ThreadsAPIError(f"Create container failed ({resp.status_code}): {resp.text}")
            data = resp.json()
            container_id = data.get("id")
            if not container_id:
                raise ThreadsAPIError(f"Create container response missing id: {data}")
            return str(container_id)
        finally:
            if owns_client:
                await client.aclose()

    async def wait_for_container_ready(
        self,
        *,
        container_id: str,
        access_token: str | None = None,
    ) -> str:
        """Poll container status until FINISHED (or instant FINISHED in DRY_RUN)."""
        if self._settings.dry_run:
            logger.info("[DRY_RUN] Simulated container %s status=FINISHED", container_id)
            return "FINISHED"

        _, token = self._resolve_credentials(access_token)
        url = f"{self._settings.threads_api_base_url.rstrip('/')}/{container_id}"
        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(timeout=20.0)
        try:
            for attempt in range(1, self._poll_max_attempts + 1):
                if attempt > 1 or self._poll_delay > 0:
                    await asyncio.sleep(self._poll_delay)
                resp = await client.get(
                    url, params={"fields": "status,error_message", "access_token": token}
                )
                if resp.status_code >= 400:
                    raise ThreadsAPIError(
                        f"Container status check failed ({resp.status_code}): {resp.text}"
                    )
                data = resp.json()
                status = str(data.get("status", "")).upper()
                if status in {"FINISHED", "PUBLISHED"}:
                    return status
                if status in {"ERROR", "EXPIRED"}:
                    raise ThreadsAPIError(
                        f"Container {container_id} failed with status={status}: {data.get('error_message')}"
                    )
            raise ThreadsAPIError(
                f"Container {container_id} did not reach FINISHED within {self._poll_max_attempts} attempts."
            )
        finally:
            if owns_client:
                await client.aclose()

    async def publish_container(
        self,
        *,
        container_id: str,
        access_token: str | None = None,
    ) -> str:
        """Stage 2: Publish an existing ready container (or simulate in DRY_RUN)."""
        if self._settings.dry_run:
            fake_post_id = f"dryrun_post_{uuid.uuid4().hex[:10]}"
            logger.info(
                "[DRY_RUN] Simulated Publish container=%s -> post_id=%s",
                container_id,
                fake_post_id,
            )
            return fake_post_id

        user_id, token = self._resolve_credentials(access_token)
        url = f"{self._settings.threads_api_base_url.rstrip('/')}/{user_id}/threads_publish"
        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(timeout=20.0)
        try:
            resp = await client.post(
                url, data={"creation_id": container_id, "access_token": token}
            )
            if resp.status_code >= 400:
                raise ThreadsAPIError(f"Publish container failed ({resp.status_code}): {resp.text}")
            data = resp.json()
            post_id = data.get("id")
            if not post_id:
                raise ThreadsAPIError(f"Publish response missing id: {data}")
            return str(post_id)
        finally:
            if owns_client:
                await client.aclose()

    async def publish_post_idempotent(
        self,
        session: Session,
        post: Post,
        *,
        access_token: str | None = None,
        now_utc: datetime | None = None,
        on_dry_run_notify: DryRunNotifyCallback | None = None,
    ) -> PublishOutcome:
        """Idempotently publish a single post or multi-segment Thread chain with safety guards."""
        current_status = PostStatus(post.status)
        if current_status == PostStatus.PUBLISHED:
            return PublishOutcome(
                post_id=post.id,
                status=PostStatus.PUBLISHED,
                root_threads_post_id=post.root_threads_post_id,
                published_segment_ids=[
                    s.threads_post_id for s in post.segments if s.threads_post_id
                ],
                was_already_published=True,
                dry_run=self._settings.dry_run,
            )

        now = now_utc or datetime.now(UTC)

        # Mandatory sleep-window guard (01:00 - 08:00 UTC+8)
        if is_in_sleep_window(
            now,
            tz=self._settings.tzinfo,
            sleep_start_hour=self._settings.sleep_start_hour,
            sleep_end_hour=self._settings.sleep_end_hour,
        ):
            deferred = defer_if_in_sleep_window(
                now,
                tz=self._settings.tzinfo,
                sleep_start_hour=self._settings.sleep_start_hour,
                sleep_end_hour=self._settings.sleep_end_hour,
            )
            post.scheduled_for = deferred
            if current_status == PostStatus.APPROVED:
                post.transition_to(PostStatus.SCHEDULED)
            session.commit()
            logger.info(
                "Post %d blocked by sleep window; deferred until %s", post.id, deferred.isoformat()
            )
            return PublishOutcome(
                post_id=post.id,
                status=PostStatus(post.status),
                root_threads_post_id=post.root_threads_post_id,
                published_segment_ids=[],
                deferred_until=deferred,
                dry_run=self._settings.dry_run,
            )

        # Hourly/daily post quota check (news has its own separate daily cap)
        allowed, quota_msg = self._rate_limiter.check_post_quota(
            session, track=post.track, now_utc=now
        )
        if not allowed:
            raise RateLimitExceededError(quota_msg)

        # Synchronize segments if manual override replaced the post text
        final_texts = compose_final_segment_texts(post)
        if not final_texts:
            raise ValueError(f"Post {post.id} has no publishable text segments.")

        ordered_segments = sorted(post.segments, key=lambda s: s.seq_order)
        if len(ordered_segments) != len(final_texts) and all(
            s.status == SegmentStatus.PENDING.value for s in ordered_segments
        ):
            post.segments.clear()
            session.flush()
            ordered_segments = []
            for idx, txt in enumerate(final_texts, start=1):
                seg = PostSegment(
                    post_id=post.id,
                    seq_order=idx,
                    body_text=txt,
                    status=SegmentStatus.PENDING.value,
                )
                post.segments.append(seg)
                ordered_segments.append(seg)
            session.flush()

        # Transition into PUBLISHING
        if current_status == PostStatus.APPROVED:
            post.transition_to(PostStatus.SCHEDULED)
        if PostStatus(post.status) == PostStatus.FAILED:
            post.transition_to(PostStatus.SCHEDULED)
        post.transition_to(PostStatus.PUBLISHING)
        session.commit()

        published_ids: list[str] = []
        previous_post_id: str | None = None

        try:
            for idx, segment in enumerate(ordered_segments):
                seg_text = final_texts[idx] if idx < len(final_texts) else segment.body_text

                # Already published segment -> resume seamlessly without duplicate publish!
                if segment.status == SegmentStatus.PUBLISHED.value and segment.threads_post_id:
                    previous_post_id = segment.threads_post_id
                    published_ids.append(segment.threads_post_id)
                    continue

                # Stage 1: Create container (skip if already created before a crash)
                if (
                    segment.status == SegmentStatus.CONTAINER_CREATED.value
                    and segment.threads_container_id
                ):
                    container_id = segment.threads_container_id
                else:
                    container_id = await self.create_text_container(
                        text=seg_text,
                        reply_to_id=previous_post_id,
                        access_token=access_token,
                    )
                    segment.threads_container_id = container_id
                    segment.status = SegmentStatus.CONTAINER_CREATED.value
                    session.commit()

                # Wait / verify container status
                await self.wait_for_container_ready(
                    container_id=container_id,
                    access_token=access_token,
                )

                # Stage 2: Publish container
                threads_post_id = await self.publish_container(
                    container_id=container_id,
                    access_token=access_token,
                )
                segment.threads_post_id = threads_post_id
                segment.status = SegmentStatus.PUBLISHED.value
                segment.published_at = utcnow()
                if post.root_threads_post_id is None:
                    post.root_threads_post_id = threads_post_id
                session.commit()

                previous_post_id = threads_post_id
                published_ids.append(threads_post_id)

                if idx < len(ordered_segments) - 1 and self._segment_gap > 0 and not self._settings.dry_run:
                    await asyncio.sleep(self._segment_gap)

            post.transition_to(PostStatus.PUBLISHED)
            post.published_at = utcnow()
            post.last_error = None
            if post.curriculum_topic is not None:
                post.curriculum_topic.status = TopicStatus.PUBLISHED.value

            publish_action = (
                RateLimitAction.NEWS_POST_PUBLISH
                if post.track == PostTrack.NEWS.value
                else RateLimitAction.POST_PUBLISH
            )
            self._rate_limiter.record_action(
                session,
                publish_action,
                target_id=post.root_threads_post_id,
                is_dry_run=self._settings.dry_run,
                now_utc=now,
            )
            session.commit()

            if self._settings.dry_run and on_dry_run_notify is not None:
                await on_dry_run_notify(post, final_texts)

            return PublishOutcome(
                post_id=post.id,
                status=PostStatus.PUBLISHED,
                root_threads_post_id=post.root_threads_post_id,
                published_segment_ids=published_ids,
                dry_run=self._settings.dry_run,
            )
        except Exception as exc:
            post.retry_count += 1
            post.last_error = str(exc)
            post.transition_to(PostStatus.FAILED)
            session.commit()
            logger.error("Failed publishing Post %d: %s", post.id, exc)
            raise
