"""Topic and detail generation through NotebookLM, its cache, and media uploads."""

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from notebooklm import ChatError, SourceAddError
from pymongo.errors import OperationFailure
from summary_fakes import VIDEO_ID, VIDEO_REF, FakeNotebookClient, FakeVideoRecord

import vsummary.util.summarizer as summarizer_util
from vsummary.model.video import Topic
from vsummary.services.notebook_login import GenerationDeferred
from vsummary.settings import RuntimeConfig
from vsummary.util.summarizer import (
    InvalidSummaryResponse,
    NotebookLMSummaryService,
    PermanentSummaryError,
    TransientSummaryError,
)
from vsummary.util.video import VideoRef, parse_non_space_video_source

pytestmark = pytest.mark.usefixtures("fake_storage")


@pytest.mark.asyncio
async def test_topic_list_requests_english_names_and_caches_them_in_order():
    client = FakeNotebookClient(
        answers=['[{"name": "Preparing for the concert"}, {"name": "Future plans"}]']
    )

    topics = await summarizer_util.get_topic_list(client, VIDEO_REF)

    assert len(client.prompts) == 1
    for notebook_id, text in client.prompts:
        prompt = " ".join(text.split())
        assert notebook_id == "notebook-1"
        assert "Write every topic name in English" in prompt
        assert (
            "regardless of the language spoken in the video or used in its transcript"
            in prompt
        )
        assert (
            "Translate descriptive topic names from other languages into English"
            in prompt
        )
        assert "100 characters" in prompt
        assert '[{"name": "topic name"}]' in prompt
        assert "JSON only" in prompt
    assert [topic.name for topic in topics] == [
        "Preparing for the concert",
        "Future plans",
    ]
    assert len(FakeVideoRecord.records) == 1
    assert FakeVideoRecord.records[0].topics == topics
    assert client.deleted == ["notebook-1"]

    cached_client = FakeNotebookClient()
    assert await summarizer_util.get_topic_list(cached_client, VIDEO_REF) == topics
    assert cached_client.created == []
    assert cached_client.prompts == []


@pytest.mark.asyncio
async def test_topic_list_keeps_nonconsecutive_returns_to_the_same_subject():
    names = ["Concert", "Travel", "Concert"]
    client = FakeNotebookClient(
        answers=[json.dumps([{"name": name} for name in names])]
    )

    topics = await summarizer_util.get_topic_list(client, VIDEO_REF)

    assert [topic.name for topic in topics] == names
    assert FakeVideoRecord.records[0].topics == topics
    assert len(client.prompts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["topics", "detail", "all", "service"])
async def test_large_topic_inventories_keep_every_topic_with_bounded_chat_requests(
    monkeypatch, operation
):
    names = [f"Segment {i:04}: " + "🎵" * 86 for i in range(100)]
    names.append("Audience questions")
    answers = [json.dumps([{"name": name} for name in names], ensure_ascii=False)]
    if operation == "detail":
        answers.append("Selected details")
    elif operation != "topics":
        answers += [f"Details {index}" for index in range(len(names))]
    client = FakeNotebookClient(answers=answers)
    ask = client.chat.ask

    async def size_limited_ask(notebook_id, prompt):
        if len(prompt.encode("utf-8")) > 4000:
            raise ChatError(
                "Chat request was rejected by the server (status 3). Question too large."
            )
        return await ask(notebook_id, prompt)

    monkeypatch.setattr(client.chat, "ask", size_limited_ask)
    config = RuntimeConfig(output_language="Japanese")
    if operation == "topics":
        result = await summarizer_util.get_topic_list(client, VIDEO_REF, config=config)
        assert [topic.name for topic in result] == names
    elif operation == "detail":
        result = await summarizer_util.get_topic_details(
            client, VIDEO_REF, 50, config=config
        )
        assert result == Topic(name=names[50], detail="Selected details")
    elif operation == "all":
        result = await summarizer_util.get_topic_details_all(
            client, VIDEO_REF, config=config
        )
        assert [item.name for item in result] == names
    else:
        result = await NotebookLMSummaryService(client, config=config).summarize(
            VIDEO_REF
        )
        assert [topic.name for topic in result] == names
    assert [topic.name for topic in FakeVideoRecord.records[0].topics] == names
    assert client.deleted == ["notebook-1"]
    assert all(notebook_id == "notebook-1" for notebook_id, _ in client.prompts)
    assert all(len(prompt.encode("utf-8")) <= 4000 for _, prompt in client.prompts)
    detail_count = {"topics": 0, "detail": 1, "all": len(names), "service": len(names)}
    assert len(client.prompts) == 1 + detail_count[operation]
    cached_client = FakeNotebookClient()
    assert [
        topic.name
        for topic in await summarizer_util.get_topic_list(
            cached_client, VIDEO_REF, config=config
        )
    ] == names
    assert cached_client.created == cached_client.prompts == []


