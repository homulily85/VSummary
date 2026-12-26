"""Discord command for the active NotebookLM account's quota."""

import asyncio
import logging

import discord
from discord import app_commands
from discord.ext import commands
from notebooklm.types import UsageWindowKind

from vsummary.bot import Bot
from vsummary.services.notebook_quota import NOTEBOOK_ERRORS
from vsummary.util.discord import send_limited

logger = logging.getLogger(__name__)
QUOTA_UNAVAILABLE = "NotebookLM quota is temporarily unavailable. Please try again."
QUOTA_WINDOW_LABELS = {
    UsageWindowKind.FIVE_HOUR: "5h",
    UsageWindowKind.WEEKLY: "7d",
}


class Quota(commands.Cog):
    """Report live quota for the NotebookLM account used by the bot."""

    def __init__(self, bot: Bot):
        self.bot = bot

    @app_commands.command(
        name="quota", description="Show the bot's current NotebookLM quota."
    )
    async def quota(self, interaction: discord.Interaction):
        """Acknowledge the command, then read quota and report it privately."""
        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            async with asyncio.timeout(60):
                usage = await self.bot.notebook_client.settings.get_usage()
        except (*NOTEBOOK_ERRORS, TimeoutError) as exc:
            logger.warning("Could not read NotebookLM quota (%s).", type(exc).__name__)
            await send_limited(
                self.bot,
                interaction.followup.send,
                QUOTA_UNAVAILABLE,
                ephemeral=True,
            )
            return

        if not usage.enabled:
            message = (
                "The current NotebookLM account does not have quota metering enabled."
            )
        elif not usage.available:
            message = QUOTA_UNAVAILABLE
        else:
            lines = ["**NotebookLM quota**"]
            for window in sorted(usage.windows, key=lambda window: window.kind):
                label = QUOTA_WINDOW_LABELS[window.kind]
                reset = discord.utils.format_dt(window.resets_at, style="F")
                lines.append(
                    f"**{label}** · {window.used_percent:.2f}% used · "
                    f"{window.remaining_percent:.2f}% remaining · Resets {reset}"
                )
            message = "\n".join(lines)

        await send_limited(self.bot, interaction.followup.send, message, ephemeral=True)


async def setup(bot: Bot):
    """Register the quota cog with the extension loader."""
    await bot.add_cog(Quota(bot))
