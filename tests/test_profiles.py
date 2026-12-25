"""Unit tests for modular BotProfile loading, template validity, and multi-domain switching."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from curator_robot.config import PROJECT_ROOT
from curator_robot.content.compliance import check_compliance
from curator_robot.content.research import ResearchFetcher
from curator_robot.db.models import CurriculumTopic, Post, PostSegment
from curator_robot.profile import list_available_profiles, load_profile
from curator_robot.telegram_bot.formatters import format_review_card


def test_builtin_security_learner_and_template_profiles_load_cleanly() -> None:
    profiles_dir = PROJECT_ROOT / "profiles"
    assert "security_learner" in list_available_profiles(profiles_dir)
    assert "_template" not in list_available_profiles(profiles_dir)

    sec = load_profile(profiles_dir, "security_learner")
    assert sec.profile_id == "security_learner"
    assert sec.config.enable_security_exploit_guard is True
    assert "owasp.org" in sec.config.trusted_domains
    assert (sec.prompts_dir / "system_persona.md").is_file()
    assert sec.curriculum_path.is_file()

    # Ensure the starter _template itself is always valid and loadable
    tpl = load_profile(profiles_dir, "_template")
    assert tpl.config.enable_security_exploit_guard is False
    assert (tpl.prompts_dir / "system_persona.md").is_file()
    assert tpl.curriculum_path.is_file()


def test_missing_profile_raises_helpful_error() -> None:
    with pytest.raises(FileNotFoundError, match="security_learner"):
        load_profile(PROJECT_ROOT / "profiles", "does_not_exist")


def test_custom_non_security_domain_profile_switches_behavior(tmp_path: Path) -> None:
    """Verify a custom coffee domain profile changes domains, card labels, and compliance rules."""
    profile_dir = tmp_path / "coffee_notes"
    (profile_dir / "prompts").mkdir(parents=True)
    (profile_dir / "profile.json").write_text(
        json.dumps(
            {
                "profile_id": "coffee_notes",
                "display_name": "手沖咖啡實驗室 AI 小編",
                "badge_emoji": "☕",
                "card_title": "咖啡筆記草稿審核",
                "cheat_sheet_title": "今日沖煮重點",
                "trusted_domains": [],
                "enable_security_exploit_guard": False,
                "banned_style_phrases": ["網紅必喝"],
                "homophone_dict": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (profile_dir / "prompts" / "system_persona.md").write_text("Coffee persona", encoding="utf-8")
    (profile_dir / "curriculum.json").write_text("[]", encoding="utf-8")

    coffee = load_profile(tmp_path, "coffee_notes")

    # Empty trusted_domains trusts any curated https:// URL
    fetcher = ResearchFetcher(trusted_domains=coffee.config.trusted_domains)
    assert fetcher.is_trusted_url("https://sca.coffee/research/coffee-standards") is True
    assert fetcher.is_trusted_url("ftp://invalid.example.com") is False

    # Non-security profile still blocks leaked credentials while using custom style warnings
    report = check_compliance(
        ["這支豆子不是網紅必喝，單純酸甜平衡。"],
        enable_exploit_guard=coffee.config.enable_security_exploit_guard,
        banned_style_phrases=coffee.config.banned_style_phrases,
    )
    assert report.passed_hard_checks is True
    assert any("網紅必喝" in w for w in report.style_warnings)

    fake_token = "AQ." + "AbCdEfGhIjKlMnOpQrStUvWxYz123456"
    leak = check_compliance(
        [f"我的測試金鑰是 {fake_token}"],
        enable_exploit_guard=coffee.config.enable_security_exploit_guard,
    )
    assert leak.passed_hard_checks is False

    # Telegram review card reflects custom badge, title, and cheat sheet heading
    post = Post(
        id=99,
        idempotency_key="coffee-1",
        cheat_sheet_json=["水溫 89 度萃取較柔和", "研磨度偏中細", "悶蒸 30 秒"],
        references_json=[{"title": "SCA", "url": "https://sca.coffee"}],
        hook_options_json=["水溫差 3 度差這麼多", "淺焙別再 93 度硬沖", "今天手沖實測踩雷"],
    )
    post.segments = [PostSegment(post_id=99, seq_order=1, body_text="實測結果超有感。")]
    topic = CurriculumTopic(day_number=1, phase="basics", title="淺焙水溫實測", angle_hint="實測")

    card = format_review_card(
        post,
        topic,
        dry_run=True,
        badge_emoji=coffee.badge_emoji,
        card_title=coffee.card_title,
        cheat_sheet_title=coffee.cheat_sheet_title,
    )
    assert "☕ 咖啡筆記草稿審核 #99" in card
    assert "【今日沖煮重點】" in card
