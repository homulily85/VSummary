"""Durable generation and Discord delivery for manual summary requests."""

import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING

from discord.ext import commands, tasks

from vsummary.model.channel import (
    JobStatus,
    ManualSummaryOperation,
    SummaryJob,
)
from vsummary.model.video import Topic
from vsummary.services.notebook_login import (
    GenerationDeferred,
    NotebookLoginExpired,
)
from vsummary.services.result_cards import (
    escape_display_text,
    format_detail_chunks,
    resolve_detail_destination,
    send_card,
    send_detail_card,
    short_label,
    topic_count_label,
    utf16_length,
    video_embed,
    video_title,
    video_url,
)
from vsummary.services.summary_generation import generate_for_job
from vsummary.services.summary_jobs import SummaryJobService
from vsummary.services.summary_retry import AudioFallbackDisabledError
from vsummary.settings import RuntimeConfig, Settings, runtime_config
from vsummary.util.discord import DISCORD_MESSAGE_LIMIT, send_limited
from vsummary.util.generic_media import inspect_generic_media
from vsummary.util.summarizer import (
    SummaryRefused,
    get_topic_details,
    get_topic_details_all,
    get_topic_list,
    has_saved_result,
)
from vsummary.util.video import VideoRef
from vsummary.util.video_metadata import (
    VideoMetadata,
    VideoMetadataError,
    get_video_metadata,
)
from vsummary.util.video_work import VideoWorkCoordinator

if TYPE_CHECKING:
    from vsummary.bot import Bot

logger = logging.getLogger(__name__)

_TOPICS_PER_PAGE = 10
# Leave room for the title, channel name, page number, and help in plain text.
_TOPIC_PAGE_BODY_LIMIT = 1400
_DETAIL_HELP = "Use `/detail <URL> <number>` to open a topic."


def _format_topic_pages(topics: Sequence[Topic]) -> list[str]:
    """Group complete, continuously numbered topic rows into message bodies."""
    pages: list[str] = []
    rows: list[str] = []
    page_length = 0
    for index, topic in enumerate(topics, start=1):
        name = escape_display_text(" ".join(topic.name.split()))
        row = f"**{index}.** {name}"
        row_length = utf16_length(row) + 1  # Include room for a line break.
        if rows and (
            len(rows) == _TOPICS_PER_PAGE
            or page_length + row_length > _TOPIC_PAGE_BODY_LIMIT
        ):
            pages.append("\n".join(rows))
            rows = []
            page_length = 0
        page_length += row_length
        rows.append(row)
    if rows:
        pages.append("\n".join(rows))
    return pages


