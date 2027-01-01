import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from discord_fakes import make_text_channel, reload_job
from workers import FakeServerPolicy, make_auto_worker, make_worker_bot

import vsummary.cogs.autosummary.worker as worker_module
from vsummary.cogs.autosummary.autosummary import Autosummary
from vsummary.cogs.autosummary.worker import AutoSummaryWorker
from vsummary.cogs.manualsummary.manualsummary import ManualSummary
from vsummary.model.channel import JobStatus, SummaryJob
from vsummary.model.video import Topic
from vsummary.services.notebook_login import GenerationDeferred
from vsummary.services.summary_jobs import SummaryJobService
from vsummary.settings import RuntimeConfig
from vsummary.util.holodex import TransientHolodexError
from vsummary.util.summarizer import (
    InvalidSummaryResponse,
    PermanentSummaryError,
    SummaryRefused,
    TransientSummaryError,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_id", [None, 123])
async def test_auto_jobs_wait_until_destination_can_be_resolved(channel_id):
    cog = make_auto_worker(
        get_channel=Mock(return_value=None),
        policy=FakeServerPolicy({789: channel_id}),
    )
    job = object()
    cog._claim_next_job = AsyncMock(side_effect=[job, None])
    cog._process_pending_video = AsyncMock()

    await cog.process_due_videos()

    cog._claim_next_job.assert_not_awaited()
    cog._process_pending_video.assert_not_awaited()

    cog.bot.policy.channels[789] = 123
    cog.bot.get_channel.return_value = object()

    await cog.process_due_videos()

    assert cog._claim_next_job.await_count == 2
    cog._process_pending_video.assert_awaited_once_with(job)


class FakeJob:
    guild_id = 789
    source = "youtube"
    source_url = None
    detail_headings = ()
    thread_starter_id = None
    failure_notice = False
    id = None
    youtube_audio_fallback = False
    delivery_chunks = ()
    delivery_chunk_index = 0
    status = JobStatus.QUEUED

    def __init__(self):
        self.video_id = "video"
        self.channel_id = "channel"
        self.channel_name = "Channel"
        self.title = "Title"
        self.available_at = datetime.now(UTC)
        self.next_attempt_at = datetime.now(UTC)
        self.retry_count = 0
        self.delivery_retry_count = 0
        self.summary_details = []
        self.last_error = None
        self.saved = 0

    async def save(self):
        self.saved += 1


@pytest.fixture(autouse=True)
def fake_job_persistence(monkeypatch):
    original = AutoSummaryWorker._save_item

    async def save(cog, job):
        if isinstance(job, FakeJob):
            await job.save()
            return True
        return await original(cog, job)

    monkeypatch.setattr(AutoSummaryWorker, "_save_item", save)
    monkeypatch.setattr(
        SummaryJobService, "servers_with_due_jobs", AsyncMock(return_value=[789])
    )


def make_youtube_fallback_job(*, enabled=True, retry_count=1):
    cog = make_auto_worker(
        settings=SimpleNamespace(
            source_retry_limit=2,
            delivery_retry_limit=3,
            auto_summary_channel_id=123,
            youtube_yt_dlp_fallback_enabled=enabled,
        ),
        summary_service=SimpleNamespace(
            summarize=AsyncMock(side_effect=TransientSummaryError("no transcript"))
        ),
    )
    cog._save_item = AsyncMock(return_value=True)
    job = SummaryJob.model_construct(
        guild_id=789,
        job_type="auto",
        video_id="dQw4w9WgXcQ",
        channel_id="channel",
        channel_name="Channel",
        title="Title",
        available_at=datetime.now(UTC),
        next_attempt_at=datetime.now(UTC),
        retry_count=retry_count,
    )
    return cog, job


@pytest.mark.asyncio
async def test_auto_job_backoff_uses_operational_config():
    cog, job = make_youtube_fallback_job(enabled=False, retry_count=0)
    cog.settings = RuntimeConfig(
        source_retry_limit=5,
        retry_initial_delay_seconds=7,
        retry_multiplier=3,
    )
    for delay in (7, 21):
        before = datetime.now(UTC)
        await cog._fail(job, RuntimeError("offline"))
        assert delay <= (job.next_attempt_at - before).total_seconds() < delay + 1


@pytest.mark.asyncio
async def test_auto_invalid_response_retry_budget_comes_from_config():
    cog, job = make_youtube_fallback_job(retry_count=0)
    cog.settings = RuntimeConfig(invalid_summary_retries=2)
    error = InvalidSummaryResponse("bad JSON")
    cog.summary_service.summarize.side_effect = [
        error,
        error,
        [Topic(name="Intro", detail="Details")],
    ]
    assert await cog._generate_for_job(job)
    assert cog.summary_service.summarize.await_count == 3
    assert job.retry_count == 0


@pytest.mark.asyncio
async def test_auto_summary_queues_one_persisted_audio_fallback_after_native_retries():
    cog, job = make_youtube_fallback_job()
    before = datetime.now(UTC)

    assert not await cog._generate_for_job(job)

    assert job.status is JobStatus.QUEUED
    assert job.youtube_audio_fallback is True
    assert job.retry_count == 2
    assert before <= job.next_attempt_at <= datetime.now(UTC)
    assert not job.failure_notice
    cog._save_item.assert_awaited_once_with(job)
    assert SummaryJob.model_construct(**job.model_dump()).youtube_audio_fallback is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "retry_count", "permanent", "expected_status"),
    [
        (False, 1, False, JobStatus.READY_TO_DELIVER),
        (True, 0, False, JobStatus.QUEUED),
        (True, 1, True, JobStatus.READY_TO_DELIVER),
    ],
)
async def test_auto_summary_only_schedules_audio_fallback_for_eligible_failures(
    enabled,
    retry_count,
    permanent,
    expected_status,
):
    cog, job = make_youtube_fallback_job(enabled=enabled, retry_count=retry_count)
    if permanent:
        cog.summary_service.summarize.side_effect = PermanentSummaryError("invalid")

    assert not await cog._generate_for_job(job)

    assert job.status is expected_status
    assert job.youtube_audio_fallback is False


