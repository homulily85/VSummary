"""Slash commands for manual requests, queue inspection, and cache management."""

import logging

import discord
from bson import ObjectId
from discord import app_commands
from discord.ext import commands
from pymongo.errors import PyMongoError

from vsummary.model.channel import (
    JobStatus,
    ManualSummaryOperation,
    SummaryJob,
)
from vsummary.util.audio import MediaError
from vsummary.util.discord import send_limited, split_message
from vsummary.util.permissions import missing_permissions
from vsummary.util.video import (
    VIDEO_SOURCE_LABELS,
    UnsupportedVideoSource,
    VideoRef,
    build_video_url,
    parse_non_space_video_source,
)
from vsummary.util.video_cache import delete_cached_summary
from vsummary.util.x_space import (
    XPostWithoutSpaceError,
    XSpaceInput,
    XSpaceInputKind,
    XSpaceResolutionError,
    parse_x_space_input,
    resolve_parsed_x_space,
)

logger = logging.getLogger(__name__)

_CANCELLABLE_JOB_STATUSES = [
    JobStatus.QUEUED.value,
    JobStatus.GENERATING.value,
    JobStatus.READY_TO_DELIVER.value,
]
_ACTIVE_JOB_STATUSES = [*_CANCELLABLE_JOB_STATUSES, JobStatus.DELIVERING.value]


async def _resolve_x_status(x_input: XSpaceInput) -> VideoRef:
    """Resolve a status post to an archived Space or generic media.

    Args:
        x_input: Recognized X status URL, including its original URL.

    Returns:
        Reference for the archived Space, or a generic media reference if the post
            contains no Space.

    Raises:
        XSpaceResolutionError: If the post has a Space without a playable archive or the
            lookup fails.
        ValueError: If the original URL cannot be normalized for generic media.
    """
    try:
        return await resolve_parsed_x_space(x_input)
    except XPostWithoutSpaceError:
        return parse_non_space_video_source(x_input.original_url)


async def _resolve_manual_source(value: str) -> VideoRef:
    """Resolve user input to a reference suitable for creating a manual job.

    Verify an archived replay for Space links. A status post without a Space can proceed
    as generic media.

    Args:
        value: Media URL or bare YouTube video ID.

    Returns:
        Normalized source reference for the worker.

    Raises:
        ValueError: If local parsing rejects the media input.
        XSpaceResolutionError: If a recognized X link cannot be resolved to a usable
            replay.
    """
    x_input = parse_x_space_input(value)
    if x_input is None:
        return parse_non_space_video_source(value)
    if x_input.kind is XSpaceInputKind.STATUS:
        return await _resolve_x_status(x_input)
    return await resolve_parsed_x_space(x_input)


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
        return await _resolve_x_status(x_input)
    except XSpaceResolutionError as exc:
        raise XSpaceResolutionError(
            "Could not resolve this X post. Use the direct X Space URL "
            "to delete its cached summary."
        ) from exc


