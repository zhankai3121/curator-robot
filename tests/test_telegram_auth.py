"""Unit tests for Telegram strict ALLOWED_TELEGRAM_USER_ID allowlist enforcement."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from curator_robot.db.models import AuditLog
from curator_robot.telegram_bot.auth import is_authorized_user, require_allowed_user


class _FakeMessage:
    def __init__(self, text: str) -> None:
        self.text = text
        self.replies: list[str] = []

    async def reply_text(self, text: str) -> None:
        self.replies.append(text)


def test_is_authorized_user_strict_matching() -> None:
    assert is_authorized_user(12345, 12345) is True
    assert is_authorized_user(99999, 12345) is False
    assert is_authorized_user(None, 12345) is False
    assert is_authorized_user(12345, 0) is False


@pytest.mark.asyncio
async def test_require_allowed_user_blocks_and_logs_unauthorized_actor(session_factory) -> None:
    called = {"count": 0}

    @require_allowed_user(allowed_user_id=987654321, session_factory=session_factory)
    async def protected_handler(_update, _context) -> str:
        called["count"] += 1
        return "SECRET_OK"

    # Unauthorized user attempt
    bad_msg = _FakeMessage("/generate")
    bad_update = SimpleNamespace(
        effective_user=SimpleNamespace(id=111222333, username="stranger"),
        effective_message=bad_msg,
        message=bad_msg,
        callback_query=None,
    )
    res_bad = await protected_handler(bad_update, SimpleNamespace())
    assert res_bad is None
    assert called["count"] == 0
    assert len(bad_msg.replies) == 1 and "未授權" not in ""  # rejection sent

    with session_factory() as session:
        logs = list(session.scalars(select(AuditLog)).all())
        assert len(logs) == 1
        assert logs[0].event_type == "UNAUTHORIZED_TELEGRAM_ACCESS"
        assert logs[0].actor_id == "111222333"

    # Authorized user succeeds
    ok_msg = _FakeMessage("/generate")
    ok_update = SimpleNamespace(
        effective_user=SimpleNamespace(id=987654321, username="owner"),
        effective_message=ok_msg,
        message=ok_msg,
        callback_query=None,
    )
    res_ok = await protected_handler(ok_update, SimpleNamespace())
    assert res_ok == "SECRET_OK"
    assert called["count"] == 1
