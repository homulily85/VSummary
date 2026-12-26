"""Generation steps shared by the automatic and manual summary workers."""

from collections.abc import Awaitable, Callable
from typing import Protocol

from vsummary.model.channel import SummaryJob
from vsummary.services.notebook_quota import NotebookQuotaExceeded
from vsummary.services.summary_retry import AudioFallbackDisabledError
from vsummary.settings import RuntimeConfig
from vsummary.util.audio import MediaUnavailableError
from vsummary.util.summarizer import (
    PermanentSummaryError,
    retry_invalid_summary_response,
)
from vsummary.util.video import VideoRef
from vsummary.util.video_work import VideoWorkCoordinator


class FailureHandler(Protocol):
    """Record one failed generation in the worker's own words."""

    async def __call__(
        self,
        job: SummaryJob,
        exc: Exception,
        *,
        permanent: bool = False,
        allow_youtube_fallback: bool = False,
    ) -> object:
        """Log the error, update the job, and save it."""


async def generate_for_job[ResultT](
    job: SummaryJob,
    build: Callable[..., Awaitable[ResultT]],
    fail: FailureHandler,
    *,
    config: RuntimeConfig,
    video_work: VideoWorkCoordinator,
    prepare: Callable[[VideoRef], Awaitable[bool]] | None = None,
) -> ResultT | None:
    """Generate one job's output while holding the video's lock.

    Retry malformed output at once, except in the final YouTube audio attempt. Pass
    every other failure to the worker's handler.

    Args:
        job: Claimed job in the generation phase.
        build: Generates the output from the video reference. Receives
            ``use_youtube_audio=True`` for the audio attempt.
        fail: Worker's failure handler.
        config: Retry and YouTube fallback settings.
        video_work: Per-video lock shared by both workers.
        prepare: Optional step before taking the lock. Return ``False`` to stop without
            a failure.

    Returns:
        Generated output, or ``None`` if generation failed or was stopped.

    Raises:
        pymongo.errors.PyMongoError: If a failed job cannot be saved.
    """
    use_youtube_audio = job.source == "youtube" and job.youtube_audio_fallback
    if use_youtube_audio and not config.youtube_yt_dlp_fallback_enabled:
        await fail(job, AudioFallbackDisabledError(), permanent=True)
        return None
    ref = VideoRef(source=job.source, video_id=job.video_id, url=job.source_url)
    started = False
    try:
        if prepare is not None and not await prepare(ref):
            return None
        async with video_work.for_video(ref):
            started = True
            if use_youtube_audio:
                return await build(ref, use_youtube_audio=True)
            return await retry_invalid_summary_response(
                lambda: build(ref), retries=config.invalid_summary_retries
            )
    except NotebookQuotaExceeded as exc:
        await fail(job, exc)
    except (MediaUnavailableError, PermanentSummaryError) as exc:
        await fail(job, exc, permanent=True)
    except Exception as exc:  # noqa: BLE001 - source backends vary
        # Only a failed generation, not a failed preparation, can switch to audio.
        await fail(job, exc, allow_youtube_fallback=started)
    return None
