"""Unit tests for dashboard status computation, news expiration, actions, and HTTP API."""

from __future__ import annotations

import socket
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from curator_robot.dashboard.server import DashboardServer
from curator_robot.dashboard.service import (
    build_dashboard_payload,
    compute_effective_status,
    expedite_post_by_id,
    pause_post_by_id,
    skip_post_by_id,
)
from curator_robot.db.models import NewsItem, Post, PostSegment, PostStatus, PostTrack
from curator_robot.db.session import create_db_engine, create_session_factory, init_db


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_news_draft_expiration_vs_evergreen_draft(db_session) -> None:
    now = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)

    # Evergreen draft older than 5 days MUST remain 'draft' (never expires)
    evergreen = Post(
        idempotency_key="dash-ev-1",
        track=PostTrack.EVERGREEN.value,
        status=PostStatus.DRAFT.value,
        created_at=now - timedelta(days=5),
    )
    assert compute_effective_status(evergreen, now_utc=now, news_expire_hours=48) == "draft"

    # Fresh news draft (12 hours old) -> 'draft'
    fresh_news = NewsItem(
        source_name="TWCERT/CC",
        guid="dash-news-fresh",
        title="Fresh CVE",
        url="https://example.org/fresh",
        published_at=now - timedelta(hours=12),
        status="USED",
    )
    db_session.add(fresh_news)
    db_session.flush()
    p_fresh = Post(
        idempotency_key="dash-news-p1",
        track=PostTrack.NEWS.value,
        news_item_id=fresh_news.id,
        status=PostStatus.DRAFT.value,
        created_at=now - timedelta(hours=12),
    )
    db_session.add(p_fresh)
    db_session.flush()
    assert compute_effective_status(p_fresh, now_utc=now, news_expire_hours=48) == "draft"

    # Stale news draft (50 hours old > 48h threshold) -> 'expired'
    p_stale = Post(
        idempotency_key="dash-news-p2",
        track=PostTrack.NEWS.value,
        news_item_id=fresh_news.id,
        status=PostStatus.DRAFT.value,
        created_at=now - timedelta(hours=50),
    )
    db_session.add(p_stale)
    db_session.flush()
    assert compute_effective_status(p_stale, now_utc=now, news_expire_hours=48) == "expired"

    # Published news post older than 5 days stays 'published'
    p_pub = Post(
        idempotency_key="dash-news-p3",
        track=PostTrack.NEWS.value,
        news_item_id=fresh_news.id,
        status=PostStatus.PUBLISHED.value,
        created_at=now - timedelta(days=5),
    )
    assert compute_effective_status(p_pub, now_utc=now, news_expire_hours=48) == "published"


def test_dashboard_skip_and_expedite_actions(db_session, test_settings) -> None:
    p_sched = Post(
        idempotency_key="dash-sched-1",
        track=PostTrack.EVERGREEN.value,
        status=PostStatus.SCHEDULED.value,
        scheduled_for=datetime.now(UTC) + timedelta(hours=2),
        hook_options_json=["標題一", "標題二", "標題三"],
        selected_hook_index=0,
    )
    p_pub = Post(
        idempotency_key="dash-pub-1",
        track=PostTrack.EVERGREEN.value,
        status=PostStatus.PUBLISHED.value,
    )
    db_session.add_all([p_sched, p_pub])
    db_session.flush()
    db_session.add(PostSegment(post_id=p_sched.id, seq_order=1, body_text="測試內文"))
    db_session.commit()

    exp_res = expedite_post_by_id(db_session, p_sched.id)
    assert exp_res["ok"] is True

    pause_res = pause_post_by_id(db_session, p_sched.id)
    assert pause_res["status"] == PostStatus.DRAFT.value
    assert p_sched.scheduled_for is None
    assert p_sched.selected_hook_index == 0  # Chosen hook preserved when paused

    skip_res = skip_post_by_id(db_session, p_sched.id)
    assert skip_res["status"] == PostStatus.SKIPPED.value

    with pytest.raises(ValueError, match="already PUBLISHED"):
        skip_post_by_id(db_session, p_pub.id)

    payload = build_dashboard_payload(db_session, settings=test_settings)
    assert payload["summary"]["counts"]["published"] == 1
    assert payload["summary"]["counts"]["skipped"] == 1


def test_dashboard_http_server_serves_html_and_json_api(tmp_path, test_settings) -> None:
    port = _find_free_port()
    db_url = f"sqlite:///{tmp_path / 'dash_test.db'}"
    settings = test_settings.model_copy(
        update={"database_url": db_url, "dashboard_host": "127.0.0.1", "dashboard_port": port}
    )
    engine = create_db_engine(db_url)
    init_db(engine)
    factory = create_session_factory(engine)

    with factory() as sess:
        p = Post(
            idempotency_key="dash-http-1",
            track=PostTrack.EVERGREEN.value,
            status=PostStatus.DRAFT.value,
            hook_options_json=["HTTP 測試標題", "備選二", "備選三"],
        )
        sess.add(p)
        sess.flush()
        sess.add(PostSegment(post_id=p.id, seq_order=1, body_text="完整測試正文內容"))
        sess.commit()
        post_id = p.id

    server = DashboardServer(settings=settings, session_factory=factory)
    server.start()
    try:
        base = server.url
        r_html = httpx.get(f"{base}/", timeout=5.0)
        assert r_html.status_code == 200
        assert "Threads AI 小編狀態總表" in r_html.text

        r_api = httpx.get(f"{base}/api/dashboard", timeout=5.0)
        assert r_api.status_code == 200
        data = r_api.json()
        assert data["summary"]["total_posts"] == 1
        assert data["posts"][0]["display_title"] == "HTTP 測試標題"
        assert "完整測試正文內容" in data["posts"][0]["full_text"]

        # Cross-site / unauthenticated POST without required header must be rejected
        r_unauth = httpx.post(f"{base}/api/posts/{post_id}/skip", timeout=5.0)
        assert r_unauth.status_code == 403

        r_foreign = httpx.post(
            f"{base}/api/posts/{post_id}/skip",
            headers={
                "X-Requested-With": "curator-dashboard",
                "Origin": "https://evil.example.com",
            },
            timeout=5.0,
        )
        assert r_foreign.status_code == 403

        r_skip = httpx.post(
            f"{base}/api/posts/{post_id}/skip",
            headers={"X-Requested-With": "curator-dashboard"},
            timeout=5.0,
        )
        assert r_skip.status_code == 200
        assert r_skip.json()["status"] == "SKIPPED"
    finally:
        server.shutdown()
        engine.dispose()
