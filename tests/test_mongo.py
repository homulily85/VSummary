"""Run against a disposable MongoDB: MONGODB_TEST_URI=mongodb://127.0.0.1:27028.

Each test uses and removes its own randomly named test database.
"""

import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from beanie import init_beanie
from pymongo import AsyncMongoClient
from pymongo.errors import DuplicateKeyError
from workers import make_auto_worker, make_manual_worker, make_worker_bot

from vsummary.cogs.autosummary.polling import HolodexPoller
from vsummary.model.channel import (
    AutoSummaryTopicPolicy,
    FollowedChannel,
    JobStatus,
    SummaryJob,
)
from vsummary.util import holodex
from vsummary.util.auto_summary_topics import (
    get_ignored_auto_summary_topics,
    policy_ignores_video,
)
from vsummary.util.video import VideoRef


@pytest.fixture
async def database():
    uri = os.environ.get("MONGODB_TEST_URI")
    if not uri:
        pytest.skip("Set MONGODB_TEST_URI to a disposable MongoDB server")
    client = AsyncMongoClient(uri, tz_aware=True)
    database = client["vsummary_test_" + uuid.uuid4().hex]
    try:
        await init_beanie(
            database=database,
            document_models=[SummaryJob, AutoSummaryTopicPolicy, FollowedChannel],
        )
        yield database
    finally:
        try:
            await client.drop_database(database.name)
        finally:
            await client.close()


def auto_job():
    now = datetime.now(UTC).replace(microsecond=0)
    return SummaryJob(
        job_type="auto",
        video_id="video",
        channel_id="UC1",
        channel_name="Name",
        title="Title",
        available_at=now,
        next_attempt_at=now,
    )


def manual_job(**values):
    return SummaryJob(
        job_type="manual",
        video_id="video",
        discord_channel_id=123,
        requester_id=456,
        operation="topics",
        next_attempt_at=datetime.now(UTC).replace(microsecond=0),
        **values,
    )


async def test_summary_job_uniqueness_applies_only_to_auto_jobs(database):
    await auto_job().insert()
    await manual_job().insert()
    await manual_job().insert()
    with pytest.raises(DuplicateKeyError):
        await auto_job().insert()


async def test_workers_claim_only_their_job_type(database):
    now = datetime.now(UTC).replace(microsecond=0)
    auto = await auto_job().insert()
    manual = await manual_job(
        status=JobStatus.DELIVERING,
        lease_expires_at=now - timedelta(minutes=1),
        delivery_chunks=["saved"],
    ).insert()
    auto_worker = make_auto_worker(worker_id="auto-worker")
    manual_worker = make_manual_worker(worker_id="manual-worker")
    claimed_auto = await auto_worker._claim_next_job()
    assert claimed_auto.id == auto.id
    claimed_manual = await manual_worker._claim_next_job()
    assert claimed_manual.id == manual.id
    assert claimed_manual.delivery_chunks == ["saved"]
    await database.SummaryJob.update_one(
        {"_id": auto.id}, {"$set": {"claimed_by": "new-worker"}}
    )
    assert not await auto_worker._save_item(claimed_auto)
    await database.SummaryJob.update_one(
        {"_id": manual.id}, {"$set": {"claimed_by": "new-worker"}}
    )
    assert not await manual_worker._save(claimed_manual)


async def test_worker_claims_each_job_only_when_it_can_start(database):
    now = datetime.now(UTC).replace(microsecond=0)

    async def add(minutes_due, **values):
        job = manual_job(**values)
        job.next_attempt_at = now - timedelta(minutes=minutes_due)
        return await job.insert()

    newer = await add(1)
    cancelled = await add(2)
    older = await add(3)
    crashed = await add(
        4, status=JobStatus.GENERATING, lease_expires_at=now - timedelta(minutes=1)
    )
    ready = await add(0, status=JobStatus.READY_TO_DELIVER)
    await add(-60)
    worker = make_manual_worker()
    processed = []

    async def process(job):
        """Leave each job claimed, and cancel a waiting one during the first."""
        active = await SummaryJob.find({"claimed_by": worker.worker_id}).to_list()
        assert {item.id for item in active} == {*processed, job.id}
        if not processed:
            await cancelled.set({"status": JobStatus.CANCELLED})
        processed.append(job.id)

    worker._process = process
    await worker.process_due_jobs()

    assert processed == [ready.id, crashed.id, older.id, newer.id]


async def test_ignored_topics_use_latest_policy_per_topic(database):
    initial = datetime(2026, 9, 20, tzinfo=UTC)
    later = initial + timedelta(days=1)
    await AutoSummaryTopicPolicy.insert_many(
        [
            AutoSummaryTopicPolicy(
                topic_key=key, topic_id=display, ignored=ignored, effective_at=at
            )
            for key, display, ignored, at in [
                ("shorts", "shorts", False, later),
                ("shorts", "SHORTS", True, initial),
                ("music", "Music", True, later),
                ("music", "music", False, initial),
                ("art", "Art", True, initial),
            ]
        ]
    )

    assert await get_ignored_auto_summary_topics() == ["Art", "Music"]