@pytest.mark.asyncio
async def test_holodex_failure_does_not_trigger_youtube_audio_fallback():
    cog, job = make_youtube_fallback_job()
    cog._refresh_video_topic = AsyncMock(side_effect=TransientHolodexError("offline"))

    assert not await cog._generate_for_job(job)

    assert job.status is JobStatus.READY_TO_DELIVER
    assert job.failure_notice
    assert job.youtube_audio_fallback is False
    cog.summary_service.summarize.assert_not_awaited()


@pytest.mark.asyncio
async def test_auto_audio_fallback_resumes_and_delivery_retries_reuse_its_output():
    cog, job = make_youtube_fallback_job(retry_count=2)
    job.youtube_audio_fallback = True
    job = SummaryJob.model_construct(**job.model_dump())
    cog.summary_service.summarize = AsyncMock(
        return_value=[Topic(name="Intro", detail="Details")]
    )
    target = SimpleNamespace(send=AsyncMock(side_effect=RuntimeError("discord down")))
    cog.bot.get_channel = lambda _: target

    await cog._process_pending_video(job)

    assert job.status is JobStatus.READY_TO_DELIVER
    assert job.summary_details == [Topic(name="Intro", detail="Details")]
    assert cog.summary_service.summarize.await_args.kwargs["use_youtube_audio"]
    assert cog.summary_service.summarize.await_args.args[0].source == "youtube"
    target.send = AsyncMock()
    await cog._process_pending_video(job)
    assert job.status is JobStatus.COMPLETED
    cog.summary_service.summarize.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        InvalidSummaryResponse("bad JSON"),
        TransientSummaryError("upload failed"),
        PermanentSummaryError("too large"),
    ],
)
async def test_auto_audio_fallback_failure_is_terminal_without_generation_retries(
    error,
):
    cog, job = make_youtube_fallback_job(retry_count=2)
    job.youtube_audio_fallback = True
    cog.summary_service.summarize.side_effect = error

    assert not await cog._generate_for_job(job)

    assert job.status is JobStatus.READY_TO_DELIVER
    assert job.failure_notice
    assert job.retry_count == 3
    cog.summary_service.summarize.assert_awaited_once()
    assert job.failure_notice
    assert job.delivery_chunks


