"""Pluggable BotProfile system allowing the curator bot to switch domains, personas, and rules via config."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, Field

from curator_robot.content.compliance import BANNED_STYLE_PHRASES


class BotProfileConfig(BaseModel):
    """Schema for profiles/<profile_id>/profile.json."""

    profile_id: str = Field(min_length=1, max_length=64)
    display_name: str = Field(min_length=1, max_length=120)
    domain_description: str = Field(default="")
    badge_emoji: str = Field(default="🤖", max_length=8)
    card_title: str = Field(default="貼文草稿審核", max_length=80)
    cheat_sheet_title: str = Field(default="今日重點小抄", max_length=40)

    # Empty list means allow any valid https:// URL explicitly curated in curriculum.json.
    # Non-empty list enforces strict domain allowlisting for authoritative research fetching.
    trusted_domains: list[str] = Field(default_factory=list)

    # Toggle cybersecurity-specific exploit payload blocking (keep credential/IP checks always on).
    enable_security_exploit_guard: bool = Field(default=False)

    # Customizable AI cliché / forbidden phrases surfaced as reviewer warnings.
    banned_style_phrases: list[str] = Field(default_factory=lambda: list(BANNED_STYLE_PHRASES))

    # Optional RSS feeds for the 20% breaking news / commentary track.
    rss_feeds: list[dict[str, str]] = Field(default_factory=list)
    news_keywords: list[str] = Field(default_factory=list)
    news_ratio: float = Field(default=0.2, ge=0.0, le=1.0)


class BotProfile(BaseModel):
    """Resolved runtime profile including paths to its prompts/ directory and curriculum.json."""

    config: BotProfileConfig
    profile_dir: Path
    prompts_dir: Path
    curriculum_path: Path

    @property
    def profile_id(self) -> str:
        return self.config.profile_id

    @property
    def display_name(self) -> str:
        return self.config.display_name

    @property
    def badge_emoji(self) -> str:
        return self.config.badge_emoji

    @property
    def card_title(self) -> str:
        return self.config.card_title

    @property
    def cheat_sheet_title(self) -> str:
        return self.config.cheat_sheet_title


def load_profile(profiles_dir: Path, profile_id: str) -> BotProfile:
    """Load and validate a BotProfile from profiles/<profile_id>/."""
    profile_dir = profiles_dir / profile_id
    config_path = profile_dir / "profile.json"
    prompts_dir = profile_dir / "prompts"
    curriculum_path = profile_dir / "curriculum.json"

    if not config_path.is_file():
        available = list_available_profiles(profiles_dir)
        raise FileNotFoundError(
            f"Profile '{profile_id}' not found at {config_path}. "
            f"Available profiles: {', '.join(available) or '(none)'}"
        )
    if not prompts_dir.is_dir():
        raise FileNotFoundError(f"Profile prompts directory missing: {prompts_dir}")
    if not curriculum_path.is_file():
        raise FileNotFoundError(f"Profile curriculum file missing: {curriculum_path}")

    raw_data = json.loads(config_path.read_text(encoding="utf-8"))
    raw_data.setdefault("profile_id", profile_id)
    cfg = BotProfileConfig.model_validate(raw_data)

    return BotProfile(
        config=cfg,
        profile_dir=profile_dir,
        prompts_dir=prompts_dir,
        curriculum_path=curriculum_path,
    )


def list_available_profiles(profiles_dir: Path) -> list[str]:
    """Return sorted profile IDs present under profiles_dir (excluding _template)."""
    if not profiles_dir.is_dir():
        return []
    return sorted(
        entry.name
        for entry in profiles_dir.iterdir()
        if entry.is_dir() and not entry.name.startswith("_") and (entry / "profile.json").is_file()
    )
