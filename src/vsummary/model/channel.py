"""MongoDB documents for channel subscriptions, topic policies, and summary jobs."""

from datetime import UTC, datetime
from enum import Enum
from typing import ClassVar, Literal, Self

from beanie import Document
from pydantic import BaseModel, Field, field_validator, model_validator
from pymongo import IndexModel

from vsummary.model.video import Topic


class JobStatus(str, Enum):
    """Describe the queued, active, and terminal states of a durable summary job."""

    QUEUED = "queued"
    GENERATING = "generating"
    READY_TO_DELIVER = "ready_to_deliver"
    DELIVERING = "delivering"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ManualSummaryOperation(str, Enum):
    """Select topics, one topic's details, or every topic's details for a manual job."""

    TOPICS = "topics"
    DETAIL_ONE = "detail_one"
    DETAIL_ALL = "detail_all"


class FollowedChannel(Document):
    """Store a Holodex channel that one server follows for automatic summaries.

    Attributes:
        guild_id: Discord server that follows the channel.
        channel_id: Holodex/YouTube channel identifier.
        name: Display name captured when the channel was followed.
        added_at: UTC subscription time. Earlier streams are never summarized.
        last_polled_at: UTC start of the last successful poll, or ``None`` before one.
    """

    guild_id: int
    channel_id: str
    name: str
    added_at: datetime
    last_polled_at: datetime | None = None

    @field_validator("added_at", "last_polled_at")
    @classmethod
    def require_timezone(cls, value: datetime | None) -> datetime | None:
        """Normalize a populated timestamp to UTC.

        Args:
            value: Timestamp or ``None`` for a channel that has not been polled.

        Returns:
            Timestamp in UTC, or ``None`` when unset.

        Raises:
            ValueError: If the timestamp has no timezone.
        """
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("channel timestamps must be timezone-aware")
        return value.astimezone(UTC)

    async def record_poll(self, polled_at: datetime) -> None:
        """Save the start of a successful poll unless the channel was removed.

        Args:
            polled_at: UTC time when the poll started.

        Raises:
            pymongo.errors.PyMongoError: If MongoDB cannot complete the update.
        """
        await self.get_pymongo_collection().update_one(
            {"_id": self.id}, {"$set": {"last_polled_at": polled_at}}
        )
        self.last_polled_at = polled_at

    class Settings:
        """Configure the collection name and one subscription per server and channel."""

        name = "FollowedChannel"
        indexes: ClassVar[list] = [
            IndexModel(
                [("guild_id", 1), ("channel_id", 1)],
                unique=True,
                name="guild_channel_unique",
            )
        ]


class AutoSummaryTopicPolicy(Document):
    """Record a server's decision to allow or ignore a Holodex topic.

    Attributes:
        guild_id: Discord server that made the decision.
        topic_id: Trimmed topic ID used for display.
        topic_key: Case-folded lookup key shared by all decisions for this topic.
        ignored: Whether to skip automatic summaries under this decision.
        effective_at: UTC activation time compared with the video's publication time.
    """

    guild_id: int
    topic_id: str
    topic_key: str
    ignored: bool
    effective_at: datetime

    @field_validator("topic_id", "topic_key")
    @classmethod
    def require_nonempty_topic_text(cls, value: str) -> str:
        """Validate text used to identify a policy topic.

        Args:
            value: Display ID or normalized lookup key.

        Returns:
            Value with surrounding whitespace removed.

        Raises:
            ValueError: If the trimmed text is empty.
        """
        value = value.strip()
        if not value:
            raise ValueError("topic IDs must not be blank")
        return value

    @field_validator("effective_at")
    @classmethod
    def require_policy_timezone(cls, value: datetime) -> datetime:
        """Normalize a policy's activation time to UTC.

        Args:
            value: Activation timestamp supplied during validation.

        Returns:
            Timestamp representing the same instant in UTC.

        Raises:
            ValueError: If the timestamp has no timezone.
        """
        if value.tzinfo is None:
            raise ValueError("effective_at must be timezone-aware")
        return value.astimezone(UTC)

    class Settings:
        """Index decisions by server, topic key, and activation time, one for each."""

        name = "AutoSummaryTopicPolicy"
        indexes: ClassVar[list] = [
            IndexModel(
                [("guild_id", 1), ("topic_key", 1), ("effective_at", 1)],
                unique=True,
                name="guild_topic_effective_unique",
            )
        ]


class DetailHeading(BaseModel):
    """Identify the topic shown by one saved detail chunk.

    Attributes:
        topic_number: One-based position of the topic in the video.
        topic_name: Display name of the topic.
        part: One-based position of this chunk within the topic.
        part_count: Number of chunks used by the topic.
    """

    topic_number: int = Field(gt=0)
    topic_name: str
    part: int = Field(default=1, gt=0)
    part_count: int = Field(default=1, gt=0)


