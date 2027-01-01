"""Slash commands for summaries, cached results, and queued jobs."""

import asyncio
from datetime import UTC, datetime, timedelta
from importlib import metadata
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from bson import ObjectId
from discord_fakes import (
    FakeChannelTarget,
    FakeInteraction,
)
from pymongo.errors import AutoReconnect, OperationFailure
from summary_fakes import (
    VIDEO_ID,
    VIDEO_REF,
    FakeNotebookClient,
    FakeSummaryJob,
    FakeVideoRecord,
    make_autosummary,
    make_manual_detail_job,
)
from workers import make_worker_bot

import vsummary.cogs.summarizer.cache as cache_module
import vsummary.cogs.summarizer.summarizer as summarizer_module
import vsummary.util.summarizer as summarizer_util
from vsummary.bot import Bot
from vsummary.cogs.autosummary.commands import AutosummaryCommands
from vsummary.cogs.summarizer.cache import SummaryCache
from vsummary.cogs.summarizer.summarizer import RequestRefused, Summarizer
from vsummary.model.channel import (
    JobStatus,
    ManualSummaryOperation,
    SummaryJob,
)
from vsummary.model.video import Topic, VideoSummary
from vsummary.settings import RuntimeConfig
from vsummary.util.summarizer import (
    NotebookLMSummaryService,
)
from vsummary.util.video import VideoRef, parse_non_space_video_source
from vsummary.util.video_work import VideoWorkCoordinator

pytestmark = pytest.mark.usefixtures("fake_storage")


@pytest.fixture
def fake_cache_collection(monkeypatch):
    async def delete_many(query):
        before = len(FakeVideoRecord.records)
        FakeVideoRecord.records[:] = [
            record
            for record in FakeVideoRecord.records
            if not all(getattr(record, key) == value for key, value in query.items())
        ]
        return SimpleNamespace(deleted_count=before - len(FakeVideoRecord.records))

    collection = SimpleNamespace(delete_many=AsyncMock(side_effect=delete_many))
    monkeypatch.setattr(VideoSummary, "get_pymongo_collection", lambda: collection)
    return collection