@pytest.mark.asyncio
@pytest.mark.parametrize("last_error", ["summary source unavailable", None])
async def test_auto_pending_audio_fallback_stops_when_setting_is_disabled(last_error):
    cog, job = make_youtube_fallback_job(enabled=False, retry_count=2)
    job.youtube_audio_fallback = True
    job.last_error = last_error

    assert not await cog._generate_for_job(job)

    assert job.status is JobStatus.READY_TO_DELIVER
    assert job.failure_notice
    assert job.retry_count == 2
    assert job.last_error == "YouTube audio fallback is disabled."
    cog.summary_service.summarize.assert_not_awaited()
    assert job.failure_notice
    assert job.delivery_chunks


@pytest.mark.asyncio
async def test_auto_terminal_failure_notice_mentions_the_audio_fallback():
    cog, job = make_youtube_fallback_job(retry_count=3)
    job.youtube_audio_fallback = True
    target = SimpleNamespace(send=AsyncMock())
    cog.bot.get_channel = lambda _: target

    message = cog._failure_message(job)
    assert "2 normal attempts" in message
    assert "one yt-dlp audio fallback attempt" in message
    assert "no transcript could be fetched" not in message


@pytest.mark.asyncio
async def test_enabling_audio_fallback_does_not_revive_failed_auto_jobs():
    cog, job = make_youtube_fallback_job(retry_count=2)
    job.status = JobStatus.FAILED

    await cog._process_pending_video(job)

    assert job.status is JobStatus.FAILED
    cog.summary_service.summarize.assert_not_awaited()
    cog._save_item.assert_not_awaited()


@pytest.mark.asyncio
async def test_delivery_failure_keeps_persisted_summary_and_does_not_regenerate(
    monkeypatch,
):
    target = SimpleNamespace(send=AsyncMock(side_effect=RuntimeError("discord down")))
    cog = make_auto_worker(
        get_channel=lambda _: target,
        settings=SimpleNamespace(auto_summary_channel_id=123, delivery_retry_limit=3),
        summary_service=SimpleNamespace(
            summarize=AsyncMock(return_value=[Topic(name="Intro", detail="Details")])
        ),
    )
    job = FakeJob()

    await cog._process_pending_video(job)

    assert job.summary_details == [Topic(name="Intro", detail="Details")]
    assert job.status is JobStatus.READY_TO_DELIVER
    cog.summary_service.summarize.assert_awaited_once()
    assert job.last_error == "discord down"

    monkeypatch.setattr(target, "send", AsyncMock())
    await cog._process_pending_video(job)

    cog.summary_service.summarize.assert_awaited_once()
    assert job.status is JobStatus.COMPLETED


@pytest.mark.asyncio
async def test_claim_next_job_uses_current_beanie_collection_api(monkeypatch):
    record = {
        "guild_id": 789,
        "job_type": "auto",
        "video_id": "video",
        "channel_id": "channel",
        "channel_name": "Channel",
        "title": "Title",
        "available_at": datetime.now(UTC),
        "next_attempt_at": datetime.now(UTC),
        "status": JobStatus.GENERATING.value,
        "claimed_by": "worker",
        "claimed_at": datetime.now(UTC),
    }
    collection = SimpleNamespace(
        find_one_and_update=AsyncMock(side_effect=[None, record])
    )
    monkeypatch.setattr(
        SummaryJob,
        "get_pymongo_collection",
        classmethod(lambda cls: collection),
    )

    cog = make_auto_worker()

    claimed = await cog._claim_next_job()

    assert claimed.video_id == "video"
    assert collection.find_one_and_update.await_count == 2


