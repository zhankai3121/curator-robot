"""Tests for Threads two-stage API, DRY_RUN zero-write guarantee, and full Phase 1 E2E flow."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from curator_robot.content.engine import ContentEngine
from curator_robot.content.prompt_loader import PromptLoader
from curator_robot.content.research import FetchedSource, ResearchFetcher
from curator_robot.db.models import (
    Post,
    PostFormat,
    PostSegment,
    PostStatus,
    SegmentStatus,
    TopicStatus,
)
from curator_robot.llm.base import LLMProvider
from curator_robot.llm.schemas import DraftGenerationOutput, ReferenceLink
from curator_robot.telegram_bot.formatters import format_review_card
from curator_robot.threads.client import ThreadsClient
from curator_robot.threads.rate_limiter import RateLimiter

TAIPEI = ZoneInfo("Asia/Taipei")


class _ExplodingTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"DRY_RUN must NEVER issue real HTTP requests: {request.method} {request.url}")


class _MockDraftLLM(LLMProvider):
    def __init__(self) -> None:
        self.prompts_seen: list[str] = []

    @property
    def provider_name(self) -> str:
        return "mock"

    async def generate_structured(self, *, system_prompt, user_prompt, schema, max_output_tokens=4096):
        self.prompts_seen.append(user_prompt)
        return DraftGenerationOutput(
            cheat_sheet=[
                "HttpOnly 阻止前端 JavaScript 透過 document.cookie 讀取敏感 Cookie。",
                "Secure 強制 Cookie 僅在 HTTPS 加密通道傳送。",
                "SameSite=Lax/Strict 可降低跨站請求自動帶入 Cookie 的 CSRF 風險。",
            ],
            references=[
                ReferenceLink(
                    title="MDN - Using HTTP cookies",
                    url="https://developer.mozilla.org/en-US/docs/Web/HTTP/Guides/Cookies",
                ),
                ReferenceLink(
                    title="Hallucinated Blog",
                    url="https://fake-blog.example.org/made-up-post",
                ),
            ],
            hook_options=[
                "翻以前登入 API 才發現漏了這個",
                "只設 Set-Cookie 其實超裸奔",
                "AI 寫的登入範例又忘記加旗標",
            ],
            segments=[
                "今天回頭翻自己三年前寫的登入 API，真的覺得以前能平安上線根本靠運氣。"
                "當時只管塞了 `Set-Cookie` 就收工，完全沒補 `HttpOnly`、`Secure` 跟 `SameSite=Lax`。"
                "如果站內哪天不幸中 XSS，沒設 `HttpOnly` 整個 session 就被前端腳本直接搬走。"
                "你們線上專案目前登入態是用 Cookie 還是別的方案？實務踩過什麼坑？"
            ],
            memory_summary="搞懂 Cookie 的 HttpOnly、Secure 與 SameSite 三旗標各自防禦的攻擊面。",
            has_open_question=True,
        )


class _StubResearchFetcher(ResearchFetcher):
    async def fetch_sources(self, authoritative_urls: list[dict[str, str]]) -> list[FetchedSource]:
        return [
            FetchedSource(
                title=item["title"],
                url=item["url"],
                excerpt="Official documentation excerpt about HTTP cookies and security attributes.",
                fetched_live=True,
            )
            for item in authoritative_urls
        ]


@pytest.mark.asyncio
async def test_dry_run_makes_zero_outbound_http_calls(db_session, test_settings) -> None:
    exploding_http = httpx.AsyncClient(transport=_ExplodingTransport())
    limiter = RateLimiter(test_settings)
    client = ThreadsClient(
        settings=test_settings,
        rate_limiter=limiter,
        http_client=exploding_http,
        container_poll_delay_seconds=0.0,
        segment_gap_seconds=0.0,
    )

    post = Post(
        idempotency_key="dry-run-zero-http",
        post_format=PostFormat.SINGLE.value,
        status=PostStatus.SCHEDULED.value,
        hook_options_json=["測試開頭一", "測試開頭二", "測試開頭三"],
        selected_hook_index=1,
    )
    db_session.add(post)
    db_session.flush()
    db_session.add(
        PostSegment(
            post_id=post.id,
            seq_order=1,
            body_text="這是測試正文內容。",
            status=SegmentStatus.PENDING.value,
        )
    )
    db_session.commit()

    notified_payloads: list[tuple[int, list[str]]] = []

    async def on_notify(published_post: Post, texts: list[str]) -> None:
        notified_payloads.append((published_post.id, texts))

    daytime_utc = datetime(2026, 5, 10, 15, 0, tzinfo=TAIPEI).astimezone(UTC)
    outcome = await client.publish_post_idempotent(
        db_session, post, now_utc=daytime_utc, on_dry_run_notify=on_notify
    )
    await exploding_http.aclose()

    assert outcome.dry_run is True
    assert outcome.status == PostStatus.PUBLISHED
    assert outcome.root_threads_post_id and outcome.root_threads_post_id.startswith("dryrun_post_")
    assert len(notified_payloads) == 1
    assert notified_payloads[0][1][0].startswith("測試開頭二\n\n")


@pytest.mark.asyncio
async def test_live_mode_two_stage_thread_chain_protocol(db_session, test_settings) -> None:
    """Verify exact Meta Threads two-stage API calls and reply_to_id chaining when DRY_RUN=false."""
    live_settings = test_settings.model_copy(
        update={
            "dry_run": False,
            "threads_user_id": "10001",
            "threads_access_token": "LIVE_TOKEN_MOCK",
        }
    )
    requests_log: list[tuple[str, str, str]] = []
    seq = {"container": 0, "post": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode("utf-8") if request.content else ""
        requests_log.append((request.method, str(request.url), body))
        if request.url.path.endswith("/10001/threads"):
            seq["container"] += 1
            return httpx.Response(200, json={"id": f"cont_{seq['container']}"})
        if request.url.path.endswith("/10001/threads_publish"):
            seq["post"] += 1
            return httpx.Response(200, json={"id": f"th_post_{seq['post']}"})
        if "/cont_" in request.url.path:
            return httpx.Response(200, json={"status": "FINISHED"})
        return httpx.Response(404, json={"error": "unexpected"})

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = ThreadsClient(
        settings=live_settings,
        rate_limiter=RateLimiter(live_settings),
        http_client=mock_http,
        container_poll_delay_seconds=0.0,
        segment_gap_seconds=0.0,
    )

    post = Post(
        idempotency_key="live-thread-chain",
        post_format=PostFormat.THREAD.value,
        status=PostStatus.SCHEDULED.value,
        hook_options_json=["串文開頭", "備選二", "備選三"],
        selected_hook_index=0,
    )
    db_session.add(post)
    db_session.flush()
    for i in range(1, 4):
        db_session.add(PostSegment(post_id=post.id, seq_order=i, body_text=f"段落 {i}"))
    db_session.commit()

    daytime_utc = datetime(2026, 5, 10, 15, 0, tzinfo=TAIPEI).astimezone(UTC)
    outcome = await client.publish_post_idempotent(db_session, post, now_utc=daytime_utc)
    await mock_http.aclose()

    assert outcome.status == PostStatus.PUBLISHED
    assert outcome.published_segment_ids == ["th_post_1", "th_post_2", "th_post_3"]

    # Segment 2 create call must carry reply_to_id=th_post_1; Segment 3 must carry reply_to_id=th_post_2
    create_reqs = [body for method, url, body in requests_log if url.endswith("/10001/threads")]
    assert len(create_reqs) == 3
    assert "reply_to_id=" not in create_reqs[0]
    assert "reply_to_id=th_post_1" in create_reqs[1]
    assert "reply_to_id=th_post_2" in create_reqs[2]


@pytest.mark.asyncio
async def test_phase1_end_to_end_generation_memory_and_dry_run_publish(db_session, test_settings) -> None:
    """Full Phase 1 pipeline: generate Day 1 -> anti-hallucination URL filter -> publish -> Day 2 memory."""
    mock_llm = _MockDraftLLM()
    rate_limiter = RateLimiter(test_settings)
    engine = ContentEngine(
        settings=test_settings,
        llm_provider=mock_llm,
        prompt_loader=PromptLoader(test_settings.prompts_dir),
        research_fetcher=_StubResearchFetcher(),
        rate_limiter=rate_limiter,
    )

    # 1. Generate Day 1 draft
    bundle1 = await engine.generate_evergreen_draft(db_session)
    assert bundle1.topic.day_number == 1
    assert bundle1.post.status == PostStatus.DRAFT.value
    assert len(bundle1.post.cheat_sheet_json) == 3
    assert len(bundle1.post.hook_options_json) == 3
    # Hallucinated URL from mock LLM MUST be stripped; only verified MDN URL survives
    ref_urls = [r["url"] for r in bundle1.post.references_json]
    assert "https://fake-blog.example.org/made-up-post" not in ref_urls
    assert "https://developer.mozilla.org/en-US/docs/Web/HTTP/Guides/Cookies" in ref_urls
    # Technical terms preserved and Markdown backticks stripped
    assert "HttpOnly" in bundle1.post.segments[0].body_text
    assert "`" not in bundle1.post.segments[0].body_text

    # 2. Approve + DRY_RUN publish Day 1
    bundle1.post.selected_hook_index = 0
    bundle1.post.transition_to(PostStatus.APPROVED)
    bundle1.post.transition_to(PostStatus.SCHEDULED)
    db_session.commit()

    threads_client = ThreadsClient(
        settings=test_settings,
        rate_limiter=rate_limiter,
        container_poll_delay_seconds=0.0,
    )
    daytime_utc = datetime(2026, 5, 10, 14, 0, tzinfo=TAIPEI).astimezone(UTC)
    outcome = await threads_client.publish_post_idempotent(
        db_session, bundle1.post, now_utc=daytime_utc
    )
    assert outcome.status == PostStatus.PUBLISHED
    assert bundle1.topic.status == TopicStatus.PUBLISHED.value

    # 3. Generate Day 2: must carry Day 1 memory_summary
    bundle2 = await engine.generate_evergreen_draft(db_session)
    assert bundle2.topic.day_number == 2
    assert "搞懂 Cookie 的 HttpOnly" in mock_llm.prompts_seen[-1]


@pytest.mark.asyncio
async def test_format_review_card_works_after_session_closed(session_factory, test_settings) -> None:
    """Regression: formatting Telegram card after DB session closes must not fail on lazy segments."""
    engine = ContentEngine(
        settings=test_settings,
        llm_provider=_MockDraftLLM(),
        prompt_loader=PromptLoader(test_settings.prompts_dir),
        research_fetcher=_StubResearchFetcher(),
        rate_limiter=RateLimiter(test_settings),
    )
    with session_factory() as session:
        bundle = await engine.generate_evergreen_draft(session)

    # Session is now closed; Post and Topic are detached.
    card_text = format_review_card(bundle.post, bundle.topic, dry_run=True)
    assert "【今日學習小抄】" in card_text
    assert "HttpOnly" in card_text
    assert "`HttpOnly`" not in card_text


def test_compose_final_segment_texts_strips_legacy_backticks() -> None:
    """Even a pre-existing DB draft containing backticks MUST be stripped before publishing."""
    from curator_robot.threads.client import compose_final_segment_texts

    legacy_post = Post(
        idempotency_key="legacy-backtick-test",
        hook_options_json=["以前只塞了 `Set-Cookie` 就收工"],
        selected_hook_index=0,
    )
    legacy_post.segments = [
        PostSegment(
            post_id=1,
            seq_order=1,
            body_text="漏掉 `HttpOnly`、`Secure` 與 **SameSite**，用 `document.cookie` 就被拿走。",
        )
    ]
    texts = compose_final_segment_texts(legacy_post)
    assert len(texts) == 1
    assert "`" not in texts[0]
    assert "**" not in texts[0]
    assert "Set-Cookie" in texts[0]
    assert "HttpOnly" in texts[0]
    assert "document.cookie" in texts[0]


@pytest.mark.asyncio
async def test_short_thread_auto_collapses_into_single_post(db_session, test_settings) -> None:
    """If LLM returns a THREAD whose combined length easily fits in one post (<=440 chars), collapse to SINGLE."""

    class _ShortThreadLLM(LLMProvider):
        @property
        def provider_name(self) -> str:
            return "mock-short-thread"

        async def generate_structured(self, *, system_prompt, user_prompt, schema, max_output_tokens=4096):
            return DraftGenerationOutput(
                cheat_sheet=["重點一", "重點二", "重點三"],
                references=[
                    ReferenceLink(
                        title="MDN",
                        url="https://developer.mozilla.org/en-US/docs/Web/HTTP/Guides/CORS",
                    )
                ],
                hook_options=["短串文測試標題", "備選二", "備選三"],
                segments=[
                    "第一段只有五十個字左右，講個開場故事。",
                    "第二段也只有五十個字，講一個重點。",
                    "第三段結尾五十個字，合起來還不到兩百字。",
                ],
                memory_summary="短串文自動合併測試。",
                has_open_question=False,
            )

    from sqlalchemy import select

    from curator_robot.db.models import CurriculumTopic

    day3 = db_session.scalar(select(CurriculumTopic).where(CurriculumTopic.day_number == 3))
    assert day3 is not None and day3.target_format == PostFormat.THREAD.value

    engine = ContentEngine(
        settings=test_settings,
        llm_provider=_ShortThreadLLM(),
        prompt_loader=PromptLoader(test_settings.prompts_dir),
        research_fetcher=_StubResearchFetcher(),
        rate_limiter=RateLimiter(test_settings),
    )
    bundle = await engine.generate_evergreen_draft(db_session, topic_id=day3.id)
    assert bundle.post.post_format == PostFormat.SINGLE.value
    assert len(bundle.post.segments) == 1
    assert "第一段" in bundle.post.segments[0].body_text
    assert "第三段" in bundle.post.segments[0].body_text
