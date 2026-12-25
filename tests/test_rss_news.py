"""Unit tests for RSS 2.0/Atom parsing, deduplication, relevance scoring, and news commentary drafts."""

from __future__ import annotations

import random

import httpx
import pytest
from sqlalchemy import func, select

from curator_robot.config import PROJECT_ROOT
from curator_robot.content.engine import ContentEngine
from curator_robot.content.prompt_loader import PromptLoader
from curator_robot.content.research import ResearchFetcher
from curator_robot.content.rss_fetcher import (
    RSSFetcher,
    parse_cisa_kev_json,
    parse_feed_xml,
    score_relevance,
)
from curator_robot.db.models import NewsItem, PostTrack
from curator_robot.llm.base import LLMProvider
from curator_robot.llm.schemas import DraftGenerationOutput, ReferenceLink
from curator_robot.profile import load_profile
from curator_robot.telegram_bot.formatters import format_review_card
from curator_robot.threads.client import compose_final_segment_texts
from curator_robot.threads.rate_limiter import RateLimiter

SAMPLE_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Security Feed</title>
    <item>
      <title>重大高危 SQL Injection 漏洞 CVE-2026-9999 影響熱門 API 框架</title>
      <link>https://news.example.org/cve-2026-9999</link>
      <guid>guid-cve-9999</guid>
      <description>&lt;p&gt;官方已釋出修補版本，建議開發者立即更新並檢查 parameterized query。&lt;/p&gt;</description>
      <pubDate>Wed, 09 Dec 2026 08:00:00 +0000</pubDate>
    </item>
    <item>
      <title>今天台北天氣晴朗適合出遊</title>
      <link>https://news.example.org/weather</link>
      <guid>guid-weather</guid>
      <description>無關技術新聞。</description>
      <pubDate>Wed, 09 Dec 2026 07:00:00 +0000</pubDate>
    </item>
  </channel>
</rss>
"""

SAMPLE_ATOM = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Advisory Atom</title>
  <entry>
    <title>OAuth JWT authentication bypass patch released</title>
    <link rel="alternate" href="https://advisory.example.org/oauth-patch" />
    <id>atom-oauth-1</id>
    <updated>2026-12-09T09:00:00Z</updated>
    <summary>Critical authentication flaw fixed in latest SDK release.</summary>
  </entry>
</feed>
"""


class _MockNewsLLM(LLMProvider):
    @property
    def provider_name(self) -> str:
        return "mock-news"

    async def generate_structured(self, *, system_prompt, user_prompt, schema, max_output_tokens=4096):
        return DraftGenerationOutput(
            cheat_sheet=[
                "熱門 API 框架揭露高危 SQLi 漏洞（CVE-2026-9999）。",
                "成因是部分動態查詢路徑未做完整參數化。",
                "開發者應立即升級修補版本並盤點專案內所有 raw query。",
            ],
            references=[
                ReferenceLink(
                    title="Security Feed",
                    url="https://news.example.org/cve-2026-9999",
                )
            ],
            hook_options=[
                "剛滑到新 CVE：熱門 API 框架爆高危洞",
                "今天這則 SQLi 公告，寫後端的快去檢查版本",
                "又一個套件漏洞，來看看開發者怎麼自保",
            ],
            segments=[
                "剛剛在看最新資安公告，看到熱門 API 框架爆出高危 SQLi 漏洞 CVE-2026-9999。\n\n"
                "看了一下原因，又是動態組查詢的地方沒做好 parameterized query。官方已經出 patch，有用到的專案建議今天就把相依套件升上去，順便掃一下 repo 裡有沒有自己手拼的 SQL。\n\n"
                "大家平常公司專案都是靠 Dependabot 通知，還是會固定看資安公告？"
            ],
            memory_summary="評論最新 API 框架高危 SQLi 漏洞 CVE-2026-9999 與開發者版本盤點防禦。",
            has_open_question=True,
        )


def test_parse_rss_and_atom_and_relevance_scoring() -> None:
    rss_entries = parse_feed_xml(SAMPLE_RSS, source_name="TestRSS")
    assert len(rss_entries) == 2
    assert rss_entries[0].guid == "guid-cve-9999"
    assert "parameterized query" in rss_entries[0].summary

    atom_entries = parse_feed_xml(SAMPLE_ATOM, source_name="TestAtom")
    assert len(atom_entries) == 1
    assert atom_entries[0].url == "https://advisory.example.org/oauth-patch"

    keywords = ["資安", "漏洞", "CVE", "SQL", "API", "OAuth", "JWT"]
    assert score_relevance(rss_entries[0].title, rss_entries[0].summary, keywords) >= 75
    assert score_relevance(rss_entries[1].title, rss_entries[1].summary, keywords) == 0


