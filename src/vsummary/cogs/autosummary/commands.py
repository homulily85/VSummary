"""Slash commands for followed channels and ignored topics."""

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands
from pymongo.errors import DuplicateKeyError

from vsummary.logging import log_event
from vsummary.model.channel import (
    FollowedChannel,
    JobStatus,
    SummaryJob,
)
from vsummary.util.auto_summary_topics import (
    get_ignored_auto_summary_topics,
    set_auto_summary_topic_policy,
)
from vsummary.util.discord import send_limited, split_message
from vsummary.util.holodex import (
    ChannelNotFoundError,
    HolodexChannel,
    PermanentHolodexError,
    TransientHolodexError,
)

if TYPE_CHECKING:
    from vsummary.bot import Bot

logger = logging.getLogger(__name__)


class AutosummaryCommands(commands.Cog):
    """Manage the channels and topics that automatic summaries use."""

    def __init__(self, bot: "Bot"):
        """Bind the commands to the bot's Holodex client and send limiter."""
        self.bot = bot
        self.holodex = bot.holodex

    def channel_refusal(self, channel: HolodexChannel) -> str | None:
        """Explain why a channel may not be followed, or return ``None`` to allow it.

        Subclasses can override this to add their own limits.
        """
        return None

    @app_commands.command(
        name="addignoredtopic",
        description="Ignore a Holodex topic for future automatic summaries.",
    )
    @app_commands.describe(topic_id="The Holodex topic ID to ignore.")
    @app_commands.default_permissions(manage_guild=True)
    async def addignoredtopic(self, interaction: discord.Interaction, topic_id: str):
        """Append an ignore decision for subsequently published videos.

        Reply privately with the activation time, existing state, or validation error.

        Args:
            interaction: Discord request used for the ephemeral response.
            topic_id: Holodex topic ID to ignore.

        Raises:
            discord.HTTPException: If Discord cannot send the response.
            discord.InteractionResponded: If the interaction was already answered.
            pymongo.errors.PyMongoError: If the policy cannot be read or saved.
        """
        try:
            changed, policy = await set_auto_summary_topic_policy(
                interaction.guild_id, topic_id, ignored=True
            )
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        if not changed:
            await interaction.response.send_message(
                f"Topic `{policy.topic_id if policy else topic_id.strip()}` is already "
                "ignored for new videos.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"Topic `{policy.topic_id}` will be ignored for videos published after "
            f"<t:{int(policy.effective_at.timestamp())}:F>.",
            ephemeral=True,
        )

    @app_commands.command(
        name="removeignoredtopic",
        description="Allow a Holodex topic in future automatic summaries.",
    )
    @app_commands.describe(topic_id="The Holodex topic ID to allow.")
    @app_commands.default_permissions(manage_guild=True)
    async def removeignoredtopic(self, interaction: discord.Interaction, topic_id: str):
        """Append an allow decision for subsequently published videos.

        Reply privately with the activation time, existing state, or validation error.

        Args:
            interaction: Discord request used for the ephemeral response.
            topic_id: Holodex topic ID to allow.

        Raises:
            discord.HTTPException: If Discord cannot send the response.
            discord.InteractionResponded: If the interaction was already answered.
            pymongo.errors.PyMongoError: If the policy cannot be read or saved.
        """
        try:
            changed, policy = await set_auto_summary_topic_policy(
                interaction.guild_id, topic_id, ignored=False
            )
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        if not changed:
            await interaction.response.send_message(
                f"Topic `{policy.topic_id if policy else topic_id.strip()}` is already "
                "allowed for new videos.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"Topic `{policy.topic_id}` will be allowed for videos published after "
            f"<t:{int(policy.effective_at.timestamp())}:F>.",
            ephemeral=True,
        )

    @app_commands.command(
        name="listignoredtopics",
        description="List Holodex topics ignored by automatic summaries.",
    )
    async def listignoredtopics(self, interaction: discord.Interaction):
        """Report topics whose latest saved policy is to ignore them.

        Args:
            interaction: Discord request used for the ephemeral response.

        Raises:
            discord.HTTPException: If Discord cannot send the response.
            discord.InteractionResponded: If the interaction was already answered.
            pymongo.errors.PyMongoError: If policy history cannot be queried.
        """
        ignored = await get_ignored_auto_summary_topics(interaction.guild_id)
        if not ignored:
            await interaction.response.send_message(
                "No topics are ignored for automatic summaries.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            "Ignored auto-summary topics:\n"
            + "\n".join(f"- `{topic}`" for topic in ignored),
            ephemeral=True,
        )

    @app_commands.command(
        name="addchannel",
        description="Add a Vtuber channel to follow for automatic summaries.",
    )
    @app_commands.describe(
        channel_id="The Holodex/YouTube channel ID (e.g. UCQ0UDLQCjY0rmuxCDE38FGg)."
    )
    @app_commands.default_permissions(manage_guild=True)
    async def addchannel(self, interaction: discord.Interaction, channel_id: str):
        """Validate a Holodex channel and save its subscription for future streams.

        Report lookup failures and already-followed channels in the follow-up.

        Args:
            interaction: Discord request used to acknowledge the subscription.
            channel_id: Holodex or YouTube channel ID.

        Raises:
            discord.HTTPException: If deferral or the follow-up fails.
            discord.InteractionResponded: If the interaction was already answered.
            pymongo.errors.PyMongoError: If the subscription cannot be read or saved,
                except for handled duplicate inserts.
        """
        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            channel = await self.holodex.fetch_channel(channel_id)
        except ChannelNotFoundError:
            await send_limited(
                self.bot,
                interaction.followup.send,
                f"Channel '{channel_id}' was not found on Holodex.",
                ephemeral=True,
            )
            return
        except (TransientHolodexError, PermanentHolodexError) as exc:
            log_event(
                logger,
                logging.ERROR,
                "Error fetching channel %s: %s",
                channel_id,
                exc,
                channel_id=channel_id,
                error_type=type(exc).__name__,
            )
            channel = None

        if channel is None:
            await send_limited(
                self.bot,
                interaction.followup.send,
                f"An error occurred while fetching channel '{channel_id}' from Holodex.",
                ephemeral=True,
            )
            return

        refusal = self.channel_refusal(channel)
        if refusal is not None:
            await send_limited(
                self.bot, interaction.followup.send, refusal, ephemeral=True
            )
            return

        existing = await FollowedChannel.find_one(
            {"guild_id": interaction.guild_id, "channel_id": channel_id}
        )
        if existing:
            await send_limited(
                self.bot,
                interaction.followup.send,
                f"Channel **{channel.name}** (`{channel_id}`) is already being followed.",
                ephemeral=True,
            )
            return
        try:
            await FollowedChannel(
                guild_id=interaction.guild_id,
                channel_id=channel_id,
                name=channel.name,
                added_at=datetime.now(UTC),
            ).save()
        except DuplicateKeyError:
            await send_limited(
                self.bot,
                interaction.followup.send,
                f"Channel **{channel.name}** (`{channel_id}`) is already being followed.",
                ephemeral=True,
            )
            return
        await send_limited(
            self.bot,
            interaction.followup.send,
            f"Added channel **{channel.name}** (`{channel_id}`) for automatic summaries.",
            ephemeral=True,
        )

    @app_commands.command(
        name="removechannel",
        description="Stop following a channel for automatic summaries.",
    )
    @app_commands.describe(
        channel_id="The Holodex/YouTube channel ID to stop following."
    )
    @app_commands.default_permissions(manage_guild=True)
    async def removechannel(self, interaction: discord.Interaction, channel_id: str):
        """Unfollow a channel and delete its queued or ready-to-deliver automatic jobs.

        Args:
            interaction: Discord request used to confirm the removal or report a missing
                subscription.
            channel_id: Holodex or YouTube channel ID to unfollow.

        Raises:
            discord.HTTPException: If deferral or the follow-up fails.
            discord.InteractionResponded: If the interaction was already answered.
            pymongo.errors.PyMongoError: If MongoDB cannot read or delete the
                subscription or jobs.
        """
        await interaction.response.defer(thinking=True, ephemeral=True)
        result = await FollowedChannel.find_one(
            {"guild_id": interaction.guild_id, "channel_id": channel_id}
        )
        if result is None:
            await send_limited(
                self.bot,
                interaction.followup.send,
                f"Channel '{channel_id}' is not being followed.",
                ephemeral=True,
            )
            return
        await result.delete()
        await SummaryJob.find(
            {
                "guild_id": interaction.guild_id,
                "job_type": "auto",
                "channel_id": channel_id,
                "status": {
                    "$in": [JobStatus.QUEUED.value, JobStatus.READY_TO_DELIVER.value]
                },
            }
        ).delete()
        await send_limited(
            self.bot,
            interaction.followup.send,
            f"Removed channel '{channel_id}' and its pending videos.",
            ephemeral=True,
        )

    @app_commands.command(
        name="listchannels",
        description="List channels followed for automatic summaries.",
    )
    async def listchannels(self, interaction: discord.Interaction):
        """Report followed channels in Discord-sized response chunks.

        Args:
            interaction: Discord request used to send the list.

        Raises:
            discord.HTTPException: If deferral or a follow-up fails.
            discord.InteractionResponded: If the interaction was already answered.
            pymongo.errors.PyMongoError: If the subscription list cannot be loaded.
        """
        await interaction.response.defer(thinking=True, ephemeral=True)
        channels = await FollowedChannel.find(
            {"guild_id": interaction.guild_id}
        ).to_list()
        if not channels:
            await send_limited(
                self.bot,
                interaction.followup.send,
                "No channels are currently followed for automatic summaries.",
                ephemeral=True,
            )
            return
        lines = [f"**{channel.name}** (`{channel.channel_id}`)" for channel in channels]
        for chunk in split_message("Followed channels:\n" + "\n".join(lines)):
            await send_limited(
                self.bot, interaction.followup.send, chunk, ephemeral=True
            )
