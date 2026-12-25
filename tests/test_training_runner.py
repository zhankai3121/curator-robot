"""Tests for training_runner commit/discard and daily_auto_generate_enabled pause switch."""

from __future__ import annotations

from datetime import UTC, datetime

from curator_robot.db.models import (
    Post,
    PostFormat,
    PostSegment,
    PostStatus,
    PostTrack,
    SegmentStatus,
)
from curator_robot.scheduler.manager import SchedulerManager
from curator_robot.threads.client import ThreadsClient
from curator_robot.threads.rate_limiter import RateLimiter
from curator_robot.threads.token_manager import TokenManager
from curator_robot.training_runner import cmd_publish_commit, cmd_publish_discard


def test_scheduler_skips_daily_generation_when_paused(test_settings, session_factory) -> None:
    paused_settings = test_settings.model_copy(update={"daily_auto_generate_enabled": False})
    rate_limiter = RateLimiter(paused_settings)
    threads_client = ThreadsClient(settings=paused_settings, rate_limiter=rate_limiter)
    token_manager = TokenManager(settings=paused_settings)

    async def _noop() -> None:
        return None

    manager = SchedulerManager(
        settings=paused_settings,
        session_factory=session_factory,
        threads_client=threads_client,
        token_manager=token_manager,
        on_daily_generate=_noop,
        use_persistent_jobstore=False,
    )
    # Inspect jobs without needing a running event loop via start check
    assert paused_settings.daily_auto_generate_enabled is False
    assert manager._scheduler.get_job("daily_content_generation") is None


def test_training_runner_commit_and_discard(tmp_path, test_settings) -> None:
    db_path = tmp_path / "runner_test.db"
    settings = test_settings.model_copy(update={"database_url": f"sqlite:///{db_path.as_posix()}"})

    from curator_robot.db.session import create_db_engine, create_session_factory, init_db

    engine = create_db_engine(settings.database_url)
    init_db(engine)
    sf = create_session_factory(engine)

    with sf() as session:
        p1 = Post(
            idempotency_key="test-commit-1",
            track=PostTrack.EVERGREEN.value,
            post_format=PostFormat.SINGLE.value,
            status=PostStatus.DRAFT.value,
            cheat_sheet_json=["a", "b", "c"],
            references_json=[],
            hook_options_json=["開頭一", "開頭二", "開頭三"],
        )
        p1.segments.append(
            PostSegment(seq_order=1, body_text="正文內容", status=SegmentStatus.PENDING.value)
        )
        p2 = Post(
            idempotency_key="test-discard-2",
            track=PostTrack.NEWS.value,
            post_format=PostFormat.SINGLE.value,
            status=PostStatus.DRAFT.value,
            cheat_sheet_json=["a", "b", "c"],
            references_json=[],
            hook_options_json=["新聞一", "新聞二", "新聞三"],
        )
        p2.segments.append(
            PostSegment(seq_order=1, body_text="新聞內容", status=SegmentStatus.PENDING.value)
        )
        session.add_all([p1, p2])
        session.commit()
        p1_id, p2_id = p1.id, p2.id

    rc1 = cmd_publish_commit(
        settings,
        post_id=p1_id,
        hook_index=1,
        override_file=None,
        delay_minutes=20,
    )
    assert rc1 == 0

    rc2 = cmd_publish_discard(settings, post_id=p2_id)
    assert rc2 == 0

    with sf() as session:
        committed = session.get(Post, p1_id)
        discarded = session.get(Post, p2_id)
        assert committed is not None
        assert committed.status == PostStatus.SCHEDULED.value
        assert committed.selected_hook_index == 1
        assert committed.scheduled_for is not None
        assert committed.scheduled_for.replace(tzinfo=UTC) > datetime.now(UTC)

        assert discarded is not None
        assert discarded.status == PostStatus.SKIPPED.value


def test_ai_tuning_log_captures_every_generated_draft(tmp_path, db_session, test_settings) -> None:
    """Every draft (scheduled or manual) is appended to ai_tuning_log.jsonl for zero-waste tuning."""
    import asyncio
    import json

    from curator_robot.config import PROJECT_ROOT
    from curator_robot.content.engine import ContentEngine
    from curator_robot.content.prompt_loader import PromptLoader
    from curator_robot.content.research import ResearchFetcher
    from curator_robot.llm.base import LLMProvider
    from curator_robot.llm.schemas import DraftGenerationOutput, ReferenceLink
    from curator_robot.profile import load_profile

    class _StubLLM(LLMProvider):
        @property
        def provider_name(self) -> str:
            return "stub"

        async def generate_structured(self, *, system_prompt, user_prompt, schema, max_output_tokens=2048):
            return DraftGenerationOutput(
                cheat_sheet=["重點一", "重點二", "重點三"],
                references=[ReferenceLink(title="OWASP", url="https://owasp.org/")],
                hook_options=["測試標題一", "測試標題二", "測試標題三"],
                segments=["這是一篇用來驗證自動記錄降 AI 訓練語料的測試草稿。"],
                memory_summary="測試記憶摘要",
                has_open_question=False,
            )

    profile = load_profile(PROJECT_ROOT / "profiles", "security_learner")
    log_file = tmp_path / "ai_tuning_log.jsonl"
    settings = test_settings.model_copy(update={"ai_tuning_log_path": log_file})
    engine = ContentEngine(
        settings=settings,
        llm_provider=_StubLLM(),
        prompt_loader=PromptLoader(profile.prompts_dir),
        research_fetcher=ResearchFetcher(trusted_domains=[]),
        rate_limiter=RateLimiter(settings),
        profile=profile,
    )

    bundle = asyncio.run(engine.generate_evergreen_draft(db_session, topic_id=1))
    assert log_file.exists()
    lines = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0]["post_id"] == bundle.post.id
    assert lines[0]["track"] == "EVERGREEN"
    assert lines[0]["hook_options"] == ["測試標題一", "測試標題二", "測試標題三"]
    assert "writing_style" in lines[0]