def test_parse_cisa_kev_json_links_to_official_cve_org() -> None:
    sample_kev = """{
      "vulnerabilities": [
        {
          "cveID": "CVE-2026-10001",
          "vendorProject": "ExampleVendor",
          "product": "WebGateway",
          "vulnerabilityName": "Authentication Bypass Vulnerability",
          "dateAdded": "2026-12-08",
          "shortDescription": "ExampleVendor WebGateway contains an authentication bypass vulnerability.",
          "requiredAction": "Apply vendor mitigations immediately."
        },
        {
          "cveID": "CVE-2026-10002",
          "vendorProject": "Acme",
          "product": "DBProxy",
          "vulnerabilityName": "SQL Injection Flaw",
          "dateAdded": "2026-12-09",
          "shortDescription": "Remote SQL injection in query parser.",
          "requiredAction": "Upgrade to latest version."
        }
      ]
    }"""
    entries = parse_cisa_kev_json(sample_kev, source_name="CVE.org / CISA KEV")
    assert len(entries) == 2
    # Sorted newest dateAdded first
    assert entries[0].guid == "cve:CVE-2026-10002"
    assert entries[0].url == "https://www.cve.org/CVERecord?id=CVE-2026-10002"
    assert "SQL Injection" in entries[0].title


def test_select_top_news_priority_critical_then_newest_then_unshared_cve(db_session) -> None:
    """Verify priority: Critical (非常嚴重) > Newest > Unshared (skips already-covered CVE)."""
    from datetime import UTC, datetime, timedelta

    now = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)

    # Already shared CVE-2026-5555 previously
    db_session.add(
        NewsItem(
            source_name="CVE.org / CISA KEV",
            guid="cve:CVE-2026-5555",
            title="CVE-2026-5555 Critical RCE",
            url="https://www.cve.org/CVERecord?id=CVE-2026-5555",
            published_at=now - timedelta(days=2),
            relevance_score=100,
            status="USED",
        )
    )
    # Candidate A: Duplicate media coverage of already-shared CVE-2026-5555 (must be skipped!)
    db_session.add(
        NewsItem(
            source_name="The Hacker News",
            guid="thn-dup-5555",
            title="Critical Zero-Day CVE-2026-5555 Exploited in the Wild",
            url="https://thehackernews.com/dup-5555",
            published_at=now,
            relevance_score=100,
            status="NEW",
        )
    )
    # Candidate B: Brand-new general security news (newest, but NOT Critical)
    db_session.add(
        NewsItem(
            source_name="iThome",
            guid="ithome-normal",
            title="API 密碼認證最佳實務整理",
            url="https://ithome.com.tw/normal",
            published_at=now,
            relevance_score=60,
            status="NEW",
        )
    )
    # Candidate C: Older Critical (3 days ago)
    db_session.add(
        NewsItem(
            source_name="SecurityWeek",
            guid="sw-crit-old",
            title="Critical RCE CVE-2026-7777 actively exploited",
            url="https://securityweek.com/7777",
            published_at=now - timedelta(days=3),
            relevance_score=95,
            status="NEW",
        )
    )
    # Candidate D: Newer Critical (1 day ago) -> MUST WIN!
    db_session.add(
        NewsItem(
            source_name="CVE.org / CISA KEV",
            guid="cve:CVE-2026-8888",
            title="CVE-2026-8888 Critical Zero-Day Authentication Bypass",
            url="https://www.cve.org/CVERecord?id=CVE-2026-8888",
            published_at=now - timedelta(days=1),
            relevance_score=95,
            status="NEW",
        )
    )
    db_session.commit()

    first = RSSFetcher.select_top_news_item(db_session, now_utc=now)
    assert first is not None
    assert first.guid == "cve:CVE-2026-8888"  # Newer Critical beats older Critical & non-Critical & dup CVE

    first.status = "USED"
    db_session.commit()

    second = RSSFetcher.select_top_news_item(db_session, now_utc=now)
    assert second is not None
    assert second.guid == "sw-crit-old"  # Remaining Critical beats non-Critical

    second.status = "USED"
    db_session.commit()

    third = RSSFetcher.select_top_news_item(db_session, now_utc=now)
    assert third is not None
    assert third.guid == "ithome-normal"  # Unshared non-Critical beats duplicate CVE-2026-5555

    third.status = "USED"
    db_session.commit()

    # Only duplicate CVE-2026-5555 remains -> returns None (never re-shares same CVE)
    fourth = RSSFetcher.select_top_news_item(db_session, now_utc=now)
    assert fourth is None


