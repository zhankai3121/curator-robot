"""Quiet-hours sleep window enforcement (01:00-08:00 UTC+8) and staggered publish delay helpers."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo


def is_in_sleep_window(
    dt: datetime,
    *,
    tz: ZoneInfo,
    sleep_start_hour: int = 1,
    sleep_end_hour: int = 8,
) -> bool:
    """Return True if dt falls inside the mandatory sleep window [start_hour, end_hour) in local tz."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    local_dt = dt.astimezone(tz)
    hour = local_dt.hour
    if sleep_start_hour < sleep_end_hour:
        return sleep_start_hour <= hour < sleep_end_hour
    # Overnight wrap-around (e.g., 23:00 to 07:00)
    return hour >= sleep_start_hour or hour < sleep_end_hour


def defer_if_in_sleep_window(
    target_utc: datetime,
    *,
    tz: ZoneInfo,
    sleep_start_hour: int = 1,
    sleep_end_hour: int = 8,
    wake_jitter_min_minutes: int = 5,
    wake_jitter_max_minutes: int = 45,
    rng: random.Random | None = None,
) -> datetime:
    """If target_utc falls inside sleep window, defer it to wake-up hour + random jitter (returned in UTC)."""
    if target_utc.tzinfo is None:
        target_utc = target_utc.replace(tzinfo=UTC)

    if not is_in_sleep_window(
        target_utc, tz=tz, sleep_start_hour=sleep_start_hour, sleep_end_hour=sleep_end_hour
    ):
        return target_utc.astimezone(UTC)

    local_dt = target_utc.astimezone(tz)
    wake_local = local_dt.replace(hour=sleep_end_hour, minute=0, second=0, microsecond=0)
    if sleep_start_hour > sleep_end_hour and local_dt.hour >= sleep_start_hour:
        wake_local += timedelta(days=1)

    generator = rng or random.Random()
    jitter_seconds = generator.randint(wake_jitter_min_minutes * 60, wake_jitter_max_minutes * 60)
    deferred_local = wake_local + timedelta(seconds=jitter_seconds)
    return deferred_local.astimezone(UTC)


def compute_random_publish_time(
    now_utc: datetime | None = None,
    *,
    tz: ZoneInfo,
    min_delay_minutes: int = 10,
    max_delay_minutes: int = 60,
    sleep_start_hour: int = 1,
    sleep_end_hour: int = 8,
    rng: random.Random | None = None,
) -> datetime:
    """Compute a randomized future publish timestamp in UTC that respects the sleep window."""
    base = now_utc or datetime.now(UTC)
    if base.tzinfo is None:
        base = base.replace(tzinfo=UTC)

    generator = rng or random.Random()
    delay_seconds = generator.randint(min_delay_minutes * 60, max_delay_minutes * 60)
    candidate = base + timedelta(seconds=delay_seconds)
    return defer_if_in_sleep_window(
        candidate,
        tz=tz,
        sleep_start_hour=sleep_start_hour,
        sleep_end_hour=sleep_end_hour,
        rng=generator,
    )


def compute_random_reply_time(
    now_utc: datetime | None = None,
    *,
    tz: ZoneInfo,
    min_delay_minutes: int = 3,
    max_delay_minutes: int = 45,
    sleep_start_hour: int = 1,
    sleep_end_hour: int = 8,
    rng: random.Random | None = None,
) -> datetime:
    """Compute randomized reply delay (3-45 minutes per PRD) deferred past the sleep window."""
    return compute_random_publish_time(
        now_utc=now_utc,
        tz=tz,
        min_delay_minutes=min_delay_minutes,
        max_delay_minutes=max_delay_minutes,
        sleep_start_hour=sleep_start_hour,
        sleep_end_hour=sleep_end_hour,
        rng=rng,
    )