async def test_video_topic_policy_uses_latest_transition_before_publication(database):
    initial = datetime(2026, 9, 20, tzinfo=UTC)
    allowed = initial + timedelta(days=1)
    ignored_again = allowed + timedelta(days=1)
    # Insert out of order to ensure the query selects by effective_at.
    for topic, ignored, at in [
        ("shorts", True, ignored_again),
        ("shorts", True, initial),
        ("shorts", False, allowed),
        ("music", True, initial),
    ]:
        await AutoSummaryTopicPolicy(
            topic_id=topic, topic_key=topic, ignored=ignored, effective_at=at
        ).insert()

    for published_at, expected in [
        (initial - timedelta(seconds=1), False),
        (initial, False),
        (initial + timedelta(seconds=1), True),
        (allowed, True),
        (allowed + timedelta(seconds=1), False),
        (ignored_again, False),
        (ignored_again + timedelta(seconds=1), True),
    ]:
        assert await policy_ignores_video(" SHORTS ", published_at) is expected
    assert not await policy_ignores_video("unknown", ignored_again)


@pytest.mark.parametrize("status", [JobStatus.GENERATING, JobStatus.DELIVERING])
async def test_restarted_worker_continues_a_job_released_at_shutdown(database, status):
    lease = datetime.now(UTC).replace(microsecond=0) + timedelta(minutes=10)

    async def add(**values):
        return await manual_job(lease_expires_at=lease, **values).insert()

    running = await add(status=status, claimed_by="old", delivery_chunk_index=1)
    other_worker = await add(status=status, claimed_by="other")
    finished = await add(status=JobStatus.COMPLETED, claimed_by="old")
    restarted = make_manual_worker(worker_id="new")
    assert await restarted._claim_next_job() is None

    await make_manual_worker(worker_id="old").close()

    claimed = await restarted._claim_next_job()
    assert (claimed.id, claimed.status) == (running.id, status)
    assert claimed.delivery_chunk_index == 1
    assert await restarted._claim_next_job() is None
    for job in (other_worker, finished):
        assert (await SummaryJob.get(job.id)).lease_expires_at == lease


async def test_manual_worker_runs_other_videos_while_one_is_busy(database):
    now = datetime.now(UTC).replace(microsecond=0)

    async def add(minutes_due, **values):
        job = manual_job(**values)
        job.next_attempt_at = now - timedelta(minutes=minutes_due)
        return await job.insert()

    worker = make_manual_worker()
    worker._process = AsyncMock()

    async def poll():
        worker._process.reset_mock()
        await worker.process_due_jobs()
        return [call.args[0].id for call in worker._process.await_args_list]

    waiting = await add(3)
    interrupted = await add(
        2, status=JobStatus.GENERATING, lease_expires_at=now - timedelta(minutes=1)
    )
    same_id_elsewhere = await add(1, source="twitch")
    saved = await add(0, status=JobStatus.READY_TO_DELIVER)

    async with worker.bot.video_work.for_video(VideoRef("youtube", "video")):
        # Posting a saved result does not need the video.
        assert await poll() == [saved.id, same_id_elsewhere.id]
        assert (await SummaryJob.get(waiting.id)).status is JobStatus.QUEUED

    assert await poll() == [waiting.id, interrupted.id]


async def test_later_polls_read_one_page_and_still_find_late_streams(
    database, monkeypatch
):
    monkeypatch.setattr(holodex, "_REQUEST_INTERVAL_SECONDS", 0)
    now = datetime.now(UTC).replace(microsecond=0)
    # A record saved before polls were remembered.
    await database.FollowedChannel.insert_one(
        {"channel_id": "UC1", "name": "Name", "added_at": now - timedelta(days=200)}
    )
    started = {f"video-{day}": now - timedelta(days=day) for day in range(1, 121)}
    offsets = []

    async def handler(request):
        offset = int(request.url.params["offset"])
        offsets.append(offset)
        newest_first = sorted(started, key=started.get, reverse=True)
        page = [
            {
                "id": video_id,
                "title": video_id,
                "available_at": started[video_id].isoformat(),
                "duration": 60,
                "channel": {"name": "Name"},
            }
            for video_id in newest_first[offset : offset + 50]
        ]
        return httpx.Response(200, json=page)

    client = holodex.HolodexClient(httpx.MockTransport(handler), api_key="test")
    poller = HolodexPoller(make_worker_bot(holodex=client))
    try:
        await poller.check_new_videos()
        assert offsets == [0, 50, 100]
        assert await SummaryJob.count() == 120

        offsets.clear()
        started["listed-late"] = now - timedelta(days=5)
        await poller.check_new_videos()
    finally:
        await client.aclose()

    assert offsets == [0]
    assert await SummaryJob.count() == 121
    assert await SummaryJob.find_one({"video_id": "listed-late"})


async def test_recording_a_poll_does_not_restore_a_removed_channel(database):
    now = datetime.now(UTC).replace(microsecond=0)
    channel = await FollowedChannel(
        channel_id="UC1", name="Name", added_at=now
    ).insert()
    await channel.record_poll(now)
    assert (await FollowedChannel.get(channel.id)).last_polled_at == now

    await FollowedChannel.find_one({"channel_id": "UC1"}).delete()
    await channel.record_poll(now)
    assert await FollowedChannel.count() == 0