@pytest.mark.asyncio
async def test_claim_next_job_reclaims_an_expired_delivery_lease(monkeypatch):
    now = datetime.now(UTC)
    record = {
        "guild_id": 789,
        "job_type": "auto",
        "video_id": "video",
        "channel_id": "channel",
        "channel_name": "Channel",
        "title": "Title",
        "available_at": now,
        "next_attempt_at": now,
        "status": JobStatus.DELIVERING.value,
        "claimed_by": "old-worker",
        "claimed_at": now - timedelta(hours=1),
        "lease_expires_at": now - timedelta(minutes=1),
    }
    collection = SimpleNamespace(find_one_and_update=AsyncMock(side_effect=[record]))
    monkeypatch.setattr(
        SummaryJob,
        "get_pymongo_collection",
        classmethod(lambda cls: collection),
    )

    cog = make_auto_worker(worker_id="new-worker")

    claimed = await cog._claim_next_job()

    assert claimed.status is JobStatus.DELIVERING
    reclaim_query = collection.find_one_and_update.await_args.args[0]["$or"][1]
    assert reclaim_query["status"] == JobStatus.DELIVERING.value
    assert reclaim_query["$or"][0]["lease_expires_at"]["$lte"] <= datetime.now(UTC)


@pytest.mark.asyncio
async def test_delivery_retry_resumes_after_the_last_confirmed_chunk():
    sent = []

    class Target:
        async def send(self, _content, *, embed, **_kwargs):
            sent.append(embed.footer.text)
            if len(sent) == 2:
                raise RuntimeError("discord down")

    cog = make_auto_worker(
        get_channel=lambda _: Target(),
        settings=SimpleNamespace(auto_summary_channel_id=123, delivery_retry_limit=3),
    )
    job = FakeJob()
    job.status = JobStatus.DELIVERING
    job.summary_details = [Topic(name="Topic", detail="a" * 5_000)]

    await cog._deliver_for_job(job)

    assert job.status is JobStatus.READY_TO_DELIVER
    assert job.delivery_chunk_index == 1
    assert job.saved == 3  # Initial state, first part, and error progress.
    first_chunk = sent[0]

    class WorkingTarget:
        async def send(self, _content, *, embed, **_kwargs):
            sent.append(embed.footer.text)

    cog.bot = make_worker_bot(get_channel=lambda _: WorkingTarget())
    await cog._deliver_for_job(job)

    assert sent.count(first_chunk) == 1
    assert job.status is JobStatus.COMPLETED
    assert job.delivery_chunk_index == len(job.delivery_chunks)
    assert job.saved == 5  # Retry initial state and completion add two saves.


@pytest.mark.asyncio
async def test_source_failure_uses_configured_retry_limit_in_notification():
    messages = []

    class Target:
        async def send(self, message):
            messages.append(message)

    cog = make_auto_worker(
        get_channel=lambda _: Target(),
        settings=SimpleNamespace(auto_summary_channel_id=123, source_retry_limit=2),
    )
    job = FakeJob()
    job.retry_count = 1

    await cog._fail(job, RuntimeError("no transcript"))

    assert job.status is JobStatus.READY_TO_DELIVER
    assert job.failure_notice
    assert "after 2 attempts" in job.delivery_chunks[0]
    assert not messages


@pytest.mark.asyncio
async def test_invalid_notebooklm_topic_response_retries_immediately_then_succeeds():
    cog = make_auto_worker(
        settings=SimpleNamespace(source_retry_limit=5),
        summary_service=SimpleNamespace(
            summarize=AsyncMock(
                side_effect=[
                    InvalidSummaryResponse("NotebookLM did not return JSON topic data"),
                    [Topic(name="Intro", detail="Details")],
                ]
            )
        ),
    )
    job = FakeJob()

    assert await cog._generate_for_job(job)

    assert cog.summary_service.summarize.await_count == 2
    assert job.retry_count == 0
    assert job.status is JobStatus.READY_TO_DELIVER
    assert job.last_error is None