@pytest.mark.asyncio
async def test_oversized_language_never_dispatches_a_chat_request():
    client = FakeNotebookClient()
    with pytest.raises(PermanentSummaryError, match="4000"):
        await summarizer_util.get_topic_list(
            client, VIDEO_REF, config=RuntimeConfig(output_language="語" * 4000)
        )
    assert client.prompts == []
    assert FakeVideoRecord.records == []
    assert client.deleted == [notebook.id for notebook in client.created]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("existing_record", "answer", "error_type"),
    [
        pytest.param(False, "not JSON", InvalidSummaryResponse, id="json-no-cache"),
        pytest.param(True, "not JSON", InvalidSummaryResponse, id="json-empty-cache"),
        pytest.param(
            False,
            httpx.ReadTimeout("extraction timed out"),
            TransientSummaryError,
            id="timeout",
        ),
        pytest.param(
            False, RuntimeError("extraction failed"), RuntimeError, id="request"
        ),
    ],
)
async def test_topic_extraction_failure_does_not_save_topics(
    existing_record, answer, error_type
):
    if existing_record:
        video = FakeVideoRecord(
            source="youtube", video_id=VIDEO_ID, topics=[], output_language="english"
        )
        await video.save()
    client = FakeNotebookClient(answers=[answer])

    with pytest.raises(error_type):
        await NotebookLMSummaryService(client).summarize(VIDEO_REF)

    assert len(client.prompts) == 1
    assert client.deleted == ["notebook-1"]
    if existing_record:
        assert FakeVideoRecord.records == [video]
        assert video.topics == []
    else:
        assert FakeVideoRecord.records == []


@pytest.mark.asyncio
async def test_topic_list_reuses_cached_names_in_the_selected_language():
    topics = [Topic(name="今後の予定", detail="The speaker discusses future plans.")]
    video = FakeVideoRecord(
        source=VIDEO_REF.source,
        video_id=VIDEO_REF.video_id,
        topics=topics,
        output_language="japanese",
    )
    await video.save()
    client = FakeNotebookClient()

    cached_topics = await summarizer_util.get_topic_list(
        client, VIDEO_REF, config=RuntimeConfig(output_language="Japanese")
    )

    assert cached_topics == topics
    assert cached_topics[0].name == "今後の予定"
    assert cached_topics[0].detail == "The speaker discusses future plans."
    assert client.created == []
    assert client.prompts == []


