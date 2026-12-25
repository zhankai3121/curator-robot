"""Unit tests for mandatory sleep window (01:00-08:00 UTC+8) and randomized delays."""

from __future__ import annotations

import random
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from curator_robot.scheduler.timing import (
    compute_random_publish_time,
    compute_random_reply_time,
    defer_if_in_sleep_window,
    is_in_sleep_window,
)

TAIPEI = ZoneInfo("Asia/Taipei")


def test_sleep_window_boundaries_taipei() -> None:
    assert is_in_sleep_window(datetime(2026, 5, 10, 0, 59, tzinfo=TAIPEI), tz=TAIPEI) is False
    assert is_in_sleep_window(datetime(2026, 5, 10, 1, 0, tzinfo=TAIPEI), tz=TAIPEI) is True
    assert is_in_sleep_window(datetime(2026, 5, 10, 4, 30, tzinfo=TAIPEI), tz=TAIPEI) is True
    assert is_in_sleep_window(datetime(2026, 5, 10, 7, 59, tzinfo=TAIPEI), tz=TAIPEI) is True
    assert is_in_sleep_window(datetime(2026, 5, 10, 8, 0, tzinfo=TAIPEI), tz=TAIPEI) is False


def test_defer_if_in_sleep_window_moves_to_morning_jitter() -> None:
    # 02:30 Taipei time -> must defer to 08:05..08:45 Taipei same day
    sleeping_utc = datetime(2026, 5, 10, 2, 30, tzinfo=TAIPEI).astimezone(UTC)
    deferred_utc = defer_if_in_sleep_window(
        sleeping_utc, tz=TAIPEI, rng=random.Random(123)
    )
    deferred_local = deferred_utc.astimezone(TAIPEI)

    assert deferred_local.date() == datetime(2026, 5, 10, tzinfo=TAIPEI).date()
    assert deferred_local.hour == 8
    assert 5 <= deferred_local.minute <= 45
    assert is_in_sleep_window(deferred_utc, tz=TAIPEI) is False


def test_active_time_is_not_deferred() -> None:
    active_utc = datetime(2026, 5, 10, 14, 15, tzinfo=TAIPEI).astimezone(UTC)
    result = defer_if_in_sleep_window(active_utc, tz=TAIPEI, rng=random.Random(1))
    assert result == active_utc


def test_random_reply_delay_bounds_and_sleep_protection() -> None:
    rng = random.Random(99)
    # Active daytime: delay must be strictly between 3 and 45 minutes
    base_day = datetime(2026, 5, 10, 11, 0, tzinfo=TAIPEI).astimezone(UTC)
    for _ in range(30):
        reply_time = compute_random_reply_time(base_day, tz=TAIPEI, rng=rng)
        delta_minutes = (reply_time - base_day).total_seconds() / 60.0
        assert 3.0 <= delta_minutes <= 45.0
        assert is_in_sleep_window(reply_time, tz=TAIPEI) is False

    # Late night 00:50 Taipei + delay pushing past 01:00 -> must never land inside 01:00-08:00
    base_night = datetime(2026, 5, 10, 0, 50, tzinfo=TAIPEI).astimezone(UTC)
    for _ in range(30):
        scheduled = compute_random_publish_time(
            base_night, tz=TAIPEI, min_delay_minutes=15, max_delay_minutes=30, rng=rng
        )
        assert is_in_sleep_window(scheduled, tz=TAIPEI) is False
        assert scheduled.astimezone(TAIPEI).hour == 8
