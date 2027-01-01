"""Find new streams on followed channels and queue their summary jobs."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import TYPE_CHECKING

from pymongo.errors import DuplicateKeyError

from vsummary.logging import log_event
from vsummary.model.channel import (
    FollowedChannel,
    SummaryJob,
)
from vsummary.settings import (
    RuntimeConfig,
    runtime_config,
)
from vsummary.util.auto_summary_topics import (
    policy_ignores_video,
)
from vsummary.util.holodex import HolodexError, HolodexVideo

if TYPE_CHECKING:
    from vsummary.bot import Bot

logger = logging.getLogger(__name__)

HOLODEX_PAGE_SIZE = 50
POLL_INTERVAL = timedelta(minutes=30)
# Streams are listed by start time once they end. Read this far before the last poll to
# find streams that were still live, or that Holodex listed late.
POLL_OVERLAP = timedelta(days=7)
_MAX_RETRY_DELAY = timedelta(hours=8)
# Let a poll that starts slightly early still count as on time.
_POLL_TOLERANCE_SECONDS = 60


@dataclass
class _ChannelBackoff:
    """Track consecutive Holodex failures for one subscription.

    Attributes:
        failures: Failed polls since the last success.
        retry_at: Monotonic time before which the channel is skipped.
    """

    failures: int = 0
    retry_at: float = 0.0

    def record_failure(self, poll_started: float) -> timedelta:
        """Double the delay after each failure, up to the limit, and return it."""
        delay = min(POLL_INTERVAL * 2 ** min(self.failures, 10), _MAX_RETRY_DELAY)
        self.failures += 1
        self.retry_at = poll_started + delay.total_seconds()
        return delay


def _poll_start(channel: FollowedChannel) -> datetime:
    """Return the time from which one server still needs a channel's streams."""
    if channel.last_polled_at is None:
        return channel.added_at
    return max(channel.added_at, channel.last_polled_at - POLL_OVERLAP)


