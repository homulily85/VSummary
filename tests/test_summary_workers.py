"""Generation behavior shared by, or coordinated between, both summary workers."""

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
import yt_dlp
from notebooklm import ChatError, SourceAddError
from summary_fakes import (
    VIDEO_ID,
    VIDEO_REF,
    FakeNotebookClient,
    FakeSummaryJob,
    FakeVideoRecord,
    make_autosummary,
    make_manual_detail_job,
    make_manual_summary,
    make_worker_job,
)
from workers import make_worker_bot

import vsummary.cogs.autosummary.worker as worker_module
import vsummary.cogs.manualsummary.manualsummary as manualsummary_module
import vsummary.util.summarizer as summarizer_util
from vsummary.model.channel import (
    JobStatus,
)
from vsummary.model.video import Topic
from vsummary.services.notebook_login import GenerationDeferred
from vsummary.settings import RuntimeConfig
from vsummary.util.summarizer import (
    NotebookLMSummaryService,
    PermanentSummaryError,
)
from vsummary.util.video import VideoRef

pytestmark = pytest.mark.usefixtures("fake_storage")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "stage"),
    [
        ("automatic", "topic_detail"),
        ("topics", "topic_extraction"),
        ("detail", "topic_detail"),
        ("all", "topic_extraction"),
    ],
)
async def test_workers_do_not_retry_or_download_audio_for_status_3(operation, stage):
    phase_index = {"topic_extraction": 0, "topic_detail": 1}[stage]
    client = FakeNotebookClient(
        answers=['[{"name": "Concert"}]'] * phase_index
        + [
            ChatError(
                "Chat request was rejected by the server (status 3). Question too large."
            )
        ]
    )
    config = RuntimeConfig(source_retry_limit=1, youtube_yt_dlp_fallback_enabled=True)
    cog, job = make_worker_job(client, config, operation)
    if operation == "automatic":
        assert not await cog._generate_for_job(job)
    else:
        await cog._generate(job)
    assert job.status is JobStatus.READY_TO_DELIVER
    assert job.retry_count == 1
    assert not job.youtube_audio_fallback
    assert len(client.prompts) == phase_index + 1
    assert client.deleted == ["notebook-1"]
    if stage == "topic_detail":
        assert FakeVideoRecord.records[0].topics == [Topic(name="Concert")]
    else:
        assert FakeVideoRecord.records == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "outcome"),
    [
        ("automatic", "recovered"),
        ("automatic", "exhausted"),
        ("automatic", "audio_failure"),
        ("topics", "recovered"),
        ("detail", "exhausted"),
        ("all", "audio_failure"),
    ],
)
async def test_workers_preserve_retry_policy_for_topic_extraction(
    monkeypatch, tmp_path, operation, outcome
):
    topics_json = '[{"name": "Audience questions"}]'
    answers = ["not JSON"]
    if outcome == "recovered":
        answers += [topics_json]
        if operation != "topics":
            answers.append("The speaker answers questions.")
    elif outcome == "exhausted":
        answers += ["not JSON"]
    client = FakeNotebookClient(answers=answers)
    client.sources.add_file = AsyncMock()
    audio = tmp_path / "audio.m4a"
    audio.write_bytes(b"audio")
    downloads = []
    cleaned = []

    @asynccontextmanager
    async def fake_download(ref):
        downloads.append(ref)
        try:
            yield audio
        finally:
            cleaned.append(ref)

    monkeypatch.setattr(summarizer_util, "download_generic_audio", fake_download)
    config = RuntimeConfig(
        youtube_yt_dlp_fallback_enabled=True, output_language="Japanese"
    )
    cog, job = make_worker_job(client, config, operation)
    if outcome == "audio_failure":
        job.youtube_audio_fallback = True
        job.retry_count = config.source_retry_limit

    if operation == "automatic":
        await cog._generate_for_job(job)
    else:
        await cog._generate(job)

    if outcome == "recovered":
        assert job.status is JobStatus.READY_TO_DELIVER
        assert job.retry_count == 0
        assert [topic.name for topic in FakeVideoRecord.records[0].topics] == [
            "Audience questions"
        ]
        assert FakeVideoRecord.records[0].output_language == "japanese"
        if operation == "automatic":
            assert job.summary_details == [
                Topic(
                    name="Audience questions", detail="The speaker answers questions."
                )
            ]
        else:
            assert "Audience questions" in "\n".join(job.delivery_chunks)
        assert len(client.prompts) == (2 if operation == "topics" else 3)
    else:
        assert FakeVideoRecord.records == []
        if outcome == "exhausted":
            assert job.status is JobStatus.QUEUED
            assert job.retry_count == 1
            assert job.next_attempt_at > datetime.now(UTC)
            assert len(client.prompts) == 2
        else:
            assert job.status is JobStatus.READY_TO_DELIVER
            assert job.retry_count == config.source_retry_limit + 1
            assert len(client.prompts) == 1
    notebook_ids = [notebook.id for notebook in client.created]
    assert client.deleted == notebook_ids
    assert len(notebook_ids) == (1 if outcome == "audio_failure" else 2)
    for _, prompt in client.prompts:
        assert "in Japanese" in prompt
        assert "in English" not in prompt
    if outcome == "audio_failure":
        assert downloads == cleaned == [VIDEO_REF]
        client.sources.add_file.assert_awaited_once()
    else:
        assert downloads == cleaned == []
        client.sources.add_file.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("automatic", [False, True])