@pytest.mark.asyncio
async def test_topic_cache_separates_languages_and_preserves_untagged_legacy_data():
    legacy = FakeVideoRecord(
        source="youtube",
        video_id=VIDEO_ID,
        topics=[Topic(name="Legacy topic", detail="Legacy details")],
    )
    await legacy.save()
    records = {}
    for language, name, detail in [
        ("English", "Concert", "The speaker discusses the concert."),
        ("Japanese", "コンサート", "話者はコンサートについて話します。"),
    ]:
        topics_json = json.dumps([{"name": name}])
        client = FakeNotebookClient(answers=[topics_json, detail])
        result = await NotebookLMSummaryService(
            client, config=RuntimeConfig(output_language=language)
        ).summarize(VIDEO_REF)
        assert result == [Topic(name=name, detail=detail)]
        assert len(client.prompts) == 2
        for _, prompt in client.prompts:
            assert f"in {language}" in prompt
        records[language] = result
    assert [record.output_language for record in FakeVideoRecord.records] == [
        None,
        "english",
        "japanese",
    ]
    for language, key in [(" eNgLiSh ", "English"), ("JAPANESE", "Japanese")]:
        cached_client = FakeNotebookClient()
        config = RuntimeConfig(output_language=language)
        assert (
            await NotebookLMSummaryService(cached_client, config=config).summarize(
                VIDEO_REF
            )
            == records[key]
        )
        assert [
            topic.name
            for topic in await summarizer_util.get_topic_list(
                cached_client, VIDEO_REF, config=config
            )
        ] == [records[key][0].name]
        assert await summarizer_util.get_topic_details(
            cached_client, VIDEO_REF, 0, config=config
        ) == Topic(name=records[key][0].name, detail=records[key][0].detail)
        assert cached_client.prompts == cached_client.created == []
    assert legacy.output_language is None
    assert legacy.topics == [Topic(name="Legacy topic", detail="Legacy details")]


@pytest.mark.asyncio
@pytest.mark.parametrize("all_details", [False, True])
async def test_missing_details_use_only_the_selected_language_cache(
    all_details, monkeypatch
):
    cached_detail = "保存された詳細 [8, 9]"
    cited_detail = (
        "新しい詳細 [1]。  補足[2,3][4, 5] と [メモ]。\n\n"
        "[6] [1](https://example.com) はリンクです。[7]  \n最後の詳細。[8]"
    )
    clean_detail = (
        "新しい詳細。  補足 と [メモ]。\n\n"
        "[1](https://example.com) はリンクです。  \n最後の詳細。"
    )
    english = FakeVideoRecord(
        source="youtube",
        video_id=VIDEO_ID,
        output_language="english",
        topics=[
            Topic(name="Concert", detail="English details"),
            Topic(name="Questions"),
        ],
    )
    japanese = FakeVideoRecord(
        source="youtube",
        video_id=VIDEO_ID,
        output_language="japanese",
        topics=[Topic(name="コンサート", detail=cached_detail), Topic(name="質問")],
    )
    await english.save()
    await japanese.save()
    update_detail = AsyncMock(wraps=japanese.set)
    monkeypatch.setattr(japanese, "set", update_detail)
    client = FakeNotebookClient(answers=[cited_detail])
    config = RuntimeConfig(output_language="Japanese")
    if all_details:
        result = await summarizer_util.get_topic_details_all(
            client, VIDEO_REF, config=config
        )
        assert result == [
            Topic(name="コンサート", detail=cached_detail),
            Topic(name="質問", detail=clean_detail),
        ]
    else:
        assert await summarizer_util.get_topic_details(
            client, VIDEO_REF, 1, config=config
        ) == Topic(name="質問", detail=clean_detail)
        assert await summarizer_util.get_topic_details(
            client, VIDEO_REF, 0, config=config
        ) == Topic(name="コンサート", detail=cached_detail)
    assert english.topics == [
        Topic(name="Concert", detail="English details"),
        Topic(name="Questions"),
    ]
    assert japanese.topics[0].detail == cached_detail
    assert japanese.topics[1].detail == clean_detail
    update_detail.assert_awaited_once_with({"topics.1.detail": clean_detail})
    assert len(client.prompts) == 1
    assert "explanation in Japanese" in client.prompts[0][1]


