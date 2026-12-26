"""Automatic summary loops and extension setup."""

import logging
from datetime import timedelta
from typing import TYPE_CHECKING

from discord.ext import commands, tasks

from vsummary.cogs.autosummary.commands import AutosummaryCommands
from vsummary.cogs.autosummary.polling import POLL_INTERVAL, HolodexPoller
from vsummary.cogs.autosummary.worker import AutoSummaryWorker
from vsummary.util.auto_summary_topics import (
    ensure_default_auto_summary_topic_policies,
)

if TYPE_CHECKING:
    from vsummary.bot import Bot

logger = logging.getLogger(__name__)


class Autosummary(commands.Cog):
    """Regularly queue new streams and advance due automatic jobs.

    Jobs run one at a time in their own loop, so a slow one does not delay polling.
    """

    def __init__(self, bot: "Bot", *, start_polling: bool = True):
        """Create the poller and worker, and optionally start polling.

        Args:
            bot: Discord bot providing Holodex, NotebookLM, and shared delivery
                services.
            start_polling: Whether to start the polling loop immediately.

        Raises:
            RuntimeError: If polling is started without a running event loop.
        """
        self.bot = bot
        self.poller = HolodexPoller(bot)
        self.worker = AutoSummaryWorker(bot)
        if start_polling:
            self.poll_loop.start()

    def cog_unload(self):
        """Cancel both loops when Discord unloads the automatic summary cog."""
        self._cancel_loops()

    def _cancel_loops(self):
        """Cancel polling first, so it cannot start the worker again."""
        self.poll_loop.cancel()
        self.worker_loop.cancel()

    async def close(self):
        """Stop both loops at shutdown and release the running job for the next start."""
        # Cancel first, so the worker cannot claim or save anything after the release.
        self._cancel_loops()
        await self.worker.jobs.release_claims()

    async def cog_load(self):
        """Seed the built-in topic policies when Discord loads the cog.

        Raises:
            pymongo.errors.PyMongoError: If MongoDB cannot load or insert the policies.
        """
        await ensure_default_auto_summary_topic_policies()

    @tasks.loop(minutes=POLL_INTERVAL / timedelta(minutes=1))
    async def poll_loop(self):
        """Scan followed channels, then start the worker unless it is still running.

        A running worker claims the new jobs itself. Log a failed scan and still start
        the worker.
        """
        # discord.py ends a loop for good when most errors escape it.
        try:
            await self.poller.check_new_videos()
        except Exception:
            logger.exception(
                "Could not check followed channels; trying again at the next poll"
            )
        if not self.worker_loop.is_running():
            self.worker_loop.start()

    @tasks.loop(count=1)
    async def worker_loop(self):
        """Advance due automatic jobs until none is left, logging any failure."""
        try:
            await self.worker.process_due_videos()
        except Exception:
            logger.exception(
                "Could not process automatic jobs; trying again at the next poll"
            )

    @poll_loop.before_loop
    async def before_poll_loop(self):
        """Wait for Discord readiness before the first automatic poll."""
        await self.bot.wait_until_ready()


async def setup(bot):
    """Register the automatic summary commands and start polling.

    Args:
        bot: Discord bot receiving the cogs.

    Raises:
        discord.ClientException: If a cog is already registered.
        pymongo.errors.PyMongoError: If MongoDB cannot load or seed topic policies.
    """
    await bot.add_cog(AutosummaryCommands(bot))
    await bot.add_cog(Autosummary(bot))