async def test_current_language_applies_to_generation_but_not_saved_delivery(automatic):
    english = FakeVideoRecord(
        source="youtube",
        video_id=VIDEO_ID,
        output_language="english",
        topics=[Topic(name="Concert", detail="English details")],
    )
    await english.save()
    topics = json.dumps([{"name": "コンサート"}])
    client = FakeNotebookClient(answers=[topics, "日本語の詳細"])
    target = SimpleNamespace(
        send=AsyncMock(side_effect=RuntimeError("Discord offline"))
    )

    def make_worker(language):
        bot = make_worker_bot(notebook_client=client, get_channel=lambda _: target)
        config = RuntimeConfig(output_language=language, auto_summary_channel_id=123)
        if automatic:
            cog = make_autosummary(bot)
            cog.summary_service = NotebookLMSummaryService(client, config=config)
            cog._save_item = AsyncMock(return_value=True)
        else:
            cog = make_manual_summary(bot)
        cog.settings = config
        return cog

    if automatic:
        job = FakeSummaryJob(
            video_id=VIDEO_ID,
            channel_id="UC1",
            channel_name="Channel",
            title="Video",
            available_at=datetime.now(UTC),
            next_attempt_at=datetime.now(UTC),
            status=JobStatus.QUEUED,
        )
    else:
        job = make_manual_detail_job()
        job.title = "Video"
        job.channel_name = "Channel"

    # The job already exists when a restart changes the configured language.
    cog = make_worker("Japanese")
    if automatic:
        await cog._generate_for_job(job)
        await cog._deliver_for_job(job)
    else:
        await cog._generate(job)
        await cog._deliver(job)
    assert job.status is JobStatus.READY_TO_DELIVER
    assert "日本語の詳細" in "\n".join(job.delivery_chunks)
    saved_chunks = list(job.delivery_chunks)
    assert len(client.prompts) == 2

    # A later restart changes the setting again before a delivery retry.
    target.send = AsyncMock()
    restarted_worker = make_worker("English")
    if automatic:
        await restarted_worker._process_pending_video(job)
    else:
        job.status = JobStatus.DELIVERING
        job.claimed_by = "worker"
        await restarted_worker._process(job)
    assert job.status is JobStatus.COMPLETED
    assert job.delivery_chunks == saved_chunks
    assert len(client.prompts) == 2
    assert "日本語の詳細" in "".join(
        call.args[0] or call.kwargs["embed"].description
        for call in target.send.await_args_list
    )
    assert english.topics == [Topic(name="Concert", detail="English details")]