@pytest.mark.asyncio
@pytest.mark.parametrize("all_details", [False, True])
async def test_citation_only_detail_is_rejected_without_caching(
    all_details, monkeypatch
):
    video = FakeVideoRecord(
        source="youtube",
        video_id=VIDEO_ID,
        output_language="english",
        topics=[Topic(name="Concert")],
    )
    await video.save()
    update_detail = AsyncMock(wraps=video.set)
    monkeypatch.setattr(video, "set", update_detail)
    client = FakeNotebookClient(answers=[" [1][2, 3]\n\n [4] "])

    with pytest.raises(InvalidSummaryResponse):
        if all_details:
            await summarizer_util.get_topic_details_all(client, VIDEO_REF)
        else:
            await summarizer_util.get_topic_details(client, VIDEO_REF, 0)

    assert video.topics[0].detail is None
    update_detail.assert_not_awaited()
    assert client.deleted == ["notebook-1"]


@pytest.mark.asyncio
async def test_summarization_pipeline_generates_caches_and_reuses_all_topic_details():
    client = FakeNotebookClient(
        answers=[
            '[{"name": "Introduction"}, {"name": "Audience questions"}, {"name": "Conclusion"}]',
            "The speaker introduces the subject.",
            "The speaker answers questions.",
            "The speaker closes the discussion.",
        ]
    )

    details = await summarizer_util.get_topic_details_all(client, VIDEO_REF)

    assert details == [
        Topic(name="Introduction", detail="The speaker introduces the subject."),
        Topic(name="Audience questions", detail="The speaker answers questions."),
        Topic(name="Conclusion", detail="The speaker closes the discussion."),
    ]
    assert len(FakeVideoRecord.records) == 1
    assert [topic.detail for topic in FakeVideoRecord.records[0].topics] == [
        "The speaker introduces the subject.",
        "The speaker answers questions.",
        "The speaker closes the discussion.",
    ]
    assert len(client.prompts) == 4
    assert all(notebook_id == "notebook-1" for notebook_id, _ in client.prompts)
    assert "'Audience questions'" in client.prompts[2][1]
    assert client.deleted == ["notebook-1"]

    second_client = FakeNotebookClient()
    cached_details = await summarizer_util.get_topic_details_all(
        second_client, VIDEO_REF
    )

    assert cached_details == details
    assert second_client.created == []
    assert second_client.prompts == []


