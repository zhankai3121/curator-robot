"""Tests for Stage-2 technical accuracy and anti-hallucination verification."""

from __future__ import annotations

import pytest

from curator_robot.config import PROJECT_ROOT
from curator_robot.content.engine import ContentEngine
from curator_robot.content.prompt_loader import PromptLoader
from curator_robot.content.research import ResearchFetcher
from curator_robot.llm.base import LLMProvider
from curator_robot.llm.schemas import (
    DraftGenerationOutput,
    ReferenceLink,
    TechnicalFactCheckOutput,
)
from curator_robot.profile import load_profile
from curator_robot.telegram_bot.formatters import format_review_card
from curator_robot.threads.rate_limiter import RateLimiter


class SequencedFakeLLM(LLMProvider):
    """Returns a scripted sequence of DraftGenerationOutput / TechnicalFactCheckOutput responses."""

    def __init__(self, responses: list[object]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, str]] = []

    @property
    def provider_name(self) -> str:
        return "fake-sequenced"

    async def generate_structured(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        schema: type,
        max_output_tokens: int = 2048,
    ):
        self.calls.append((schema.__name__, user_prompt))
        item = self._responses.pop(0)
        assert isinstance(item, schema), f"Expected {schema.__name__}, got {type(item).__name__}"
        return item


def _make_draft(body: str, hook: str = "Cookie 設定漏掉 HttpOnly 的風險") -> DraftGenerationOutput:
    return DraftGenerationOutput(
        cheat_sheet=[
            "HttpOnly 防止 JavaScript 透過 document.cookie 讀取 Session Cookie",
            "Secure 限制 Cookie 僅在 HTTPS 連線下傳送",
            "SameSite=Lax 可防禦多數跨站請求偽造攻擊",
        ],
        references=[
            ReferenceLink(
                title="OWASP Session Management Cheat Sheet",
                url="https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html",
            )
        ],
        hook_options=[hook, "設定 Session Cookie 要補齊三個屬性", "檢查登入回應裡的 Set-Cookie 標頭"],
        segments=[body],
        memory_summary="記錄 Session Cookie 加上 HttpOnly、Secure 與 SameSite 的實務防禦。",
        has_open_question=False,
    )


@pytest.mark.asyncio
async def test_fact_checker_passes_clean_draft_and_displays_badge(db_session, test_settings) -> None:
    settings = test_settings.model_copy(update={"enable_fact_check_verifier": True})
    profile = load_profile(PROJECT_ROOT / "profiles", "security_learner")
    llm = SequencedFakeLLM(
        [
            _make_draft("登入回應裡的 Set-Cookie 加上 HttpOnly 與 Secure 可以大幅降低 Session 遭竊風險。"),
            TechnicalFactCheckOutput(passed=True),
        ]
    )
    engine = ContentEngine(
        settings=settings,
        llm_provider=llm,
        prompt_loader=PromptLoader(profile.prompts_dir),
        research_fetcher=ResearchFetcher(trusted_domains=[]),
        rate_limiter=RateLimiter(settings),
        profile=profile,
    )

    bundle = await engine.generate_evergreen_draft(db_session, topic_id=1)

    assert bundle.fact_check_summary is not None
    assert "✅" in bundle.fact_check_summary
    assert [name for name, _ in llm.calls] == ["DraftGenerationOutput", "TechnicalFactCheckOutput"]

    card = format_review_card(
        bundle.post,
        bundle.topic,
        dry_run=True,
        style_warnings=bundle.style_warnings,
        fact_check_summary=bundle.fact_check_summary,
    )
    assert "【技術正確性與防幻覺查核】" in card
    assert "✅" in card


