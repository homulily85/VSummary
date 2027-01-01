"""NotebookLM and MongoDB doubles, with jobs and workers built from them."""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock

from notebooklm import SourceAddError
from workers import make_auto_worker, make_manual_worker, make_worker_bot

from vsummary.model.channel import (
    JobStatus,
    ManualSummaryOperation,
    SummaryJob,
)
from vsummary.util.summarizer import (
    NotebookLMSummaryService,
)
from vsummary.util.video import VideoRef

VIDEO_ID = "dQw4w9WgXcQ"
GUILD_ID = 789


VIDEO_REF = VideoRef(source="youtube", video_id=VIDEO_ID)


class QueryField:
    def __init__(self, name=None):
        self.name = name

    def __eq__(self, other):
        return (self, other)

    def __le__(self, other):
        return (self, "<=", other)


class FakeNotebookClient:
    def __init__(self, answers=None, source_error=False):
        self.settings = SimpleNamespace(
            get_usage=AsyncMock(return_value=SimpleNamespace(enabled=False))
        )
        self.refresh_auth = AsyncMock()
        self.answers = list(answers or [])
        self.source_error = source_error
        self.created = []
        self.deleted = []
        self.added_urls = []
        self.prompts = []
        self._next_id = 1
        self.notebooks = SimpleNamespace(
            create=self.create_notebook,
            delete=self.delete_notebook,
        )
        self.sources = SimpleNamespace(add_url=self.add_source)
        self.chat = SimpleNamespace(ask=self.ask)

    async def create_notebook(self, title):
        notebook = SimpleNamespace(id=f"notebook-{self._next_id}", title=title)
        self._next_id += 1
        self.created.append(notebook)
        return notebook

    async def delete_notebook(self, notebook_id):
        self.deleted.append(notebook_id)

    async def add_source(self, notebook_id, url):
        if self.source_error:
            raise SourceAddError("source unavailable")
        self.added_urls.append((notebook_id, url))

    async def ask(self, notebook_id, prompt):
        self.prompts.append((notebook_id, prompt))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(answer=answer)


class FakeVideoRecord:
    source = QueryField("source")
    video_id = QueryField("video_id")
    output_language = QueryField("output_language")
    records: ClassVar[list] = []

    def __init__(self, source, video_id, topics=None, *, output_language=None):
        self.source = source
        self.video_id = video_id
        self.topics = topics
        self.output_language = output_language

    @classmethod
    async def find_one(cls, *args):
        for record in cls.records:
            if all(getattr(record, field.name) == value for field, value in args):
                return record
        return None

    async def save(self):
        if self not in self.records:
            self.records.append(self)

    async def set(self, fields):
        for path, detail in fields.items():
            _, index, _ = path.split(".")
            self.topics[int(index)].detail = detail


class FakeSummaryJob:
    source = "youtube"
    failure_notice = False
    id = None
    youtube_audio_fallback = False
    video_id = QueryField()
    channel_id = QueryField()
    status = QueryField()
    next_attempt_at = QueryField()
    records: ClassVar[list] = []
    deleted_queries: ClassVar[list] = []

    def __init__(
        self,
        video_id,
        channel_id,
        channel_name,
        title,
        available_at,
        next_attempt_at,
        retry_count=0,
        job_type="auto",
        status=JobStatus.QUEUED,
        guild_id=GUILD_ID,
    ):
        self.guild_id = guild_id
        self.video_id = video_id
        self.channel_id = channel_id
        self.channel_name = channel_name
        self.title = title
        self.available_at = available_at
        self.next_attempt_at = next_attempt_at
        self.retry_count = retry_count
        self.status = status
        self.job_type = job_type
        self.summary_details = []
        self.source_url = None
        self.delivery_chunks = []
        self.detail_headings = []
        self.thread_starter_id = None
        self.delivery_chunk_index = 0
        self.delivery_retry_count = 0
        self.claimed_by = "worker"
        self.save_count = 0

    @classmethod
    async def find_one(cls, query):
        return next(
            (
                record
                for record in cls.records
                if all(getattr(record, key) == value for key, value in query.items())
            ),
            None,
        )

    @classmethod
    def find(cls, *args):
        async def delete():
            cls.deleted_queries.append(args[0])

        return SimpleNamespace(to_list=lambda: cls._to_list(), delete=delete)

    @classmethod
    async def _to_list(cls):
        return list(cls.records)

    @classmethod
    async def delete_one(cls, query):
        cls.deleted_queries.append(query)

    async def save(self):
        self.save_count += 1
        if self not in self.records:
            self.records.append(self)


