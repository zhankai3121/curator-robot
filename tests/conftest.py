"""Shared pytest fixtures for in-memory SQLite, settings, and seeded curriculum."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from curator_robot.config import PROJECT_ROOT, Settings
from curator_robot.db.seed import seed_curriculum
from curator_robot.db.session import create_db_engine, create_session_factory, init_db
from curator_robot.profile import load_profile


@pytest.fixture
def test_settings(tmp_path: Path) -> Settings:
    profile = load_profile(PROJECT_ROOT / "profiles", "security_learner")
    return Settings(
        bot_profile="security_learner",
        dry_run=True,
        timezone="Asia/Taipei",
        database_url="sqlite:///:memory:",
        scheduler_jobstore_url=f"sqlite:///{tmp_path / 'jobs.db'}",
        llm_provider="gemini",
        llm_model="gemini-3.5-flash-lite",
        enable_fact_check_verifier=False,
        gemini_api_key="test-key",
        telegram_bot_token="123456:TESTTOKEN",
        allowed_telegram_user_id=987654321,
        profiles_dir=PROJECT_ROOT / "profiles",
        prompts_dir=profile.prompts_dir,
        seed_curriculum_path=profile.curriculum_path,
        ai_tuning_log_path=tmp_path / "ai_tuning_log.jsonl",
    )


@pytest.fixture
def session_factory(test_settings: Settings) -> sessionmaker[Session]:
    engine = create_db_engine("sqlite:///:memory:")
    init_db(engine)
    factory = create_session_factory(engine)
    with factory() as session:
        seed_curriculum(session, test_settings.seed_curriculum_path)
    return factory


@pytest.fixture
def db_session(session_factory: sessionmaker[Session]) -> Session:
    with session_factory() as session:
        yield session
