"""Channel and topic commands, Holodex polling, and automatic jobs."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from discord_fakes import FakeChannelTarget, FakeInteraction
from pymongo.errors import AutoReconnect
from summary_fakes import (
    VIDEO_ID,
    FakeFollowedChannel,
    FakeSummaryJob,
    make_autosummary,
)
from workers import FakeServerPolicy, make_worker_bot

import vsummary.cogs.autosummary.commands as commands_module
import vsummary.cogs.autosummary.polling as polling_module
from vsummary.cogs.autosummary.autosummary import Autosummary
from vsummary.cogs.autosummary.autosummary import setup as autosummary_setup
from vsummary.cogs.autosummary.commands import AutosummaryCommands
from vsummary.cogs.autosummary.polling import HolodexPoller
from vsummary.model.channel import (
    JobStatus,
)
from vsummary.model.video import Topic
from vsummary.services.summary_jobs import SummaryJobService
from vsummary.settings import RuntimeConfig, Settings
from vsummary.util.holodex import (
    ChannelNotFoundError,
    HolodexChannel,
    HolodexVideo,
    PermanentHolodexError,
    TransientHolodexError,
)

pytestmark = pytest.mark.usefixtures("fake_storage")


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [TransientHolodexError, PermanentHolodexError])
async def test_autosummary_add_channel_handles_success_duplicate_and_api_errors(
    monkeypatch,
    caplog,
    error_type,
):
    channel = HolodexChannel(id="UC123", name="Test Channel")
    cog = AutosummaryCommands(make_worker_bot())
    interaction = FakeInteraction()
    cog.holodex.fetch_channel = AsyncMock(return_value=channel)
    FakeFollowedChannel.find_one_result = None

    await AutosummaryCommands.addchannel.callback(cog, interaction, "UC123")
    assert interaction.response.deferred == [{"thinking": True, "ephemeral": True}]

    assert interaction.followup.messages == [
        (
            "Added channel **Test Channel** (`UC123`) for automatic summaries.",
            {"ephemeral": True},
        )
    ]
    assert [
        (record.guild_id, record.channel_id, record.name)
        for record in FakeFollowedChannel.records
    ] == [(789, "UC123", "Test Channel")]

    duplicate_interaction = FakeInteraction()
    FakeFollowedChannel.find_one_result = FakeFollowedChannel("UC123", "Test Channel")

    await AutosummaryCommands.addchannel.callback(cog, duplicate_interaction, "UC123")
    assert duplicate_interaction.response.deferred == [
        {"thinking": True, "ephemeral": True}
    ]

    assert duplicate_interaction.followup.messages == [
        (
            "Channel **Test Channel** (`UC123`) is already being followed.",
            {"ephemeral": True},
        )
    ]

    not_found_interaction = FakeInteraction()
    cog.holodex.fetch_channel = AsyncMock(side_effect=ChannelNotFoundError())

    await AutosummaryCommands.addchannel.callback(cog, not_found_interaction, "missing")
    assert not_found_interaction.response.deferred == [
        {"thinking": True, "ephemeral": True}
    ]

    assert not_found_interaction.followup.messages == [
        ("Channel 'missing' was not found on Holodex.", {"ephemeral": True})
    ]

    error_interaction = FakeInteraction()
    cog.holodex.fetch_channel = AsyncMock(side_effect=error_type("lookup failed"))

    await AutosummaryCommands.addchannel.callback(cog, error_interaction, "broken")
    assert error_interaction.response.deferred == [
        {"thinking": True, "ephemeral": True}
    ]

    assert error_interaction.followup.messages == [
        (
            "An error occurred while fetching channel 'broken' from Holodex.",
            {"ephemeral": True},
        )
    ]

    assert "Error fetching channel broken: lookup failed" in caplog.messages
    cog.holodex.fetch_channel.assert_awaited_once_with("broken")


@pytest.mark.asyncio
async def test_autosummary_remove_channel_deletes_pending_videos_and_handles_missing():
    cog = AutosummaryCommands(make_worker_bot())
    followed = FakeFollowedChannel("UC123", "Test Channel")
    FakeFollowedChannel.find_one_result = followed
    interaction = FakeInteraction()

    await AutosummaryCommands.removechannel.callback(cog, interaction, "UC123")
    assert interaction.response.deferred == [{"thinking": True, "ephemeral": True}]

    assert followed.deleted is True
    assert FakeSummaryJob.deleted_queries == [
        {
            "guild_id": 789,
            "job_type": "auto",
            "channel_id": "UC123",
            "status": {"$in": ["queued", "ready_to_deliver"]},
        }
    ]
    assert interaction.followup.messages == [
        ("Removed channel 'UC123' and its pending videos.", {"ephemeral": True})
    ]

    missing_interaction = FakeInteraction()
    FakeFollowedChannel.find_one_result = None

    await AutosummaryCommands.removechannel.callback(
        cog, missing_interaction, "missing"
    )
    assert missing_interaction.response.deferred == [
        {"thinking": True, "ephemeral": True}
    ]

    assert missing_interaction.followup.messages == [
        ("Channel 'missing' is not being followed.", {"ephemeral": True})
    ]


@pytest.mark.asyncio
async def test_autosummary_list_channels_handles_empty_and_populated_storage():
    cog = AutosummaryCommands(make_worker_bot())
    empty_interaction = FakeInteraction()

    await AutosummaryCommands.listchannels.callback(cog, empty_interaction)
    assert empty_interaction.response.deferred == [
        {"thinking": True, "ephemeral": True}
    ]

    assert empty_interaction.followup.messages == [
        (
            "No channels are currently followed for automatic summaries.",
            {"ephemeral": True},
        )
    ]

    FakeFollowedChannel.records = [
        FakeFollowedChannel("UC1", "First"),
        FakeFollowedChannel("UC2", "Second"),
        FakeFollowedChannel("UC3", "Elsewhere", guild_id=111),
    ]
    populated_interaction = FakeInteraction()

    await AutosummaryCommands.listchannels.callback(cog, populated_interaction)
    assert populated_interaction.response.deferred == [
        {"thinking": True, "ephemeral": True}
    ]

    assert populated_interaction.followup.messages == [
        (
            "Followed channels:\n**First** (`UC1`)\n**Second** (`UC2`)",
            {"ephemeral": True},
        )
    ]


@pytest.mark.asyncio
async def test_autosummary_list_channels_splits_messages_at_discord_limit():
    cog = AutosummaryCommands(make_worker_bot())
    FakeFollowedChannel.records = [
        FakeFollowedChannel(f"UC{i}", "x" * 100) for i in range(30)
    ]
    interaction = FakeInteraction()

    await AutosummaryCommands.listchannels.callback(cog, interaction)
    assert interaction.response.deferred == [{"thinking": True, "ephemeral": True}]

    assert len(interaction.followup.messages) > 1
    assert all(
        len(content) <= 2_000 and kwargs == {"ephemeral": True}
        for content, kwargs in interaction.followup.messages
    )


@pytest.mark.asyncio
async def test_autosummary_poll_and_process_loops_delegate_each_due_item(monkeypatch):
    poller = HolodexPoller(make_worker_bot())
    channel = FakeFollowedChannel("UC1", "First")
    FakeFollowedChannel.records = [channel]
    videos = [HolodexVideo("video", "Title", None, datetime.now(UTC), "First")]
    poller.holodex.fetch_channel_videos_since = AsyncMock(return_value=videos)
    poller._enqueue_new_video = AsyncMock()

    await poller.check_new_videos()

    poller.holodex.fetch_channel_videos_since.assert_awaited_once_with(
        "UC1", channel.added_at, page_size=50
    )
    poller._enqueue_new_video.assert_awaited_once_with(
        videos[0], FakeFollowedChannel.records[0]
    )

    worker = make_autosummary()
    due_item = FakeSummaryJob(
        video_id="due",
        channel_id="UC1",
        channel_name="First",
        title="Due",
        available_at=datetime.now(UTC),
        next_attempt_at=datetime.now(UTC),
    )
    FakeSummaryJob.records = [due_item]
    monkeypatch.setattr(
        SummaryJobService, "servers_with_due_jobs", AsyncMock(return_value=[789])
    )
    worker._claim_next_job = AsyncMock(side_effect=[due_item, None])
    worker._process_pending_video = AsyncMock()
    worker._get_auto_summary_channel = AsyncMock(return_value=object())

    await worker.process_due_videos()

    worker._process_pending_video.assert_awaited_once_with(due_item)


@pytest.mark.asyncio
async def test_autosummary_poll_continues_after_one_channel_fails():
    poller = HolodexPoller(make_worker_bot())
    first = FakeFollowedChannel("UC1", "First")
    second = FakeFollowedChannel("UC2", "Second")
    FakeFollowedChannel.records = [first, second]
    video = HolodexVideo("video", "Title", None, datetime.now(UTC), "Second")
    poller.holodex.fetch_channel_videos_since = AsyncMock(
        side_effect=[RuntimeError("Holodex unavailable"), [video]]
    )
    poller._enqueue_new_video = AsyncMock()

    await poller.check_new_videos()

    assert poller.holodex.fetch_channel_videos_since.await_count == 2
    poller._enqueue_new_video.assert_awaited_once_with(video, second)


@pytest.mark.asyncio
async def test_poll_loop_waits_for_discord_ready_before_first_run():
    bot = make_worker_bot(wait_until_ready=AsyncMock())
    cog = Autosummary(bot, start_polling=False)

    await cog.before_poll_loop()

    bot.wait_until_ready.assert_awaited_once_with()


def test_autosummary_poll_interval_is_fixed():
    settings = Settings(
        discord_token="token",
        mongodb_uri="mongodb://localhost",
        holodex_api_key="test-holodex-key",
    )
    bot = make_worker_bot(
        settings=settings,
        holodex=SimpleNamespace(aclose=AsyncMock()),
        summary_service=object(),
    )
    cog = Autosummary(bot, start_polling=False)

    for part in (cog.poller, cog.worker):
        assert part.settings is bot.settings
        assert part.holodex is bot.holodex
    assert cog.worker.summary_service is bot.summary_service

    assert cog.poll_loop.minutes == 30


@pytest.mark.asyncio
async def test_autosummary_leaves_shared_holodex_open_on_unload():
    bot = make_worker_bot(
        holodex=SimpleNamespace(aclose=AsyncMock()), summary_service=object()
    )
    cog = Autosummary(bot, start_polling=False)

    cog.cog_unload()
    await cog.close()

    bot.holodex.aclose.assert_not_awaited()


@pytest.mark.asyncio
async def test_auto_transcript_delay_uses_operational_config():
    poller = HolodexPoller(make_worker_bot())
    poller.settings = RuntimeConfig(transcript_delay_seconds=60)
    published = datetime.now(UTC)
    channel = FakeFollowedChannel(
        "UC1", "Channel", added_at=published - timedelta(seconds=1)
    )
    video = HolodexVideo(
        id=VIDEO_ID,
        title="Title",
        topic_id=None,
        available_at=published,
        channel_name="Channel",
        duration=30,
    )
    await poller._enqueue_new_video(video, channel)
    assert FakeSummaryJob.records[0].next_attempt_at == published + timedelta(
        seconds=90
    )


@pytest.mark.asyncio
async def test_autosummary_poll_only_enqueues_videos_released_after_channel_was_added():
    poller = HolodexPoller(make_worker_bot())
    added_at = datetime.now(UTC) - timedelta(hours=1)
    channel = FakeFollowedChannel("UC1", "First", added_at=added_at)
    FakeFollowedChannel.records = [channel]
    videos = [
        HolodexVideo(
            "before",
            "Before",
            None,
            added_at - timedelta(seconds=1),
            "First",
        ),
        HolodexVideo("after", "After", None, added_at + timedelta(seconds=1), "First"),
    ]
    poller.holodex.fetch_channel_videos_since = AsyncMock(return_value=videos)
    poller._enqueue_new_video = AsyncMock()

    await poller.check_new_videos()

    poller._enqueue_new_video.assert_awaited_once_with(videos[1], channel)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [JobStatus.QUEUED, JobStatus.CANCELLED])
async def test_autosummary_enqueue_skips_ignored_and_duplicate_videos(
    monkeypatch, status
):
    poller = HolodexPoller(make_worker_bot())
    channel = FakeFollowedChannel("UC1", "Test")
    monkeypatch.setattr(
        polling_module, "policy_ignores_video", AsyncMock(return_value=True)
    )
    ignored = HolodexVideo(
        id="ignored",
        title="Ignored",
        topic_id="shorts",
        available_at=datetime.now(UTC) - timedelta(hours=3),
        channel_name="Test",
    )

    await poller._enqueue_new_video(ignored, channel)

    assert FakeSummaryJob.records == []

    existing = FakeSummaryJob(
        video_id=VIDEO_ID,
        channel_id="UC1",
        channel_name="Test",
        title="Existing",
        available_at=datetime.now(UTC),
        next_attempt_at=datetime.now(UTC),
        status=status,
    )
    FakeSummaryJob.records = [existing]
    duplicate = HolodexVideo(
        id=VIDEO_ID,
        title="Duplicate",
        topic_id=None,
        available_at=datetime.now(UTC) - timedelta(hours=3),
        channel_name="Test",
    )

    await poller._enqueue_new_video(duplicate, channel)

    assert FakeSummaryJob.records == [existing]


@pytest.mark.asyncio
async def test_autosummary_only_enqueues_unignored_topic_videos_published_after_removal(
    monkeypatch,
):
    poller = HolodexPoller(make_worker_bot())
    channel = FakeFollowedChannel("UC1", "Test")
    removed_at = datetime.now(UTC)
    monkeypatch.setattr(
        polling_module, "policy_ignores_video", AsyncMock(side_effect=[True, False])
    )
    before_removal = HolodexVideo(
        "before", "Before", "shorts", removed_at - timedelta(seconds=1), "Test"
    )
    after_removal = HolodexVideo(
        "after", "After", "shorts", removed_at + timedelta(seconds=1), "Test"
    )

    await poller._enqueue_new_video(before_removal, channel)
    await poller._enqueue_new_video(after_removal, channel)

    assert [job.video_id for job in FakeSummaryJob.records] == ["after"]


@pytest.mark.asyncio
async def test_addignoredtopic_does_not_require_manage_guild_permission(monkeypatch):
    """Discord integration permissions, not bot code, control topic commands."""
    cog = AutosummaryCommands(make_worker_bot())
    interaction = FakeInteraction()
    interaction.guild_id = 123
    interaction.permissions = SimpleNamespace(manage_guild=False)
    policy = SimpleNamespace(
        topic_id="shorts", effective_at=datetime(2026, 9, 22, 12, tzinfo=UTC)
    )
    setter = AsyncMock(return_value=(True, policy))
    monkeypatch.setattr(commands_module, "set_auto_summary_topic_policy", setter)

    await AutosummaryCommands.addignoredtopic.callback(cog, interaction, "shorts")

    setter.assert_awaited_once_with(123, "shorts", ignored=True)
    assert interaction.response.sent == (
        "Topic `shorts` will be ignored for videos published after <t:1790078400:F>."
    )
    assert interaction.response.sent_kwargs == {"ephemeral": True}


@pytest.mark.asyncio
async def test_removeignoredtopic_is_idempotent_for_an_already_allowed_topic(
    monkeypatch,
):
    cog = AutosummaryCommands(make_worker_bot())
    interaction = FakeInteraction()
    monkeypatch.setattr(
        commands_module,
        "set_auto_summary_topic_policy",
        AsyncMock(return_value=(False, None)),
    )

    await AutosummaryCommands.removeignoredtopic.callback(cog, interaction, "unlisted")

    assert (
        interaction.response.sent
        == "Topic `unlisted` is already allowed for new videos."
    )
    assert interaction.response.sent_kwargs == {"ephemeral": True}


@pytest.mark.asyncio
async def test_autosummary_enqueue_sets_ready_and_delayed_attempt_times(monkeypatch):
    poller = HolodexPoller(make_worker_bot())
    channel = FakeFollowedChannel("UC1", "Test")
    ready_at = datetime.now(UTC) - timedelta(hours=3)
    ready_video = HolodexVideo("ready", "Ready", None, ready_at, "Test")

    await poller._enqueue_new_video(ready_video, channel)

    ready_pending = FakeSummaryJob.records[-1]
    assert ready_pending.video_id == "ready"
    assert ready_pending.next_attempt_at <= datetime.now(UTC)

    delayed_at = datetime.now(UTC) - timedelta(minutes=30)
    delayed_video = HolodexVideo(
        "delayed", "Delayed", None, delayed_at, "Test", duration=1800
    )

    await poller._enqueue_new_video(delayed_video, channel)

    delayed_pending = FakeSummaryJob.records[-1]
    assert abs(
        delayed_pending.next_attempt_at
        - (delayed_at + timedelta(seconds=1800, hours=2))
    ) < timedelta(seconds=1)


@pytest.mark.asyncio
async def test_autosummary_processes_success_and_posts_summary(monkeypatch):
    target = FakeChannelTarget()
    bot = make_worker_bot(
        get_channel=lambda channel_id: target if channel_id == 123 else None
    )
    cog = make_autosummary(bot)
    item = FakeSummaryJob(
        video_id=VIDEO_ID,
        channel_id="UC1",
        channel_name="Test",
        title="A stream",
        available_at=datetime.now(UTC),
        next_attempt_at=datetime.now(UTC),
    )
    cog.settings = RuntimeConfig(auto_summary_channel_id=123)
    monkeypatch.setattr(
        cog.summary_service,
        "summarize",
        AsyncMock(
            return_value=[
                Topic(name="Intro", detail="Details"),
                Topic(name="Outro", detail="More details"),
            ]
        ),
    )

    await cog._process_pending_video(item)

    assert item.status is JobStatus.COMPLETED
    assert target.messages == ["Details", "More details"]


@pytest.mark.asyncio
async def test_autosummary_retries_then_marks_video_failed_and_posts_failure(
    monkeypatch,
):
    target = FakeChannelTarget()
    bot = make_worker_bot(get_channel=lambda _: target)
    cog = make_autosummary(bot)
    cog.settings = RuntimeConfig(auto_summary_channel_id=123)

    retry_item = FakeSummaryJob(
        video_id="retry",
        channel_id="UC1",
        channel_name="Test",
        title="Retry me",
        available_at=datetime.now(UTC),
        next_attempt_at=datetime.now(UTC),
        retry_count=0,
    )
    await cog._fail(retry_item, RuntimeError("summary generation failed"))

    assert retry_item.status is JobStatus.QUEUED
    assert retry_item.retry_count == 1
    assert retry_item.next_attempt_at > datetime.now(UTC)
    assert target.messages == []

    failed_item = FakeSummaryJob(
        video_id="failed",
        channel_id="UC1",
        channel_name="Test",
        title="Failed video",
        available_at=datetime.now(UTC),
        next_attempt_at=datetime.now(UTC),
        retry_count=4,
    )
    await cog._fail(failed_item, RuntimeError("summary generation failed"))

    assert failed_item.status is JobStatus.READY_TO_DELIVER
    assert target.messages == []
    await cog._deliver_for_job(failed_item)
    assert failed_item.status is JobStatus.FAILED
    assert len(target.messages) == 1
    assert "Failed to generate a summary after 5 attempts" in target.messages[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_id", [None, 123])
async def test_autosummary_channel_lookup_skips_unset_or_missing_channel(channel_id):
    policy = FakeServerPolicy({789: channel_id})
    cog = make_autosummary(make_worker_bot(get_channel=lambda _: None, policy=policy))

    assert await cog._get_auto_summary_channel(789) is None


@pytest.mark.asyncio
async def test_channel_followed_by_several_servers_is_read_once():
    now = datetime.now(UTC)
    early = FakeFollowedChannel("UC1", "Channel", now - timedelta(days=9), guild_id=1)
    late = FakeFollowedChannel("UC1", "Channel", now - timedelta(days=1), guild_id=2)
    left = FakeFollowedChannel("UC1", "Channel", now - timedelta(days=90), guild_id=3)
    FakeFollowedChannel.records = [late, early, left]
    poller = HolodexPoller(make_worker_bot(policy=FakeServerPolicy({1: None, 2: None})))
    old = HolodexVideo("old", "Old", None, now - timedelta(days=2), "Channel")
    new = HolodexVideo("new", "New", None, now, "Channel")
    fetch = poller.holodex.fetch_channel_videos_since = AsyncMock(
        return_value=[new, old]
    )

    await poller.check_new_videos()

    fetch.assert_awaited_once_with("UC1", early.added_at, page_size=50)
    queued = {(job.guild_id, job.video_id) for job in FakeSummaryJob.records}
    assert queued == {(1, "old"), (1, "new"), (2, "new")}
    assert early.last_polled_at and late.last_polled_at
    assert left.last_polled_at is None


@pytest.mark.asyncio
async def test_one_server_failing_to_queue_does_not_affect_the_others(caplog):
    first = FakeFollowedChannel("UC1", "Channel", guild_id=1)
    second = FakeFollowedChannel("UC1", "Channel", guild_id=2)
    FakeFollowedChannel.records = [first, second]
    poller = HolodexPoller(make_worker_bot(policy=FakeServerPolicy({1: None, 2: None})))
    video = HolodexVideo("video", "Title", None, datetime.now(UTC), "Channel")
    poller.holodex.fetch_channel_videos_since = AsyncMock(return_value=[video])
    poller._enqueue_new_video = AsyncMock(side_effect=[AutoReconnect("offline"), None])

    await poller.check_new_videos()

    assert first.last_polled_at is None
    assert second.last_polled_at is not None
    assert "Failed to queue videos of channel UC1 for server 1" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("topics", [[], ["Art", "shorts"]])
async def test_listignoredtopics_uses_current_ignored_topics(monkeypatch, topics):
    cog = AutosummaryCommands(make_worker_bot())
    interaction = FakeInteraction()
    get_topics = AsyncMock(return_value=topics)
    monkeypatch.setattr(commands_module, "get_ignored_auto_summary_topics", get_topics)

    await AutosummaryCommands.listignoredtopics.callback(cog, interaction)

    get_topics.assert_awaited_once_with(789)
    assert interaction.response.sent == (
        "Ignored auto-summary topics:\n- `Art`\n- `shorts`"
        if topics
        else "No topics are ignored for automatic summaries."
    )
    assert interaction.response.sent_kwargs == {"ephemeral": True}


@pytest.mark.asyncio
async def test_poll_queues_new_videos_before_processing_due_jobs():
    calls = []
    cog = Autosummary(make_worker_bot(), start_polling=False)
    cog.poller.check_new_videos = AsyncMock(side_effect=lambda: calls.append("check"))
    cog.worker.process_due_videos = AsyncMock(side_effect=lambda: calls.append("run"))

    await cog.poll_loop.coro(cog)
    await cog.worker_loop.get_task()

    assert calls == ["check", "run"]


@pytest.mark.asyncio
async def test_slow_summary_does_not_delay_holodex_checks():
    checked = asyncio.Event()
    finish_job = asyncio.Event()
    checks = runs = running = 0
    cog = Autosummary(
        make_worker_bot(wait_until_ready=AsyncMock()), start_polling=False
    )

    async def check():
        nonlocal checks
        checks += 1
        if checks % 3 == 0:
            checked.set()

    async def process():
        nonlocal runs, running
        runs += 1
        running += 1
        assert running == 1
        await finish_job.wait()
        running -= 1

    cog.poller.check_new_videos = check
    cog.worker.process_due_videos = process
    cog.poll_loop.change_interval(seconds=0)
    cog.poll_loop.start()
    try:
        await asyncio.wait_for(checked.wait(), 1)
        assert runs == 1

        # Later checks start the worker again once it has finished.
        finish_job.set()
        checked.clear()
        await asyncio.wait_for(checked.wait(), 1)
        await asyncio.wait_for(checked.wait(), 1)
        assert runs > 1
    finally:
        cog.cog_unload()
    await asyncio.gather(
        cog.poll_loop.get_task(), cog.worker_loop.get_task(), return_exceptions=True
    )
    assert not cog.poll_loop.is_running()
    assert not cog.worker_loop.is_running()


@pytest.mark.asyncio
async def test_autosummary_extension_registers_both_cogs():
    never_ready = AsyncMock(side_effect=asyncio.Event().wait)
    bot = make_worker_bot(add_cog=AsyncMock(), wait_until_ready=never_ready)

    await autosummary_setup(bot)

    cogs = [call.args[0] for call in bot.add_cog.await_args_list]
    assert [type(cog) for cog in cogs] == [AutosummaryCommands, Autosummary]
    assert cogs[1].poll_loop.is_running()
    cogs[1].cog_unload()


async def run_polls(monkeypatch, poller, count, *, first=0):
    """Poll every 30 minutes, with loop timing that varies by up to a second."""
    for index in range(first, first + count):
        now = index * 1800 + (0.9 if index % 2 == 0 else 0.1)
        monkeypatch.setattr(polling_module, "monotonic", lambda now=now: now)
        poller.poll_index = index
        await poller.check_new_videos()


def make_failing_poller(errors):
    """Build a poller that records polls and raises the error set for a channel."""
    poller = HolodexPoller(make_worker_bot())
    polls = {}

    async def fetch(channel_id, since, **_):
        polls.setdefault(channel_id, []).append(poller.poll_index)
        if channel_id in errors:
            raise errors[channel_id]
        return []

    poller.holodex.fetch_channel_videos_since = fetch
    return poller, polls


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [TransientHolodexError, PermanentHolodexError])
async def test_failing_channel_is_retried_with_exponential_delays_up_to_8_hours(
    monkeypatch, caplog, error_type
):
    FakeFollowedChannel.records = [
        FakeFollowedChannel("UC1", "Failing"),
        FakeFollowedChannel("UC2", "Working"),
    ]
    poller, polls = make_failing_poller({"UC1": error_type("HTTP 503")})

    await run_polls(monkeypatch, poller, 50)

    # Waits of 0.5, 1, 2, 4, 8, and 8 hours, at two polls per hour.
    assert polls["UC1"] == [0, 1, 3, 7, 15, 31, 47]
    assert polls["UC2"] == list(range(50))
    messages = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert messages[0] == "Failed to poll channel UC1; retrying in 0.5 hours"
    assert messages[-1] == "Failed to poll channel UC1; retrying in 8 hours"
    assert len(messages) == 7


@pytest.mark.asyncio
async def test_successful_poll_resets_the_holodex_delay(monkeypatch):
    FakeFollowedChannel.records = [FakeFollowedChannel("UC1", "Channel")]
    errors = {"UC1": TransientHolodexError("HTTP 503")}
    poller, polls = make_failing_poller(errors)

    await run_polls(monkeypatch, poller, 3)
    error = errors.pop("UC1")
    await run_polls(monkeypatch, poller, 2, first=3)
    errors["UC1"] = error
    await run_polls(monkeypatch, poller, 3, first=5)

    assert polls["UC1"] == [0, 1, 3, 4, 5, 6]


@pytest.mark.asyncio
async def test_following_a_channel_again_resets_the_holodex_delay(monkeypatch):
    first = FakeFollowedChannel("UC1", "Channel", datetime(2026, 1, 1, tzinfo=UTC))
    again = FakeFollowedChannel("UC1", "Channel", datetime(2026, 1, 2, tzinfo=UTC))
    poller, polls = make_failing_poller({"UC1": TransientHolodexError("HTTP 503")})

    FakeFollowedChannel.records = [first]
    await run_polls(monkeypatch, poller, 2)
    FakeFollowedChannel.records = [again]
    await run_polls(monkeypatch, poller, 1, first=2)

    assert polls["UC1"] == [0, 1, 2]


@pytest.mark.asyncio
async def test_other_poll_failures_are_retried_at_the_next_poll(monkeypatch):
    FakeFollowedChannel.records = [FakeFollowedChannel("UC1", "Channel")]
    poller, polls = make_failing_poller({"UC1": RuntimeError("MongoDB offline")})

    await run_polls(monkeypatch, poller, 5)

    assert polls["UC1"] == [0, 1, 2, 3, 4]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [AutoReconnect("offline"), ValueError("bad record")])
async def test_poll_loop_survives_errors_in_either_step(caplog, error):
    polled_again = asyncio.Event()
    outcomes = iter([error, None])

    async def process():
        outcome = next(outcomes, None)
        if outcome is not None:
            raise outcome
        polled_again.set()

    cog = Autosummary(
        make_worker_bot(wait_until_ready=AsyncMock()), start_polling=False
    )
    cog.poller.check_new_videos = AsyncMock(side_effect=error)
    cog.worker.process_due_videos = AsyncMock(side_effect=process)
    cog.poll_loop.change_interval(seconds=0)
    cog.poll_loop.start()
    try:
        await asyncio.wait_for(polled_again.wait(), 1)
        assert cog.poll_loop.is_running()
    finally:
        cog.cog_unload()

    messages = [record.getMessage() for record in caplog.records]
    assert (
        "Could not check followed channels; trying again at the next poll" in messages
    )
    assert "Could not process automatic jobs; trying again at the next poll" in messages


@pytest.mark.asyncio
async def test_poll_reads_only_streams_since_the_last_successful_poll():
    now = datetime.now(UTC)
    week = timedelta(days=7)
    new = FakeFollowedChannel("new", "New", now - timedelta(days=90))
    polled = FakeFollowedChannel("polled", "Polled", now - timedelta(days=90))
    polled.last_polled_at = now - timedelta(days=30)
    recent = FakeFollowedChannel("recent", "Recent", now - timedelta(days=1))
    recent.last_polled_at = now - timedelta(minutes=30)
    FakeFollowedChannel.records = [new, polled, recent]
    poller = HolodexPoller(make_worker_bot())
    fetch = poller.holodex.fetch_channel_videos_since = AsyncMock(return_value=[])

    await poller.check_new_videos()

    # Reading an extra week finds streams that were live or unlisted at the last poll.
    assert [call.args for call in fetch.await_args_list] == [
        ("new", new.added_at),
        ("polled", now - timedelta(days=30) - week),
        ("recent", recent.added_at),
    ]
    for channel in FakeFollowedChannel.records:
        assert now <= channel.last_polled_at <= datetime.now(UTC)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["Holodex", "queue"])
async def test_failed_poll_does_not_move_the_start_of_the_next_one(failure):
    now = datetime.now(UTC)
    channel = FakeFollowedChannel("UC1", "Channel", now - timedelta(days=90))
    channel.last_polled_at = last_polled_at = now - timedelta(days=20)
    FakeFollowedChannel.records = [channel]
    poller = HolodexPoller(make_worker_bot())
    video = HolodexVideo("video", "Title", None, now, "Channel")
    poller.holodex.fetch_channel_videos_since = AsyncMock(
        side_effect=TransientHolodexError("503") if failure == "Holodex" else None,
        return_value=[video],
    )
    poller._enqueue_new_video = AsyncMock(side_effect=AutoReconnect("offline"))

    await poller.check_new_videos()

    assert channel.last_polled_at == last_polled_at


async def test_subclass_can_refuse_a_channel_after_its_lookup():
    channel = HolodexChannel(id="UC123", name="Test Channel", org="Other")
    checked = []

    class Restricted(AutosummaryCommands):
        def channel_refusal(self, channel):
            checked.append(channel)
            return "This channel is not allowed."

    cog = Restricted(make_worker_bot())
    cog.holodex.fetch_channel = AsyncMock(return_value=channel)
    FakeFollowedChannel.find_one_result = None
    interaction = FakeInteraction()

    await AutosummaryCommands.addchannel.callback(cog, interaction, "UC123")

    assert checked == [channel]
    assert interaction.followup.messages == [
        ("This channel is not allowed.", {"ephemeral": True})
    ]
    assert FakeFollowedChannel.records == []