class ManualSummary(commands.Cog):
    """Run manual video requests independently of expiring Discord interactions."""

    def __init__(
        self, bot: "Bot", *, settings: Settings | None = None, start_worker: bool = True
    ):
        """Configure the worker and optionally start its polling loop.

        Args:
            bot: Discord bot providing NotebookLM, video locks, and delivery services.
            settings: Settings override. When omitted, use the bot's settings.
            start_worker: Whether to start polling immediately.

        Raises:
            RuntimeError: If polling is started without a running event loop.
        """
        self.bot = bot
        self.settings = settings if settings is not None else bot.settings
        self.worker_id = uuid.uuid4().hex
        if start_worker:
            self.worker_loop.start()

    @property
    def jobs(self):
        """Job service for the manual worker's identity and current runtime configuration."""
        return SummaryJobService("manual", self.worker_id, self.config, logger)

    @property
    def config(self) -> RuntimeConfig:
        """Effective operational settings for the worker, including runtime defaults."""
        return runtime_config(self.settings)

    @property
    def video_work(self) -> VideoWorkCoordinator:
        """Per-video locks that keep two jobs from generating the same video."""
        return self.bot.video_work

    def cog_unload(self):
        """Cancel the manual worker loop when Discord unloads the cog."""
        self.worker_loop.cancel()

    async def close(self):
        """Stop the worker at shutdown and release its job for the next start."""
        # Cancel first, so the worker cannot claim or save anything after the release.
        self.worker_loop.cancel()
        await self.jobs.release_claims()

    @tasks.loop(seconds=10)
    async def worker_loop(self):
        """Run one poll of the durable manual-job queue, logging any failure."""
        # discord.py ends a loop for good when most errors escape it.
        try:
            await self.process_due_jobs()
        except Exception:
            logger.exception(
                "Could not process manual jobs; trying again at the next poll"
            )

    @worker_loop.before_loop
    async def before_worker_loop(self):
        """Wait for Discord readiness before the first manual-job poll."""
        await self.bot.wait_until_ready()
        logger.info(
            "Manual summary worker ready",
            extra={"context": {"worker_id": self.worker_id}},
        )

    async def enqueue(
        self,
        *,
        guild_id: int,
        ref: VideoRef,
        operation: ManualSummaryOperation,
        channel_id: int,
        requester_id: int,
        topic_index: int | None = None,
    ) -> SummaryJob:
        """Inspect media metadata and save a manual job that is due immediately.

        Missing metadata for dedicated sources is logged and the job can proceed.
        Generic URLs are inspected before any job is saved.

        Args:
            guild_id: Discord server where the summary was requested.
            ref: Normalized source reference, including the URL for generic media.
            operation: Topics, one topic detail, or all topic details.
            channel_id: Discord channel where the worker will deliver the result.
            requester_id: ID of the Discord user requesting the summary.
            topic_index: Zero-based index for a single-topic job, or ``None`` when
                omitted.

        Returns:
            Persisted manual job with any available display metadata.

        Raises:
            MediaError: If generic media cannot be validated or inspected.
            UnsupportedVideoSource: If the reference cannot be turned into a supported
                URL.
            pydantic.ValidationError: If the proposed job does not pass model
                validation.
            pymongo.errors.PyMongoError: If the job cannot be saved.
        """
        metadata = (
            await inspect_generic_media(ref)
            if ref.source == "yt_dlp"
            else await self._load_metadata(ref)
        )
        job = SummaryJob(
            guild_id=guild_id,
            job_type="manual",
            source=ref.source,
            video_id=ref.video_id,
            source_url=ref.url,
            title=metadata.title if metadata else None,
            channel_name=metadata.channel_name if metadata else None,
            operation=operation,
            topic_index=topic_index,
            discord_channel_id=channel_id,
            requester_id=requester_id,
            next_attempt_at=datetime.now(UTC),
        )
        await job.save()
        return job

    async def process_due_jobs(self):
        """Claim and advance due manual jobs one at a time.

        A job stays queued until its turn. Log per-job failures and continue.

        Raises:
            pymongo.errors.PyMongoError: If claiming due jobs fails.
        """
        while (job := await self._claim_next_job()) is not None:
            try:
                await self._process(job)
            except Exception:
                logger.exception(
                    "Manual summary job crashed",
                    extra={"context": {"job_id": str(job.id)}},
                )

    async def _claim_next_job(self):
        """Claim the next manual job, including one with an expired or absent lease.

        Leave jobs queued while the automatic worker uses their video, so they do not
        hold up requests for other videos.

        Returns:
            Claimed job to generate or deliver, or ``None`` if none is due.

        Raises:
            pymongo.errors.PyMongoError: If the claim operation fails.
        """
        return await self.jobs.claim_next_job(self.video_work.busy_videos())

    async def _process(self, job):
        """Advance one manual job under a renewable lease.

        Generate output for a job in the generation phase. Deliver the saved payload if
        the job is ready and still owned by this worker.

        Args:
            job: Claimed manual job.

        Raises:
            LeaseLostError: If the lease heartbeat interrupts processing.
            pymongo.errors.PyMongoError: If job state cannot be persisted.
        """
        async with self.jobs.maintain_lease(job):
            if job.status == JobStatus.GENERATING:
                await self._generate(job)
            if (
                job.status in {JobStatus.READY_TO_DELIVER, JobStatus.DELIVERING}
                and job.claimed_by == self.worker_id
            ):
                await self._deliver(job)

    async def _generate(self, job: SummaryJob):
        """Build and save the manual job's Discord delivery payload.

        Args:
            job: Claimed job to populate with delivery chunks and generation state.

        Raises:
            pymongo.errors.PyMongoError: If job state cannot be persisted.
        """

        async def prepare(ref: VideoRef) -> bool:
            """Load the display metadata that detail cards need."""
            if job.operation != ManualSummaryOperation.TOPICS:
                metadata = self._stored_metadata(job) or await self._load_metadata(ref)
                if metadata is not None:
                    job.title = metadata.title
                    job.channel_name = metadata.channel_name
            return True

        async def build(ref: VideoRef, **options) -> list[str]:
            """Generate the requested chunks, or explain an invalid topic number."""
            try:
                return await self._build_chunks(job, ref, **options)
            except IndexError:
                return [f"Invalid topic index: {(job.topic_index or 0) + 1}"]

        chunks = await generate_for_job(
            job,
            build,
            self._fail,
            config=self.config,
            video_work=self.video_work,
            prepare=prepare,
        )
        if chunks is None:
            return
        job.delivery_chunks = chunks
        job.delivery_chunk_index = 0
        self.jobs.mark_generated(job)
        if not await self._save(job):
            job.claimed_by = None

    async def _before_notebook(self, job: SummaryJob) -> None:
        """Ask the server policy to approve NotebookLM work for a job.

        Raises:
            GenerationDeferred: If the job must wait.
        """
        await self.bot.policy.before_generation(job)

    async def _build_chunks(
        self, job: SummaryJob, ref: VideoRef, **options
    ) -> list[str]:
        """Generate and format the output requested by a manual job.

        Args:
            job: Manual job whose topic count or detail headings are updated.
            ref: Media reference to summarize.
            **options: Source options passed to the summary functions.

        Returns:
            Discord-sized chunks containing the topics or details.

        Raises:
            IndexError: If the requested topic does not exist.
            SummaryServiceError: If generation fails with a classified summary error.
            MediaError: If audio for an upload cannot be prepared.
            notebooklm.NotebookLMError: If a NotebookLM request fails.
            pymongo.errors.PyMongoError: If a cache read or write fails.
        """
        client = self.bot.notebook_client
        options["config"] = self.config
        options["before_notebook"] = partial(self._before_notebook, job)
        options["content_rules"] = self.bot.policy.content_rules
        if job.operation == ManualSummaryOperation.TOPICS:
            topics = await get_topic_list(client, ref, **options)
            pages = _format_topic_pages(topics)
            job.topic_count = len(topics)
            return pages
        first_number = 1
        if job.operation == ManualSummaryOperation.DETAIL_ONE:
            topic_index = job.topic_index or 0
            first_number = topic_index + 1
            topics = [await get_topic_details(client, ref, topic_index, **options)]
        else:
            topics = await get_topic_details_all(client, ref, **options)
        chunks, job.detail_headings = format_detail_chunks(topics, first_number)
        return chunks

    async def _deliver(self, job: SummaryJob):
        """Deliver saved chunks to the originating Discord channel.

        Render topic pages and details as embeds and checkpoint each delivered one.
        Post the details of several topics in a thread when Discord allows it. Keep
        the saved text path for legacy results and failure notices.

        Args:
            job: Manual job with its saved delivery payload and destination.

        Returns:
            Whether delivery and final persistence both succeeded.

        Raises:
            pymongo.errors.PyMongoError: If a job checkpoint cannot be saved.
        """
        topic_count = (
            job.topic_count
            if job.operation == ManualSummaryOperation.TOPICS and not job.failure_notice
            else None
        )
        has_cards = bool(job.detail_headings) and not job.failure_notice

        async def resolve_channel():
            """Resolve the destination for the enclosing job.

            Returns:
                Cached or fetched Discord channel, or the thread for its details.

            Raises:
                discord.HTTPException: If a channel is absent from the cache and the
                    fetch fails, or the thread cannot be opened.
                LeaseLostError: If another worker owns the job.
            """
            channel = self.bot.get_channel(
                job.discord_channel_id
            ) or await self.bot.fetch_channel(job.discord_channel_id)
            if has_cards and job.operation == ManualSummaryOperation.DETAIL_ALL:
                return await resolve_detail_destination(
                    self.bot, channel, job, self._save
                )
            return channel

        async def send(channel, chunk):
            """Send one manual-job chunk through the shared rate limiter.

            Args:
                channel: Resolved Discord destination.
                chunk: Saved text or a page of topic rows.

            Raises:
                discord.HTTPException: If Discord cannot send the chunk.
            """
            if topic_count is not None:
                await self._send_topic_page(channel, job, chunk, topic_count)
                return
            if has_cards:
                await send_detail_card(self.bot, channel, job, chunk)
                return
            if (
                job.operation == ManualSummaryOperation.TOPICS
                and job.delivery_chunk_index == 0
                and not job.failure_notice
            ):
                with_intro = "Here are the topics mentioned in the video:\n" + chunk
                if utf16_length(with_intro) <= DISCORD_MESSAGE_LIMIT:
                    chunk = with_intro
            await send_limited(self.bot, channel.send, chunk)

        return await self.jobs.deliver(
            job,
            resolve_channel,
            send,
            self._save,
            checkpoint_each_chunk=topic_count is not None or has_cards,
        )

    async def _send_topic_page(
        self, channel, job: SummaryJob, rows: str, topic_count: int
    ) -> None:
        """Post one saved topics page as an embed or a bounded text message."""
        page = job.delivery_chunk_index + 1
        page_count = len(job.delivery_chunks)
        footer = topic_count_label(topic_count)
        if page_count > 1:
            footer = f"Page {page}/{page_count} · {footer}"
        # Only the last page explains how to open a topic.
        help_text = _DETAIL_HELP if page == page_count else ""

        title = video_title(job)
        embed = video_embed(job, title, f"{rows}\n\n{help_text}".rstrip(), footer)

        header = f"**{escape_display_text(title)}**"
        if channel_name := short_label(job.channel_name, 80):
            header += f"\nChannel: {escape_display_text(channel_name)}"
        body = f"\n\n{rows}\n\n{footer}\n{help_text}".rstrip()
        source = f"\n<{video_url(job)}>"
        if utf16_length(header + source + body) <= DISCORD_MESSAGE_LIMIT:
            header += source
        await send_card(self.bot, channel, embed, header + body)

    async def _fail(self, job, exc, *, permanent=False, allow_youtube_fallback=False):
        """Record a source failure, schedule the next action, and release the lease.

        Args:
            job: Manual job whose generation failed.
            exc: Exception to log and record.
            permanent: Whether to prepare a terminal notice immediately.
            allow_youtube_fallback: Whether an exhausted native attempt may switch to
                audio.

        Returns:
            Whether the resulting job state was saved while still owned.

        Raises:
            pymongo.errors.PyMongoError: If the save fails.
        """
        # The expired login has already been reported once for all jobs.
        if isinstance(exc, (AudioFallbackDisabledError, NotebookLoginExpired)):
            notice = str(exc)
        elif isinstance(exc, (GenerationDeferred, SummaryRefused)):
            notice = str(exc)
            logger.info(
                "Manual summary %s: %s",
                "refused" if isinstance(exc, SummaryRefused) else "postponed",
                exc,
                extra={"context": {"source": job.source, "video_id": job.video_id}},
            )
        else:
            notice = f"Could not summarize the requested media: {str(exc)[:1500]}"
            logger.error(
                "Manual summary failed: %s",
                exc,
                exc_info=exc,
                extra={"context": {"source": job.source, "video_id": job.video_id}},
            )
        return await self.jobs.fail_generation(
            job,
            exc,
            lambda: notice,
            self._save,
            permanent=permanent,
            allow_youtube_fallback=allow_youtube_fallback,
        )

    @staticmethod
    def _stored_metadata(job: SummaryJob) -> VideoMetadata | None:
        """Recover display metadata already saved with a job.

        Args:
            job: Manual job with an optional title and channel name.

        Returns:
            Metadata with the saved title and optional channel, or ``None`` without a
                title.
        """
        title = job.title
        channel_name = job.channel_name
        if isinstance(title, str) and title:
            return VideoMetadata(
                title=title,
                channel_name=channel_name
                if isinstance(channel_name, str) and channel_name
                else None,
            )
        return None

    async def _load_metadata(self, ref: VideoRef) -> VideoMetadata | None:
        """Look up display metadata for a dedicated media source.

        Args:
            ref: Media reference to inspect with yt-dlp.

        Returns:
            Video metadata, or ``None`` if yt-dlp cannot provide the required fields.

        Raises:
            UnsupportedVideoSource: If the reference cannot be turned into a URL.
        """
        try:
            return await get_video_metadata(ref)
        except VideoMetadataError as exc:
            logger.warning(
                "Could not load manual summary metadata: %s",
                exc,
                exc_info=(type(exc), exc, exc.__traceback__),
                extra={"context": {"source": ref.source, "video_id": ref.video_id}},
            )
            return None

    async def _save(self, job):
        """Persist a manual job through the ownership filter.

        Args:
            job: Job state to save.

        Returns:
            Whether the worker still matched the claim and saved the job.

        Raises:
            pymongo.errors.PyMongoError: If the save fails.
        """
        return await self.jobs.save_owned(job)