def test_daily_generation_runs_1_evergreen_and_1_to_3_news(test_settings, session_factory) -> None:
    """run_daily_generation produces configured evergreen count + randomized 1..3 news count."""
    import asyncio
    from unittest.mock import AsyncMock

    from curator_robot.content.engine import GeneratedDraftBundle
    from curator_robot.telegram_bot.handlers import TelegramReviewBot

    settings = test_settings.model_copy(
        update={"daily_evergreen_count": 1, "daily_news_min_count": 1, "daily_news_max_count": 3}
    )
    fake_engine = AsyncMock()
    dummy_post = Post(
        id=99,
        idempotency_key="dummy",
        track=PostTrack.EVERGREEN.value,
        post_format=PostFormat.SINGLE.value,
        status=PostStatus.DRAFT.value,
        cheat_sheet_json=["a", "b", "c"],
        references_json=[],
        hook_options_json=["h1", "h2", "h3"],
    )
    fake_engine.generate_evergreen_draft.return_value = GeneratedDraftBundle(post=dummy_post)
    fake_engine.generate_news_draft.return_value = GeneratedDraftBundle(post=dummy_post)

    bot = TelegramReviewBot(
        settings=settings,
        session_factory=session_factory,
        content_engine=fake_engine,
        rate_limiter=RateLimiter(settings),
    )
    pushed: list[GeneratedDraftBundle] = []

    async def _fake_push(bundle: GeneratedDraftBundle, chat_id: int | None = None) -> None:
        pushed.append(bundle)

    bot.push_review_card = _fake_push  # type: ignore[method-assign]
    bot.send_alert = AsyncMock()  # type: ignore[method-assign]

    asyncio.run(bot.run_daily_generation())

    assert fake_engine.generate_evergreen_draft.await_count == 1
    assert 1 <= fake_engine.generate_news_draft.await_count <= 3
    assert len(pushed) == 1 + fake_engine.generate_news_draft.await_count


def test_scheduled_post_never_shows_add_to_schedule_button_again(test_settings, session_factory) -> None:
    """Already-scheduled posts inform the user and never show the '列入隨機排程' button again."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from curator_robot.telegram_bot.handlers import TelegramReviewBot

    with session_factory() as session:
        post = Post(
            idempotency_key="sched-guard-1",
            track=PostTrack.EVERGREEN.value,
            post_format=PostFormat.SINGLE.value,
            status=PostStatus.DRAFT.value,
            cheat_sheet_json=["a", "b", "c"],
            references_json=[],
            hook_options_json=["開頭 1", "開頭 2", "開頭 3"],
            selected_hook_index=0,
        )
        post.segments.append(
            PostSegment(seq_order=1, body_text="正文", status=SegmentStatus.PENDING.value)
        )
        session.add(post)
        session.commit()
        post_id = post.id

    bot = TelegramReviewBot(
        settings=test_settings,
        session_factory=session_factory,
        content_engine=AsyncMock(),
        rate_limiter=RateLimiter(test_settings),
    )

    replies: list[tuple[str, object]] = []
    edited_markups: list[object] = []

    async def _reply(text: str, reply_markup: object = None, **_kw) -> None:
        replies.append((text, reply_markup))

    async def _edit_markup(reply_markup: object = None) -> None:
        edited_markups.append(reply_markup)

    fake_query = SimpleNamespace(
        message=SimpleNamespace(reply_text=_reply),
        edit_message_reply_markup=_edit_markup,
    )

    # 1. Schedule the post -> original message markup should be replaced (no 'sched:' button)
    asyncio.run(bot._handle_schedule_approval(fake_query, post_id=post_id))
    assert len(edited_markups) == 1
    first_kb_callbacks = [
        btn.callback_data for row in edited_markups[0].inline_keyboard for btn in row
    ]
    assert not any(cb.startswith("sched:") for cb in first_kb_callbacks)

    # 2. Clicking '列入隨機排程' again -> tells user it's already scheduled, no 'sched:' button
    asyncio.run(bot._handle_schedule_approval(fake_query, post_id=post_id))
    assert "已經進入排程" in replies[-1][0]
    second_kb_callbacks = [
        btn.callback_data for row in replies[-1][1].inline_keyboard for btn in row
    ]
    assert not any(cb.startswith("sched:") for cb in second_kb_callbacks)

    # 3. Picking another hook on an already-scheduled post -> tells user it's already scheduled, no 'sched:' button
    asyncio.run(bot._handle_hook_selected(fake_query, post_id=post_id, hook_idx=1))
    assert "已經進入排程" in replies[-1][0]
    third_kb_callbacks = [
        btn.callback_data for row in replies[-1][1].inline_keyboard for btn in row
    ]
    assert not any(cb.startswith("sched:") for cb in third_kb_callbacks)


