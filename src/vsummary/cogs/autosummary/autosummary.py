"""Automatic summary polling loop and extension setup."""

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


class Autosummary(commands.Cog):
    """Regularly queue new streams, then advance due automatic jobs."""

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
        """Cancel polling when Discord unloads the automatic summary cog."""
        self.poll_loop.cancel()

    async def close(self):
        """Request cancellation of polling during application shutdown."""
        self.poll_loop.cancel()

    async def cog_load(self):
        """Seed the built-in topic policies when Discord loads the cog.

        Raises:
            pymongo.errors.PyMongoError: If MongoDB cannot load or insert the policies.
        """
        await ensure_default_auto_summary_topic_policies()

    @tasks.loop(minutes=POLL_INTERVAL / timedelta(minutes=1))
    async def poll_loop(self):
        """Scan followed channels and advance due automatic jobs for one poll."""
        await self.poller.check_new_videos()
        await self.worker.process_due_videos()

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