@pytest.mark.asyncio
async def test_fact_checker_catches_hallucination_and_auto_remediates(db_session, test_settings) -> None:
    settings = test_settings.model_copy(update={"enable_fact_check_verifier": True})
    profile = load_profile(PROJECT_ROOT / "profiles", "security_learner")
    bad_draft = _make_draft("收第三方金流 Webhook 沒做去重會導致重複扣款。")
    fixed_draft = _make_draft(
        "收第三方金流 Webhook 沒做冪等保護，會導致重複出貨或重複入帳，且 timestamp 必須一起算進 HMAC 簽章。"
    )
    llm = SequencedFakeLLM(
        [
            bad_draft,
            TechnicalFactCheckOutput(
                passed=False,
                factual_errors=["收金流 Webhook 不會執行扣款，重複送會導致重複出貨或重複入帳。"],
                unsupported_claims=[],
                correction_instructions="把「重複扣款」改成「重複出貨或重複入帳」，並補上 timestamp 必須進 HMAC 簽章。",
            ),
            fixed_draft,
            TechnicalFactCheckOutput(passed=True),
        ]
    )
    engine = ContentEngine(
        settings=settings,
        llm_provider=llm,
        prompt_loader=PromptLoader(profile.prompts_dir),
        research_fetcher=ResearchFetcher(trusted_domains=[]),
        rate_limiter=RateLimiter(settings),
        profile=profile,
    )

    bundle = await engine.generate_evergreen_draft(db_session, topic_id=1)

    assert "重複出貨" in bundle.post.segments[0].body_text
    assert "重複扣款" not in bundle.post.segments[0].body_text
    assert bundle.fact_check_summary is not None
    assert "🛠️" in bundle.fact_check_summary
    assert "複檢通過" in bundle.fact_check_summary
    assert [name for name, _ in llm.calls] == [
        "DraftGenerationOutput",
        "TechnicalFactCheckOutput",
        "DraftGenerationOutput",
        "TechnicalFactCheckOutput",
    ]


@pytest.mark.asyncio
async def test_fact_checker_surfaces_unresolved_warnings_on_review_card(db_session, test_settings) -> None:
    settings = test_settings.model_copy(update={"enable_fact_check_verifier": True})
    profile = load_profile(PROJECT_ROOT / "profiles", "security_learner")
    llm = SequencedFakeLLM(
        [
            _make_draft("初稿包含未確認版本號 9.9.9。"),
            TechnicalFactCheckOutput(
                passed=False,
                factual_errors=[],
                unsupported_claims=["捏造未確認版本號 9.9.9"],
                correction_instructions="移除未確認的版本號 9.9.9。",
            ),
            _make_draft("修正稿仍留有未查證版本號 9.9.8。"),
            TechnicalFactCheckOutput(
                passed=False,
                factual_errors=[],
                unsupported_claims=["仍包含未查證版本號 9.9.8"],
                correction_instructions="請直接刪除版本號。",
            ),
        ]
    )
    engine = ContentEngine(
        settings=settings,
        llm_provider=llm,
        prompt_loader=PromptLoader(profile.prompts_dir),
        research_fetcher=ResearchFetcher(trusted_domains=[]),
        rate_limiter=RateLimiter(settings),
        profile=profile,
    )

    bundle = await engine.generate_evergreen_draft(db_session, topic_id=1)

    assert bundle.fact_check_summary is not None
    assert "🚨" in bundle.fact_check_summary
    assert any("9.9.8" in w for w in bundle.style_warnings)


@pytest.mark.asyncio
async def test_fact_checker_gracefully_preserves_draft_on_503(db_session, test_settings) -> None:
    """A transient 503 during Stage-2 fact-check MUST NOT discard the already-generated Stage-1 draft."""

    class _DraftThen503LLM(LLMProvider):
        def __init__(self) -> None:
            self.calls = 0

        @property
        def provider_name(self) -> str:
            return "fake-503"

        async def generate_structured(self, *, system_prompt, user_prompt, schema, max_output_tokens=2048):
            self.calls += 1
            if self.calls == 1:
                return _make_draft("登入回應裡的 Set-Cookie 加上 HttpOnly 與 Secure。")
            raise RuntimeError("503 UNAVAILABLE. This model is currently experiencing high demand.")

    settings = test_settings.model_copy(update={"enable_fact_check_verifier": True})
    profile = load_profile(PROJECT_ROOT / "profiles", "security_learner")
    engine = ContentEngine(
        settings=settings,
        llm_provider=_DraftThen503LLM(),
        prompt_loader=PromptLoader(profile.prompts_dir),
        research_fetcher=ResearchFetcher(trusted_domains=[]),
        rate_limiter=RateLimiter(settings),
        profile=profile,
    )

    bundle = await engine.generate_evergreen_draft(db_session, topic_id=1)

    assert bundle.post.id is not None
    assert "HttpOnly" in bundle.post.segments[0].body_text
    assert bundle.fact_check_summary is not None
    assert "503" in bundle.fact_check_summary
    assert any("503" in w for w in bundle.style_warnings)