class HolodexPoller:
    """Queue eligible streams on followed channels, once for each following server."""

    def __init__(self, bot: "Bot"):
        """Bind the poller to the bot's Holodex client, settings, and server policy."""
        self.settings = bot.settings
        self.holodex = bot.holodex
        self.policy = bot.policy
        self._backoffs: dict[tuple[str, datetime], _ChannelBackoff] = {}

    @property
    def config(self) -> RuntimeConfig:
        """Effective operational settings for scheduling jobs."""
        return runtime_config(self.settings)

    async def check_new_videos(self):
        """Poll each followed channel once and queue its eligible streams per server.

        Log the failures of individual channels and servers, and continue with the rest.
        After a Holodex failure, skip that channel for 30 minutes, then 1, 2, 4, and at
        most 8 hours until a poll succeeds. Each poll starts before the last successful
        one, so it also finds streams missed in between.

        Raises:
            pymongo.errors.PyMongoError: If the followed channel list cannot be loaded.
        """
        polled_at = datetime.now(UTC)
        poll_started = monotonic()
        followers: dict[str, list[FollowedChannel]] = {}
        for channel in await FollowedChannel.find().to_list():
            if self.policy.serves(channel.guild_id):
                followers.setdefault(channel.channel_id, []).append(channel)
        # Following a channel again changes its time, which starts a new backoff.
        keys = {
            channel_id: (channel_id, max(channel.added_at for channel in channels))
            for channel_id, channels in followers.items()
        }
        self._backoffs = {
            key: backoff
            for key, backoff in self._backoffs.items()
            if keys.get(key[0]) == key
        }
        for channel_id, channels in followers.items():
            key = keys[channel_id]
            backoff = self._backoffs.get(key)
            if backoff and poll_started + _POLL_TOLERANCE_SECONDS < backoff.retry_at:
                continue
            try:
                videos = await self.holodex.fetch_channel_videos_since(
                    channel_id,
                    min(_poll_start(channel) for channel in channels),
                    page_size=HOLODEX_PAGE_SIZE,
                )
            except HolodexError:
                backoff = self._backoffs.setdefault(key, _ChannelBackoff())
                delay = backoff.record_failure(poll_started)
                logger.exception(
                    "Failed to poll channel %s; retrying in %g hours",
                    channel_id,
                    delay / timedelta(hours=1),
                    extra={
                        "context": {
                            "channel_id": channel_id,
                            "failures": backoff.failures,
                        }
                    },
                )
                continue
            except Exception:
                logger.exception(
                    "Failed to poll channel %s",
                    channel_id,
                    extra={"context": {"channel_id": channel_id}},
                )
                continue
            self._backoffs.pop(key, None)
            for channel in channels:
                try:
                    await self._enqueue_released_videos(videos, channel)
                    await channel.record_poll(polled_at)
                except Exception:
                    logger.exception(
                        "Failed to queue videos of channel %s for server %s",
                        channel_id,
                        channel.guild_id,
                        extra={
                            "context": {
                                "channel_id": channel_id,
                                "guild_id": channel.guild_id,
                            }
                        },
                    )

    async def _enqueue_released_videos(
        self, videos: list[HolodexVideo], channel: FollowedChannel
    ):
        """Queue the streams released after one server followed the channel.

        Args:
            videos: Streams read for every server that follows the channel.
            channel: One server's subscription.

        Raises:
            ValueError: If a stream has invalid topic data.
            pymongo.errors.PyMongoError: If a job cannot be read or saved.
        """
        for video in videos:
            if video.available_at <= channel.added_at:
                log_event(
                    logger,
                    logging.INFO,
                    "Skipping video %s released before channel %s was added.",
                    video.video_id,
                    channel.channel_id,
                    video_id=video.video_id,
                    channel_id=channel.channel_id,
                )
                continue
            await self._enqueue_new_video(video, channel)

    async def _enqueue_new_video(self, video: HolodexVideo, channel):
        """Queue a stream unless its topic is ignored.

        Schedule eligible streams no earlier than their estimated end time plus the
        transcript delay. Treat existing jobs and concurrent duplicate inserts as
        already queued.

        Args:
            video: Holodex stream with publication time, duration, and optional topic.
            channel: Subscription whose metadata is copied into the job.

        Raises:
            ValueError: If the topic ID is blank or its publication timestamp is naive.
            pymongo.errors.PyMongoError: If a policy read or job read or write fails.
        """
        if video.topic_id is not None and await policy_ignores_video(
            channel.guild_id,
            video.topic_id,
            video.available_at,
        ):
            log_event(
                logger,
                logging.INFO,
                "Skipping ignored video %s (topic %s)",
                video.video_id,
                video.topic_id,
                video_id=video.video_id,
                channel_id=channel.channel_id,
                topic_id=video.topic_id,
            )
            return

        existing = await SummaryJob.find_one(
            {
                "guild_id": channel.guild_id,
                "job_type": "auto",
                "channel_id": channel.channel_id,
                "video_id": video.video_id,
            }
        )
        if existing:
            return

        next_attempt = max(
            datetime.now(UTC),
            video.available_at
            + timedelta(seconds=video.duration + self.config.transcript_delay_seconds),
        )
        job = SummaryJob(
            guild_id=channel.guild_id,
            job_type="auto",
            video_id=video.video_id,
            channel_id=channel.channel_id,
            channel_name=channel.name,
            title=video.title,
            available_at=video.available_at,
            next_attempt_at=next_attempt,
        )
        try:
            await job.save()
        except DuplicateKeyError:
            log_event(
                logger,
                logging.INFO,
                "Video %s was already queued by another poller",
                video.video_id,
                video_id=video.video_id,
                channel_id=channel.channel_id,
            )
            return
        log_event(
            logger,
            logging.INFO,
            "Queued video %s for auto-summary.",
            video.video_id,
            video_id=video.video_id,
            channel_id=channel.channel_id,
            job_id=str(job.id),
        )
