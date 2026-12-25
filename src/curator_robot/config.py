"""Application settings loaded via Pydantic Settings."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Typed application configuration loaded from environment variables / .env."""

    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Runtime & Safety
    bot_profile: str = Field(
        default="security_learner",
        description="Active profile folder name under profiles/ (e.g. security_learner).",
    )
    dry_run: bool = Field(default=True, description="When True, never call real Threads write endpoints.")
    log_level: str = Field(default="INFO")
    timezone: str = Field(default="Asia/Taipei")

    # Database & Scheduler persistence
    database_url: str = Field(default="sqlite:///./data/curator.db")
    scheduler_jobstore_url: str = Field(default="sqlite:///./data/scheduler_jobs.db")

    # LLM Provider
    llm_provider: Literal["gemini", "anthropic", "openai"] = Field(default="gemini")
    llm_model: str = Field(default="gemini-3.8-flash")
    llm_max_output_tokens: int = Field(default=4096, ge=256, le=32768)
    max_daily_llm_calls: int = Field(default=20, ge=1, le=500)
    enable_fact_check_verifier: bool = Field(
        default=True,
        description="Run an independent Stage-2 technical accuracy & anti-hallucination verifier on every draft.",
    )

    gemini_api_key: str = Field(default="")
    anthropic_api_key: str = Field(default="")
    openai_api_key: str = Field(default="")

    # Telegram Bot HITL
    telegram_bot_token: str = Field(default="")
    allowed_telegram_user_id: int = Field(default=0)

    # Content & Persona
    daily_auto_generate_enabled: bool = Field(
        default=True,
        description="When False, pauses the automatic daily draft generation cron job.",
    )
    daily_generate_time: str = Field(default="09:30")
    daily_evergreen_count: int = Field(
        default=1, ge=0, le=5, description="Number of evergreen curriculum drafts generated daily."
    )
    daily_news_min_count: int = Field(
        default=1, ge=0, le=5, description="Minimum number of security news drafts generated daily."
    )
    daily_news_max_count: int = Field(
        default=3, ge=0, le=5, description="Maximum number of security news drafts generated daily."
    )
    ai_tuning_log_path: Path = Field(
        default=PROJECT_ROOT / "data" / "ai_tuning_log.jsonl",
        description="JSONL ledger capturing every scheduled & manual draft for quality review.",
    )
    publish_delay_min_minutes: int = Field(default=10, ge=0)
    publish_delay_max_minutes: int = Field(default=60, ge=1)
    sleep_start_hour: int = Field(default=1, ge=0, le=23)
    sleep_end_hour: int = Field(default=8, ge=0, le=23)

    # Rate limits
    max_posts_per_hour: int = Field(default=2, ge=1)
    max_posts_per_day: int = Field(default=4, ge=1)
    max_news_posts_per_day: int = Field(default=5, ge=1)
    max_replies_per_hour: int = Field(default=4, ge=1)
    max_replies_per_day: int = Field(default=15, ge=1)

    # Threads Official API
    threads_api_base_url: str = Field(default="https://graph.threads.net/v1.0")
    threads_app_id: str = Field(default="")
    threads_app_secret: str = Field(default="")
    threads_user_id: str = Field(default="")
    threads_access_token: str = Field(default="")
    token_encryption_key: str = Field(default="")
    token_refresh_threshold_days: int = Field(default=10, ge=1, le=45)

    # Local Web Dashboard (localhost-only status table)
    dashboard_enabled: bool = Field(default=True)
    dashboard_host: str = Field(default="127.0.0.1")
    dashboard_port: int = Field(default=8787, ge=1024, le=65535)
    news_expire_hours: int = Field(default=48, ge=1, le=720)

    # Paths
    profiles_dir: Path = Field(default=PROJECT_ROOT / "profiles")
    prompts_dir: Path | None = Field(default=None)
    seed_curriculum_path: Path | None = Field(default=None)

    @field_validator("daily_generate_time")
    @classmethod
    def _validate_hhmm(cls, value: str) -> str:
        parts = value.split(":")
        if len(parts) != 2:
            raise ValueError("daily_generate_time must be in HH:MM format")
        hour, minute = int(parts[0]), int(parts[1])
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError("daily_generate_time hour/minute out of range")
        return f"{hour:02d}:{minute:02d}"

    @property
    def tzinfo(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def daily_generate_hour_minute(self) -> tuple[int, int]:
        h, m = self.daily_generate_time.split(":")
        return int(h), int(m)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached settings instance."""
    return Settings()
