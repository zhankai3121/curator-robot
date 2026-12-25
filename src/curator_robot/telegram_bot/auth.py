"""Strict ALLOWED_TELEGRAM_USER_ID allowlist enforcement with audit logging."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from functools import wraps
from typing import Any

from sqlalchemy.orm import Session, sessionmaker
from telegram import Update
from telegram.ext import ContextTypes

from curator_robot.db.models import AuditLog

logger = logging.getLogger(__name__)


def is_authorized_user(user_id: int | None, allowed_user_id: int) -> bool:
    """Return True strictly when allowed_user_id is configured (>0) and matches user_id."""
    if allowed_user_id <= 0 or user_id is None:
        return False
    return int(user_id) == int(allowed_user_id)


def record_unauthorized_attempt(
    session_factory: sessionmaker[Session],
    *,
    user_id: int | None,
    username: str | None,
    action: str,
) -> None:
    """Persist unauthorized Telegram access attempts to audit_logs."""
    logger.warning(
        "Blocked unauthorized Telegram access: user_id=%s username=%s action=%s",
        user_id,
        username,
        action,
    )
    with session_factory() as session:
        session.add(
            AuditLog(
                event_type="UNAUTHORIZED_TELEGRAM_ACCESS",
                actor_id=str(user_id) if user_id is not None else "unknown",
                detail_json={"username": username or "", "action": action},
            )
        )
        session.commit()


def require_allowed_user(
    allowed_user_id: int,
    session_factory: sessionmaker[Session],
) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
    """Decorator enforcing ALLOWED_TELEGRAM_USER_ID on every Telegram handler."""

    def decorator(func: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        @wraps(func)
        async def wrapper(
            update: Update,
            context: ContextTypes.DEFAULT_TYPE,
            *args: Any,
            **kwargs: Any,
        ) -> Any:
            user = update.effective_user
            user_id = user.id if user else None
            username = user.username if user else None
            if not is_authorized_user(user_id, allowed_user_id):
                action = (
                    update.callback_query.data
                    if update.callback_query and update.callback_query.data
                    else (update.message.text if update.message and update.message.text else func.__name__)
                )
                record_unauthorized_attempt(
                    session_factory,
                    user_id=user_id,
                    username=username,
                    action=str(action)[:200],
                )
                if update.callback_query is not None:
                    await update.callback_query.answer("⛔ 未授權的操作。", show_alert=True)
                elif update.effective_message is not None:
                    await update.effective_message.reply_text("⛔ 此 Bot 僅限授權帳號使用。")
                return None
            return await func(update, context, *args, **kwargs)

        return wrapper

    return decorator