@pytest.mark.asyncio
async def test_invalid_notebooklm_topic_response_queues_after_immediate_retry():
    error = InvalidSummaryResponse("NotebookLM did not return JSON topic data")
    cog = make_auto_worker(
        settings=SimpleNamespace(source_retry_limit=5),
        summary_service=SimpleNamespace(
            summarize=AsyncMock(side_effect=[error, error])
        ),
    )
    job = FakeJob()

    assert not await cog._generate_for_job(job)

    assert cog.summary_service.summarize.await_count == 2
    assert job.retry_count == 1
    assert job.status is JobStatus.QUEUED
    assert job.last_error == "NotebookLM did not return JSON topic data"
    assert job.next_attempt_at > datetime.now(UTC)


@pytest.mark.asyncio
async def test_generation_cancels_when_refreshed_topic_is_ignored(monkeypatch):
    published_at = datetime(2026, 9, 20, tzinfo=UTC)

    monkeypatch.setattr(
        worker_module, "policy_ignores_video", AsyncMock(return_value=True)
    )
    cog = make_auto_worker(
        holodex=SimpleNamespace(get_video_topic=AsyncMock(return_value="SHORTS"))
    )
    job = FakeJob()
    job.available_at = published_at

    assert not await cog._generate_for_job(job)

    cog.holodex.get_video_topic.assert_awaited_once_with(job.video_id)
    cog.summary_service.summarize.assert_not_awaited()
    assert job.status is JobStatus.CANCELLED
    assert job.retry_count == 0
    assert job.saved == 1


@pytest.mark.asyncio
async def test_cancellation_persists_and_releases_claimed_job(monkeypatch):
    published_at = datetime(2026, 9, 20, tzinfo=UTC)

    monkeypatch.setattr(
        worker_module, "policy_ignores_video", AsyncMock(return_value=True)
    )
    collection = SimpleNamespace(
        update_one=AsyncMock(return_value=SimpleNamespace(matched_count=1))
    )
    monkeypatch.setattr(
        SummaryJob,
        "get_pymongo_collection",
        classmethod(lambda cls: collection),
    )
    job = SummaryJob.model_construct(
        job_type="auto",
        id="job-id",
        video_id="video",
        channel_id="channel",
        channel_name="Channel",
        title="Title",
        available_at=published_at,
        next_attempt_at=datetime.now(UTC),
        status=JobStatus.GENERATING,
        claimed_by="worker",
        claimed_at=datetime.now(UTC),
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=15),
    )
    cog = make_auto_worker(
        holodex=SimpleNamespace(get_video_topic=AsyncMock(return_value="shorts"))
    )

    assert not await cog._generate_for_job(job)

    query, update = collection.update_one.await_args.args
    assert query == {"_id": "job-id", "job_type": "auto", "claimed_by": "worker"}
    assert update["$set"]["status"] == JobStatus.CANCELLED
    assert update["$set"]["claimed_by"] is None
    assert update["$set"]["lease_expires_at"] is None
    cog.summary_service.summarize.assert_not_awaited()


@pytest.mark.asyncio
async def test_generation_uses_policy_effective_at_video_publication(monkeypatch):
    published_at = datetime(2026, 9, 20, tzinfo=UTC)

    monkeypatch.setattr(
        worker_module, "policy_ignores_video", AsyncMock(return_value=False)
    )
    cog = make_auto_worker(
        summary_service=SimpleNamespace(
            summarize=AsyncMock(return_value=[Topic(name="Intro", detail="Details")])
        ),
        holodex=SimpleNamespace(get_video_topic=AsyncMock(return_value="shorts")),
    )
    job = FakeJob()
    job.available_at = published_at

    assert await cog._generate_for_job(job)
    cog.summary_service.summarize.assert_awaited_once()
    assert job.status is JobStatus.READY_TO_DELIVER


