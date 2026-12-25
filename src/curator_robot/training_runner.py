"""CLI runner supporting automated training loops and verified staggered publishing.

Usage:
  python -m curator_robot.training_runner quota
  python -m curator_robot.training_runner train-gen --track news|evergreen [--item-id ID] --out PATH [--reserve 2]
  python -m curator_robot.training_runner publish-gen --track news|evergreen [--item-id ID] --out PATH
  python -m curator_robot.training_runner publish-commit --post-id ID --hook-index 0 [--override-file PATH] [--delay-minutes 20]
  python -m curator_robot.training_runner publish-discard --post-id ID
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from curator_robot.config import Settings, get_settings
from curator_robot.content.compliance import ComplianceViolationError, check_compliance
from curator_robot.content.engine import ContentEngine
from curator_robot.content.prompt_loader import PromptLoader
from curator_robot.content.research import ResearchFetcher
from curator_robot.content.rss_fetcher import RSSFetcher
from curator_robot.db.models import (
    CurriculumTopic,
    NewsItem,
    Post,
    PostStatus,
    PostTrack,
    TopicStatus,
)
from curator_robot.db.session import create_db_engine, create_session_factory, init_db
from curator_robot.llm.factory import create_llm_provider
from curator_robot.profile import load_profile
from curator_robot.scheduler.timing import defer_if_in_sleep_window
from curator_robot.threads.rate_limiter import RateLimiter

RSS_CACHE_PATH = Path("data/rss_summary_cache.json")


def _load_rss_cache(rss_fetcher: RSSFetcher) -> None:
    if RSS_CACHE_PATH.exists():
        try:
            cached = json.loads(RSS_CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(cached, dict):
                rss_fetcher._summary_cache.update(
                    {str(k): str(v) for k, v in cached.items() if v}
                )
        except Exception:
            pass


def _save_rss_cache(rss_fetcher: RSSFetcher) -> None:
    if not rss_fetcher._summary_cache:
        return
    RSS_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, str] = {}
    if RSS_CACHE_PATH.exists():
        try:
            loaded = json.loads(RSS_CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing.update({str(k): str(v) for k, v in loaded.items() if v})
        except Exception:
            pass
    existing.update(rss_fetcher._summary_cache)
    RSS_CACHE_PATH.write_text(
        json.dumps(existing, ensure_ascii=False), encoding="utf-8"
    )


def _build_runtime(
    settings: Settings,
    *,
    enable_verifier: bool = False,
):
    effective_settings = settings.model_copy(
        update={"enable_fact_check_verifier": enable_verifier}
    )
    profile = load_profile(effective_settings.profiles_dir, effective_settings.bot_profile)
    engine = create_db_engine(effective_settings.database_url)
    init_db(engine)
    session_factory = create_session_factory(engine)
    rate_limiter = RateLimiter(effective_settings)
    llm = create_llm_provider(effective_settings)
    prompt_loader = PromptLoader(effective_settings.prompts_dir or profile.prompts_dir)
    research = ResearchFetcher(trusted_domains=profile.config.trusted_domains)
    rss_fetcher = RSSFetcher(
        feeds=profile.config.rss_feeds,
        keywords=profile.config.news_keywords,
    )
    _load_rss_cache(rss_fetcher)
    content_engine = ContentEngine(
        settings=effective_settings,
        llm_provider=llm,
        prompt_loader=prompt_loader,
        research_fetcher=research,
        rate_limiter=rate_limiter,
        profile=profile,
        rss_fetcher=rss_fetcher,
    )
    return effective_settings, profile, session_factory, rate_limiter, rss_fetcher, content_engine


async def cmd_quota(settings: Settings, sync_rss: bool = False) -> int:
    effective, profile, session_factory, rate_limiter, rss_fetcher, _ = _build_runtime(settings)
    with session_factory() as session:
        if sync_rss:
            await rss_fetcher.sync_feeds(session)
            _save_rss_cache(rss_fetcher)
        ok, llm_msg = rate_limiter.check_llm_daily_quota(session)
        used = int(llm_msg.split("/")[0]) if ok and "/" in llm_msg else effective.max_daily_llm_calls
        remaining = max(0, effective.max_daily_llm_calls - used)
        post_summary = rate_limiter.get_daily_post_summary(session)

        pending_topics = [
            {
                "id": t.id,
                "day": t.day_number,
                "format": t.target_format,
                "title": t.title,
            }
            for t in session.query(CurriculumTopic)
            .filter_by(status=TopicStatus.PENDING.value)
            .order_by(CurriculumTopic.day_number.asc())
            .limit(15)
            .all()
        ]
        new_news = (
            session.query(NewsItem)
            .filter_by(status="NEW")
            .order_by(NewsItem.relevance_score.desc(), NewsItem.published_at.desc())
            .all()
        )
        by_source: dict[str, list[dict[str, object]]] = {}
        for item in new_news:
            bucket = by_source.setdefault(item.source_name, [])
            if len(bucket) < 3:
                bucket.append(
                    {
                        "id": item.id,
                        "score": item.relevance_score,
                        "published_at": item.published_at.isoformat() if item.published_at else None,
                        "title": item.title,
                    }
                )

        info = {
            "llm_quota": llm_msg,
            "llm_used": used,
            "llm_max": effective.max_daily_llm_calls,
            "llm_remaining": remaining,
            "post_quota": post_summary,
            "daily_auto_generate_enabled": effective.daily_auto_generate_enabled,
            "dry_run": effective.dry_run,
            "model": effective.llm_model,
            "pending_topics_count": session.query(CurriculumTopic)
            .filter_by(status=TopicStatus.PENDING.value)
            .count(),
            "pending_topics": pending_topics,
            "news_by_source": by_source,
        }
        print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


async def _run_generation(
    settings: Settings,
    *,
    track: str,
    item_id: int | None,
    out_path: Path,
    reserve_quota: int,
    cleanup_after: bool,
    sync_rss: bool,
) -> int:
    effective, _, session_factory, rate_limiter, rss_fetcher, content_engine = _build_runtime(
        settings, enable_verifier=False
    )
    with session_factory() as session:
        ok, msg = rate_limiter.check_llm_daily_quota(session)
        used = int(msg.split("/")[0]) if ok and "/" in msg else effective.max_daily_llm_calls
        remaining = max(0, effective.max_daily_llm_calls - used)
        if remaining <= reserve_quota:
            print(
                f"STOP_QUOTA: used={used}/{effective.max_daily_llm_calls}, "
                f"remaining={remaining}, reserve={reserve_quota}"
            )
            return 2

    with session_factory() as session:
        orig_topic_status: str | None = None
        orig_news_status: str | None = None
        topic_id_used: int | None = None
        news_id_used: int | None = None
        source_excerpt = ""

        if track == "news":
            if sync_rss:
                await rss_fetcher.sync_feeds(session)
                _save_rss_cache(rss_fetcher)
            if item_id is not None:
                ni = session.get(NewsItem, item_id)
                if ni is not None:
                    orig_news_status = ni.status
                    news_id_used = ni.id
                    source_excerpt = rss_fetcher.get_cached_summary(ni.guid)
            bundle = await content_engine.generate_news_draft(
                session,
                news_item_id=item_id,
                sync_rss=False,
            )
            if bundle.news_item is not None:
                news_id_used = bundle.news_item.id
                if orig_news_status is None:
                    orig_news_status = "NEW"
                if not source_excerpt:
                    source_excerpt = rss_fetcher.get_cached_summary(bundle.news_item.guid)
                if len(source_excerpt) < 800:
                    af = ResearchFetcher(trusted_domains=[], max_chars_per_source=4000)
                    fetched = await af.fetch_sources(
                        [{"title": bundle.news_item.title, "url": bundle.news_item.url}]
                    )
                    if fetched and fetched[0].fetched_live and len(fetched[0].excerpt) > len(source_excerpt):
                        source_excerpt = fetched[0].excerpt
        else:
            if item_id is not None:
                tp = session.get(CurriculumTopic, item_id)
                if tp is not None:
                    orig_topic_status = tp.status
                    topic_id_used = tp.id
            bundle = await content_engine.generate_evergreen_draft(
                session,
                topic_id=item_id,
            )
            if bundle.topic is not None:
                topic_id_used = bundle.topic.id
                if orig_topic_status is None:
                    orig_topic_status = TopicStatus.PENDING.value

        post = bundle.post
        post_id = post.id
        hooks = list(post.hook_options_json or [])
        segments = [seg.body_text for seg in sorted(post.segments, key=lambda s: s.seq_order)]
        rendered_segments = list(segments)
        if hooks and rendered_segments:
            rendered_segments[0] = f"{hooks[0]}\n\n{rendered_segments[0]}"

        ok_after, msg_after = rate_limiter.check_llm_daily_quota(session)
        used_after = (
            int(msg_after.split("/")[0])
            if ok_after and "/" in msg_after
            else effective.max_daily_llm_calls
        )
        remaining_after = max(0, effective.max_daily_llm_calls - used_after)

        payload = {
            "post_id": None if cleanup_after else post_id,
            "track": track,
            "post_format": post.post_format,
            "topic_title": bundle.topic.title if bundle.topic else None,
            "topic_id": topic_id_used,
            "news_id": news_id_used,
            "news_source": bundle.news_item.source_name if bundle.news_item else None,
            "news_title": bundle.news_item.title if bundle.news_item else None,
            "news_url": bundle.news_item.url if bundle.news_item else None,
            "source_excerpt": source_excerpt,
            "hook_options": hooks,
            "segments": segments,
            "rendered_segments": rendered_segments,
            "cheat_sheet": list(post.cheat_sheet_json or []),
            "memory_summary": post.memory_summary,
            "style_warnings": bundle.style_warnings,
            "quota_after": msg_after,
            "remaining_after": remaining_after,
        }

        if cleanup_after:
            db_post = session.get(Post, post_id)
            if db_post is not None:
                session.delete(db_post)
            if topic_id_used is not None and orig_topic_status is not None:
                tp = session.get(CurriculumTopic, topic_id_used)
                if tp is not None:
                    tp.status = orig_topic_status
            if news_id_used is not None and orig_news_status is not None:
                ni = session.get(NewsItem, news_id_used)
                if ni is not None:
                    ni.status = orig_news_status
            session.commit()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"OK post_id={payload['post_id']} track={track} format={payload['post_format']} "
        f"quota={payload['quota_after']} remaining={remaining_after}"
    )
    print(f"HOOKS: {hooks}")
    print("--- RENDERED POST ---")
    for idx, seg in enumerate(rendered_segments, 1):
        if len(rendered_segments) > 1:
            print(f"[{idx}/{len(rendered_segments)}]")
        print(seg)
        print()
    return 0


def cmd_publish_commit(
    settings: Settings,
    *,
    post_id: int,
    hook_index: int,
    override_file: Path | None,
    delay_minutes: int,
) -> int:
    """Schedule a verified DRAFT post for staggered publication by the running daemon."""
    profile = load_profile(settings.profiles_dir, settings.bot_profile)
    engine = create_db_engine(settings.database_url)
    init_db(engine)
    session_factory = create_session_factory(engine)
    rate_limiter = RateLimiter(settings)

    with session_factory() as session:
        post = session.get(Post, post_id)
        if post is None:
            print(f"ERROR: Post #{post_id} not found")
            return 1
        if post.status not in (PostStatus.DRAFT.value, PostStatus.APPROVED.value):
            print(f"ERROR: Post #{post_id} is in status {post.status}, cannot commit")
            return 1

        track = PostTrack.NEWS if post.track == PostTrack.NEWS.value else PostTrack.EVERGREEN
        ok_quota, quota_msg = rate_limiter.check_post_quota(session, track=track)
        if not ok_quota:
            print(f"ERROR: Post publish quota reached: {quota_msg}")
            return 1

        if override_file is not None:
            override_text = override_file.read_text(encoding="utf-8").strip()
            report = check_compliance(
                [override_text],
                enable_exploit_guard=profile.config.enable_security_exploit_guard,
                banned_style_phrases=profile.config.banned_style_phrases,
            )
            if not report.passed_hard_checks:
                raise ComplianceViolationError(report.hard_violations)
            post.custom_override_text = ContentEngine._normalize_taiwan_terms(
                ContentEngine._strip_markdown(override_text)
            )
            post.selected_hook_index = None
        else:
            hooks = list(post.hook_options_json or [])
            if not (0 <= hook_index < len(hooks)):
                print(f"ERROR: hook_index {hook_index} out of range (0..{len(hooks) - 1})")
                return 1
            post.selected_hook_index = hook_index
            post.custom_override_text = None

        now_utc = datetime.now(UTC)
        scheduled_utc = defer_if_in_sleep_window(
            now_utc + timedelta(minutes=max(1, delay_minutes)),
            tz=settings.tzinfo,
            sleep_start_hour=settings.sleep_start_hour,
            sleep_end_hour=settings.sleep_end_hour,
        )

        post.scheduled_for = scheduled_utc
        post.status = PostStatus.SCHEDULED.value
        session.commit()

        local_dt = scheduled_utc.astimezone(settings.tzinfo)
        print(
            f"SCHEDULED post_id={post.id} track={post.track} "
            f"scheduled_local={local_dt:%Y-%m-%d %H:%M %Z}"
        )
    return 0


def cmd_publish_discard(settings: Settings, *, post_id: int) -> int:
    """Safely discard a DRAFT post that failed verification so it never gets published."""
    engine = create_db_engine(settings.database_url)
    init_db(engine)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        post = session.get(Post, post_id)
        if post is None:
            print(f"ERROR: Post #{post_id} not found")
            return 1
        post.status = PostStatus.SKIPPED.value
        if post.curriculum_topic is not None:
            post.curriculum_topic.status = TopicStatus.PENDING.value
        if post.news_item is not None:
            post.news_item.status = "IGNORED"
        session.commit()
        print(f"DISCARDED post_id={post.id}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="curator_robot.training_runner")
    sub = parser.add_subparsers(dest="command", required=True)

    p_quota = sub.add_parser("quota", help="Show remaining LLM/post quotas and available items")
    p_quota.add_argument("--sync-rss", action="store_true")

    p_train = sub.add_parser("train-gen", help="Run 1 training generation and clean up temporary DB rows")
    p_train.add_argument("--track", choices=["news", "evergreen"], required=True)
    p_train.add_argument("--item-id", type=int, default=None)
    p_train.add_argument("--out", type=Path, required=True)
    p_train.add_argument("--reserve", type=int, default=2)
    p_train.add_argument("--no-sync-rss", action="store_true")

    p_pubgen = sub.add_parser("publish-gen", help="Generate a real DRAFT post for verification before publish")
    p_pubgen.add_argument("--track", choices=["news", "evergreen"], required=True)
    p_pubgen.add_argument("--item-id", type=int, default=None)
    p_pubgen.add_argument("--out", type=Path, required=True)
    p_pubgen.add_argument("--no-sync-rss", action="store_true")

    p_commit = sub.add_parser("publish-commit", help="Schedule a verified DRAFT post via the daemon")
    p_commit.add_argument("--post-id", type=int, required=True)
    p_commit.add_argument("--hook-index", type=int, default=0)
    p_commit.add_argument("--override-file", type=Path, default=None)
    p_commit.add_argument("--delay-minutes", type=int, default=15)

    p_discard = sub.add_parser("publish-discard", help="Discard an unverified DRAFT post")
    p_discard.add_argument("--post-id", type=int, required=True)

    args = parser.parse_args(argv)
    settings = get_settings()

    if args.command == "quota":
        return asyncio.run(cmd_quota(settings, sync_rss=args.sync_rss))
    if args.command == "train-gen":
        return asyncio.run(
            _run_generation(
                settings,
                track=args.track,
                item_id=args.item_id,
                out_path=args.out,
                reserve_quota=args.reserve,
                cleanup_after=True,
                sync_rss=not args.no_sync_rss,
            )
        )
    if args.command == "publish-gen":
        return asyncio.run(
            _run_generation(
                settings,
                track=args.track,
                item_id=args.item_id,
                out_path=args.out,
                reserve_quota=0,
                cleanup_after=False,
                sync_rss=not args.no_sync_rss,
            )
        )
    if args.command == "publish-commit":
        return cmd_publish_commit(
            settings,
            post_id=args.post_id,
            hook_index=args.hook_index,
            override_file=args.override_file,
            delay_minutes=args.delay_minutes,
        )
    if args.command == "publish-discard":
        return cmd_publish_discard(settings, post_id=args.post_id)
    return 1


if __name__ == "__main__":
    sys.exit(main())