class Summarizer(commands.Cog):
    """Handle manual summary requests, queue inspection, and cache deletion."""

    def __init__(self, bot):
        """Initialize the slash-command cog.

        Args:
            bot: Discord bot providing the job worker, cache lock, and send limiter.
        """
        self.bot = bot

    async def _refuse_channel(
        self, interaction: discord.Interaction, *, opens_thread: bool
    ) -> bool:
        """Tell the user privately when results cannot be posted in this channel.

        Args:
            interaction: Deferred command with the bot's permissions in its channel.
            opens_thread: Whether the result may need a new thread.

        Returns:
            Whether the request was refused.

        Raises:
            discord.HTTPException: If the follow-up fails.
        """
        missing = missing_permissions(
            interaction.channel, interaction.app_permissions, opens_thread=opens_thread
        )
        if not missing:
            return False
        await send_limited(
            self.bot,
            interaction.followup.send,
            "I can't post results in this channel. Ask a server admin to give me: "
            f"{', '.join(missing)}.",
            ephemeral=True,
        )
        return True

    async def _confirm_queued(
        self,
        interaction: discord.Interaction,
        ref: VideoRef,
        result: str,
        *,
        busy: bool,
    ):
        """Privately confirm a queued request and explain a wait for a busy recording.

        Args:
            interaction: Deferred Discord request.
            ref: Requested recording.
            result: Queued output and its verb, such as ``topics are``.
            busy: Whether another job was using the recording.

        Raises:
            discord.HTTPException: If the follow-up fails.
        """
        message = (
            f"{VIDEO_SOURCE_LABELS[ref.source]} {result} queued and will be posted "
            "here."
        )
        if busy:
            message += (
                " Another job is using this recording, so yours will start after that "
                "one finishes."
            )
        await send_limited(self.bot, interaction.followup.send, message, ephemeral=True)

    @app_commands.command(name="topics", description="Get topic list from a video.")
    @app_commands.describe(
        video_url_or_id=(
            "A YouTube ID or a public URL for one finished video or audio item."
        )
    )
    async def topics(
        self,
        interaction: discord.Interaction,
        video_url_or_id: str,
    ):
        """Queue a topic-list request and acknowledge it privately.

        Report handled source errors in the private follow-up. The worker posts the
        topics publicly in the request channel.

        Args:
            interaction: Discord request carrying the channel and requester IDs.
            video_url_or_id: YouTube ID or public URL for a completed recording.

        Raises:
            discord.HTTPException: If deferral or the follow-up fails.
            discord.InteractionResponded: If the interaction was already answered.
            pymongo.errors.PyMongoError: If the job cannot be saved.
        """
        await interaction.response.defer(thinking=True, ephemeral=True)
        if await self._refuse_channel(interaction, opens_thread=False):
            return

        try:
            ref = await _resolve_manual_source(video_url_or_id)
            # Check first, because the worker may start this job before the reply.
            busy = (ref.source, ref.video_id) in self.bot.video_work.busy_videos()
            await self.bot.get_cog("ManualSummary").enqueue(
                guild_id=interaction.guild_id,
                ref=ref,
                operation=ManualSummaryOperation.TOPICS,
                channel_id=interaction.channel_id,
                requester_id=interaction.user.id,
            )
            await self._confirm_queued(interaction, ref, "topics are", busy=busy)
        except (
            UnsupportedVideoSource,
            XSpaceResolutionError,
            MediaError,
        ) as exc:
            await send_limited(
                self.bot, interaction.followup.send, str(exc), ephemeral=True
            )

    @app_commands.command(
        name="detail", description="Get details about a specific topic in the video."
    )
    @app_commands.describe(
        video_url_or_id="A YouTube ID or a public URL for a finished video or an audio item.",
        topic_index="The index of the topic to get details for (1-based).",
    )
    async def detail(
        self,
        interaction: discord.Interaction,
        video_url_or_id: str,
        topic_index: int | None = None,
    ):
        """Queue a single-topic explanation or all topic details.

        Convert a supplied one-based index before enqueuing. Report handled source
        errors in the private follow-up. The worker posts the details publicly in the
        request channel.

        Args:
            interaction: Discord request carrying the channel and requester IDs.
            video_url_or_id: YouTube ID or public URL for a completed recording.
            topic_index: Optional one-based topic index. When omitted, request every
                topic.

        Raises:
            discord.HTTPException: If deferral or the follow-up fails.
            discord.InteractionResponded: If the interaction was already answered.
            pydantic.ValidationError: If the converted topic index fails job validation.
            pymongo.errors.PyMongoError: If the job cannot be saved.
        """
        await interaction.response.defer(thinking=True, ephemeral=True)
        if await self._refuse_channel(interaction, opens_thread=topic_index is None):
            return

        try:
            ref = await _resolve_manual_source(video_url_or_id)
            operation = (
                ManualSummaryOperation.DETAIL_ALL
                if topic_index is None
                else ManualSummaryOperation.DETAIL_ONE
            )
            # Check first, because the worker may start this job before the reply.
            busy = (ref.source, ref.video_id) in self.bot.video_work.busy_videos()
            await self.bot.get_cog("ManualSummary").enqueue(
                guild_id=interaction.guild_id,
                ref=ref,
                operation=operation,
                topic_index=None if topic_index is None else topic_index - 1,
                channel_id=interaction.channel_id,
                requester_id=interaction.user.id,
            )
            await self._confirm_queued(interaction, ref, "summary is", busy=busy)
        except (
            UnsupportedVideoSource,
            XSpaceResolutionError,
            MediaError,
        ) as exc:
            await send_limited(
                self.bot, interaction.followup.send, str(exc), ephemeral=True
            )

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

    @app_commands.command(
        name="canceljob", description="Cancel a summary job before delivery starts."
    )
    @app_commands.describe(job_id="The job ID shown in /queue.")
    async def canceljob(self, interaction: discord.Interaction, job_id: str):
        """Cancel one of this server's jobs before its delivery starts."""
        await interaction.response.defer(thinking=True, ephemeral=True)
        job_id = job_id.strip()
        if not ObjectId.is_valid(job_id):
            await send_limited(
                self.bot,
                interaction.followup.send,
                "Enter a job ID shown by /queue.",
                ephemeral=True,
            )
            return

        object_id = ObjectId(job_id)
        try:
            # Revoke any worker lease so it cannot renew or overwrite cancellation.
            result = await SummaryJob.get_pymongo_collection().update_one(
                {
                    "_id": object_id,
                    "guild_id": interaction.guild_id,
                    "status": {"$in": _CANCELLABLE_JOB_STATUSES},
                },
                {
                    "$set": {
                        "status": JobStatus.CANCELLED.value,
                        "claimed_by": None,
                        "claimed_at": None,
                        "lease_expires_at": None,
                    }
                },
            )
        except PyMongoError:
            logger.exception(
                "Could not confirm cancellation for summary job %s.", object_id
            )
            message = "Could not confirm whether the job was cancelled. Check /queue."
        else:
            message = (
                f"Cancelled job `{object_id}`."
                if result.matched_count
                else "That job is no longer pending."
            )
        await send_limited(self.bot, interaction.followup.send, message, ephemeral=True)

    @app_commands.command(name="queue", description="List videos awaiting a summary.")
    async def queue(self, interaction: discord.Interaction):
        """Report this server's active jobs in next-attempt order.

        Show each job's ID, title or video ID, source URL, status, and next-attempt
        time. Discord renders timestamps in each viewer's timezone. Split long
        responses into Discord-sized chunks.

        Args:
            interaction: Discord request used to report the queue.

        Raises:
            discord.HTTPException: If deferral or a follow-up fails.
            discord.InteractionResponded: If the interaction was already answered.
            pymongo.errors.PyMongoError: If MongoDB cannot read the queue.
            UnsupportedVideoSource: If a stored job cannot be turned into a media URL.
        """
        await interaction.response.defer(thinking=True, ephemeral=True)
        query = {
            "guild_id": interaction.guild_id,
            "status": {"$in": _ACTIVE_JOB_STATUSES},
        }
        jobs = await SummaryJob.find(query).to_list()
        if not jobs:
            await send_limited(
                self.bot,
                interaction.followup.send,
                "The queue is empty.",
                ephemeral=True,
            )
            return

        jobs.sort(key=lambda job: job.next_attempt_at)
        lines = ["Active jobs:"]
        for index, job in enumerate(jobs, start=1):
            kind = "Auto" if job.job_type == "auto" else "Manual"
            title = job.title or job.video_id
            url = build_video_url(
                VideoRef(source=job.source, video_id=job.video_id, url=job.source_url)
            )
            status = job.status.value.replace("_", " ").capitalize()
            timestamp = discord.utils.format_dt(job.next_attempt_at, "S")
            lines.append(
                f"{index}. **{kind}:** {title} — <{url}> — **{status}** — {timestamp}"
                f" — ID `{job.id}`"
            )

        for chunk in split_message("\n".join(lines)):
            await send_limited(
                self.bot, interaction.followup.send, chunk, ephemeral=True
            )


async def setup(bot):
    """Register the manual request and cache-management commands.

    Args:
        bot: Discord bot receiving the cog.

    Raises:
        discord.ClientException: If the cog is already registered.
    """
    await bot.add_cog(Summarizer(bot))
