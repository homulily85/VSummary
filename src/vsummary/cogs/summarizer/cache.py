"""Slash command that deletes cached summaries."""

import logging

import discord
from discord import app_commands
from discord.ext import commands
from pymongo.errors import PyMongoError

from vsummary.cogs.summarizer.summarizer import resolve_x_status
from vsummary.util.discord import send_limited
from vsummary.util.video import VideoRef, parse_non_space_video_source
from vsummary.util.video_cache import delete_cached_summary
from vsummary.util.x_space import (
    XSpaceInputKind,
    XSpaceResolutionError,
    parse_x_space_input,
)

logger = logging.getLogger(__name__)


async def _resolve_cached_source(value: str) -> VideoRef:
    """Resolve a reference for locating existing summary caches.

    Direct Space URLs supply their cache ID without a remote replay check. X posts still
    require resolution.

    Args:
        value: Media URL or bare YouTube video ID.

    Returns:
        Source reference used to select cache records.

    Raises:
        ValueError: If local parsing rejects the media input.
        XSpaceResolutionError: If a status post cannot be resolved and a direct link is
            needed.
    """
    x_input = parse_x_space_input(value)
    if x_input is None:
        return parse_non_space_video_source(value)
    if x_input.kind is XSpaceInputKind.SPACE:
        return VideoRef(source="x_space", video_id=x_input.input_id)
    try:
        return await resolve_x_status(x_input)
    except XSpaceResolutionError as exc:
        raise XSpaceResolutionError(
            "Could not resolve this X post. Use the direct X Space URL "
            "to delete its cached summary."
        ) from exc


class SummaryCache(commands.Cog):
    """Delete summaries from the cache that every server shares."""

    def __init__(self, bot):
        """Initialize the slash-command cog.

        Args:
            bot: Discord bot providing the video locks and send limiter.
        """
        self.bot = bot

    @app_commands.command(
        name="deletecache",
        description="Delete a video's cached topics and details in all languages.",
    )
    @app_commands.describe(
        video_url_or_id="A YouTube ID or the URL of the cached video or audio item."
    )
    @app_commands.default_permissions(manage_guild=True)
    async def deletecache(self, interaction: discord.Interaction, video_url_or_id: str):
        """Clear cached summaries for one video and report the result privately.

        Hold the per-video lock during deletion. The follow-up reports the number of
        documents deleted, an invalid input, or a database failure.

        Args:
            interaction: Discord request used for the ephemeral response.
            video_url_or_id: YouTube ID or URL identifying the media to clear.

        Raises:
            discord.HTTPException: If deferral or the follow-up fails.
            discord.InteractionResponded: If the interaction was already answered.
        """
        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            ref = await _resolve_cached_source(video_url_or_id)
        except ValueError as exc:
            await send_limited(
                self.bot, interaction.followup.send, str(exc), ephemeral=True
            )
            return

        try:
            async with self.bot.video_work.for_video(ref):
                deleted_count = await delete_cached_summary(ref)
        except PyMongoError:
            logger.exception(
                "Could not delete cached summary for %s:%s.", ref.source, ref.video_id
            )
            message = "Could not delete the cached summary. Please try again."
        else:
            if deleted_count:
                noun = "record" if deleted_count == 1 else "records"
                message = (
                    f"Deleted {deleted_count} cached summary {noun} for this video "
                    "across all languages."
                )
            else:
                message = "No cached summary found for this video."
        await send_limited(self.bot, interaction.followup.send, message, ephemeral=True)


async def setup(bot):
    """Register the cache command.

    Args:
        bot: Discord bot receiving the cog.

    Raises:
        discord.ClientException: If the cog is already registered.
    """
    await bot.add_cog(SummaryCache(bot))