def test_deletecache_command_has_one_required_argument_and_existing_access_model():
    command = SummaryCache.deletecache
    assert command.name == "deletecache"
    assert [
        (parameter.display_name, parameter.required) for parameter in command.parameters
    ] == [("video_url_or_id", True)]
    assert (
        command.default_permissions
        == AutosummaryCommands.addignoredtopic.default_permissions
    )
    assert command.checks == AutosummaryCommands.addignoredtopic.checks


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("video", "expected"),
    [
        (f"https://youtu.be/{VIDEO_ID}?t=42", VideoRef("youtube", VIDEO_ID)),
        ("https://m.twitch.tv/videos/123456789", VideoRef("twitch", "123456789")),
        (
            "https://mobile.twitter.com/i/spaces/1OwxWwQOPlNxQ?foo=bar",
            VideoRef("x_space", "1OwxWwQOPlNxQ"),
        ),
        (
            "https://VIMEO.com:443/123456789#fragment",
            parse_non_space_video_source("https://vimeo.com/123456789"),
        ),
    ],
)
async def test_deletecache_normalizes_direct_references_without_availability_checks(
    monkeypatch, video, expected
):
    delete = AsyncMock(return_value=3)
    resolver = AsyncMock(
        side_effect=AssertionError("direct references must not need remote resolution")
    )
    monkeypatch.setattr(cache_module, "delete_cached_summary", delete, raising=False)
    monkeypatch.setattr(summarizer_module, "resolve_parsed_x_space", resolver)
    bot = make_worker_bot(notebook_client=FakeNotebookClient(), get_cog=AsyncMock())
    interaction = FakeInteraction()

    await SummaryCache.deletecache.callback(SummaryCache(bot), interaction, video)

    delete.assert_awaited_once_with(expected)
    resolver.assert_not_awaited()
    bot.get_cog.assert_not_called()
    assert bot.notebook_client.created == bot.notebook_client.prompts == []
    assert interaction.response.deferred == [{"thinking": True, "ephemeral": True}]
    assert interaction.followup.messages == [
        (
            "Deleted 3 cached summary records for this video across all languages.",
            {"ephemeral": True},
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [0, 1])
async def test_deletecache_reports_count_or_missing_cache_through_rate_limiter(
    monkeypatch, count
):
    monkeypatch.setattr(
        cache_module,
        "delete_cached_summary",
        AsyncMock(return_value=count),
        raising=False,
    )

    async def send(sender, content, **kwargs):
        return await sender(content, **kwargs)

    limiter = SimpleNamespace(send=AsyncMock(side_effect=send))
    bot = make_worker_bot(message_rate_limiter=limiter)
    interaction = FakeInteraction()
    await SummaryCache.deletecache.callback(SummaryCache(bot), interaction, VIDEO_ID)

    message = (
        "No cached summary found for this video."
        if count == 0
        else "Deleted 1 cached summary record for this video across all languages."
    )
    limiter.send.assert_awaited_once_with(
        interaction.followup.send, message, ephemeral=True
    )
    assert interaction.followup.messages == [(message, {"ephemeral": True})]


@pytest.mark.asyncio
@pytest.mark.parametrize("contains_space", [False, True])
async def test_deletecache_resolves_x_posts_using_existing_media_fallback(
    monkeypatch, contains_space
):
    value = "https://x.com/example/status/1234567890123456789"
    space_ref = VideoRef(source="x_space", video_id="1OwxWwQOPlNxQ")
    resolver = AsyncMock(return_value=space_ref)
    if not contains_space:
        from vsummary.util.x_space import XPostWithoutSpaceError

        resolver.side_effect = XPostWithoutSpaceError(
            "This X post does not contain an X Space."
        )
    delete = AsyncMock(return_value=1)
    monkeypatch.setattr(summarizer_module, "resolve_parsed_x_space", resolver)
    monkeypatch.setattr(cache_module, "delete_cached_summary", delete, raising=False)

    parser = Mock(wraps=cache_module.parse_x_space_input)
    monkeypatch.setattr(cache_module, "parse_x_space_input", parser)
    await SummaryCache.deletecache.callback(
        SummaryCache(
            SimpleNamespace(
                video_work=VideoWorkCoordinator(), message_rate_limiter=None
            )
        ),
        FakeInteraction(),
        value,
    )
    parser.assert_called_once()

    resolver.assert_awaited_once_with(cache_module.parse_x_space_input(value))
    delete.assert_awaited_once_with(
        space_ref if contains_space else parse_non_space_video_source(value)
    )


@pytest.mark.asyncio
async def test_deletecache_requests_direct_space_url_when_post_cannot_be_resolved(
    monkeypatch,
):
    from vsummary.util.x_space import XSpaceResolutionError

    resolver = AsyncMock(
        side_effect=XSpaceResolutionError("This X Space is unavailable.")
    )
    delete = AsyncMock()
    monkeypatch.setattr(summarizer_module, "resolve_parsed_x_space", resolver)
    monkeypatch.setattr(cache_module, "delete_cached_summary", delete, raising=False)
    interaction = FakeInteraction()

    await SummaryCache.deletecache.callback(
        SummaryCache(
            SimpleNamespace(
                video_work=VideoWorkCoordinator(), message_rate_limiter=None
            )
        ),
        interaction,
        "https://x.com/example/status/1234567890123456789",
    )

    delete.assert_not_awaited()
    assert "direct X Space URL" in interaction.followup.messages[0][0]
    assert interaction.followup.messages[0][1] == {"ephemeral": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("video", ["http://127.0.0.1/video", "https://[invalid"])
async def test_deletecache_rejects_invalid_references_without_deleting(
    monkeypatch, video
):
    delete = AsyncMock()
    monkeypatch.setattr(cache_module, "delete_cached_summary", delete, raising=False)
    interaction = FakeInteraction()

    await SummaryCache.deletecache.callback(
        SummaryCache(
            SimpleNamespace(
                video_work=VideoWorkCoordinator(), message_rate_limiter=None
            )
        ),
        interaction,
        video,
    )

    delete.assert_not_awaited()
    assert len(interaction.followup.messages) == 1
    assert interaction.followup.messages[0][1] == {"ephemeral": True}


@pytest.mark.asyncio
async def test_deletecache_reports_database_failure_and_releases_lock(
    fake_cache_collection, caplog
):
    fake_cache_collection.delete_many.side_effect = OperationFailure(
        "database unavailable"
    )
    bot = make_worker_bot()
    interaction = FakeInteraction()

    await SummaryCache.deletecache.callback(SummaryCache(bot), interaction, VIDEO_ID)

    assert interaction.followup.messages == [
        ("Could not delete the cached summary. Please try again.", {"ephemeral": True})
    ]
    assert "Could not delete cached summary" in caplog.text
    async with asyncio.timeout(0.1):
        async with bot.video_work.for_video(VIDEO_REF):
            pass


@pytest.mark.asyncio
async def test_deletecache_waits_for_generation_and_preserves_jobs_and_delivery(
    monkeypatch, fake_cache_collection
):
    client = FakeNotebookClient(answers=['[{"name": "Concert"}]', "Concert details"])
    started = asyncio.Event()
    release = asyncio.Event()
    ask = client.chat.ask

    async def blocked_ask(notebook_id, prompt):
        started.set()
        await release.wait()
        return await ask(notebook_id, prompt)

    monkeypatch.setattr(client.chat, "ask", blocked_ask)
    target = FakeChannelTarget()
    bot = make_worker_bot(notebook_client=client, get_channel=lambda _: target)
    automatic = make_autosummary(bot)
    automatic.settings = RuntimeConfig(auto_summary_channel_id=123)
    automatic.summary_service = NotebookLMSummaryService(client)
    automatic._save_item = AsyncMock(return_value=True)
    job = FakeSummaryJob(
        video_id=VIDEO_ID,
        channel_id="UC1",
        channel_name="Channel",
        title="Video",
        available_at=datetime.now(UTC),
        next_attempt_at=datetime.now(UTC),
        status=JobStatus.QUEUED,
    )
    queued_job = make_manual_detail_job()
    queued_before = queued_job.model_dump()
    interaction = FakeInteraction()
    generation = asyncio.create_task(automatic._generate_for_job(job))
    await started.wait()
    deletion = asyncio.create_task(
        SummaryCache.deletecache.callback(SummaryCache(bot), interaction, VIDEO_ID)
    )
    await asyncio.sleep(0)

    assert interaction.response.deferred == [{"thinking": True, "ephemeral": True}]
    fake_cache_collection.delete_many.assert_not_awaited()
    release.set()
    assert await generation
    await deletion

    fake_cache_collection.delete_many.assert_awaited_once_with(
        {"source": "youtube", "video_id": VIDEO_ID}
    )
    assert FakeVideoRecord.records == []
    assert job.status is JobStatus.READY_TO_DELIVER
    assert job.summary_details == [Topic(name="Concert", detail="Concert details")]
    assert queued_job.model_dump() == queued_before
    assert target.messages == []
    assert len(client.prompts) == 2

    assert await automatic._deliver_for_job(job)
    assert job.status is JobStatus.COMPLETED
    assert "Concert details" in "".join(target.messages)
    assert len(client.prompts) == 2
    fresh_client = FakeNotebookClient(answers=['[{"name": "Fresh concert topic"}]'])
    topics = await summarizer_util.get_topic_list(fresh_client, VIDEO_REF)
    assert topics == [Topic(name="Fresh concert topic")]
    assert len(fresh_client.prompts) == 1


@pytest.mark.asyncio
async def test_topics_command_queues_youtube_topics_without_a_picker():
    manual_summary = SimpleNamespace(enqueue=AsyncMock())
    bot = make_worker_bot(
        get_cog=lambda name: manual_summary if name == "ManualSummary" else None
    )
    cog = Summarizer(bot)
    interaction = FakeInteraction()

    await Summarizer.topics.callback(cog, interaction, VIDEO_ID)

    assert interaction.response.deferred == [{"thinking": True, "ephemeral": True}]
    assert interaction.followup.messages == [
        (
            "YouTube video topics are queued and will be posted here.",
            {"ephemeral": True},
        ),
    ]
    manual_summary.enqueue.assert_awaited_once_with(
        guild_id=789,
        ref=VIDEO_REF,
        operation=ManualSummaryOperation.TOPICS,
        channel_id=123,
        requester_id=456,
    )
    assert not hasattr(summarizer_module, "get_topic_list")


@pytest.mark.asyncio
async def test_topics_command_reports_invalid_video_input():
    cog = Summarizer(make_worker_bot())
    interaction = FakeInteraction()

    await Summarizer.topics.callback(cog, interaction, "not-a-url")

    assert interaction.response.deferred == [{"thinking": True, "ephemeral": True}]
    assert interaction.followup.messages == [
        ("'not-a-url' is not a supported video source.", {"ephemeral": True})
    ]


@pytest.mark.asyncio
async def test_topics_command_queues_generic_media_url():
    manual_summary = SimpleNamespace(enqueue=AsyncMock())
    cog = Summarizer(make_worker_bot(get_cog=lambda _: manual_summary))
    interaction = FakeInteraction()

    await Summarizer.topics.callback(cog, interaction, "https://vimeo.com/123")

    assert interaction.followup.messages == [
        ("Media topics are queued and will be posted here.", {"ephemeral": True})
    ]
    assert manual_summary.enqueue.await_args.kwargs[
        "ref"
    ] == parse_non_space_video_source("https://vimeo.com/123")


@pytest.mark.asyncio
async def test_detail_reports_generic_media_preflight_failure():
    from vsummary.util.audio import MediaError

    manual_summary = SimpleNamespace(
        enqueue=AsyncMock(side_effect=MediaError("Could not resolve the media host."))
    )
    cog = Summarizer(make_worker_bot(get_cog=lambda _: manual_summary))
    interaction = FakeInteraction()

    await Summarizer.detail.callback(cog, interaction, "https://vimeo.com/123", 1)

    assert interaction.followup.messages == [
        ("Could not resolve the media host.", {"ephemeral": True})
    ]


@pytest.mark.asyncio
async def test_x_post_without_space_falls_back_to_generic_media(monkeypatch):
    from vsummary.util.x_space import XPostWithoutSpaceError

    manual_summary = SimpleNamespace(enqueue=AsyncMock())
    cog = Summarizer(make_worker_bot(get_cog=lambda _: manual_summary))
    interaction = FakeInteraction()
    monkeypatch.setattr(
        summarizer_module,
        "resolve_parsed_x_space",
        AsyncMock(side_effect=XPostWithoutSpaceError("ordinary post")),
    )

    parser = Mock(wraps=summarizer_module.parse_x_space_input)
    monkeypatch.setattr(summarizer_module, "parse_x_space_input", parser)
    value = "https://twitter.com/speaker/status/123456789?ref=share"
    await Summarizer.topics.callback(cog, interaction, value)
    parser.assert_called_once()

    assert manual_summary.enqueue.await_args.kwargs[
        "ref"
    ] == parse_non_space_video_source(value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value",
    [
        "https://x.com/i/spaces/1OwxWwQOPlNxQ",
        "https://x.com/example/status/1234567890123456789",
    ],
)
async def test_topics_command_resolves_an_archived_x_space_before_enqueueing(
    monkeypatch,
    value,
):
    manual_summary = SimpleNamespace(enqueue=AsyncMock())
    bot = make_worker_bot(
        get_cog=lambda name: manual_summary if name == "ManualSummary" else None
    )
    cog = Summarizer(bot)
    interaction = FakeInteraction()
    x_space_ref = VideoRef(source="x_space", video_id="1OwxWwQOPlNxQ")
    resolver = AsyncMock(return_value=x_space_ref)
    monkeypatch.setattr(summarizer_module, "resolve_parsed_x_space", resolver)

    await Summarizer.topics.callback(cog, interaction, value)

    resolver.assert_awaited_once_with(cache_module.parse_x_space_input(value))
    assert interaction.response.deferred == [{"thinking": True, "ephemeral": True}]
    assert interaction.followup.messages == [
        ("X Space topics are queued and will be posted here.", {"ephemeral": True}),
    ]
    manual_summary.enqueue.assert_awaited_once_with(
        guild_id=789,
        ref=x_space_ref,
        operation=ManualSummaryOperation.TOPICS,
        channel_id=123,
        requester_id=456,
    )


@pytest.mark.asyncio
async def test_detail_command_reports_unarchived_x_space_without_queueing(monkeypatch):
    from vsummary.util.x_space import XSpaceResolutionError

    manual_summary = SimpleNamespace(enqueue=AsyncMock())
    cog = Summarizer(
        make_worker_bot(
            get_cog=lambda name: manual_summary if name == "ManualSummary" else None
        )
    )
    interaction = FakeInteraction()
    monkeypatch.setattr(
        summarizer_module,
        "resolve_parsed_x_space",
        AsyncMock(
            side_effect=XSpaceResolutionError(
                "This X Space has ended but has not been archived yet."
            )
        ),
    )

    await Summarizer.detail.callback(
        cog, interaction, "https://x.com/i/spaces/1OwxWwQOPlNxQ", None
    )

    assert interaction.response.deferred == [{"thinking": True, "ephemeral": True}]
    assert interaction.followup.messages == [
        ("This X Space has ended but has not been archived yet.", {"ephemeral": True}),
    ]
    manual_summary.enqueue.assert_not_awaited()


@pytest.mark.parametrize(
    ("values", "hours", "expected"),
    [
        ({}, 1, "**Queued** — {time}"),
        ({"retry_count": 1}, 1, "**Retrying (attempt 2 of 5)** — next try {time}"),
        # A due job waits only for its turn.
        ({"retry_count": 4}, -1, "**Retrying (attempt 5 of 5)** — {time}"),
        (
            {"retry_count": 5, "youtube_audio_fallback": True},
            -1,
            "**Retrying with audio** — {time}",
        ),
        (
            {"retry_count": 1, "wait_reason": "Server limit reached"},
            1,
            "**Waiting: Server limit reached** — next try {time}",
        ),
        ({"wait_reason": "Server limit reached"}, -1, "**Queued** — {time}"),
        (
            {"retry_count": 1, "status": JobStatus.GENERATING},
            -1,
            "**Generating** — {time}",
        ),
        (
            {"retry_count": 2, "status": JobStatus.READY_TO_DELIVER},
            -1,
            "**Ready to deliver** — {time}",
        ),
        (
            {"delivery_retry_count": 1, "status": JobStatus.READY_TO_DELIVER},
            1,
            "**Retrying to post (attempt 2 of 5)** — next try {time}",
        ),
    ],
)
async def test_queue_explains_retries_and_waits(monkeypatch, values, hours, expected):
    job = make_manual_detail_job()
    job.title, job.last_error = "Title", "secret details"
    job.next_attempt_at = datetime.now(UTC) + timedelta(hours=hours)
    for name, value in values.items():
        setattr(job, name, value)
    monkeypatch.setattr(
        summarizer_module,
        "SummaryJob",
        SimpleNamespace(
            find=lambda _: SimpleNamespace(to_list=AsyncMock(return_value=[job]))
        ),
    )
    interaction = FakeInteraction()

    await Summarizer.queue.callback(Summarizer(make_worker_bot()), interaction)

    [(reply, _)] = interaction.followup.messages
    time = discord.utils.format_dt(job.next_attempt_at, "S")
    assert f"> — {expected.format(time=time)} — ID" in reply
    assert "secret details" not in reply


@pytest.mark.asyncio
async def test_queue_lists_active_auto_and_manual_jobs_in_processing_order(monkeypatch):
    class QueueModel:
        jobs: ClassVar[list] = []
        query: ClassVar[object | None] = None

        @classmethod
        def find(cls, query):
            cls.query = query
            return SimpleNamespace(to_list=AsyncMock(return_value=cls.jobs))

    auto_jobs = type("AutoQueue", (QueueModel,), {"ephemeral": True})
    auto_jobs.jobs = [
        SimpleNamespace(
            video_id="dQw4w9WgXcQ",
            title="Auto video",
            id=ObjectId("000000000000000000000001"),
            status=JobStatus.QUEUED,
            next_attempt_at=datetime(2026, 9, 19, 12, tzinfo=UTC),
        )
    ]
    manual_jobs = type("ManualQueue", (QueueModel,), {"ephemeral": True})
    manual_jobs.jobs = [
        SimpleNamespace(
            source="twitch",
            video_id="123456789",
            title="Manual video",
            id=ObjectId("000000000000000000000003"),
            status=JobStatus.GENERATING,
            next_attempt_at=datetime.fromisoformat("2026-09-19T18:00:20+07:00"),
        ),
        SimpleNamespace(
            source="x_space",
            video_id="1DxleVnmlOmKL",
            title="Archived Space",
            id=ObjectId("000000000000000000000002"),
            status=JobStatus.READY_TO_DELIVER,
            next_attempt_at=datetime(2026, 9, 19, 11, 30, tzinfo=UTC),
        ),
        SimpleNamespace(
            source="yt_dlp",
            video_id="hash",
            source_url="https://vimeo.com/123",
            title="Other media",
            id=ObjectId("000000000000000000000004"),
            status=JobStatus.DELIVERING,
            next_attempt_at=datetime(2026, 9, 19, 11, 45, tzinfo=UTC),
        ),
    ]
    for job in (*auto_jobs.jobs, *manual_jobs.jobs):
        job.retry_count = job.delivery_retry_count = 0
        job.wait_reason = None
    for job in auto_jobs.jobs:
        job.job_type, job.source, job.source_url = "auto", "youtube", None
    for job in manual_jobs.jobs:
        job.job_type = "manual"
        if not hasattr(job, "source_url"):
            job.source_url = None
    auto_jobs.jobs += manual_jobs.jobs
    monkeypatch.setattr(summarizer_module, "SummaryJob", auto_jobs)
    interaction = FakeInteraction()

    await Summarizer.queue.callback(Summarizer(make_worker_bot()), interaction)

    assert interaction.response.deferred == [{"thinking": True, "ephemeral": True}]
    assert interaction.followup.messages == [
        (
            (
                "Active jobs:\n"
                "1. **Manual:** Manual video — <https://www.twitch.tv/videos/123456789> "
                "— **Generating** — <t:1789815620:S> — ID `000000000000000000000003`\n"
                "2. **Manual:** Archived Space — <https://x.com/i/spaces/1DxleVnmlOmKL> "
                "— **Ready to deliver** — <t:1789817400:S> — ID `000000000000000000000002`\n"
                "3. **Manual:** Other media — <https://vimeo.com/123> "
                "— **Delivering** — <t:1789818300:S> — ID `000000000000000000000004`\n"
                "4. **Auto:** Auto video — <https://www.youtube.com/watch?v=dQw4w9WgXcQ> "
                "— **Queued** — <t:1789819200:S> — ID `000000000000000000000001`"
            ),
            {"ephemeral": True},
        )
    ]
    assert auto_jobs.query == {
        "guild_id": 789,
        "status": {"$in": ["queued", "generating", "ready_to_deliver", "delivering"]},
    }
    assert not hasattr(summarizer_module, "get_topic_list")


@pytest.mark.parametrize("job_type", ["auto", "manual"])
@pytest.mark.parametrize(
    "status", [JobStatus.QUEUED, JobStatus.GENERATING, JobStatus.READY_TO_DELIVER]
)
async def test_canceljob_cancels_one_pending_job(monkeypatch, job_type, status):
    job_id = ObjectId()
    job = {
        "_id": job_id,
        "guild_id": 789,
        "job_type": job_type,
        "status": status.value,
        "claimed_by": None if status == JobStatus.QUEUED else "worker",
    }
    other_job = {**job, "_id": ObjectId()}
    foreign_job = {**job, "_id": ObjectId(), "guild_id": 111}

    async def update_one(query, update):
        for record in (job, other_job, foreign_job):
            if (
                record["_id"] == query["_id"]
                and record["guild_id"] == query["guild_id"]
                and record["status"] in query["status"]["$in"]
            ):
                record.update(update["$set"])
                return SimpleNamespace(matched_count=1)
        return SimpleNamespace(matched_count=0)

    collection = SimpleNamespace(update_one=AsyncMock(side_effect=update_one))
    monkeypatch.setattr(SummaryJob, "get_pymongo_collection", lambda: collection)
    cog = Summarizer(SimpleNamespace(message_rate_limiter=None))
    interaction = FakeInteraction()

    await Summarizer.canceljob.callback(cog, interaction, f" {job_id} ")

    collection.update_one.assert_awaited_once_with(
        {
            "_id": job_id,
            "guild_id": 789,
            "status": {"$in": ["queued", "generating", "ready_to_deliver"]},
        },
        {
            "$set": {
                "status": "cancelled",
                "claimed_by": None,
                "claimed_at": None,
                "lease_expires_at": None,
            }
        },
    )
    assert job["status"] == "cancelled"
    assert job["claimed_by"] is None
    assert other_job["status"] == status.value
    assert interaction.response.deferred == [{"thinking": True, "ephemeral": True}]
    assert interaction.followup.messages == [
        (f"Cancelled job `{job_id}`.", {"ephemeral": True})
    ]

    for finished_or_foreign in (job_id, foreign_job["_id"]):
        retry = FakeInteraction()
        await Summarizer.canceljob.callback(cog, retry, str(finished_or_foreign))

        assert retry.followup.messages == [
            ("That job is no longer pending.", {"ephemeral": True})
        ]
    assert foreign_job["status"] == status.value


async def test_canceljob_rejects_invalid_id_before_touching_mongodb(monkeypatch):
    get_collection = Mock()
    monkeypatch.setattr(SummaryJob, "get_pymongo_collection", get_collection)
    cog = Summarizer(SimpleNamespace(message_rate_limiter=None))
    interaction = FakeInteraction()

    await Summarizer.canceljob.callback(cog, interaction, "1")

    get_collection.assert_not_called()
    assert interaction.followup.messages == [
        ("Enter a job ID shown by /queue.", {"ephemeral": True})
    ]


@pytest.mark.parametrize("status", [None, "delivering", "completed", "failed"])
async def test_canceljob_rejects_missing_or_non_cancellable_job(monkeypatch, status):
    job_id = ObjectId()

    async def update_one(query, _update):
        return SimpleNamespace(matched_count=int(status in query["status"]["$in"]))

    collection = SimpleNamespace(update_one=AsyncMock(side_effect=update_one))
    monkeypatch.setattr(SummaryJob, "get_pymongo_collection", lambda: collection)
    cog = Summarizer(SimpleNamespace(message_rate_limiter=None))
    interaction = FakeInteraction()

    await Summarizer.canceljob.callback(cog, interaction, str(job_id))

    collection.update_one.assert_awaited_once()
    assert interaction.followup.messages == [
        ("That job is no longer pending.", {"ephemeral": True})
    ]


async def test_canceljob_reports_unconfirmed_result_after_database_error(
    monkeypatch, caplog
):
    job_id = ObjectId()
    collection = SimpleNamespace(update_one=AsyncMock(side_effect=AutoReconnect()))
    monkeypatch.setattr(SummaryJob, "get_pymongo_collection", lambda: collection)
    cog = Summarizer(SimpleNamespace(message_rate_limiter=None))
    interaction = FakeInteraction()

    await Summarizer.canceljob.callback(cog, interaction, str(job_id))

    assert interaction.followup.messages == [
        (
            "Could not confirm whether the job was cancelled. Check /queue.",
            {"ephemeral": True},
        ),
    ]
    assert str(job_id) in caplog.text


@pytest.mark.asyncio
async def test_detail_command_queues_youtube_summary_for_durable_delivery():
    manual_summary = SimpleNamespace(enqueue=AsyncMock())
    cog = Summarizer(
        make_worker_bot(
            get_cog=lambda name: manual_summary if name == "ManualSummary" else None
        )
    )
    all_interaction = FakeInteraction()

    await Summarizer.detail.callback(cog, all_interaction, VIDEO_ID, None)

    assert all_interaction.followup.messages == [
        (
            "YouTube video summary is queued and will be posted here.",
            {"ephemeral": True},
        ),
    ]
    manual_summary.enqueue.assert_awaited_once_with(
        guild_id=789,
        ref=VIDEO_REF,
        operation=ManualSummaryOperation.DETAIL_ALL,
        topic_index=None,
        channel_id=123,
        requester_id=456,
    )

    one_interaction = FakeInteraction()

    await Summarizer.detail.callback(cog, one_interaction, VIDEO_ID, 2)

    assert one_interaction.followup.messages == [
        (
            "YouTube video summary is queued and will be posted here.",
            {"ephemeral": True},
        ),
    ]
    assert manual_summary.enqueue.await_args_list[-1].kwargs == {
        "guild_id": 789,
        "ref": VIDEO_REF,
        "operation": ManualSummaryOperation.DETAIL_ONE,
        "topic_index": 1,
        "channel_id": 123,
        "requester_id": 456,
    }
    assert not hasattr(summarizer_module, "get_topic_details")
    assert not hasattr(summarizer_module, "get_topic_details_all")


@pytest.mark.asyncio
async def test_detail_command_reports_unsupported_source_without_queueing():
    manual_summary = SimpleNamespace(enqueue=AsyncMock())
    cog = Summarizer(
        make_worker_bot(
            get_cog=lambda name: manual_summary if name == "ManualSummary" else None
        )
    )
    interaction = FakeInteraction()

    await Summarizer.detail.callback(cog, interaction, "not-a-url", 1)

    assert interaction.followup.messages == [
        ("'not-a-url' is not a supported video source.", {"ephemeral": True}),
    ]
    manual_summary.enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_version_command_reports_installed_package_version(monkeypatch):
    installed_version = Mock(return_value="2.3.4")
    monkeypatch.setattr(metadata, "version", installed_version)
    holodex = SimpleNamespace(aclose=AsyncMock())
    interaction = FakeInteraction()

    async with Bot(
        notebook_client=object(),
        settings=RuntimeConfig(discord_guild_id=789),
        holodex=holodex,
    ) as bot:
        await bot.load_extension("vsummary.cogs.misc.version")
        command = bot.tree.get_command("version")
        assert command is not None
        assert command.parameters == []
        assert bot.tree.get_command("ping") is None

        await command.callback(command.binding, interaction)

    installed_version.assert_called_once_with("vsummary")
    assert interaction.response.sent == "VSummary v2.3.4"
    assert interaction.response.sent_kwargs == {"ephemeral": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "denied", "missing"),
    [
        ("topics", "send_messages", "Send Messages"),
        ("detail", "create_public_threads", "Create Public Threads"),
    ],
)
async def test_commands_refuse_channels_without_required_permissions(
    command, denied, missing
):
    manual_summary = SimpleNamespace(enqueue=AsyncMock())
    cog = Summarizer(make_worker_bot(get_cog=lambda _: manual_summary))
    interaction = FakeInteraction()
    interaction.app_permissions.update(**{denied: False})

    await getattr(Summarizer, command).callback(cog, interaction, VIDEO_ID)

    assert interaction.followup.messages == [
        (
            (
                "I can't post results in this channel. Ask a server admin to give "
                f"me: {missing}."
            ),
            {"ephemeral": True},
        )
    ]
    manual_summary.enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_single_detail_does_not_need_thread_permissions():
    manual_summary = SimpleNamespace(enqueue=AsyncMock())
    cog = Summarizer(make_worker_bot(get_cog=lambda _: manual_summary))
    interaction = FakeInteraction()
    interaction.app_permissions.update(
        create_public_threads=False, send_messages_in_threads=False
    )

    await Summarizer.detail.callback(cog, interaction, VIDEO_ID, 1)

    manual_summary.enqueue.assert_awaited_once()


def test_management_commands_default_to_server_managers():
    managed = {
        "addchannel",
        "removechannel",
        "addignoredtopic",
        "removeignoredtopic",
        "deletecache",
    }
    commands = [
        *AutosummaryCommands.__cog_app_commands__,
        *Summarizer.__cog_app_commands__,
        *SummaryCache.__cog_app_commands__,
    ]
    restricted = {c.name for c in commands if c.default_permissions is not None}

    assert restricted == managed
    for command in commands:
        if command.name in managed:
            assert command.default_permissions == discord.Permissions(manage_guild=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [True, False])
@pytest.mark.parametrize(
    ("command", "reply"),
    [
        (
            Summarizer.topics,
            "YouTube video topics are queued and will be posted here.",
        ),
        (
            Summarizer.detail,
            "YouTube video summary is queued and will be posted here.",
        ),
    ],
)
async def test_queued_reply_explains_a_wait_for_a_busy_video(command, reply, busy):
    bot = make_worker_bot()
    own_job = bot.video_work.for_video(VIDEO_REF)

    async def enqueue(**_):
        # The worker can start this very job before the reply is sent.
        if not busy:
            await own_job.__aenter__()

    bot.get_cog = lambda _: SimpleNamespace(enqueue=enqueue)
    interaction = FakeInteraction()
    used_ref = VIDEO_REF if busy else VideoRef(source="twitch", video_id=VIDEO_ID)

    async with bot.video_work.for_video(used_ref):
        await command.callback(Summarizer(bot), interaction, VIDEO_ID)
    if not busy:
        await own_job.__aexit__(None, None, None)

    if busy:
        reply += (
            " Another job is using this recording, so yours will start after that one "
            "finishes."
        )
    assert interaction.followup.messages == [(reply, {"ephemeral": True})]


async def test_queued_reply_promises_no_wait_for_a_saved_result(monkeypatch):
    monkeypatch.setattr(
        summarizer_module, "has_saved_result", AsyncMock(return_value=True)
    )
    bot = make_worker_bot(get_cog=lambda _: SimpleNamespace(enqueue=AsyncMock()))
    interaction = FakeInteraction()

    async with bot.video_work.for_video(VIDEO_REF):
        await Summarizer.topics.callback(Summarizer(bot), interaction, VIDEO_ID)

    [(reply, _)] = interaction.followup.messages
    assert reply == "YouTube video topics are queued and will be posted here."


@pytest.mark.parametrize(
    ("command", "arguments", "expected"),
    [
        ("topics", (), (ManualSummaryOperation.TOPICS, None)),
        ("detail", (), (ManualSummaryOperation.DETAIL_ALL, None)),
        ("detail", (3,), (ManualSummaryOperation.DETAIL_ONE, 2)),
    ],
)
async def test_subclass_can_refuse_a_request_before_it_is_queued(
    command, arguments, expected
):
    requests = []

    class Restricted(Summarizer):
        async def prepare_request(self, interaction, value, operation, topic_index):
            requests.append((value, operation, topic_index))
            raise RequestRefused("This server has no summaries left.")

    manual_summary = SimpleNamespace(enqueue=AsyncMock())
    cog = Restricted(make_worker_bot(get_cog=lambda _: manual_summary))
    interaction = FakeInteraction()
    registered = next(c for c in cog.get_app_commands() if c.name == command)

    await registered.callback(cog, interaction, VIDEO_ID, *arguments)

    assert requests == [(VIDEO_ID, *expected)]
    manual_summary.enqueue.assert_not_awaited()
    assert interaction.followup.messages == [
        ("This server has no summaries left.", {"ephemeral": True})
    ]
