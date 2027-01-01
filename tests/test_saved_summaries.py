"""Requests with saved results must not wait for slow jobs. Needs MONGODB_TEST_URI."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from discord_fakes import make_text_channel
from summary_fakes import FakeNotebookClient
from workers import make_manual_worker, make_saved_worker, make_worker_bot

from vsummary.cogs.manualsummary import manualsummary as module
from vsummary.model.channel import JobStatus, ManualSummaryOperation, SummaryJob
from vsummary.model.video import Topic, VideoSummary
from vsummary.settings import RuntimeConfig
from vsummary.util.summarizer import has_saved_result
from vsummary.util.video import VideoRef

TOPICS = ManualSummaryOperation.TOPICS
ONE = ManualSummaryOperation.DETAIL_ONE
ALL = ManualSummaryOperation.DETAIL_ALL


async def save_video(video_id, *details, language="english"):
    return await VideoSummary(
        source="youtube",
        video_id=video_id,
        output_language=language,
        topics=[Topic(name="Topic", detail=detail) for detail in details],
    ).insert()


async def request(video_id, operation=ALL, *, due=0, **values):
    return await SummaryJob(
        guild_id=789,
        job_type="manual",
        video_id=video_id,
        title="Title",
        channel_name="Channel",
        operation=operation,
        discord_channel_id=123,
        requester_id=456,
        next_attempt_at=datetime.now(UTC) + timedelta(minutes=due),
        **values,
    ).insert()


async def status_of(job):
    return (await SummaryJob.get(job.id)).status


@pytest.fixture
def bot(database):
    channel, _, _ = make_text_channel()
    return make_worker_bot(
        notebook_client=FakeNotebookClient(), get_channel=lambda _: channel
    )


async def test_saved_results_are_posted_while_another_video_is_summarized(bot):
    """Hold one slow job open and check that later requests still finish."""
    asked, release = asyncio.Event(), asyncio.Event()

    async def slow_answer(*_):
        asked.set()
        await release.wait()
        return SimpleNamespace(answer='[{"name": "Topic"}]')

    bot.notebook_client.chat.ask = slow_answer
    await save_video("saved", "detail")
    slow = await request("new", TOPICS, due=-5)
    saved = [
        await request("saved", TOPICS),
        await request("saved", ONE, topic_index=0),
        await request("saved", ALL),
    ]
    waiting = await request("other")
    slow_worker = asyncio.create_task(make_manual_worker(bot).process_due_jobs())
    await asyncio.wait_for(asked.wait(), 5)

    await asyncio.wait_for(make_saved_worker(bot).process_due_jobs(), 5)

    assert [await status_of(job) for job in saved] == [JobStatus.COMPLETED] * 3
    assert await status_of(slow) is JobStatus.GENERATING
    assert await status_of(waiting) is JobStatus.QUEUED
    assert len(bot.notebook_client.created) == 1
    bot.policy.before_generation.assert_awaited_once()
    slow_worker.cancel()
    await asyncio.gather(slow_worker, return_exceptions=True)


async def test_saved_topics_are_posted_while_their_details_are_generated(bot):
    await save_video("video", None)
    topics = await request("video", TOPICS)
    details = await request("video", ALL)

    async with bot.video_work.for_video(VideoRef("youtube", "video")):
        await asyncio.wait_for(make_saved_worker(bot).process_due_jobs(), 5)

    assert await status_of(topics) is JobStatus.COMPLETED
    assert await status_of(details) is JobStatus.QUEUED


async def test_only_due_waiting_manual_jobs_are_taken(bot):
    await save_video("saved", "detail")
    now = datetime.now(UTC)
    others = [
        await request("saved", due=60),
        await request("saved", status=JobStatus.CANCELLED),
        await request(
            "saved",
            status=JobStatus.GENERATING,
            lease_expires_at=now - timedelta(hours=1),
        ),
        await request("saved", status=JobStatus.READY_TO_DELIVER),
    ]
    before = [job.status for job in others]

    await make_saved_worker(bot).process_due_jobs()

    assert [await status_of(job) for job in others] == before


async def test_two_workers_cannot_take_the_same_job(bot):
    await save_video("saved", "detail")
    job = await request("saved")
    workers = [make_saved_worker(bot, worker_id=str(n)) for n in range(4)]

    claims = await asyncio.gather(*(worker._claim_next_job() for worker in workers))

    assert [claim.id for claim in claims if claim] == [job.id]


async def test_job_cancelled_while_checking_is_not_taken(bot, monkeypatch):
    job = await request("saved")

    async def cancel_first(*_args, **_kwargs):
        await job.set({"status": JobStatus.CANCELLED.value})
        return True

    monkeypatch.setattr(module, "has_saved_result", cancel_first)

    assert await make_saved_worker(bot)._claim_next_job() is None
    assert await status_of(job) is JobStatus.CANCELLED


async def test_result_deleted_after_the_claim_returns_to_the_queue(bot, monkeypatch):
    monkeypatch.setattr(module, "has_saved_result", AsyncMock(return_value=True))
    job = await request("deleted")

    await make_saved_worker(bot).process_due_jobs()

    job = await SummaryJob.get(job.id)
    assert job.status is JobStatus.QUEUED
    assert job.retry_count == 0
    assert job.next_attempt_at < datetime.now(UTC) + timedelta(minutes=1)
    assert bot.notebook_client.created == []
    bot.policy.before_generation.assert_not_awaited()


async def test_unreadable_job_does_not_block_others(bot, caplog):
    await save_video("saved", "detail")
    broken = await request("saved", due=-5)
    await SummaryJob.get_pymongo_collection().update_one(
        {"_id": broken.id}, {"$unset": {"requester_id": ""}}
    )
    job = await request("saved")

    await make_saved_worker(bot).process_due_jobs()

    assert await status_of(job) is JobStatus.COMPLETED


@pytest.mark.parametrize(
    ("operation", "topic_index", "details", "expected"),
    [
        (TOPICS, None, [None], True),
        (TOPICS, None, [], False),
        (ONE, 0, [None, "x"], False),
        (ONE, 1, [None, "x"], True),
        (ONE, 2, [None, "x"], True),  # Answered as an invalid topic number.
        (ALL, None, [None, "x"], False),
        (ALL, None, ["x", "x"], True),
    ],
)
async def test_recognizes_saved_results(
    database, operation, topic_index, details, expected
):
    await save_video("video", *details)

    assert (
        await has_saved_result(VideoRef("youtube", "video"), operation, topic_index)
        is expected
    )


async def test_saved_results_depend_on_source_video_and_language(database):
    await save_video("video", "x", language="german")
    german = RuntimeConfig(output_language=" German ")

    assert await has_saved_result(
        VideoRef("youtube", "video"), TOPICS, None, config=german
    )
    for ref, config in (
        (VideoRef("youtube", "video"), None),
        (VideoRef("youtube", "other"), german),
        (VideoRef("twitch", "video"), german),
    ):
        assert not await has_saved_result(ref, TOPICS, None, config=config)


async def test_extension_starts_both_workers(monkeypatch):
    added = []
    monkeypatch.setattr(module.ManualSummary.worker_loop, "start", lambda: None)
    monkeypatch.setattr("discord.ext.tasks.Loop.start", lambda *_: None)
    bot = SimpleNamespace(
        settings=None, add_cog=AsyncMock(side_effect=lambda cog: added.append(cog))
    )

    await module.setup(bot)

    assert [cog.qualified_name for cog in added] == ["ManualSummary", "SavedSummaries"]
    assert added[0].worker_id != added[1].worker_id