class SavedSummaries(ManualSummary):
    """Answer requests whose results are already saved while other videos are summarized.

    This worker never uses NotebookLM, so its jobs are short. ``ManualSummary`` may also
    take such a job when it is free.
    """

    @property
    def video_work(self) -> VideoWorkCoordinator:
        """Separate locks, because reading saved results need not wait for the video."""
        return self._video_work

    def __init__(self, bot: "Bot", **options):
        """Configure the worker like ``ManualSummary``, with its own identity."""
        self._video_work = VideoWorkCoordinator()
        super().__init__(bot, **options)

    async def _claim_next_job(self):
        """Claim the longest-due queued job whose result is saved.

        Raises:
            pymongo.errors.PyMongoError: If a job or the cache cannot be read, or the
                claim fails.
        """
        return await self.jobs.claim_queued_job(self._has_saved_result)

    async def _has_saved_result(self, job: SummaryJob) -> bool:
        """Tell whether the cache has everything a job needs."""
        ref = VideoRef(source=job.source, video_id=job.video_id, url=job.source_url)
        return await has_saved_result(
            ref, job.operation, job.topic_index, config=self.config
        )

    async def _before_notebook(self, job: SummaryJob) -> None:
        """Return a job to the queue if its saved result was deleted meanwhile.

        Raises:
            GenerationDeferred: Always.
        """
        raise GenerationDeferred(
            "The saved result was deleted",
            datetime.now(UTC) + timedelta(seconds=10),
        )


async def setup(bot):
    """Register and start the workers for new and for saved summaries.

    Args:
        bot: Discord bot receiving the worker cogs.

    Raises:
        discord.ClientException: If a cog is already registered.
    """
    await bot.add_cog(ManualSummary(bot))
    await bot.add_cog(SavedSummaries(bot))