@pytest.mark.asyncio
async def test_generation_continues_after_two_failed_topic_refreshes():
    cog = make_auto_worker(
        settings=SimpleNamespace(source_retry_limit=5),
        summary_service=SimpleNamespace(
            summarize=AsyncMock(return_value=[Topic(name="Intro", detail="Details")])
        ),
        holodex=SimpleNamespace(
            get_video_topic=AsyncMock(
                side_effect=[
                    TransientHolodexError("unavailable"),
                    TransientHolodexError("still unavailable"),
                ]
            )
        ),
    )
    job = FakeJob()

    assert await cog._generate_for_job(job)

    assert cog.holodex.get_video_topic.await_count == 2
    cog.summary_service.summarize.assert_awaited_once()
    assert job.status is JobStatus.READY_TO_DELIVER
    assert job.retry_count == 0


@pytest.mark.asyncio
async def test_second_topic_refresh_can_still_cancel_ignored_video(monkeypatch):
    published_at = datetime(2026, 9, 20, tzinfo=UTC)

    monkeypatch.setattr(
        worker_module, "policy_ignores_video", AsyncMock(return_value=True)
    )
    cog = make_auto_worker(
        holodex=SimpleNamespace(
            get_video_topic=AsyncMock(
                side_effect=[TransientHolodexError("unavailable"), "shorts"]
            )
        )
    )
    job = FakeJob()
    job.available_at = published_at

    assert not await cog._generate_for_job(job)

    assert cog.holodex.get_video_topic.await_count == 2
    cog.summary_service.summarize.assert_not_awaited()
    assert job.status is JobStatus.CANCELLED


@pytest.mark.asyncio
async def test_missing_topic_is_retried_before_generation(monkeypatch):
    published_at = datetime(2026, 9, 20, tzinfo=UTC)

    monkeypatch.setattr(
        worker_module, "policy_ignores_video", AsyncMock(return_value=True)
    )
    cog = make_auto_worker(
        holodex=SimpleNamespace(get_video_topic=AsyncMock(side_effect=[None, "shorts"]))
    )
    job = FakeJob()
    job.available_at = published_at

    assert not await cog._generate_for_job(job)

    assert cog.holodex.get_video_topic.await_count == 2
    cog.summary_service.summarize.assert_not_awaited()
    assert job.status is JobStatus.CANCELLED


@pytest.mark.asyncio
async def test_owned_job_writes_include_the_current_claimed_by(monkeypatch):
    job = SummaryJob.model_construct(
        job_type="auto",
        id="job-id",
        video_id="video",
        channel_id="channel",
        channel_name="Channel",
        title="Title",
        available_at=datetime.now(UTC),
        next_attempt_at=datetime.now(UTC),
        status=JobStatus.GENERATING,
        claimed_by="worker",
    )
    collection = SimpleNamespace(
        update_one=AsyncMock(return_value=SimpleNamespace(matched_count=1))
    )
    monkeypatch.setattr(
        SummaryJob,
        "get_pymongo_collection",
        classmethod(lambda cls: collection),
    )
    cog = make_auto_worker()

    assert await cog._save_item(job)
    assert collection.update_one.await_args.args[0] == {
        "_id": "job-id",
        "job_type": "auto",
        "claimed_by": "worker",
    }


def make_auto_delivery(topics):
    cog, job = make_youtube_fallback_job()
    job.summary_details = topics
    job.status = JobStatus.DELIVERING
    job.claimed_by = "worker"
    channel, message, thread = make_text_channel()
    cog.bot.get_channel = lambda _: channel
    return cog, job, channel, message, thread


TWO_TOPICS = [
    Topic(name="Intro", detail="First"),
    Topic(name="Outro", detail="Last"),
]


@pytest.mark.asyncio
async def test_auto_summary_posts_an_overview_and_a_thread():
    cog, job, channel, message, thread = make_auto_delivery(TWO_TOPICS)

    assert await cog._deliver_for_job(job)

    channel.send.assert_awaited_once()
    card = channel.send.await_args.kwargs["embed"]
    assert card.title == "Title"
    assert card.url == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert card.author.name == "Channel"
    assert card.description is None
    assert card.footer.text == "2 topics"
    message.create_thread.assert_awaited_once_with(name="Title")
    embeds = [call.kwargs["embed"] for call in thread.send.await_args_list]
    assert [(e.title, e.description, e.footer.text) for e in embeds] == [
        ("1. Intro", "First", "Title · Topic 1"),
        ("2. Outro", "Last", "Title · Topic 2"),
    ]
    assert job.status is JobStatus.COMPLETED