@pytest.mark.asyncio
async def test_all_topic_details_resume_from_cache_after_generation_error(monkeypatch):
    video = FakeVideoRecord(
        source="youtube",
        video_id=VIDEO_ID,
        output_language="english",
        topics=[
            Topic(name="Introduction"),
            Topic(name="Discussion"),
            Topic(name="Conclusion"),
        ],
    )
    await video.save()
    update_detail = AsyncMock(wraps=video.set)
    monkeypatch.setattr(video, "set", update_detail)
    client = FakeNotebookClient(
        answers=[
            "Opening remarks",
            "Discussion notes",
            ChatError("NotebookLM unavailable"),
        ]
    )

    with pytest.raises(ChatError, match="NotebookLM unavailable"):
        await summarizer_util.get_topic_details_all(client, VIDEO_REF)

    update_detail.assert_awaited_once_with(
        {"topics.0.detail": "Opening remarks", "topics.1.detail": "Discussion notes"}
    )
    assert video.topics[2].detail is None
    assert client.deleted == ["notebook-1"]

    retry_client = FakeNotebookClient(answers=["Closing remarks"])
    assert await summarizer_util.get_topic_details_all(retry_client, VIDEO_REF) == [
        Topic(name="Introduction", detail="Opening remarks"),
        Topic(name="Discussion", detail="Discussion notes"),
        Topic(name="Conclusion", detail="Closing remarks"),
    ]
    assert len(retry_client.prompts) == 1
    assert "'Conclusion'" in retry_client.prompts[0][1]
    assert retry_client.deleted == ["notebook-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("generation_fails", [False, True])
async def test_all_topic_details_cleans_up_when_batch_update_fails(
    monkeypatch, generation_fails
):
    video = FakeVideoRecord(
        source="youtube",
        video_id=VIDEO_ID,
        output_language="english",
        topics=[Topic(name="Introduction"), Topic(name="Conclusion")],
    )
    await video.save()
    cache_error = OperationFailure("MongoDB write failed")
    generation_error = ChatError("NotebookLM unavailable")
    monkeypatch.setattr(video, "set", AsyncMock(side_effect=cache_error))
    client = FakeNotebookClient(
        answers=[
            "Opening remarks",
            generation_error if generation_fails else "Closing remarks",
        ]
    )

    expected_error = generation_error if generation_fails else cache_error
    with pytest.raises(type(expected_error)) as raised:
        await summarizer_util.get_topic_details_all(client, VIDEO_REF)

    assert raised.value is expected_error
    assert client.deleted == ["notebook-1"]


@pytest.mark.asyncio
async def test_summarization_pipeline_deletes_notebook_when_source_cannot_be_added():
    client = FakeNotebookClient(source_error=True)

    with pytest.raises(SourceAddError):
        await summarizer_util.get_topic_list(client, VIDEO_REF)

    assert client.created[0].id == "notebook-1"
    assert client.deleted == ["notebook-1"]


@pytest.mark.asyncio
async def test_twitch_source_uploads_temporary_audio_file(monkeypatch, tmp_path):
    client = FakeNotebookClient()
    uploaded = []
    client.sources.add_file = AsyncMock(
        side_effect=lambda *args, **kwargs: uploaded.append((args, kwargs))
    )
    audio = tmp_path / "vod.m4a"
    audio.write_bytes(b"audio")

    @asynccontextmanager
    async def fake_download(ref):
        assert ref == VideoRef(source="twitch", video_id="123456789")
        yield audio

    monkeypatch.setattr(summarizer_util, "download_twitch_audio", fake_download)

    notebook = await summarizer_util._create_notebook_with_source(
        client, VideoRef(source="twitch", video_id="123456789")
    )

    assert uploaded == [
        (
            (notebook.id, audio),
            {
                "mime_type": "audio/mp4",
                "wait": True,
                "wait_timeout": 600,
                "title": "Twitch VOD 123456789",
            },
        )
    ]


@pytest.mark.asyncio
async def test_x_space_source_uploads_temporary_audio_file(monkeypatch, tmp_path):
    client = FakeNotebookClient()
    uploaded = []
    client.sources.add_file = AsyncMock(
        side_effect=lambda *args, **kwargs: uploaded.append((args, kwargs))
    )
    audio = tmp_path / "space.m4a"
    audio.write_bytes(b"audio")

    @asynccontextmanager
    async def fake_download(ref):
        assert ref == VideoRef(source="x_space", video_id="1OwxWwQOPlNxQ")
        yield audio

    monkeypatch.setattr(summarizer_util, "download_x_space_audio", fake_download)

    notebook = await summarizer_util._create_notebook_with_source(
        client, VideoRef(source="x_space", video_id="1OwxWwQOPlNxQ")
    )

    assert uploaded == [
        (
            (notebook.id, audio),
            {
                "mime_type": "audio/mp4",
                "wait": True,
                "wait_timeout": 600,
                "title": "X Space 1OwxWwQOPlNxQ",
            },
        )
    ]


@pytest.mark.asyncio
async def test_generic_source_uploads_temporary_audio_file(monkeypatch, tmp_path):
    client = FakeNotebookClient()
    client.sources.add_file = AsyncMock()
    audio = tmp_path / "media.m4a"
    audio.write_bytes(b"audio")
    ref = parse_non_space_video_source("https://vimeo.com/123")

    @asynccontextmanager
    async def fake_download(received):
        assert received == ref
        yield audio

    monkeypatch.setattr(summarizer_util, "download_generic_audio", fake_download)

    notebook = await summarizer_util._create_notebook_with_source(client, ref)

    client.sources.add_file.assert_awaited_once_with(
        notebook.id,
        audio,
        mime_type="audio/mp4",
        wait=True,
        wait_timeout=600,
        title="Media",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["topics", "service"])
async def test_youtube_audio_fallback_uploads_audio_and_keeps_the_youtube_cache(
    monkeypatch,
    tmp_path,
    operation,
):
    config = RuntimeConfig(output_language="Japanese")
    answers = ['[{"name": "Intro"}]']
    if operation != "topics":
        answers.append("Details")
    client = FakeNotebookClient(answers=answers, source_error=True)
    client.sources.add_file = AsyncMock()
    audio = tmp_path / "youtube.m4a"
    audio.write_bytes(b"audio")
    downloads = []
    cleaned = []

    @asynccontextmanager
    async def fake_download(ref):
        assert ref == VIDEO_REF
        downloads.append(ref)
        try:
            yield audio
        finally:
            cleaned.append(ref)

    monkeypatch.setattr(summarizer_util, "download_generic_audio", fake_download)
    if operation == "topics":
        result = await summarizer_util.get_topic_list(
            client, VIDEO_REF, use_youtube_audio=True, config=config
        )
        assert result == [Topic(name="Intro")]
    else:
        result = await NotebookLMSummaryService(client, config=config).summarize(
            VIDEO_REF, use_youtube_audio=True
        )
        assert result == [Topic(name="Intro", detail="Details")]

    assert len(downloads) == len(cleaned) == 1
    client.sources.add_file.assert_awaited_once_with(
        "notebook-1",
        audio,
        mime_type="audio/mp4",
        wait=True,
        wait_timeout=600,
        title=f"YouTube video {VIDEO_ID}",
    )
    assert client.added_urls == []
    assert client.deleted == ["notebook-1"]
    assert len(client.prompts) == (1 if operation == "topics" else 2)
    assert all("in Japanese" in prompt for _, prompt in client.prompts)
    assert len(FakeVideoRecord.records) == 1
    assert FakeVideoRecord.records[0].source == "youtube"
    assert FakeVideoRecord.records[0].video_id == VIDEO_ID
    assert await summarizer_util.get_topic_list(client, VIDEO_REF, config=config) == [
        Topic(name="Intro", detail=None if operation == "topics" else "Details")
    ]
    assert len(downloads) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("all_details", [False, True])
async def test_youtube_audio_fallback_preserves_cached_topics_and_completed_details(
    monkeypatch,
    tmp_path,
    all_details,
):
    video = FakeVideoRecord(
        source="youtube",
        video_id=VIDEO_ID,
        topics=[
            Topic(name="Intro", detail="Cached details"),
            Topic(name="Outro"),
        ],
        output_language="english",
    )
    await video.save()
    client = FakeNotebookClient(answers=["New details"], source_error=True)
    client.sources.add_file = AsyncMock()
    audio = tmp_path / "youtube.m4a"
    audio.write_bytes(b"audio")

    @asynccontextmanager
    async def fake_download(ref):
        assert ref == VIDEO_REF
        yield audio

    monkeypatch.setattr(summarizer_util, "download_generic_audio", fake_download)
    if all_details:
        assert await summarizer_util.get_topic_details_all(
            client, VIDEO_REF, use_youtube_audio=True
        ) == [
            Topic(name="Intro", detail="Cached details"),
            Topic(name="Outro", detail="New details"),
        ]
    else:
        assert await summarizer_util.get_topic_details(
            client, VIDEO_REF, 1, use_youtube_audio=True
        ) == Topic(name="Outro", detail="New details")
    assert video.topics == [
        Topic(name="Intro", detail="Cached details"),
        Topic(name="Outro", detail="New details"),
    ]
    assert len(client.prompts) == 1
    client.sources.add_file.assert_awaited_once()
    assert client.deleted == ["notebook-1"]
    cached_client = FakeNotebookClient()
    assert await summarizer_util.get_topic_details_all(
        cached_client, VIDEO_REF, use_youtube_audio=True
    )
    assert cached_client.created == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["download", "upload", "chat"])