def test_news_daily_post_limit_is_separate_from_evergreen_limit(db_session, test_settings) -> None:
    """News posts use MAX_NEWS_POSTS_PER_DAY=5 and MUST NOT consume evergreen daily quota."""
    from datetime import UTC, datetime, timedelta
    from zoneinfo import ZoneInfo

    from curator_robot.db.models import RateLimitAction

    taipei = ZoneInfo("Asia/Taipei")
    settings = test_settings.model_copy(
        update={"max_posts_per_day": 4, "max_news_posts_per_day": 5, "max_posts_per_hour": 10}
    )
    limiter = RateLimiter(settings)
    base = datetime(2026, 12, 9, 10, 0, tzinfo=taipei).astimezone(UTC)

    # Publish 5 news posts across the day -> hits 5/5 news cap
    for i in range(5):
        ok, _ = limiter.check_post_quota(db_session, track=PostTrack.NEWS, now_utc=base + timedelta(minutes=i))
        assert ok is True
        limiter.record_action(
            db_session, RateLimitAction.NEWS_POST_PUBLISH, target_id=f"news_{i}", now_utc=base + timedelta(minutes=i)
        )
    db_session.commit()

    # 6th news post is blocked
    news_ok, news_msg = limiter.check_post_quota(
        db_session, track=PostTrack.NEWS, now_utc=base + timedelta(minutes=10)
    )
    assert news_ok is False
    assert "Daily news post limit reached (5/5)" in news_msg

    # Evergreen daily quota MUST STILL BE 0/4 (completely untouched by news posts!)
    ev_ok, ev_msg = limiter.check_post_quota(
        db_session, track=PostTrack.EVERGREEN, now_utc=base + timedelta(minutes=10)
    )
    assert ev_ok is True
    assert "0/4" in ev_msg
    assert "課綱 0/4 · 新聞 5/5" == limiter.get_daily_post_summary(
        db_session, now_utc=base + timedelta(minutes=10)
    )


@pytest.mark.asyncio
async def test_rss_sync_deduplication_and_news_draft_generation(db_session, test_settings) -> None:
    def transport_handler(request: httpx.Request) -> httpx.Response:
        if "rss.xml" in str(request.url):
            return httpx.Response(200, text=SAMPLE_RSS)
        return httpx.Response(404)

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(transport_handler))
    profile = load_profile(PROJECT_ROOT / "profiles", "security_learner")
    rss_fetcher = RSSFetcher(
        feeds=[{"name": "TestRSS", "url": "https://feeds.example.org/rss.xml"}],
        keywords=profile.config.news_keywords,
        http_client=mock_http,
    )

    # First sync inserts 2 items; second sync inserts 0 (deduplicated by guid)
    inserted_first = await rss_fetcher.sync_feeds(db_session)
    inserted_second = await rss_fetcher.sync_feeds(db_session)
    assert inserted_first == 2
    assert inserted_second == 0
    assert db_session.scalar(select(func.count(NewsItem.id))) == 2

    # Top selected item MUST be the CVE item, NOT the weather item
    top = RSSFetcher.select_top_news_item(db_session)
    assert top is not None
    assert top.guid == "guid-cve-9999"

    engine = ContentEngine(
        settings=test_settings,
        llm_provider=_MockNewsLLM(),
        prompt_loader=PromptLoader(profile.prompts_dir),
        research_fetcher=ResearchFetcher(trusted_domains=profile.config.trusted_domains),
        rate_limiter=RateLimiter(test_settings),
        profile=profile,
        rss_fetcher=rss_fetcher,
    )

    bundle = await engine.generate_news_draft(db_session, sync_rss=False)
    await mock_http.aclose()

    assert bundle.post.track == PostTrack.NEWS.value
    assert bundle.news_item is not None
    assert bundle.news_item.status == "USED"
    assert bundle.post.references_json[0]["url"] == "https://news.example.org/cve-2026-9999"
    # News post MUST automatically include source name & URL in the published text
    assert "來源：TestRSS" in bundle.post.segments[0].body_text
    assert "https://news.example.org/cve-2026-9999" in bundle.post.segments[0].body_text

    # Even if manual override omits the URL, compose_final_segment_texts re-attaches it
    bundle.post.custom_override_text = "這是我手動改寫的新聞評論。"
    assembled = compose_final_segment_texts(bundle.post)
    assert any("https://news.example.org/cve-2026-9999" in seg for seg in assembled)
    bundle.post.custom_override_text = None

    # If title + body + source exceeds 490 chars, source footer splits cleanly into reply segment 2
    bundle.post.selected_hook_index = 0
    long_body = "這是一段很長的新聞解析內容。" * 35
    bundle.post.segments[0].body_text = f"{long_body}\n\n來源：TestRSS\nhttps://news.example.org/cve-2026-9999"
    split_assembled = compose_final_segment_texts(bundle.post)
    assert len(split_assembled) == 2
    assert split_assembled[1].startswith("來源：TestRSS")
    assert "https://news.example.org/cve-2026-9999" in split_assembled[1]

    card = format_review_card(
        bundle.post,
        bundle.topic,
        news_item=bundle.news_item,
        dry_run=True,
    )
    assert "📰 時事評論｜TestRSS" in card

    # Regenerating a NEWS post dispatches back to news track cleanly
    regen_bundle = await engine.regenerate_draft(db_session, post_id=bundle.post.id)
    assert regen_bundle.post.id == bundle.post.id
    assert regen_bundle.post.track == PostTrack.NEWS.value

    # Daily dual-track selector falls back to evergreen when no unused news remains
    daily_bundle = await engine.generate_daily_draft(db_session, rng=random.Random(0))
    assert daily_bundle.post.track == PostTrack.EVERGREEN.value