@pytest.mark.asyncio
async def test_manual_detail_job_preserves_invalid_topic_index_response(monkeypatch):
    bot = make_worker_bot()
    manual_detail = make_manual_summary(bot)
    job = make_manual_detail_job(topic_index=3)
    monkeypatch.setattr(
        manualsummary_module,
        "get_topic_details",
        AsyncMock(side_effect=IndexError),
    )

    monkeypatch.setattr(
        manualsummary_module, "get_video_metadata", AsyncMock(return_value=None)
    )

    await manual_detail._generate(job)

    assert job.status is JobStatus.READY_TO_DELIVER
    assert job.delivery_chunks == ["Invalid topic index: 4"]


@pytest.mark.asyncio
async def test_manual_detail_waits_for_auto_summary_and_reuses_cached_details(
    monkeypatch,
):
    class BlockingNotebookClient(FakeNotebookClient):
        def __init__(self):
            super().__init__(
                answers=[
                    '[{"name": "Introduction"}, {"name": "Conclusion"}]',
                    "The speaker introduces the subject.",
                    "The speaker closes the discussion.",
                ]
            )
            self.ask_started = asyncio.Event()
            self.release_ask = asyncio.Event()

        async def ask(self, notebook_id, prompt):
            self.ask_started.set()
            await self.release_ask.wait()
            return await super().ask(notebook_id, prompt)

    client = BlockingNotebookClient()
    bot = make_worker_bot(notebook_client=client)
    auto_summary = make_autosummary(bot)
    auto_summary.summary_service = NotebookLMSummaryService(client)
    item = FakeSummaryJob(
        video_id=VIDEO_ID,
        channel_id="UC1",
        channel_name="Test",
        title="A stream",
        available_at=datetime.now(UTC),
        next_attempt_at=datetime.now(UTC),
    )
    manual_detail = make_manual_summary(bot)
    job = make_manual_detail_job()
    monkeypatch.setattr(
        manualsummary_module,
        "get_video_metadata",
        AsyncMock(
            return_value=SimpleNamespace(title="A stream", channel_name="Test Channel")
        ),
    )

    automatic_task = asyncio.create_task(auto_summary._generate_for_job(item))
    await client.ask_started.wait()
    detail_task = asyncio.create_task(manual_detail._generate(job))
    await asyncio.sleep(0)

    assert job.delivery_chunks == []

    client.release_ask.set()
    assert await automatic_task
    await detail_task

    assert job.status is JobStatus.READY_TO_DELIVER
    assert (job.title, job.channel_name) == ("A stream", "Test Channel")
    assert job.detail_headings[0].topic_name == "Introduction"
    assert job.delivery_chunks == ["The speaker introduces the subject."]
    assert len(client.created) == 1
    assert len(client.prompts) == 3


@pytest.mark.asyncio
async def test_auto_summary_waits_for_an_earlier_manual_detail_job(monkeypatch):
    detail_started = asyncio.Event()
    release_detail = asyncio.Event()

    async def blocked_detail(client, ref, topic_index, **kwargs):
        detail_started.set()
        await release_detail.wait()
        return Topic(name="Introduction", detail="Details")

    bot = make_worker_bot()
    manual_detail = make_manual_summary(bot)
    job = make_manual_detail_job()
    auto_summary = make_autosummary(bot)
    auto_summary.summary_service = SimpleNamespace(
        summarize=AsyncMock(return_value=[Topic(name="Introduction", detail="Details")])
    )
    item = FakeSummaryJob(
        video_id=VIDEO_ID,
        channel_id="UC1",
        channel_name="Test",
        title="A stream",
        available_at=datetime.now(UTC),
        next_attempt_at=datetime.now(UTC),
    )
    monkeypatch.setattr(manualsummary_module, "get_topic_details", blocked_detail)

    monkeypatch.setattr(
        manualsummary_module, "get_video_metadata", AsyncMock(return_value=None)
    )

    detail_task = asyncio.create_task(manual_detail._generate(job))
    await detail_started.wait()
    automatic_task = asyncio.create_task(auto_summary._generate_for_job(item))
    await asyncio.sleep(0)

    auto_summary.summary_service.summarize.assert_not_awaited()

    release_detail.set()
    await detail_task
    assert await automatic_task
    auto_summary.summary_service.summarize.assert_awaited_once()