async def test_youtube_audio_fallback_cleans_up_failed_generation(
    monkeypatch, tmp_path, failure_stage
):
    client = FakeNotebookClient(answers=["not JSON"], source_error=True)
    client.sources.add_file = AsyncMock(
        side_effect=RuntimeError("upload failed") if failure_stage == "upload" else None
    )
    audio = tmp_path / "youtube.m4a"
    audio.write_bytes(b"audio")
    cleaned = []

    @asynccontextmanager
    async def fake_download(ref):
        try:
            if failure_stage == "download":
                raise RuntimeError("download failed")
            yield audio
        finally:
            cleaned.append(ref)

    monkeypatch.setattr(summarizer_util, "download_generic_audio", fake_download)
    with pytest.raises((RuntimeError, InvalidSummaryResponse)):
        await summarizer_util.get_topic_list(client, VIDEO_REF, use_youtube_audio=True)
    assert cleaned == [VIDEO_REF]
    assert client.deleted == ["notebook-1"]
    assert FakeVideoRecord.records == []


@pytest.mark.asyncio
async def test_summarization_cleanup_failure_does_not_mask_source_error(monkeypatch):
    client = FakeNotebookClient(source_error=True)
    client.notebooks.delete = AsyncMock(side_effect=RuntimeError("delete failed"))

    with pytest.raises(SourceAddError):
        await summarizer_util._create_notebook_with_source(client, VIDEO_REF)
    assert FakeVideoRecord.records == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    ["[]", "not JSON", "{}", '[{"name": " "}]', json.dumps([{"name": "x" * 101}])],
)
async def test_topic_pipeline_rejects_invalid_extraction(answer):
    client = FakeNotebookClient(answers=[answer])

    with pytest.raises(InvalidSummaryResponse):
        await summarizer_util.get_topic_list(client, VIDEO_REF)

    assert client.deleted == ["notebook-1"]
    assert len(client.prompts) == 1
    assert FakeVideoRecord.records == []