def test_taiwan_term_normalization_and_hook_cleanup() -> None:
    """Unambiguous Mainland tech terms and stiff hook periods are deterministically normalized."""
    raw = "高並發下用多路複用打應用層，記得看日誌並把舊金鑰全部重新換掉，避免無效雜訊。"
    normalized = ContentEngine._normalize_taiwan_terms(raw)
    assert "高併發" in normalized
    assert "multiplexing" in normalized
    assert "程式層" in normalized
    assert "log" in normalized
    assert "全部換掉" in normalized
    assert "全部重新換掉" not in normalized
    assert "無效雜訊" not in normalized

    hook = ContentEngine._clean_hook("檢查 `並發` 與導出設定。")
    assert hook == "檢查 併發 與匯出設定"

    indented_sql = "  BEGIN;\n  SELECT set_config('app.current_tenant', 'a', true);\n  COMMIT;"
    dedented = ContentEngine._normalize_taiwan_terms(indented_sql)
    assert dedented.startswith("BEGIN;\nSELECT ")
    assert dedented.endswith("\nCOMMIT;")

    nested_js = "app.use((req, res, next) => {\n  logger.info({ url: req.url })\n  next()\n})"
    preserved = ContentEngine._normalize_taiwan_terms(nested_js)
    assert "\n  logger.info(" in preserved
    assert "\n  next()" in preserved


def test_select_top_news_avoids_same_day_duplicate_vendor(db_session) -> None:
    """When Mitel was already drafted in the last 24h, pick a different vendor (Acronis) first."""
    from datetime import UTC, datetime

    from curator_robot.content.rss_fetcher import extract_vendor_key
    from curator_robot.db.models import Post, PostFormat, PostStatus

    assert extract_vendor_key("CVE-2026-155112 (Mitel MiCollab): OS Command Injection") == "mitel"
    assert extract_vendor_key("CVE-2026-152070 (Acronis Backup): Improper Authorization") == "acronis"

    now = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
    used_mitel = NewsItem(
        source_name="CVE.org",
        guid="cve:CVE-2026-155112",
        title="CVE-2026-155112 (Mitel MiCollab): OS Command Injection",
        url="https://www.cve.org/CVERecord?id=CVE-2026-155112",
        published_at=now,
        relevance_score=100,
        status="USED",
    )
    db_session.add(used_mitel)
    db_session.flush()
    db_session.add(
        Post(
            idempotency_key="mitel-post-1",
            track=PostTrack.NEWS.value,
            news_item_id=used_mitel.id,
            post_format=PostFormat.SINGLE.value,
            status=PostStatus.DRAFT.value,
            cheat_sheet_json=["a", "b", "c"],
            references_json=[],
            hook_options_json=["h1", "h2", "h3"],
            created_at=now,
        )
    )
    # Candidate 1: another Mitel CVE (even slightly newer/higher score)
    db_session.add(
        NewsItem(
            source_name="CVE.org",
            guid="cve:CVE-2026-155111",
            title="CVE-2026-155111 (Mitel MiCollab): Insecure Default",
            url="https://www.cve.org/CVERecord?id=CVE-2026-155111",
            published_at=now,
            relevance_score=100,
            status="NEW",
        )
    )
    # Candidate 2: different vendor (Acronis) -> MUST win over duplicate Mitel!
    db_session.add(
        NewsItem(
            source_name="CVE.org",
            guid="cve:CVE-2026-152070",
            title="CVE-2026-152070 (Acronis Backup): Improper Authorization",
            url="https://www.cve.org/CVERecord?id=CVE-2026-152070",
            published_at=now,
            relevance_score=95,
            status="NEW",
        )
    )
    db_session.commit()

    picked = RSSFetcher.select_top_news_item(db_session, now_utc=now)
    assert picked is not None
    assert picked.guid == "cve:CVE-2026-152070"