@pytest.mark.asyncio
async def test_notebooklm_error_in_manual_detail_releases_work_for_auto_summary(
    monkeypatch,
):
    detail_started = asyncio.Event()
    release_detail = asyncio.Event()

    async def failing_detail(client, ref, topic_index, **kwargs):
        detail_started.set()
        await release_detail.wait()
        raise SourceAddError("no transcript")

    bot = make_worker_bot()
    manual_detail = make_manual_summary(bot)
    job = make_manual_detail_job()
    auto_summary = make_autosummary(bot)
    auto_summary.summary_service = SimpleNamespace(
        summarize=AsyncMock(return_value=[Topic(name="Introduction", detail="Details")])
    )
    item = FakeSummaryJob(
        video_id=VIDEO_ID,
        channel_id="UC1",
        channel_name="Test",
        title="A stream",
        available_at=datetime.now(UTC),
        next_attempt_at=datetime.now(UTC),
    )
    monkeypatch.setattr(manualsummary_module, "get_topic_details", failing_detail)

    monkeypatch.setattr(
        manualsummary_module, "get_video_metadata", AsyncMock(return_value=None)
    )

    detail_task = asyncio.create_task(manual_detail._generate(job))
    await detail_started.wait()
    automatic_task = asyncio.create_task(auto_summary._generate_for_job(item))
    await asyncio.sleep(0)

    auto_summary.summary_service.summarize.assert_not_awaited()

    release_detail.set()
    await detail_task
    assert job.status is JobStatus.QUEUED
    assert await automatic_task
    auto_summary.summary_service.summarize.assert_awaited_once()


@pytest.mark.parametrize("operation", ["automatic", "topics", "detail", "all"])
async def test_quota_defers_workers_without_retry_or_fallback(operation):
    from notebooklm.types import (
        UsageSummary,
        UsageSummaryStatus,
        UsageWindow,
        UsageWindowKind,
    )

    reset = datetime.now(UTC) + timedelta(hours=5)
    client = FakeNotebookClient()
    client.settings.get_usage.return_value = UsageSummary(
        UsageSummaryStatus.READY,
        windows=(UsageWindow(UsageWindowKind.FIVE_HOUR, 100, 0, reset),),
    )
    cog, job = make_worker_job(client, RuntimeConfig(), operation)
    job.retry_count = cog.config.source_retry_limit - 1
    original_count = job.retry_count
    if operation == "automatic":
        await cog._generate_for_job(job)
    else:
        await cog._generate(job)
    assert job.status == JobStatus.QUEUED
    assert job.next_attempt_at == reset
    assert job.retry_count == original_count
    assert not job.youtube_audio_fallback
    assert job.claimed_by is None
    assert not client.created
    assert not client.prompts


MEDIA_SOURCES = {
    "twitch": VideoRef(source="twitch", video_id="123456789"),
    "x_space": VideoRef(source="x_space", video_id="1OwxWwQOPlNxQ"),
    "yt_dlp": VideoRef(source="yt_dlp", video_id="hash", url="https://vimeo.com/123"),
}


def make_media_job(monkeypatch, source, *, address="93.184.216.34"):
    """Build a manual job for one media source with a fake yt-dlp downloader."""
    downloader = MagicMock()
    downloader.__enter__.return_value = downloader
    downloader.extract_info.return_value = {
        "id": MEDIA_SOURCES[source].video_id,
        "extractor_key": "TwitterSpaces" if source == "x_space" else "Other",
        "live_status": "was_live",
        "formats": [{"url": "https://media.example/audio"}],
    }
    monkeypatch.setattr("yt_dlp.YoutubeDL", lambda _: downloader)
    monkeypatch.setattr("shutil.which", lambda _: "/usr/bin/ffmpeg")
    monkeypatch.setattr(
        "socket.getaddrinfo", lambda *_: [(None, None, None, None, (address, 443))]
    )
    cog, job = make_worker_job(FakeNotebookClient(), RuntimeConfig(), "topics")
    ref = MEDIA_SOURCES[source]
    job.source, job.video_id, job.source_url = ref.source, ref.video_id, ref.url
    return cog, job, downloader