def test_topic_prompt_requests_detailed_english_prose_without_lists():
    prompt = summarizer_util._topic_prompt(
        [Topic(name="Introduction"), Topic(name="Deep Dive"), Topic(name="Conclusion")],
        1,
    )

    assert "English" in prompt
    assert "450 words" in prompt
    assert "no minimum word count or fixed paragraph count" in prompt
    assert "brief topics" in prompt
    assert "short paragraph" in prompt
    assert "longer or more complex discussions" in prompt
    assert "additional words and paragraphs" in prompt
    assert "padding" in prompt
    assert "repetition" in prompt
    assert "150-200" not in prompt
    assert "2-3" not in prompt
    assert (
        "important claims, reasoning, examples, events, distinctions, and conclusions"
        in prompt
    )
    assert "Do not use bullets, numbered lists, headings" in prompt
    assert "'Introduction' ends" in prompt
    assert "'Conclusion' begins" in prompt
    assert "do not invent missing details" in prompt


def test_detail_prompt_uses_selected_language_and_keeps_length_and_boundaries():
    prompt = summarizer_util._topic_prompt(
        [Topic(name="First"), Topic(name="Middle"), Topic(name="Last")],
        1,
        output_language="Japanese",
    )
    assert "explanation in Japanese" in prompt
    assert "in English" not in prompt
    assert "450 words" in prompt
    assert "no minimum word count or fixed paragraph count" in prompt
    assert "'First' ends" in prompt
    assert "'Last' begins" in prompt


