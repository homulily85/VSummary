"""Worker ownership and resumable delivery for MongoDB-backed summary jobs."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from logging import Logger
from typing import Literal

from pydantic import ValidationError
from pymongo import ReturnDocument

from vsummary.model.channel import JobStatus, SummaryJob
from vsummary.services.summary_retry import delivery_failure, source_failure
from vsummary.settings import RuntimeConfig
from vsummary.util.discord import split_message

_JOB_LEASE_DURATION = timedelta(seconds=900)
# Two workers must finish within Docker's default ten-second stop period.
_RELEASE_TIMEOUT_SECONDS = 3


class LeaseLostError(Exception):
    """Signal that a running job's lease could no longer be renewed."""


class SummaryJobService:
    """Coordinate claims, persistence, and Discord delivery for one worker category."""

    def __init__(
        self,
        job_type: Literal["auto", "manual"],
        worker_id: str,
        config: RuntimeConfig,
        logger: Logger,
    ) -> None:
        """Bind the persistence service to a worker and its operational settings.

        Args:
            job_type: Durable job category owned by this worker, either ``auto`` or
                ``manual``.
            worker_id: Worker identifier stored in job leases.
            config: Delivery retry settings.
            logger: Logger used for ownership and renewal failures.
        """
        self.job_type = job_type
        self.worker_id = worker_id
        self.config = config
        self.logger = logger

    def owned_query(self, job: SummaryJob) -> dict[str, object]:
        """Build a write filter for a job owned by this worker.

        Args:
            job: Persisted job whose identifier is used in the filter.

        Returns:
            MongoDB filter matching the job ID, category, and claiming worker.
        """
        return {"_id": job.id, "job_type": self.job_type, "claimed_by": self.worker_id}

    async def servers_with_due_jobs(self) -> list[int]:
        """List the servers that have unfinished jobs to run now.

        Raises:
            pymongo.errors.PyMongoError: If MongoDB cannot read the jobs.
        """
        return await SummaryJob.get_pymongo_collection().distinct(
            "guild_id",
            {
                "job_type": self.job_type,
                "status": {
                    "$in": [
                        JobStatus.QUEUED.value,
                        JobStatus.GENERATING.value,
                        JobStatus.READY_TO_DELIVER.value,
                        JobStatus.DELIVERING.value,
                    ]
                },
                "next_attempt_at": {"$lte": datetime.now(UTC)},
            },
        )

    async def claim_next_job(
        self,
        busy_videos: Collection[tuple[str, str]] = (),
        *,
        guild_ids: Collection[int] | None = None,
    ) -> SummaryJob | None:
        """Claim the job this worker should run next.

        Saved results come first, then the job that has been due longest. This includes
        active jobs with missing or expired leases. Log and skip records that cannot be
        read, so they do not block other jobs.

        Args:
            busy_videos: Source and ID of videos whose jobs should not start generating
                yet. Their saved results can still be posted.
            guild_ids: Servers whose jobs may run, or ``None`` for every server.

        Returns:
            Claimed job in its generation or delivery phase, or ``None`` if none is due.

        Raises:
            pymongo.errors.PyMongoError: If a MongoDB claim operation fails.
        """
        for waiting, active, skipped in (
            (JobStatus.READY_TO_DELIVER, JobStatus.DELIVERING, ()),
            (JobStatus.QUEUED, JobStatus.GENERATING, busy_videos),
        ):
            while record := await self._claim_record(
                waiting, active, skipped, guild_ids
            ):
                try:
                    return SummaryJob.model_validate(record)
                except ValidationError as exc:
                    # The claim keeps the record out of this loop until it expires.
                    fields = {
                        ".".join(map(str, error["loc"])) or "job"
                        for error in exc.errors()
                    }
                    self.logger.error(
                        "Skipping unreadable summary job %s; invalid fields: %s",
                        record["_id"],
                        ", ".join(sorted(fields)),
                    )
        return None

    async def claim_queued_job(
        self, accepts: Callable[[SummaryJob], Awaitable[bool]]
    ) -> SummaryJob | None:
        """Claim the longest-due queued job that meets a condition.

        Leave every other job queued, including records that cannot be read, which
        ``claim_next_job`` reports.

        Args:
            accepts: Decides whether this worker should run a job.

        Returns:
            Claimed job in its generation phase, or ``None`` if no due job qualifies.

        Raises:
            pymongo.errors.PyMongoError: If a MongoDB operation fails. Exceptions from
                the condition also propagate.
        """
        collection = SummaryJob.get_pymongo_collection()
        query = {
            "job_type": self.job_type,
            "status": JobStatus.QUEUED.value,
            "next_attempt_at": {"$lte": datetime.now(UTC)},
        }
        order = [("next_attempt_at", 1), ("_id", 1)]
        for record in await collection.find(query, sort=order).to_list():
            try:
                job = SummaryJob.model_validate(record)
            except ValidationError:
                continue
            if not await accepts(job):
                continue
            # Another worker or a cancellation may have been faster.
            claimed = await collection.find_one_and_update(
                {"_id": job.id, **query},
                self._claim_update(JobStatus.GENERATING, datetime.now(UTC)),
                return_document=ReturnDocument.AFTER,
            )
            if claimed is not None:
                return SummaryJob.model_validate(claimed)
        return None

    def _claim_update(self, active: JobStatus, now: datetime) -> dict[str, object]:
        """Build the update that leases a job to this worker in an active phase."""
        return {
            "$set": {
                "status": active.value,
                "claimed_by": self.worker_id,
                "claimed_at": now,
                "lease_expires_at": now + _JOB_LEASE_DURATION,
            }
        }

    async def _claim_record(
        self,
        waiting: JobStatus,
        active: JobStatus,
        skipped_videos: Collection[tuple[str, str]],
        guild_ids: Collection[int] | None,
    ) -> dict | None:
        """Atomically lease the longest-due record in one phase.

        Args:
            waiting: Status of jobs waiting for the phase.
            active: Status of jobs in the phase, reclaimed once their lease expires.
            skipped_videos: Source and ID of videos whose jobs are left alone.
            guild_ids: Servers whose jobs may run, or ``None`` for every server.

        Returns:
            Updated record, or ``None`` if no job is due.

        Raises:
            pymongo.errors.PyMongoError: If the MongoDB operation fails.
        """
        now = datetime.now(UTC)
        query: dict[str, object] = {
            "job_type": self.job_type,
            "$or": [
                {"status": waiting.value, "next_attempt_at": {"$lte": now}},
                {
                    "status": active.value,
                    "$or": [
                        {"lease_expires_at": {"$lte": now}},
                        {"lease_expires_at": None},
                        {"lease_expires_at": {"$exists": False}},
                    ],
                },
            ],
        }
        if guild_ids is not None:
            query["guild_id"] = {"$in": list(guild_ids)}
        if skipped_videos:
            query["$nor"] = [
                {"source": source, "video_id": video_id}
                for source, video_id in skipped_videos
            ]
        return await SummaryJob.get_pymongo_collection().find_one_and_update(
            query,
            self._claim_update(active, now),
            sort=[("next_attempt_at", 1), ("_id", 1)],
            return_document=ReturnDocument.AFTER,
        )

    async def save_owned(self, job: SummaryJob) -> bool:
        """Persist a job's fields while its record still matches this worker.

        Args:
            job: In-memory job state to save.

        Returns:
            ``True`` if the ownership filter matched, otherwise ``False``.

        Raises:
            pymongo.errors.PyMongoError: If MongoDB cannot complete the update.
        """
        values = job.model_dump(mode="python", by_alias=True, exclude={"id"})
        values.pop("_id", None)
        result = await SummaryJob.get_pymongo_collection().update_one(
            self.owned_query(job), {"$set": values}
        )
        if result.matched_count != 1:
            self.logger.warning("Lost lease for summary job %s", job.id)
            return False
        return True

    @staticmethod
    def release(job: SummaryJob) -> None:
        """Clear the claim fields on a job in memory.

        Args:
            job: Job whose claim will be cleared on the next successful save.
        """
        job.claimed_by = job.claimed_at = job.lease_expires_at = None

    async def release_claims(self) -> None:
        """Let another worker continue this worker's running jobs at once.

        Call this only when the worker is stopping. Jobs keep their phase and saved
        progress. Log a failure instead of raising it, because the claims expire anyway.
        """
        unclaimed = {"claimed_by": None, "claimed_at": None, "lease_expires_at": None}
        try:
            async with asyncio.timeout(_RELEASE_TIMEOUT_SECONDS):
                await SummaryJob.get_pymongo_collection().update_many(
                    {
                        "job_type": self.job_type,
                        "claimed_by": self.worker_id,
                        "status": {
                            "$in": [
                                JobStatus.GENERATING.value,
                                JobStatus.DELIVERING.value,
                            ]
                        },
                    },
                    {"$set": unclaimed},
                )
        except Exception as exc:  # noqa: BLE001 - shutdown must continue
            self.logger.warning(
                "Could not release running summary jobs (%s); they resume after their "
                "claims expire",
                type(exc).__name__,
            )

    async def renew(self, job: SummaryJob) -> bool:
        """Extend a matching job lease from the current UTC time.

        Args:
            job: Claimed job whose local expiration is updated on success.

        Returns:
            ``True`` if the lease was renewed, or ``False`` if ownership no longer
                matched.

        Raises:
            pymongo.errors.PyMongoError: If MongoDB cannot complete the update.
        """
        expires = datetime.now(UTC) + _JOB_LEASE_DURATION
        result = await SummaryJob.get_pymongo_collection().update_one(
            self.owned_query(job), {"$set": {"lease_expires_at": expires}}
        )
        if result.matched_count != 1:
            return False
        job.lease_expires_at = expires
        return True

    @asynccontextmanager
    async def maintain_lease(self, job: SummaryJob) -> AsyncIterator[None]:
        """Renew a job's lease while the surrounding asynchronous work runs.

        Args:
            job: Claimed job to renew every third of the configured lease duration.

        Yields:
            ``None`` while the lease heartbeat is running.

        Raises:
            LeaseLostError: If a renewal fails and the heartbeat interrupts the owner.
            asyncio.CancelledError: If the owner is independently cancelled.
        """
        owner = asyncio.current_task()
        assert owner is not None
        lost = False

        async def heartbeat() -> None:
            """Renew periodically and cancel the owner if the lease cannot be extended."""
            nonlocal lost
            while True:
                await asyncio.sleep(_JOB_LEASE_DURATION.total_seconds() / 3)
                try:
                    if await self.renew(job):
                        continue
                except Exception:
                    self.logger.exception("Could not renew summary lease")
                lost = True
                owner.cancel()
                return

        task = asyncio.create_task(heartbeat())
        try:
            yield
        except asyncio.CancelledError:
            if not lost:
                raise
            if owner.uncancel():
                raise
            raise LeaseLostError(str(job.id)) from None
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    @staticmethod
    def prepare_failure(job: SummaryJob, message: str) -> None:
        """Replace the in-memory delivery payload with an immediately due failure notice.

        Args:
            job: Job whose delivery position and retry count are reset.
            message: Notice to split into Discord-sized chunks.
        """
        job.failure_notice = True
        job.delivery_chunks = split_message(message)
        job.delivery_chunk_index = 0
        job.delivery_retry_count = 0
        job.status = JobStatus.READY_TO_DELIVER
        job.next_attempt_at = datetime.now(UTC)

    async def fail_generation(
        self,
        job: SummaryJob,
        exc: Exception,
        describe: Callable[[], str],
        save: Callable[[SummaryJob], Awaitable[bool]] | None = None,
        *,
        permanent: bool = False,
        allow_youtube_fallback: bool = False,
    ) -> bool:
        """Schedule another attempt or prepare a notice, then release and save the job.

        Args:
            job: Job whose generation failed.
            exc: Error to record.
            describe: Builds the notice from the updated job if no attempts remain.
            save: Optional persistence callback. Defaults to the ownership-checked save.
            permanent: Whether to stop without another attempt.
            allow_youtube_fallback: Whether exhausted native attempts may switch to
                audio.

        Returns:
            Whether the resulting state was saved while still owned.

        Raises:
            pymongo.errors.PyMongoError: If the save fails.
        """
        if source_failure(
            job,
            exc,
            self.config,
            permanent=permanent,
            allow_youtube_fallback=allow_youtube_fallback,
        ):
            self.prepare_failure(job, describe())
        self.release(job)
        return await (save or self.save_owned)(job)

    @staticmethod
    def mark_generated(job: SummaryJob) -> None:
        """Mark generated output as ready to deliver in memory."""
        job.generated_at = datetime.now(UTC)
        job.status = JobStatus.READY_TO_DELIVER
        job.last_error = None

    async def deliver[ChannelT](
        self,
        job: SummaryJob,
        resolve_channel: Callable[[], Awaitable[ChannelT | None]],
        send: Callable[[ChannelT, str], Awaitable[None]],
        save: Callable[[SummaryJob], Awaitable[bool]] | None = None,
        *,
        checkpoint_each_chunk: bool = False,
    ) -> bool:
        """Send remaining chunks and persist the outcome at completion or failure.

        Mark the job as delivering before sending. A failed channel lookup or send
        updates retry state and saves the confirmed progress.

        Args:
            job: Claimed job with a saved delivery payload and chunk position.
            resolve_channel: Asynchronous lookup for the destination, returning ``None``
                if unavailable.
            send: Asynchronous callback that sends one chunk to the resolved channel.
            save: Optional persistence callback. Defaults to the ownership-checked save.
            checkpoint_each_chunk: Save progress before attempting the next chunk.

        Returns:
            ``True`` if delivery finished and the final save succeeded. Return ``False``
                for a delivery failure or an unsuccessful ownership-checked save.

        Raises:
            pymongo.errors.PyMongoError: If the default persistence operation fails.
                Exceptions from a supplied save callback also propagate.
        """
        save = save or self.save_owned
        job.status = JobStatus.DELIVERING
        if not await save(job):
            return False
        try:
            if not job.delivery_chunks:
                raise RuntimeError("summary has no deliverable content")
            channel = await resolve_channel()
            if channel is None:
                raise RuntimeError("summary Discord channel is unavailable")
            for chunk in job.delivery_chunks[job.delivery_chunk_index :]:
                await send(channel, chunk)
                job.delivery_chunk_index += 1
                if (
                    checkpoint_each_chunk
                    and job.delivery_chunk_index < len(job.delivery_chunks)
                    and not await save(job)
                ):
                    return False
        except Exception as exc:  # noqa: BLE001 - Discord failures are retried
            delivery_failure(job, exc, self.config)
            self.logger.warning(
                "Summary delivery failed: %s",
                exc,
                extra={
                    "context": {
                        "job_id": str(job.id),
                        "worker_id": self.worker_id,
                        "job_type": self.job_type,
                        "job_status": job.status.value,
                        "delivery_chunk_index": job.delivery_chunk_index,
                        "delivery_retry_count": job.delivery_retry_count,
                    }
                },
            )
            self.release(job)
            await save(job)
            return False
        job.delivered_at = datetime.now(UTC)
        job.status = JobStatus.FAILED if job.failure_notice else JobStatus.COMPLETED
        job.last_error = None
        self.release(job)
        return await save(job)