def assert_failed_once(job, *, retried):
    assert job.retry_count == 1
    assert job.failure_notice is not retried
    assert job.status is (JobStatus.QUEUED if retried else JobStatus.READY_TO_DELIVER)
    if retried:
        assert job.next_attempt_at > datetime.now(UTC) + timedelta(minutes=59)


@pytest.mark.parametrize("stage", ["lookup", "download", "output"])
@pytest.mark.parametrize(
    ("source", "retried"), [("twitch", True), ("x_space", True), ("yt_dlp", False)]
)
async def test_failed_media_downloads_retry_only_for_twitch_and_x(
    monkeypatch, source, retried, stage
):
    cog, job, downloader = make_media_job(monkeypatch, source)
    error = yt_dlp.utils.DownloadError("HTTP 503")
    if stage == "lookup":
        downloader.extract_info.side_effect = error
    elif stage == "download":
        downloader.download.side_effect = downloader.process_info.side_effect = error
    # The fake writes no file, so the "output" stage has no audio to upload.

    await cog._generate(job)

    assert_failed_once(job, retried=retried)


async def test_unresolved_media_host_is_not_retried(monkeypatch):
    cog, job, _ = make_media_job(monkeypatch, "yt_dlp")
    monkeypatch.setattr("socket.getaddrinfo", Mock(side_effect=OSError("DNS")))

    await cog._generate(job)

    assert_failed_once(job, retried=False)


@pytest.mark.parametrize(
    ("source", "problem"),
    [
        *product(MEDIA_SOURCES, ["no_ffmpeg", "no_media", "too_large"]),
        ("x_space", "live"),
        ("yt_dlp", "live"),
    ],
)
async def test_media_that_can_never_work_is_not_retried(monkeypatch, source, problem):
    cog, job, downloader = make_media_job(monkeypatch, source)
    if problem == "no_ffmpeg":
        monkeypatch.setattr("shutil.which", lambda _: None)
    elif problem == "live":
        downloader.extract_info.return_value["live_status"] = "is_live"
    elif problem == "no_media":
        downloader.extract_info.return_value = None
    else:

        def write_large_file(*_):
            folder = Path(options[-1]["outtmpl"]).parent
            with (folder / "audio.m4a").open("wb") as stream:
                stream.truncate(190 * 1024**2 + 1)

        options = []
        monkeypatch.setattr(
            "yt_dlp.YoutubeDL", lambda value: options.append(value) or downloader
        )
        downloader.download.side_effect = write_large_file
        downloader.process_info.side_effect = write_large_file

    await cog._generate(job)

    assert_failed_once(job, retried=False)


async def generate(cog, job, operation):
    if operation == "automatic":
        await cog._generate_for_job(job)
    else:
        await cog._generate(job)