class FakeFollowedChannel:
    channel_id = QueryField()
    records: ClassVar[list] = []
    find_one_result: ClassVar[object | None] = None

    def __init__(self, channel_id, name, added_at=None, *, guild_id=GUILD_ID):
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.name = name
        self.added_at = added_at or datetime.min.replace(tzinfo=UTC)
        self.last_polled_at = None
        self.deleted = False

    @classmethod
    async def find_one(cls, *args):
        return cls.find_one_result

    @classmethod
    def find(cls, query=None):
        return SimpleNamespace(to_list=lambda: cls._to_list(query or {}))

    @classmethod
    async def _to_list(cls, query):
        return [
            record
            for record in cls.records
            if all(getattr(record, key) == value for key, value in query.items())
        ]

    async def save(self):
        self.records.append(self)

    async def delete(self):
        self.deleted = True

    async def record_poll(self, polled_at):
        self.last_polled_at = polled_at


def auto_job(guild_id=GUILD_ID):
    """Build a valid automatic job that is due now. Needs initialized models."""
    now = datetime.now(UTC).replace(microsecond=0)
    return SummaryJob(
        guild_id=guild_id,
        job_type="auto",
        video_id="video",
        channel_id="UC1",
        channel_name="Name",
        title="Title",
        available_at=now,
        next_attempt_at=now,
    )


def make_autosummary(bot=None):
    """Build an automatic worker that saves jobs to ``FakeSummaryJob``."""
    cog = make_auto_worker(bot)

    async def save(job):
        await job.save()
        return True

    cog._save_item = AsyncMock(side_effect=save)
    return cog


def make_manual_summary(bot):
    """Build a manual worker whose saves always succeed."""
    cog = make_manual_worker(bot)
    cog._save = AsyncMock(return_value=True)
    return cog


def make_manual_detail_job(topic_index=0):
    return SummaryJob.model_construct(
        guild_id=GUILD_ID,
        job_type="manual",
        claimed_by="worker",
        source="youtube",
        video_id=VIDEO_ID,
        operation=ManualSummaryOperation.DETAIL_ONE,
        topic_index=topic_index,
        discord_channel_id=123,
        requester_id=456,
        next_attempt_at=datetime.now(UTC),
    )


def make_worker_job(client, config, operation):
    bot = make_worker_bot(notebook_client=client)
    if operation == "automatic":
        cog = make_autosummary(bot)
        cog.summary_service = NotebookLMSummaryService(client, config=config)
        cog._save_item = AsyncMock(return_value=True)
        job = FakeSummaryJob(
            video_id=VIDEO_ID,
            channel_id="UC1",
            channel_name="Channel",
            title="A stream",
            available_at=datetime.now(UTC),
            next_attempt_at=datetime.now(UTC),
            status=JobStatus.QUEUED,
        )
    else:
        cog = make_manual_summary(bot)
        job = make_manual_detail_job()
        job.operation = {
            "topics": ManualSummaryOperation.TOPICS,
            "detail": ManualSummaryOperation.DETAIL_ONE,
            "all": ManualSummaryOperation.DETAIL_ALL,
        }[operation]
        job.title, job.channel_name = "A stream", "Channel"
    cog.settings = config
    return cog, job