async def test_quota_midway_preserves_details_and_cached_results_bypass_quota():
    from notebooklm.types import (
        UsageSummary,
        UsageSummaryStatus,
        UsageWindow,
        UsageWindowKind,
    )

    from vsummary.services.notebook_quota import NotebookQuotaExceeded

    video = FakeVideoRecord(
        source="youtube",
        video_id=VIDEO_ID,
        output_language="english",
        topics=[Topic(name="First"), Topic(name="Second")],
    )
    await video.save()
    client = FakeNotebookClient(answers=["First detail"])
    available = UsageSummary(UsageSummaryStatus.DISABLED)
    exhausted = UsageSummary(
        UsageSummaryStatus.READY,
        windows=(
            UsageWindow(
                UsageWindowKind.FIVE_HOUR,
                100,
                0,
                datetime.now(UTC) + timedelta(hours=5),
            ),
        ),
    )
    client.settings.get_usage.side_effect = [available, available, exhausted]
    with pytest.raises(NotebookQuotaExceeded):
        await summarizer_util.get_topic_details_all(client, VIDEO_REF)
    assert video.topics[0].detail == "First detail"
    assert video.topics[1].detail is None
    assert client.deleted == ["notebook-1"]
    retry_client = FakeNotebookClient(answers=["Second detail"])
    await summarizer_util.get_topic_details_all(retry_client, VIDEO_REF)
    assert len(retry_client.prompts) == 1
    cached_client = FakeNotebookClient()
    cached_client.settings.get_usage.return_value = exhausted
    result = await summarizer_util.get_topic_details_all(cached_client, VIDEO_REF)
    assert [item.detail for item in result] == ["First detail", "Second detail"]
    cached_client.settings.get_usage.assert_not_awaited()
    assert not cached_client.created


def generate(name, client, before_notebook):
    """Call one of the functions that read or fill the cache."""
    arguments = (0,) if name == "get_topic_details" else ()
    return getattr(summarizer_util, name)(
        client, VIDEO_REF, *arguments, before_notebook=before_notebook
    )


@pytest.mark.parametrize(
    "name", ["get_topic_list", "get_topic_details", "get_topic_details_all"]
)
async def test_hook_runs_only_before_work_that_is_not_cached(name):
    client = FakeNotebookClient(answers=['[{"name": "Intro"}]', "Details"])

    async def before():
        # The shared account is checked first, and nothing has been created yet.
        client.settings.get_usage.assert_awaited_once()
        assert client.created == []

    hook = AsyncMock(side_effect=before)
    await generate(name, client, hook)
    hook.assert_awaited_once_with()

    cached_hook = AsyncMock()
    await generate(name, FakeNotebookClient(), cached_hook)
    cached_hook.assert_not_awaited()


async def test_hook_can_defer_generation_before_a_notebook_exists():
    error = GenerationDeferred("limit", datetime.now(UTC))
    client = FakeNotebookClient()

    with pytest.raises(GenerationDeferred) as caught:
        await summarizer_util.NotebookLMSummaryService(client).summarize(
            VIDEO_REF, before_notebook=AsyncMock(side_effect=error)
        )

    assert caught.value is error
    assert client.created == []


RULES = summarizer_util.ContentRules("Leave out the secret part.", "Not allowed.")


async def test_content_rules_reach_the_topic_and_every_detail_question():
    client = FakeNotebookClient(answers=['[{"name": "A"}, {"name": "B"}]', "a", "b"])

    await summarizer_util.NotebookLMSummaryService(client).summarize(
        VIDEO_REF, content_rules=RULES
    )

    assert len(client.prompts) == 3
    assert all(RULES.instructions in prompt for _, prompt in client.prompts)


@pytest.mark.parametrize(
    "answer",
    [
        '[{"name": "NOTHING_ALLOWED"}]',
        '[{"name": "Intro"}, {"name": " nothing_allowed "}]',
    ],
)
@pytest.mark.parametrize(
    "name", ["get_topic_list", "get_topic_details", "get_topic_details_all"]
)
async def test_video_excluded_by_content_rules_is_refused_and_not_saved(name, answer):
    client = FakeNotebookClient(answers=[answer])
    arguments = (0,) if name == "get_topic_details" else ()

    with pytest.raises(summarizer_util.SummaryRefused, match="Not allowed."):
        await getattr(summarizer_util, name)(
            client, VIDEO_REF, *arguments, content_rules=RULES
        )

    assert FakeVideoRecord.records == []
    assert client.deleted == ["notebook-1"]
