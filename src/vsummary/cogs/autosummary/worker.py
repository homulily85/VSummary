"""Generate and deliver queued automatic summaries."""

import logging
import uuid
from typing import TYPE_CHECKING

from vsummary.logging import log_event
from vsummary.model.channel import (
    JobStatus,
    SummaryJob,
)
from vsummary.services.notebook_quota import NotebookQuotaExceeded
from vsummary.services.result_cards import (
    format_detail_chunks,
    resolve_detail_destination,
    send_detail_card,
)
from vsummary.services.summary_generation import generate_for_job
from vsummary.services.summary_jobs import SummaryJobService
from vsummary.services.summary_retry import AudioFallbackDisabledError
from vsummary.settings import (
    RuntimeConfig,
    runtime_config,
)
from vsummary.util.auto_summary_topics import (
    policy_ignores_video,
)
from vsummary.util.discord import send_limited
from vsummary.util.permissions import (
    bot_permissions,
    in_configured_server,
    missing_permissions,
)
from vsummary.util.summarizer import (
    PermanentSummaryError,
    TransientSummaryError,
)

if TYPE_CHECKING:
    from vsummary.bot import Bot

logger = logging.getLogger(__name__)


class AutoSummaryWorker:
    """Advance automatic jobs through generation and delivery.

    Jobs are claimed with a renewable lease and use separate generation and delivery
    phases so a Discord outage never repeats expensive NotebookLM work.
    """

    def __init__(self, bot: "Bot"):
        """Configure the worker with a new identity.

        Args:
            bot: Discord bot providing Holodex, NotebookLM, and shared delivery
                services.
        """
        self.bot = bot
        self.settings = bot.settings
        self.holodex = bot.holodex
        self.summary_service = bot.summary_service
        self.worker_id = uuid.uuid4().hex

    @property
    def jobs(self):
        """Job service bound to the automatic worker's identity and runtime settings."""
        return SummaryJobService("auto", self.worker_id, self.config, logger)

    @property
    def config(self) -> RuntimeConfig:
        """Effective operational settings for generation and delivery."""
        return runtime_config(self.settings)

    async def process_due_videos(self):
        """Advance due automatic jobs when the delivery channel is available.

        Log failures from individual jobs and continue processing the rest.

        Raises:
            pymongo.errors.PyMongoError: If claiming due jobs fails.
            pydantic.ValidationError: If a claimed job fails model validation.
        """
        if await self._get_auto_summary_channel() is None:
            return
        due = await self._claim_due_jobs()
        for job in due:
            try:
                await self._process_pending_video(job)
            except Exception:
                logger.exception(
                    "Failed to process summary job %s",
                    job.video_id,
                    extra={"context": self._job_context(job)},
                )

    async def _claim_due_jobs(self):
        """Claim due automatic jobs and reclaim active work with missing or expired leases.

        Returns:
            Claimed jobs to generate or deliver.

        Raises:
            pymongo.errors.PyMongoError: If the claim operation fails.
            pydantic.ValidationError: If a claimed job fails model validation.
        """
        return await self.jobs.claim_due_jobs()

    async def _process_pending_video(self, job):
        """Advance one automatic job under a renewable lease.

        Attempt delivery after successful generation or when the job already has output
        ready.

        Args:
            job: Claimed automatic job.

        Raises:
            LeaseLostError: If the lease heartbeat interrupts processing.
            pymongo.errors.PyMongoError: If job state cannot be persisted.
        """
        async with self.jobs.maintain_lease(job):
            if job.status in {
                JobStatus.QUEUED,
                JobStatus.GENERATING,
            } and not await self._generate_for_job(job):
                return
            if job.status in {JobStatus.READY_TO_DELIVER, JobStatus.DELIVERING}:
                await self._deliver_for_job(job)

    async def _generate_for_job(self, job: SummaryJob):
        """Prepare and save the topic details required for automatic delivery.

        Reuse saved details. When generating, refresh the Holodex topic, cancel jobs
        excluded by policy, and coordinate through the per-video lock. Route generation
        failures through retry or notice handling.

        Args:
            job: Automatic job in the generation phase.

        Returns:
            ``True`` if the ready-to-deliver state was saved, otherwise ``False``.

        Raises:
            pymongo.errors.PyMongoError: If a job checkpoint cannot be saved.
        """
        if not job.summary_details:
            details = await generate_for_job(
                job,
                self.summary_service.summarize,
                self._fail,
                config=self.config,
                video_work=self.bot.video_work,
                prepare=lambda _: self._topic_is_allowed(job),
            )
            if details is None:
                return False
            job.summary_details = details

        self.jobs.mark_generated(job)
        saved = await self._save_item(job)
        if saved:
            log_event(
                logger,
                logging.INFO,
                "Generated summary for %s.",
                job.video_id,
                **self._job_context(job),
            )
        return saved

    async def _topic_is_allowed(self, job: SummaryJob) -> bool:
        """Refresh the video's topic and cancel the job if the topic is ignored.

        Args:
            job: Automatic job about to generate its summary.

        Returns:
            Whether generation may continue.

        Raises:
            pymongo.errors.PyMongoError: If the policy cannot be read or the
                cancellation cannot be saved.
        """
        topic_id = await self._refresh_video_topic(job)
        if topic_id is None or not await policy_ignores_video(
            topic_id, job.available_at
        ):
            return True
        job.status = JobStatus.CANCELLED
        job.last_error = None
        self.jobs.release(job)
        if await self._save_item(job):
            log_event(
                logger,
                logging.INFO,
                "Cancelled auto-summary for ignored video %s (topic %s).",
                job.video_id,
                topic_id,
                **self._job_context(job, topic_id=topic_id),
            )
        return False

    async def _refresh_video_topic(self, job: SummaryJob) -> str | None:
        """Try twice to refresh the video's Holodex topic.

        Log lookup failures and let generation proceed with an unknown topic if neither
        attempt supplies one.

        Args:
            job: Automatic job whose YouTube video is looked up.

        Returns:
            Holodex topic ID, or ``None`` if unavailable.
        """
        for attempt in (1, 2):
            try:
                topic_id = await self.holodex.get_video_topic(job.video_id)
                if topic_id is not None:
                    return topic_id
                log_event(
                    logger,
                    logging.INFO,
                    "Holodex topic is unavailable for video %s (attempt %s/2).",
                    job.video_id,
                    attempt,
                    **self._job_context(job, attempt=attempt),
                )
            except Exception as exc:  # noqa: BLE001 - lookup failure must not block generation
                log_event(
                    logger,
                    logging.WARNING,
                    "Could not refresh Holodex topic for video %s (attempt %s/2): %s",
                    job.video_id,
                    attempt,
                    exc,
                    **self._job_context(
                        job, attempt=attempt, error_type=type(exc).__name__
                    ),
                )
        return None

    async def _deliver_for_job(self, job):
        """Render missing cards and deliver the remaining automatic summary payload.

        Post an overview in the configured channel and the topics in its thread when
        Discord allows it. Send failure notices and text saved by earlier versions
        unchanged.

        Args:
            job: Automatic job with stored topic details or previously rendered chunks.

        Returns:
            Whether delivery and final persistence both succeeded.

        Raises:
            pymongo.errors.PyMongoError: If a job checkpoint cannot be saved.
        """
        if not job.delivery_chunks:
            job.delivery_chunks, job.detail_headings = format_detail_chunks(
                job.summary_details
            )
            job.delivery_chunk_index = 0
        has_cards = bool(job.detail_headings) and not job.failure_notice

        async def resolve_channel():
            """Resolve the configured channel, or the thread for its topic cards.

            Raises:
                discord.HTTPException: If the overview or thread cannot be created.
                LeaseLostError: If another worker owns the job.
            """
            channel = await self._get_auto_summary_channel()
            if channel is None or not has_cards:
                return channel
            return await resolve_detail_destination(
                self.bot, channel, job, self._save_item
            )

        async def send(channel, chunk):
            """Send one automatic-job chunk through the shared rate limiter.

            Args:
                channel: Resolved Discord destination.
                chunk: Saved summary or failure-notice text.

            Raises:
                discord.HTTPException: If Discord cannot send the chunk.
            """
            if has_cards:
                await send_detail_card(self.bot, channel, job, chunk)
                return
            await send_limited(self.bot, channel.send, chunk)

        return await self.jobs.deliver(
            job,
            resolve_channel,
            send,
            self._save_item,
            checkpoint_each_chunk=has_cards,
        )

    async def _fail(
        self,
        job: SummaryJob,
        exc: Exception,
        *,
        permanent: bool = False,
        allow_youtube_fallback: bool = False,
    ) -> bool:
        """Log a generation failure and schedule the job's next action.

        Args:
            job: Automatic job whose generation failed.
            exc: Error to log and record.
            permanent: Whether to prepare a notice immediately.
            allow_youtube_fallback: Whether exhausted native attempts may switch to
                audio.

        Returns:
            Whether the resulting job state was saved while still owned.

        Raises:
            pymongo.errors.PyMongoError: If the save fails.
        """
        if not isinstance(exc, (NotebookQuotaExceeded, AudioFallbackDisabledError)):
            if isinstance(exc, PermanentSummaryError):
                level, text = logging.WARNING, "Permanent summary source failure for %s"
            elif isinstance(exc, TransientSummaryError):
                level, text = logging.WARNING, "Transient summary source failure for %s"
            else:
                level, text = logging.ERROR, "Unexpected summary error for %s"
            logger.log(
                level,
                text,
                job.video_id,
                exc_info=exc,
                extra={"context": self._job_context(job)},
            )
        return await self.jobs.fail_generation(
            job,
            exc,
            lambda: self._failure_message(job),
            self._save_item,
            permanent=permanent,
            allow_youtube_fallback=allow_youtube_fallback,
        )

    def _failure_message(self, job: SummaryJob):
        """Format a notice describing a generation failure and the attempted source modes.

        Args:
            job: Job carrying the video metadata, latest error, and retry history.

        Returns:
            Discord message with the video heading and the failure description.
        """
        if job.youtube_audio_fallback:
            if not self.config.youtube_yt_dlp_fallback_enabled:
                failure = (
                    f"Failed to generate a summary after {job.retry_count} normal attempts; "
                    "the yt-dlp audio fallback was disabled before it could run."
                )
            else:
                failure = (
                    f"Failed to generate a summary after {job.retry_count - 1} normal attempts "
                    "and one yt-dlp audio fallback attempt."
                )
        else:
            failure = (
                f"Failed to generate a summary after {job.retry_count} attempts; "
                f"{(job.last_error or 'summary generation failed')[:1500]}"
            )
        message = (
            f"**Video:** {job.title}\n**Channel:** {job.channel_name}\n\n{failure}"
        )
        return message

    async def _get_auto_summary_channel(self):
        """Resolve the configured automatic summary destination from Discord's cache.

        Returns:
            Cached channel, or ``None`` when the destination is unavailable,
                unconfigured, in another server, or lacks a required permission.
        """
        channel_id = runtime_config(self.settings).auto_summary_channel_id
        if channel_id is None:
            logger.error(
                "discord.auto_summary_channel_id is not set; pausing auto-summary jobs."
            )
            return None
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            log_event(
                logger,
                logging.ERROR,
                "Auto-summary channel %s not found; pausing auto-summary jobs.",
                channel_id,
                discord_channel_id=channel_id,
            )
            return None
        if not in_configured_server(channel, self.config.discord_guild_id):
            log_event(
                logger,
                logging.ERROR,
                "Auto-summary channel %s is not in the configured server; "
                "pausing auto-summary jobs.",
                channel_id,
                discord_channel_id=channel_id,
            )
            return None
        missing = missing_permissions(
            channel, bot_permissions(channel), opens_thread=True
        )
        if missing:
            log_event(
                logger,
                logging.ERROR,
                "Missing permissions in auto-summary channel %s: %s; "
                "pausing auto-summary jobs.",
                channel_id,
                ", ".join(missing),
                discord_channel_id=channel_id,
            )
            return None
        return channel

    @staticmethod
    def _job_context(job: SummaryJob, **additional) -> dict[str, object]:
        """Build structured context for job-related logs.

        Args:
            job: Automatic job whose available identifiers and status are included.
            **additional: Extra fields that can override generated keys.

        Returns:
            Mapping suitable for structured logging.
        """
        context: dict[str, object] = {}
        for field, value in (
            ("job_id", job.id),
            ("video_id", job.video_id),
            ("channel_id", job.channel_id),
        ):
            if value is not None:
                context[field] = str(value)
        status = job.status
        if status is not None:
            context["job_status"] = status.value
        context.update(additional)
        return context

    async def _save_item(self, job):
        """Persist the job through the automatic worker's ownership filter.

        Args:
            job: Automatic job state to save.

        Returns:
            Whether the ownership filter matched and the job was saved.

        Raises:
            pymongo.errors.PyMongoError: If the save fails.
        """
        return await self.jobs.save_owned(job)
