"""Durable generation and Discord delivery for manual summary requests."""

import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from discord.ext import commands, tasks

from vsummary.model.channel import (
    JobStatus,
    ManualSummaryOperation,
    SummaryJob,
)
from vsummary.model.video import Topic
from vsummary.services.notebook_quota import NotebookQuotaExceeded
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
from vsummary.services.summary_jobs import SummaryJobService
from vsummary.services.summary_retry import delivery_failure, source_failure
from vsummary.settings import RuntimeConfig, Settings, runtime_config
from vsummary.util.discord import DISCORD_MESSAGE_LIMIT, send_limited
from vsummary.util.generic_media import (
    GenericMediaError,
    GenericMediaUnavailableError,
    inspect_generic_media,
)
from vsummary.util.summarizer import (
    PermanentSummaryError,
    TransientSummaryError,
    get_topic_details,
    get_topic_details_all,
    get_topic_list,
    retry_invalid_summary_response,
)
from vsummary.util.twitch import TwitchAudioError, TwitchAudioUnavailableError
from vsummary.util.video import VideoRef
from vsummary.util.video_metadata import (
    VideoMetadata,
    VideoMetadataError,
    get_video_metadata,
)
from vsummary.util.x_space import XSpaceAudioError, XSpaceAudioUnavailableError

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

    def cog_unload(self):
        """Cancel the manual worker loop when Discord unloads the cog."""
        self.worker_loop.cancel()

    async def close(self):
        """Request cancellation of the manual worker during application shutdown."""
        self.worker_loop.cancel()

    @tasks.loop(seconds=10)
    async def worker_loop(self):
        """Run one poll of the durable manual-job queue."""
        await self.process_due_jobs()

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
            ref: Normalized source reference, including the URL for generic media.
            operation: Topics, one topic detail, or all topic details.
            channel_id: Discord channel where the worker will deliver the result.
            requester_id: ID of the Discord user requesting the summary.
            topic_index: Zero-based index for a single-topic job, or ``None`` when
                omitted.

        Returns:
            Persisted manual job with any available display metadata.

        Raises:
            GenericMediaError: If generic media cannot be validated or inspected.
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
        """Claim due manual jobs and advance each independently.

        Log per-job failures and continue with the remaining claimed jobs.

        Raises:
            pymongo.errors.PyMongoError: If claiming due jobs fails.
            pydantic.ValidationError: If a claimed job fails model validation.
        """
        for job in await self._claim_due_jobs():
            try:
                await self._process(job)
            except Exception:
                logger.exception(
                    "Manual summary job crashed",
                    extra={"context": {"job_id": str(job.id)}},
                )

    async def _claim_due_jobs(self):
        """Claim due manual jobs and reclaim work with an expired or absent lease.

        Returns:
            Claimed jobs to generate or deliver.

        Raises:
            pymongo.errors.PyMongoError: If the claim operation fails.
            pydantic.ValidationError: If a claimed job fails model validation.
        """
        return await self.jobs.claim_due_jobs()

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

        Generate under the per-video lock. Convert an invalid topic index into a
        delivery message and route source failures through retry or terminal-notice
        handling.

        Args:
            job: Claimed job to populate with delivery chunks and generation state.

        Raises:
            UnsupportedVideoSource: If a metadata lookup cannot build a URL.
            pymongo.errors.PyMongoError: If job state cannot be persisted.
        """
        use_youtube_audio = job.source == "youtube" and job.youtube_audio_fallback
        if use_youtube_audio and not self.config.youtube_yt_dlp_fallback_enabled:
            job.last_error = "YouTube audio fallback is disabled."
            self.jobs.prepare_failure(job, job.last_error)
            self._release(job)
            await self._save(job)
            return
        generation_options = {"config": self.config}
        if use_youtube_audio:
            generation_options["use_youtube_audio"] = True
        ref = VideoRef(
            source=job.source,
            video_id=job.video_id,
            url=job.source_url,
        )
        metadata = self._stored_metadata(job)
        if job.operation != ManualSummaryOperation.TOPICS:
            metadata = metadata or await self._load_metadata(ref)
            if metadata is not None:
                job.title = metadata.title
                job.channel_name = metadata.channel_name

        async def generate_delivery_chunks():
            """Generate and format the output requested by the enclosing job.

            Returns:
                Discord-sized chunks containing the requested topics or details.

            Raises:
                IndexError: If a requested topic index is outside the generated list.
                SummaryServiceError: If generation fails with a classified summary
                    error.
                notebooklm.NotebookLMError: If a NotebookLM request fails.
                pymongo.errors.PyMongoError: If a cache read or write fails.
            """
            if job.operation == ManualSummaryOperation.TOPICS:
                topics = await get_topic_list(
                    self.bot.notebook_client, ref, **generation_options
                )
                pages = _format_topic_pages(topics)
                job.topic_count = len(topics)
                return pages
            if job.operation == ManualSummaryOperation.DETAIL_ONE:
                detail = await get_topic_details(
                    self.bot.notebook_client,
                    ref,
                    job.topic_index or 0,
                    **generation_options,
                )
                chunks, job.detail_headings = format_detail_chunks(
                    [self._as_topic(detail)], (job.topic_index or 0) + 1
                )
                return chunks

            details = await get_topic_details_all(
                self.bot.notebook_client, ref, **generation_options
            )
            chunks, job.detail_headings = format_detail_chunks(
                [self._as_topic(detail) for detail in details]
            )
            return chunks

        try:
            async with self.bot.video_work.for_video(ref):
                job.delivery_chunks = (
                    await generate_delivery_chunks()
                    if use_youtube_audio
                    else await retry_invalid_summary_response(
                        generate_delivery_chunks,
                        retries=self.config.invalid_summary_retries,
                    )
                )
        except NotebookQuotaExceeded as exc:
            await self._fail(job, exc)
            return
        except IndexError:
            job.delivery_chunks = [f"Invalid topic index: {(job.topic_index or 0) + 1}"]
        except (
            TwitchAudioUnavailableError,
            XSpaceAudioUnavailableError,
            GenericMediaUnavailableError,
        ) as exc:
            await self._fail(job, exc, permanent=True)
            return
        except (
            TwitchAudioError,
            XSpaceAudioError,
            GenericMediaError,
            TransientSummaryError,
        ) as exc:
            await self._fail(job, exc, allow_youtube_fallback=True)
            return
        except PermanentSummaryError as exc:
            await self._fail(job, exc, permanent=True)
            return
        except Exception as exc:  # noqa: BLE001 - source backends vary
            await self._fail(job, exc, allow_youtube_fallback=True)
            return
        job.status = JobStatus.READY_TO_DELIVER
        job.generated_at = datetime.now(UTC)
        job.delivery_chunk_index = 0
        job.last_error = None
        if not await self._save(job):
            job.claimed_by = None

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

    @staticmethod
    def _as_topic(detail) -> Topic:
        """Convert a generated detail mapping to a topic."""
        return Topic(name=detail["topic_name"], detail=detail["detail"])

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
        logger.error(
            "Manual summary failed: %s",
            exc,
            exc_info=(type(exc), exc, exc.__traceback__),
            extra={"context": {"source": job.source, "video_id": job.video_id}},
        )
        terminal = source_failure(
            job,
            exc,
            self.config,
            permanent=permanent,
            allow_youtube_fallback=allow_youtube_fallback,
        )
        if terminal:
            self.jobs.prepare_failure(
                job, f"Could not summarize the requested media: {str(exc)[:1500]}"
            )
        self._release(job)
        return await self._save(job)

    async def _delivery_failure(self, job, exc):
        """Record a delivery failure and save the updated state after releasing the lease.

        Args:
            job: Manual job with saved delivery progress.
            exc: Exception from the delivery attempt.

        Returns:
            Whether the resulting job state was saved while still owned.

        Raises:
            pymongo.errors.PyMongoError: If the save fails.
        """
        delivery_failure(job, exc, self.config)
        self._release(job)
        return await self._save(job)

    def _release(self, job):
        """Clear the in-memory claim on a manual job.

        Args:
            job: Job whose lease fields should be cleared.
        """
        SummaryJobService.release(job)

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


async def setup(bot):
    """Register and start the durable manual-summary cog.

    Args:
        bot: Discord bot receiving the worker cog.

    Raises:
        discord.ClientException: If the cog is already registered.
    """
    await bot.add_cog(ManualSummary(bot))