@pytest.mark.parametrize(
    ("error", "operation", "permanent", "log"),
    [
        (RuntimeError("x"), "automatic", False, ("ERROR", "Unexpected summary error")),
        (OSError("x"), "automatic", False, ("WARNING", "Transient summary source")),
        # Automatic jobs treat unusable data as permanent; manual jobs retry it.
        (ValueError("x"), "automatic", True, ("WARNING", "Permanent summary source")),
        (KeyError("x"), "automatic", True, ("WARNING", "Permanent summary source")),
        (
            PermanentSummaryError("x"),
            "automatic",
            True,
            ("WARNING", "Permanent summary source"),
        ),
        (RuntimeError("x"), "all", False, ("ERROR", "Manual summary failed: x")),
        (OSError("x"), "all", False, ("ERROR", "Manual summary failed: x")),
        (ValueError("x"), "all", False, ("ERROR", "Manual summary failed: x")),
        (KeyError("x"), "all", False, ("ERROR", "Manual summary failed: 'x'")),
        (PermanentSummaryError("x"), "all", True, ("ERROR", "Manual summary failed")),
    ],
)
async def test_workers_classify_and_log_generation_errors(
    caplog, error, operation, permanent, log
):
    client = FakeNotebookClient(answers=[error])
    cog, job = make_worker_job(client, RuntimeConfig(), operation)

    await generate(cog, job, operation)

    assert_failed_once(job, retried=not permanent)
    assert job.last_error == str(error)
    assert job.claimed_by is None
    records = [
        r
        for r in caplog.records
        if r.name.startswith("vsummary.cogs") and r.levelno >= logging.WARNING
    ]
    assert [r.levelname for r in records] == [log[0]]
    assert records[0].getMessage().startswith(log[1])
    assert records[0].exc_info[1] is not None
    if permanent:
        assert "".join(job.delivery_chunks) == (
            "**Video:** A stream\n**Channel:** Channel\n\n"
            "Failed to generate a summary after 1 attempts; "
            f"{error}"
            if operation == "automatic"
            else "Could not summarize the requested media: x"
        )


async def test_postponed_manual_job_is_not_logged_as_an_error(caplog):
    caplog.set_level(logging.INFO)
    retry_at = datetime.now(UTC) + timedelta(hours=3)
    cog, job = make_worker_job(FakeNotebookClient(), RuntimeConfig(), "all")
    cog.bot.policy.before_generation = AsyncMock(
        side_effect=GenerationDeferred("server limit reached", retry_at)
    )

    await cog._generate(job)

    assert job.status is JobStatus.QUEUED
    assert job.next_attempt_at == retry_at
    assert job.retry_count == 0
    [record] = [r for r in caplog.records if "postponed" in r.getMessage()]
    assert record.levelno == logging.INFO
    assert record.exc_info is None
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.parametrize("operation", ["automatic", "all"])
async def test_disabled_audio_fallback_stops_before_any_lookup(
    monkeypatch, caplog, operation
):
    metadata = AsyncMock()
    monkeypatch.setattr(manualsummary_module, "get_video_metadata", metadata)
    client = FakeNotebookClient()
    cog, job = make_worker_job(client, RuntimeConfig(), operation)
    job.title = "A stream" if operation == "automatic" else None
    job.youtube_audio_fallback, job.retry_count = True, 5

    await generate(cog, job, operation)

    assert job.status is JobStatus.READY_TO_DELIVER
    assert job.failure_notice
    assert job.retry_count == 5
    assert job.last_error == "YouTube audio fallback is disabled."
    assert job.claimed_by is None
    text = "".join(job.delivery_chunks)
    if operation == "automatic":
        cog.holodex.get_video_topic.assert_not_awaited()
        assert text.endswith(
            "after 5 normal attempts; the yt-dlp audio fallback was disabled before "
            "it could run."
        )
    else:
        metadata.assert_not_awaited()
        assert text == "YouTube audio fallback is disabled."
    assert client.created == []
    assert not [r for r in caplog.records if r.name.startswith("vsummary.cogs")]


async def test_topic_policy_failure_does_not_start_the_audio_fallback(monkeypatch):
    config = RuntimeConfig(source_retry_limit=1, youtube_yt_dlp_fallback_enabled=True)
    cog, job = make_worker_job(FakeNotebookClient(), config, "automatic")
    cog.holodex.get_video_topic.return_value = "shorts"
    monkeypatch.setattr(
        worker_module,
        "policy_ignores_video",
        AsyncMock(side_effect=RuntimeError("MongoDB offline")),
    )

    await cog._generate_for_job(job)

    assert_failed_once(job, retried=False)
    assert not job.youtube_audio_fallback
