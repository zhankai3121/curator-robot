"""Long-lived Threads access token storage, optional Fernet encryption, and auto-refresh."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import httpx
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.orm import Session

from curator_robot.config import Settings
from curator_robot.db.models import AuditLog, SystemToken, TokenStatus, utcnow

logger = logging.getLogger(__name__)

AlertCallback = Callable[[str], Awaitable[None]]


class TokenManager:
    """Manages Threads Long-lived Access Token encryption and automatic refresh before expiry."""

    def __init__(
        self,
        *,
        settings: Settings,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._http_client = http_client
        self._fernet = (
            Fernet(settings.token_encryption_key.encode("utf-8"))
            if settings.token_encryption_key.strip()
            else None
        )

    def _encrypt(self, plaintext: str) -> str:
        if self._fernet is None:
            return plaintext
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def _decrypt(self, stored: str) -> str:
        if self._fernet is None:
            return stored
        return self._fernet.decrypt(stored.encode("utf-8")).decode("utf-8")

    def get_active_token(self, session: Session) -> str | None:
        record = session.scalar(select(SystemToken).where(SystemToken.provider == "threads"))
        if record is not None:
            return self._decrypt(record.access_token_encrypted)
        if self._settings.threads_access_token.strip():
            return self._settings.threads_access_token.strip()
        return None

    def bootstrap_from_env(self, session: Session, *, default_ttl_days: int = 60) -> SystemToken | None:
        """Seed SystemToken from .env if not yet present in DB."""
        existing = session.scalar(select(SystemToken).where(SystemToken.provider == "threads"))
        if existing is not None:
            return existing
        env_token = self._settings.threads_access_token.strip()
        if not env_token:
            return None
        record = SystemToken(
            provider="threads",
            access_token_encrypted=self._encrypt(env_token),
            threads_user_id=self._settings.threads_user_id.strip(),
            expires_at=utcnow() + timedelta(days=default_ttl_days),
            last_refreshed_at=utcnow(),
            status=TokenStatus.ACTIVE.value,
        )
        session.add(record)
        session.commit()
        return record

    async def refresh_if_needed(
        self,
        session: Session,
        *,
        now_utc: datetime | None = None,
        on_alert: AlertCallback | None = None,
    ) -> bool:
        """Refresh the Threads long-lived token if within threshold days of expiry.

        Returns True if a refresh was performed successfully, False otherwise.
        """
        record = session.scalar(select(SystemToken).where(SystemToken.provider == "threads"))
        if record is None:
            record = self.bootstrap_from_env(session)
            if record is None:
                return False

        now = now_utc or datetime.now(UTC)
        expires_at = record.expires_at
        if expires_at is not None and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)

        threshold = timedelta(days=self._settings.token_refresh_threshold_days)
        if expires_at is not None and (expires_at - now) > threshold:
            return False

        if self._settings.dry_run:
            record.expires_at = now + timedelta(days=60)
            record.last_refreshed_at = now
            record.status = TokenStatus.ACTIVE.value
            session.commit()
            logger.info("[DRY_RUN] Simulated Threads long-lived token refresh.")
            return True

        current_token = self._decrypt(record.access_token_encrypted)
        url = "https://graph.threads.net/refresh_access_token"
        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(timeout=20.0)
        try:
            resp = await client.get(
                url,
                params={"grant_type": "th_refresh_token", "access_token": current_token},
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text}")
            data = resp.json()
            new_token = data.get("access_token")
            expires_in = int(data.get("expires_in", 5184000))
            if not new_token:
                raise RuntimeError(f"Refresh response missing access_token: {data}")

            record.access_token_encrypted = self._encrypt(str(new_token))
            record.expires_at = now + timedelta(seconds=expires_in)
            record.last_refreshed_at = now
            record.status = TokenStatus.ACTIVE.value
            session.commit()
            logger.info("Threads long-lived token refreshed; expires at %s", record.expires_at)
            return True
        except Exception as exc:
            record.status = TokenStatus.REFRESH_FAILED.value
            session.add(
                AuditLog(
                    event_type="TOKEN_REFRESH_FAILED",
                    actor_id="system",
                    detail_json={"error": str(exc)},
                )
            )
            session.commit()
            logger.error("Threads token refresh failed: %s", exc)
            if on_alert is not None:
                await on_alert(
                    f"⚠️ Threads Long-lived Access Token 自動續期失敗，請儘速檢查並手動更新！\n錯誤：{exc}"
                )
            return False
        finally:
            if owns_client:
                await client.aclose()