@pytest.mark.asyncio
async def test_auto_overview_without_embeds_omits_topic_names():
    cog, job, *_ = make_auto_delivery(TWO_TOPICS)
    channel, _, thread = make_text_channel(embeds=False)
    cog.bot.get_channel = lambda _: channel

    assert await cog._deliver_for_job(job)

    channel.send.assert_awaited_once()
    assert channel.send.await_args.args[0] == (
        "**Title**\n<https://www.youtube.com/watch?v=dQw4w9WgXcQ>\n2 topics"
    )
    assert thread.send.await_count == 2


@pytest.mark.asyncio
async def test_auto_summary_is_not_posted_without_thread_permission():
    cog, job, _, _, _ = make_auto_delivery(TWO_TOPICS)
    channel, message, _ = make_text_channel(threads=False)
    cog.bot.get_channel = lambda _: channel

    assert not await cog._deliver_for_job(job)

    channel.send.assert_not_awaited()
    message.create_thread.assert_not_awaited()
    assert job.status is JobStatus.READY_TO_DELIVER


@pytest.mark.asyncio
async def test_auto_jobs_wait_until_permissions_are_granted(caplog):
    cog, job = make_youtube_fallback_job()
    cog._claim_next_job = AsyncMock(side_effect=[job, None])
    cog._process_pending_video = AsyncMock()
    blocked, _, _ = make_text_channel(threads=False)
    cog.bot.get_channel = lambda _: blocked

    await cog.process_due_videos()

    cog._claim_next_job.assert_not_awaited()
    assert "Create Public Threads, Send Messages in Threads" in caplog.text

    allowed, _, _ = make_text_channel()
    cog.bot.get_channel = lambda _: allowed
    await cog.process_due_videos()

    cog._process_pending_video.assert_awaited_once_with(job)


@pytest.mark.asyncio
async def test_auto_delivery_resumes_in_the_same_thread():
    cog, job, channel, message, thread = make_auto_delivery(TWO_TOPICS)
    thread.send.side_effect = [None, RuntimeError("Discord unavailable")]
    assert not await cog._deliver_for_job(job)

    job = reload_job(job)
    thread.send = AsyncMock()
    cog.bot.get_channel = {123: channel, 999: thread}.get
    assert await cog._deliver_for_job(job)

    thread.send.assert_awaited_once()
    assert thread.send.await_args.kwargs["embed"].title == "2. Outro"
    channel.send.assert_awaited_once()
    message.create_thread.assert_awaited_once()


@pytest.mark.asyncio
async def test_auto_text_saved_before_cards_is_delivered_unchanged():
    cog, job, channel, message, _ = make_auto_delivery(TWO_TOPICS)
    job.delivery_chunks = ["old first", "old second"]
    job.delivery_chunk_index = 1

    assert await cog._deliver_for_job(job)

    channel.send.assert_awaited_once_with("old second")
    message.create_thread.assert_not_awaited()


@pytest.mark.asyncio
async def test_auto_jobs_do_not_use_a_channel_in_another_server(caplog):
    cog, job = make_youtube_fallback_job()
    cog._claim_next_job = AsyncMock(side_effect=[job, None])
    channel, _, _ = make_text_channel()
    channel.guild.id = 111
    cog.bot.get_channel = lambda _: channel

    await cog.process_due_videos()

    cog._claim_next_job.assert_not_awaited()
    assert "is not in server 789" in caplog.text