class SummaryJob(Document):
    """Persist one automatic or manual request across generation and Discord delivery.

    A worker lease coordinates processing. Saved chunks let delivery retry from the
    recorded position after a send failure.

    Attributes:
        guild_id: Discord server that the job belongs to.
        job_type: Worker category, either ``auto`` or ``manual``.
        source: Media source key, defaulting to YouTube.
        video_id: Source-local video identifier or URL-derived generic media key.
        source_url: Stored URL needed to reopen generic media.
        channel_id: YouTube channel identifier required by automatic jobs.
        discord_channel_id: Destination Discord channel ID required by manual jobs.
        channel_name: Display channel name, required by automatic jobs.
        title: Video title, required by automatic jobs.
        available_at: UTC Holodex publication time for automatic jobs.
        operation: Requested output shape for a manual job.
        topic_index: Optional zero-based topic index for a single-topic request.
        requester_id: Discord user ID required by manual jobs.
        failure_notice: Whether the payload reports a terminal generation failure.
        retry_count: Number of generation failures recorded.
        youtube_audio_fallback: Whether the job should attempt YouTube audio.
        delivery_retry_count: Number of delivery failures recorded.
        next_attempt_at: Earliest UTC time at which the current queued phase is due.
        status: Current generation or delivery state.
        summary_details: Stored topic output associated with the job.
        last_error: Most recent recorded error, if any.
        wait_reason: Why generation was postponed without a failure, if it last was.
        claimed_by: ID of the worker that owns the lease.
        claimed_at: UTC time when the lease was acquired.
        lease_expires_at: UTC deadline after which the lease may be reclaimed.
        generated_at: UTC time when generation completed.
        delivered_at: UTC time when delivery completed.
        delivery_chunks: Saved Discord message chunks in send order.
        delivery_chunk_index: Zero-based position of the next unsent chunk.
        topic_count: Total topics in a paginated manual topics result, if present.
        detail_headings: Topic heading for each delivery chunk of an automatic or
            manual detail result. Empty for other results and for jobs saved as plain text.
        thread_starter_id: Discord message that opens the all-topics thread, once
            posted. Discord gives the thread the same ID.
    """

    guild_id: int
    job_type: Literal["auto", "manual"]
    source: str = "youtube"
    video_id: str
    source_url: str | None = None
    channel_id: str | None = None
    discord_channel_id: int | None = None
    channel_name: str | None = None
    title: str | None = None
    available_at: datetime | None = None
    operation: ManualSummaryOperation | None = None
    topic_index: int | None = Field(default=None, ge=0)
    requester_id: int | None = None
    failure_notice: bool = False
    retry_count: int = 0
    youtube_audio_fallback: bool = False
    delivery_retry_count: int = 0
    next_attempt_at: datetime
    status: JobStatus = JobStatus.QUEUED
    summary_details: list[Topic] = Field(default_factory=list)
    last_error: str | None = None
    wait_reason: str | None = None
    claimed_by: str | None = None
    claimed_at: datetime | None = None
    lease_expires_at: datetime | None = None
    generated_at: datetime | None = None
    delivered_at: datetime | None = None
    delivery_chunks: list[str] = Field(default_factory=list)
    delivery_chunk_index: int = 0
    topic_count: int | None = Field(default=None, gt=0)
    detail_headings: list[DetailHeading] = Field(default_factory=list)
    thread_starter_id: int | None = None

    @field_validator(
        "available_at",
        "next_attempt_at",
        "claimed_at",
        "lease_expires_at",
        "generated_at",
        "delivered_at",
    )
    @classmethod
    def require_timezone(cls, value: datetime | None) -> datetime | None:
        """Normalize a populated job timestamp to UTC.

        Args:
            value: Timestamp or ``None`` for an unset optional field.

        Returns:
            Timestamp in UTC, or ``None`` when unset.

        Raises:
            ValueError: If a timestamp has no timezone.
        """
        if value is not None and value.tzinfo is None:
            raise ValueError("datetime values must be timezone-aware")
        return value.astimezone(UTC) if value is not None else None

    @model_validator(mode="after")
    def require_job_fields(self) -> Self:
        """Validate the fields required by the job's worker category.

        Returns:
            The validated job instance.

        Raises:
            ValueError: If an automatic job lacks its YouTube source or required
                metadata, or a manual job lacks its operation, requester, or
                destination.
        """
        if self.job_type == "auto":
            if self.source != "youtube" or any(
                value is None
                for value in (
                    self.channel_id,
                    self.channel_name,
                    self.title,
                    self.available_at,
                )
            ):
                raise ValueError(
                    "auto jobs require YouTube channel metadata and available_at"
                )
        elif any(
            value is None
            for value in (self.operation, self.requester_id, self.discord_channel_id)
        ):
            raise ValueError(
                "manual jobs require operation, requester_id and discord_channel_id"
            )
        return self

    class Settings:
        """Configure job uniqueness, queue and due-job lookups, and lease expiration."""

        name = "SummaryJob"
        indexes: ClassVar[list] = [
            IndexModel(
                [("guild_id", 1), ("channel_id", 1), ("video_id", 1)],
                unique=True,
                name="auto_guild_channel_video_unique",
                partialFilterExpression={"job_type": "auto"},
            ),
            [("guild_id", 1), ("status", 1)],
            [("job_type", 1), ("status", 1), ("next_attempt_at", 1)],
            [("lease_expires_at", 1)],
        ]
