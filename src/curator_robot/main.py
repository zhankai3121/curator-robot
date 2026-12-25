"""Application entrypoint wiring Profile, DB, LLM, ContentEngine, ThreadsClient, Scheduler, and Telegram Bot."""

from __future__ import annotations

import logging
import sys

from curator_robot.config import Settings, get_settings
from curator_robot.content.engine import ContentEngine
from curator_robot.content.prompt_loader import PromptLoader
from curator_robot.content.research import ResearchFetcher
from curator_robot.content.rss_fetcher import RSSFetcher
from curator_robot.dashboard.server import DashboardServer
from curator_robot.db.seed import seed_curriculum
from curator_robot.db.session import create_db_engine, create_session_factory, init_db
from curator_robot.llm.factory import create_llm_provider
from curator_robot.profile import load_profile
from curator_robot.scheduler.manager import SchedulerManager
from curator_robot.telegram_bot.handlers import TelegramReviewBot
from curator_robot.threads.client import ThreadsClient
from curator_robot.threads.rate_limiter import RateLimiter
from curator_robot.threads.token_manager import TokenManager

logger = logging.getLogger(__name__)


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        stream=sys.stdout,
    )
    # Prevent httpx INFO logs from printing Telegram bot tokens embedded in URLs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def bootstrap_services(
    settings: Settings,
) -> tuple[TelegramReviewBot, SchedulerManager, DashboardServer | None]:
    """Load active BotProfile, initialize database, seed topics, and wire all services."""
    profile = load_profile(settings.profiles_dir, settings.bot_profile)
    prompts_dir = settings.prompts_dir or profile.prompts_dir
    curriculum_path = settings.seed_curriculum_path or profile.curriculum_path

    engine = create_db_engine(settings.database_url)
    init_db(engine)
    session_factory = create_session_factory(engine)

    with session_factory() as session:
        inserted = seed_curriculum(session, curriculum_path)
        if inserted:
            logger.info("Seeded %d topics for profile '%s' from %s", inserted, profile.profile_id, curriculum_path)

    llm_provider = create_llm_provider(settings)
    prompt_loader = PromptLoader(prompts_dir)
    research_fetcher = ResearchFetcher(trusted_domains=profile.config.trusted_domains)
    rss_fetcher = RSSFetcher(
        feeds=profile.config.rss_feeds,
        keywords=profile.config.news_keywords,
    )
    rate_limiter = RateLimiter(settings)
    content_engine = ContentEngine(
        settings=settings,
        llm_provider=llm_provider,
        prompt_loader=prompt_loader,
        research_fetcher=research_fetcher,
        rate_limiter=rate_limiter,
        profile=profile,
        rss_fetcher=rss_fetcher,
    )
    threads_client = ThreadsClient(settings=settings, rate_limiter=rate_limiter)
    token_manager = TokenManager(settings=settings)
    with session_factory() as session:
        token_manager.bootstrap_from_env(session)

    bot = TelegramReviewBot(
        settings=settings,
        session_factory=session_factory,
        content_engine=content_engine,
        rate_limiter=rate_limiter,
        profile=profile,
    )
    scheduler = SchedulerManager(
        settings=settings,
        session_factory=session_factory,
        threads_client=threads_client,
        token_manager=token_manager,
        on_daily_generate=bot.run_daily_generation,
        on_dry_run_notify=bot.notify_dry_run_publish,
        on_alert=bot.send_alert,
    )
    bot.attach_scheduler(scheduler)
    dashboard = (
        DashboardServer(
            settings=settings,
            session_factory=session_factory,
            profile=profile,
            rate_limiter=rate_limiter,
        )
        if settings.dashboard_enabled
        else None
    )
    return bot, scheduler, dashboard


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    logger.info(
        "Starting curator-robot (PROFILE=%s, DRY_RUN=%s, LLM=%s/%s, TZ=%s)",
        settings.bot_profile,
        settings.dry_run,
        settings.llm_provider,
        settings.llm_model,
        settings.timezone,
    )

    bot, scheduler, dashboard = bootstrap_services(settings)
    app = bot.build_application()

    async def _post_init(_application: object) -> None:
        scheduler.start()
        if dashboard is not None:
            dashboard.start()

    async def _post_shutdown(_application: object) -> None:
        scheduler.shutdown()
        if dashboard is not None:
            dashboard.shutdown()

    app.post_init = _post_init
    app.post_shutdown = _post_shutdown
    app.run_polling(drop_pending_updates=True, bootstrap_retries=-1)


if __name__ == "__main__":
    main()
