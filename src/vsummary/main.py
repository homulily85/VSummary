"""Console entry points and ownership of the bot's external connections."""

import asyncio
import logging
from collections.abc import Sequence
from contextlib import AsyncExitStack

from beanie import Document, init_beanie
from dotenv import load_dotenv
from notebooklm import NotebookLMClient
from pymongo import AsyncMongoClient

from vsummary.bot import DEFAULT_EXTENSIONS, Bot
from vsummary.logging import LoggingConfigurationError, configure_logging
from vsummary.model.channel import (
    AutoSummaryTopicPolicy,
    FollowedChannel,
    SummaryJob,
)
from vsummary.model.video import VideoSummary
from vsummary.servers import ServerPolicy, SingleServerPolicy
from vsummary.settings import Settings, SettingsError, load_settings
from vsummary.util.holodex import HolodexClient

logger = logging.getLogger(__name__)


async def run_bot(
    settings: Settings,
    *,
    policy: ServerPolicy,
    extensions: Sequence[str] = DEFAULT_EXTENSIONS,
    extra_models: Sequence[type[Document]] = (),
) -> None:
    """Open the external services, run the bot, and close everything at shutdown.

    Args:
        settings: Validated credentials and operational settings.
        policy: Decides which servers the bot serves and how.
        extensions: Modules that provide the commands and workers.
        extra_models: Beanie documents to register besides the built-in ones.

    Raises:
        SystemExit: If logging configuration or Holodex setup fails, or the configured
            Discord server cannot be reached.
        pymongo.errors.PyMongoError: If MongoDB initialization fails.
        discord.LoginFailure: If Discord rejects the configured token.
        notebooklm.AuthError: If the stored NotebookLM session cannot authenticate.
    """
    try:
        discord_log_handler = configure_logging(settings)
    except LoggingConfigurationError as exc:
        logger.critical("Application startup aborted: %s", exc)
        raise SystemExit(1) from exc
    try:
        holodex = HolodexClient(api_key=settings.holodex_api_key)
    except ValueError as exc:
        logger.error("Application startup aborted: %s", exc)
        raise SystemExit(1) from exc

    async with AsyncExitStack() as services:
        services.push_async_callback(holodex.aclose)
        logger.info("Connecting to MongoDB...")
        mongo_client = AsyncMongoClient(settings.mongodb_uri, tz_aware=True)
        services.push_async_callback(mongo_client.close)
        database = mongo_client[settings.mongodb_database]
        await init_beanie(
            database=database,
            document_models=[
                FollowedChannel,
                AutoSummaryTopicPolicy,
                SummaryJob,
                VideoSummary,
                *extra_models,
            ],
        )
        logger.info("Connected to MongoDB!")

        notebook_client = await services.enter_async_context(
            NotebookLMClient.from_storage(keepalive=600)
        )
        bot = Bot(
            notebook_client=notebook_client,
            settings=settings,
            holodex=holodex,
            discord_log_handler=discord_log_handler,
            policy=policy,
            extensions=extensions,
        )
        services.push_async_callback(bot.close)
        logger.info("Bot is connecting...")
        try:
            await bot.start(settings.discord_token)
        except SettingsError as exc:
            logger.error("Application startup aborted: %s", exc)
            raise SystemExit(1) from exc


async def async_main(settings: Settings | None = None):
    """Load the settings and run the bot for the configured server until it exits.

    Args:
        settings: Validated settings to use. When omitted, load them from the
            environment and the default TOML file.

    Raises:
        SystemExit: If settings, logging configuration, or Holodex setup fails, or the
            configured Discord server cannot be reached.
        pymongo.errors.PyMongoError: If MongoDB initialization fails.
        discord.LoginFailure: If Discord rejects the configured token.
        notebooklm.AuthError: If the stored NotebookLM session cannot authenticate.
    """
    load_dotenv()
    if settings is None:
        try:
            settings = load_settings(load_dotenv_file=False)
        except SettingsError as exc:
            logger.error(str(exc))
            raise SystemExit(1) from exc
    try:
        policy = SingleServerPolicy(settings)
    except SettingsError as exc:
        logger.error(str(exc))
        raise SystemExit(1) from exc
    await run_bot(settings, policy=policy)


def main():
    """Run the bot on a new event loop as the console entry point.

    Raises:
        SystemExit: If startup rejects the settings or logging configuration.
        RuntimeError: If called from a running event loop in the same thread.
    """
    asyncio.run(async_main())


if __name__ == "__main__":
    main()