@pytest.mark.asyncio
async def test_a_server_without_a_usable_channel_does_not_pause_the_others(
    monkeypatch, caplog
):
    channel, _, _ = make_text_channel()
    cog = make_auto_worker(
        get_channel=lambda channel_id: channel if channel_id == 123 else None,
        policy=FakeServerPolicy({789: 123, 111: 456, 222: None}),
    )
    monkeypatch.setattr(
        SummaryJobService,
        "servers_with_due_jobs",
        AsyncMock(return_value=[111, 222, 333, 789]),
    )
    jobs = [object(), object()]
    cog._claim_next_job = AsyncMock(side_effect=[*jobs, None])
    cog._process_pending_video = AsyncMock()

    await cog.process_due_videos()

    assert [call.args for call in cog._claim_next_job.await_args_list] == [([789],)] * 3
    assert [c.args[0] for c in cog._process_pending_video.await_args_list] == jobs
    # Each problem is reported once per run, and unserved servers never are.
    messages = [record.getMessage() for record in caplog.records]
    assert sum("456 not found" in message for message in messages) == 1
    assert sum("server 222" in message for message in messages) == 1
    assert not any("333" in message for message in messages)


@pytest.mark.asyncio
async def test_policy_can_postpone_generation_without_using_a_retry():
    cog, job = make_youtube_fallback_job()
    retry_at = datetime.now(UTC) + timedelta(hours=3)
    cog.bot.policy.before_generation.side_effect = GenerationDeferred("limit", retry_at)

    async def summarize(_ref, *, before_notebook, content_rules):
        await before_notebook()
        raise AssertionError("the policy must stop generation")

    cog.summary_service.summarize = summarize

    assert not await cog._generate_for_job(job)

    cog.bot.policy.before_generation.assert_awaited_once_with(job)
    assert job.status is JobStatus.QUEUED
    assert job.next_attempt_at == retry_at
    assert job.retry_count == 1
    assert not job.youtube_audio_fallback


@pytest.mark.asyncio
async def test_auto_worker_stops_claiming_when_permissions_are_lost():
    cog, job = make_youtube_fallback_job()
    allowed, _, _ = make_text_channel()
    blocked, _, _ = make_text_channel(threads=False)
    cog.bot.get_channel = lambda _: allowed
    cog._claim_next_job = AsyncMock(return_value=job)

    async def process(_):
        cog.bot.get_channel = lambda _: blocked

    cog._process_pending_video = AsyncMock(side_effect=process)

    await cog.process_due_videos()

    cog._claim_next_job.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["auto", "manual"])
async def test_shutdown_stops_the_running_job_before_releasing_it(monkeypatch, kind):
    started, stopped = asyncio.Event(), asyncio.Event()
    bot = make_worker_bot(wait_until_ready=AsyncMock())

    async def work():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    if kind == "auto":
        cog = Autosummary(bot, start_polling=False)
        cog.poller.check_new_videos = AsyncMock()
        cog.worker.process_due_videos = work
        loop = cog.worker_loop
        start = cog.poll_loop.start
    else:
        cog = ManualSummary(bot, start_worker=False)
        cog.process_due_jobs = work
        loop = cog.worker_loop
        start = loop.start
    released = []

    async def release(jobs):
        released.append((jobs.job_type, jobs.worker_id, loop.get_task().cancelling()))

    monkeypatch.setattr(SummaryJobService, "release_claims", release)
    start()
    await asyncio.wait_for(started.wait(), 1)

    await cog.close()

    worker_id = cog.worker.worker_id if kind == "auto" else cog.worker_id
    assert released == [(kind, worker_id, 1)]
    await asyncio.wait_for(stopped.wait(), 1)


async def test_refused_automatic_summary_is_cancelled_silently(caplog):
    cog, job = make_youtube_fallback_job()
    cog.summary_service.summarize.side_effect = SummaryRefused("Not allowed.")

    assert not await cog._generate_for_job(job)

    options = cog.summary_service.summarize.await_args.kwargs
    assert options["content_rules"] is cog.bot.policy.content_rules
    assert job.status is JobStatus.CANCELLED
    assert job.last_error == "Not allowed."
    assert job.claimed_by is None
    assert not job.delivery_chunks
    cog._save_item.assert_awaited_once_with(job)
    assert not [r for r in caplog.records if r.levelname in {"WARNING", "ERROR"}]
