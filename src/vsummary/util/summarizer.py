"""Generate, validate, and cache NotebookLM topics and detailed summaries."""

import json
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from pathlib import Path

import httpx
from notebooklm import ChatError, NotebookLMClient, SourceAddError
from notebooklm.types import AskResult, Notebook

from vsummary.logging import log_event
from vsummary.model.channel import ManualSummaryOperation
from vsummary.model.video import Topic, VideoSummary
from vsummary.services.notebook_quota import quota_guard
from vsummary.settings import DEFAULT_CONFIG, RuntimeConfig, runtime_config
from vsummary.util.generic_media import download_generic_audio
from vsummary.util.twitch import download_twitch_audio
from vsummary.util.video import VideoRef, build_video_url
from vsummary.util.x_space import download_x_space_audio

logger = logging.getLogger(__name__)
_SOURCE_UPLOAD_TIMEOUT_SECONDS = 600
# Conservative application budget, not a claimed Google API limit. UTF-8 bytes
# also bound character count and leave headroom for multilingual topic names.
_MAX_CHAT_QUESTION_BYTES = 4000
# Match numeric markers while preserving escaped brackets and numeric link labels.
_CITATION_MARKER = (
    r"(?<!\\)(?<!\[)\[[ \t]*[0-9]+(?:[ \t]*,[ \t]*[0-9]+)*[ \t]*\](?!\(|\])"
)
_CITATION_RUN = re.compile(
    rf"(?<![ \t])([ \t]*){_CITATION_MARKER}(?:[ \t]*{_CITATION_MARKER})*([ \t]*)"
)


# NotebookLM answers with this topic name when content rules exclude a whole video.
NOTHING_ALLOWED = "NOTHING_ALLOWED"


@dataclass(frozen=True, slots=True)
class ContentRules:
    """Describe what summaries must leave out.

    Attributes:
        instructions: Sentences added to the topic-list and detail questions.
        refusal: Message for users when the rules exclude a whole video.
    """

    instructions: str
    refusal: str


class SummaryServiceError(Exception):
    """Base class for errors classified by the summary workflow."""


class TransientSummaryError(SummaryServiceError):
    """Signal a generation failure eligible for retry."""


class PermanentSummaryError(SummaryServiceError):
    """Signal an invalid request or result that should end generation retries."""


class SummaryRefused(PermanentSummaryError):
    """Signal that a policy or its content rules do not allow a summary.

    The message is shown unchanged to the user who asked for the summary.
    """


class InvalidSummaryResponse(TransientSummaryError):
    """Signal malformed NotebookLM output eligible for an immediate retry."""


async def _ask_notebook(
    client: NotebookLMClient,
    notebook_id: str,
    prompt: str,
    *,
    phase: str,
    ref: VideoRef,
    topic_count: int,
) -> AskResult:
    """Send a bounded question in the notebook's current conversation.

    Log the question's size and phase without logging its text.

    Args:
        client: Authenticated NotebookLM client.
        notebook_id: ID of the notebook whose current conversation to use.
        prompt: Question text within the 4,000-byte UTF-8 safety budget.
        phase: Workflow label for logs and errors.
        ref: Source reference for request logging.
        topic_count: Number of topics to record in request metrics.

    Returns:
        NotebookLM answer and associated metadata.

    Raises:
        PermanentSummaryError: If the question exceeds the local byte budget or
            NotebookLM rejects it with status 3.
        notebooklm.NotebookLMError: If another NotebookLM request error propagates.
    """
    character_count = len(prompt)
    byte_count = len(prompt.encode("utf-8"))
    log_event(
        logger,
        logging.INFO,
        "NotebookLM %s request: %s characters, %s UTF-8 bytes, %s topics.",
        phase,
        character_count,
        byte_count,
        topic_count,
        source=ref.source,
        video_id=ref.video_id,
        notebook_id=notebook_id,
        phase=phase,
        prompt_characters=character_count,
        prompt_utf8_bytes=byte_count,
        topic_count=topic_count,
    )
    if byte_count > _MAX_CHAT_QUESTION_BYTES:
        raise PermanentSummaryError(
            f"NotebookLM {phase} prompt exceeds the {_MAX_CHAT_QUESTION_BYTES}-byte "
            f"UTF-8 safety limit ({byte_count} bytes). Shorten the prompt or "
            "summary.output_language."
        )
    try:
        # Omitted conversation_id continues the notebook's server-side thread.
        # The review must follow extraction without resending its large answer.
        async with quota_guard(client):
            return await client.chat.ask(notebook_id, prompt)
    except ChatError as exc:
        # notebooklm-py 0.8.0 exposes this rejection only in its message. Match
        # the entire status marker, not rate-limit details or status 13 / 30.
        if "(status 3)" in str(exc):
            raise PermanentSummaryError(
                f"NotebookLM rejected the {phase} request (status 3: "
                f"INVALID_ARGUMENT; {character_count} characters, {byte_count} "
                "UTF-8 bytes). The request must be changed before retrying."
            ) from exc
        raise


async def retry_invalid_summary_response[SummaryResult](
    operation: Callable[[], Awaitable[SummaryResult]],
    *,
    retries: int = DEFAULT_CONFIG.invalid_summary_retries,
) -> SummaryResult:
    """Retry malformed output immediately within the specified budget.

    Args:
        operation: Asynchronous callable to run afresh on each attempt.
        retries: Number of additional attempts after the first. Defaults to the
            configured default retry budget.

    Returns:
        Result from the first successful call.

    Raises:
        InvalidSummaryResponse: If the final attempt still returns malformed output.

    Other operation exceptions propagate immediately.
    """
    for _ in range(retries):
        try:
            return await operation()
        except InvalidSummaryResponse:
            pass
    return await operation()


class NotebookLMSummaryService:
    """Provide the workers with typed NotebookLM summaries and shared cache reuse."""

    def __init__(
        self, client: NotebookLMClient, *, config: RuntimeConfig | None = None
    ):
        """Bind the summary service to an authenticated client and runtime options.

        Args:
            client: NotebookLM client whose lifecycle is managed by the application.
            config: Output language and source preparation settings. Defaults to runtime
                settings.
        """
        self.client = client
        self.config = config

    async def summarize(
        self,
        ref: VideoRef,
        *,
        use_youtube_audio: bool = False,
        before_notebook: Callable[[], Awaitable[None]] | None = None,
        content_rules: ContentRules | None = None,
    ) -> list[Topic]:
        """Return detailed topics for a recording, reusing cached output when available.

        Args:
            ref: Media reference identifying the source and its cache entry.
            use_youtube_audio: Whether to upload YouTube audio instead of attaching the
                watch URL when a notebook is needed.
            before_notebook: Optional step before a notebook is created, which can
                raise to stop. Skipped when the cache has everything.
            content_rules: What new topics and details must leave out, if anything.

        Returns:
            Ordered topics containing names and generated details.

        Raises:
            TransientSummaryError: If source attachment, transport, or an OS operation
                fails, or a NotebookLM answer needs to be retried.
            PermanentSummaryError: If the request is invalid or generation produces
                unusable data.
            SummaryRefused: If the content rules exclude the whole video.
            MediaError: If audio for an upload cannot be prepared.
            notebooklm.NotebookLMError: If an unclassified NotebookLM error propagates.
            pymongo.errors.PyMongoError: If a cache read or write fails.
        """
        try:
            return await get_topic_details_all(
                self.client,
                ref,
                use_youtube_audio=use_youtube_audio,
                config=self.config,
                before_notebook=before_notebook,
                content_rules=content_rules,
            )
        except SourceAddError as exc:
            log_event(
                logger,
                logging.WARNING,
                "NotebookLM could not add source for %s.",
                ref.video_id,
                source=ref.source,
                video_id=ref.video_id,
                error_type=type(exc).__name__,
            )
            raise TransientSummaryError(str(exc)) from exc
        except (httpx.TimeoutException, httpx.NetworkError, OSError) as exc:
            log_event(
                logger,
                logging.WARNING,
                "NotebookLM request failed for %s.",
                ref.video_id,
                source=ref.source,
                video_id=ref.video_id,
                error_type=type(exc).__name__,
            )
            raise TransientSummaryError(str(exc)) from exc
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            log_event(
                logger,
                logging.ERROR,
                "NotebookLM returned an invalid summary for %s.",
                ref.video_id,
                source=ref.source,
                video_id=ref.video_id,
                error_type=type(exc).__name__,
            )
            raise PermanentSummaryError(str(exc)) from exc


def _topic_boundaries(topics: list[Topic], topic_index: int) -> dict[str, str]:
    """Describe the neighbors of a topic for a detail prompt.

    Args:
        topics: Chronologically ordered topic list.
        topic_index: Valid zero-based index of the requested topic.

    Returns:
        Mapping with ``prev`` and ``next`` descriptions. Use the start or end of the
            video where a neighbor is absent.
    """
    return {
        "prev": topics[topic_index - 1].name
        if topic_index > 0
        else "the start of the video",
        "next": (
            topics[topic_index + 1].name
            if topic_index + 1 < len(topics)
            else "the end of the video"
        ),
    }


def _validated_topics(topics: Sequence[Topic]) -> list[Topic]:
    """Validate and trim topic names for caching and Discord display.

    Args:
        topics: Candidate topics. Their names are trimmed in place during validation.

    Returns:
        Ordered list containing the validated topic objects.

    Raises:
        InvalidSummaryResponse: If the list is empty or a name is blank or exceeds 100
            characters.
    """
    if not topics:
        raise InvalidSummaryResponse("NotebookLM returned an empty topic list")

    validated: list[Topic] = []
    for topic in topics:
        name = topic.name.strip() if isinstance(topic.name, str) else ""
        if not name:
            raise InvalidSummaryResponse("NotebookLM returned a blank topic name")
        if len(name) > 100:
            raise InvalidSummaryResponse(
                "NotebookLM returned a topic name longer than Discord allows"
            )
        topic.name = name
        validated.append(topic)
    return validated


def _parse_topics(
    answer: str, content_rules: ContentRules | None = None
) -> list[Topic]:
    """Decode a NotebookLM topic-list response.

    Args:
        answer: JSON text containing a list of objects with string ``name`` fields.
        content_rules: Rules that were part of the question, if any.

    Returns:
        Ordered topics with validated, trimmed names.

    Raises:
        InvalidSummaryResponse: If the JSON, list structure, or topic names are invalid.
        SummaryRefused: If the content rules exclude the whole video.
    """
    try:
        payload = json.loads(answer)
    except (TypeError, json.JSONDecodeError) as exc:
        raise InvalidSummaryResponse(
            "NotebookLM did not return JSON topic data"
        ) from exc

    if not isinstance(payload, list):
        raise InvalidSummaryResponse("NotebookLM topic data must be a list")

    topics: list[Topic] = []
    for item in payload:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise InvalidSummaryResponse("NotebookLM topic data is missing a name")
        topics.append(Topic(name=item["name"]))
    if content_rules is not None and any(
        topic.name.strip().upper() == NOTHING_ALLOWED for topic in topics
    ):
        raise SummaryRefused(content_rules.refusal)
    return _validated_topics(topics)


def _clean_topic_detail(answer: str) -> str:
    """Strip numeric citation runs from generated detail text.

    Preserve Markdown links and adjust whitespace around each removed citation run.

    Args:
        answer: Detail text from NotebookLM.

    Returns:
        Detail text with citation runs removed.

    Raises:
        InvalidSummaryResponse: If removing citations leaves only whitespace.
    """

    def remove_citations(match: re.Match[str]) -> str:
        """Choose replacement spacing for one matched citation run.

        Args:
            match: Citation run with adjacent horizontal whitespace captured.

        Returns:
            Replacement whitespace or an empty string, depending on punctuation and line
                boundaries.
        """
        before, after = match.groups()
        start, end = match.span()
        if end == len(answer):
            return ""
        following = answer[end]
        if following in "\r\n":
            # Keep explicit Markdown hard breaks.
            return after if after.endswith("  ") else ""
        if start == 0 or answer[start - 1] in "\r\n":
            return before
        if following in ".,!?;:…)]}。，！？、；：）】" or answer[start - 1] in "([{":
            return ""
        return " " if before or after else ""

    detail, removed = _CITATION_RUN.subn(remove_citations, answer)
    if removed and not detail.strip():
        raise InvalidSummaryResponse(
            "NotebookLM returned only citations for topic detail"
        )
    return detail


def _audio_upload(
    ref: VideoRef, *, use_youtube_audio: bool
) -> tuple[AbstractAsyncContextManager[Path], str] | None:
    """Choose the audio download and source title for media NotebookLM cannot open.

    Args:
        ref: Media reference to add to a notebook.
        use_youtube_audio: Whether to upload YouTube audio instead of its link.

    Returns:
        Unstarted download and title, or ``None`` when the link can be added directly.
    """
    if ref.source == "twitch":
        return download_twitch_audio(ref), f"Twitch VOD {ref.video_id}"
    if ref.source == "x_space":
        return download_x_space_audio(ref), f"X Space {ref.video_id}"
    if ref.source == "yt_dlp":
        return download_generic_audio(ref), "Media"
    if use_youtube_audio:
        return download_generic_audio(ref), f"YouTube video {ref.video_id}"
    return None


async def _create_notebook_with_source(
    client: NotebookLMClient,
    ref: VideoRef,
    *,
    use_youtube_audio: bool = False,
    before_notebook: Callable[[], Awaitable[None]] | None = None,
) -> "Notebook":
    """Open a temporary notebook and attach the requested source.

    Twitch, X Spaces, and generic media use a temporary audio upload. On source
    attachment failure, attempt to delete the notebook before propagating the error.

    Args:
        client: Authenticated NotebookLM client.
        ref: Media reference used for the URL and source selection.
        use_youtube_audio: Whether to upload downloaded YouTube audio while retaining
            the original reference.
        before_notebook: Optional step after the account check, which can raise to stop
            before anything is created.

    Returns:
        Notebook with its source attached. The caller owns its deletion.

    Raises:
        UnsupportedVideoSource: If the reference cannot be turned into a source URL.
        notebooklm.NotebookLMError: If notebook creation or source attachment fails.
        MediaError: If audio for an upload cannot be prepared.
        OSError: If a file operation fails.
    """
    video_link = build_video_url(ref)
    async with quota_guard(client):
        if before_notebook is not None:
            await before_notebook()
        notebook = await client.notebooks.create(video_link)
        try:
            upload = _audio_upload(ref, use_youtube_audio=use_youtube_audio)
            if upload is None:
                await client.sources.add_url(notebook.id, video_link)
            else:
                download, title = upload
                async with download as audio:
                    await client.sources.add_file(
                        notebook.id,
                        audio,
                        mime_type="audio/mp4",
                        wait=True,
                        wait_timeout=_SOURCE_UPLOAD_TIMEOUT_SECONDS,
                        title=title,
                    )
        except Exception:
            await _safe_delete_notebook(client, notebook.id)
            raise
        return notebook


def _topic_prompt(
    topics: list[Topic],
    topic_index: int,
    *,
    output_language: str = DEFAULT_CONFIG.output_language,
    content_rules: ContentRules | None = None,
) -> str:
    """Build a detailed-summary question for one topic.

    Args:
        topics: Chronological topic list providing the target and its immediate
            neighbors.
        topic_index: Valid zero-based index of the target topic.
        output_language: Language requested for the generated prose. Defaults to
            English.
        content_rules: What the detail must leave out, if anything.

    Returns:
        NotebookLM prompt scoped to the selected topic and its boundaries.

    Raises:
        IndexError: If topic indexing runs outside the list.
    """
    boundaries = _topic_boundaries(topics, topic_index)
    rules = f"{content_rules.instructions} " if content_rules else ""
    return (
        f"Summarize topic {topic_index + 1} of {len(topics)} in chronological order. "
        f"Write a detailed, coherent explanation in {output_language.strip()} of only the topic "
        f"'{topics[topic_index].name}'. "
        f"Start after the previous topic "
        f"'{boundaries['prev']}' ends and stop before "
        f"the next topic '{boundaries['next']}' begins. "
        f"Match the length and paragraph count to the amount of substantive source "
        f"material, with no minimum word count or fixed paragraph count. For brief "
        f"topics, a short paragraph may be enough; give longer or more complex "
        f"discussions additional words and paragraphs as needed. Write no more than "
        f"450 words for this topic. Avoid padding and repetition. Explain the flow "
        f"of the discussion and preserve the important claims, reasoning, examples, "
        f"events, distinctions, and conclusions that the speaker makes when they are "
        f"present in the video. Integrate related subtopics into a readable narrative; "
        f"do not merely list them. "
        f"Do not use bullets, numbered lists, headings, labels such as 'Subtopic:', "
        f"a title, or meta-commentary. Do not discuss adjacent topics. Use only "
        f"information supported by the video and do not invent missing details. "
        f"{rules}"
        "Return only the prose summary. End immediately after the final sentence "
        "of the summary. Do not append follow-up questions, suggested questions, "
        "or invitations to continue the discussion."
    )


def _topic_list_prompt(
    *,
    output_language: str = DEFAULT_CONFIG.output_language,
    content_rules: ContentRules | None = None,
) -> str:
    """Build a prompt for chronological topic extraction within any content rules."""
    output_language = output_language.strip()
    rules = (
        f"{content_rules.instructions} If these rules exclude the whole video, return "
        f'only [{{"name": "{NOTHING_ALLOWED}"}}] without translating it. '
        if content_rules
        else ""
    )
    return (
        "List the topics of this video in chronological order. Each topic is a "
        "continuous discussion with one shared focus. Keep directly related "
        "explanations, examples, causes, consequences, anecdotes, and audience "
        "questions within that topic. Split only when the focus shifts to an "
        "independent subject. When the boundary is unclear, keep adjacent material "
        "together. If a subject returns after an intervening topic, list it again "
        "at that point (A → B → A). Cover all substantive discussions, including "
        "brief standalone announcements. Exclude filler and incidental mentions. "
        "Do not target a fixed topic count. "
        "Use only information supported by the video and do not invent topics. "
        f"Write every topic name in {output_language}, regardless of the language spoken in "
        "the video or used in its transcript. Translate descriptive topic names "
        f"from other languages into {output_language}. Keep each name within 100 characters. "
        f"{rules}"
        'Return a JSON list using this structure: [{"name": "topic name"}]. '
        "Return JSON only, do not include any other text in your response."
    )


async def _find_saved_video(ref: VideoRef, language: str) -> VideoSummary | None:
    """Find the cache record of a video for an output language.

    Raises:
        pymongo.errors.PyMongoError: If the cache cannot be read.
    """
    return await VideoSummary.find_one(
        VideoSummary.source == ref.source,
        VideoSummary.video_id == ref.video_id,
        VideoSummary.output_language == language.strip().casefold(),
    )


async def has_saved_result(
    ref: VideoRef,
    operation: ManualSummaryOperation,
    topic_index: int | None,
    *,
    config: RuntimeConfig | None = None,
) -> bool:
    """Tell whether a manual request can be answered without NotebookLM.

    Args:
        ref: Source and video identity of the request.
        operation: Requested output.
        topic_index: Zero-based topic index for a single-topic request.
        config: Output language. Defaults to runtime settings.

    Returns:
        Whether the cache has everything the request needs. This includes a topic number
            that does not exist, because the saved topics are enough to reject it.

    Raises:
        pymongo.errors.PyMongoError: If the cache cannot be read.
    """
    video = await _find_saved_video(ref, runtime_config(config).output_language)
    if video is None or not video.topics:
        return False
    if operation is ManualSummaryOperation.TOPICS:
        return True
    if operation is ManualSummaryOperation.DETAIL_ALL:
        return all(topic.detail for topic in video.topics)
    index = topic_index or 0
    return index >= len(video.topics) or bool(video.topics[index].detail)


async def _get_or_create_topic_list(
    client: NotebookLMClient,
    ref: VideoRef,
    *,
    use_youtube_audio: bool = False,
    config: RuntimeConfig | None = None,
    before_notebook: Callable[[], Awaitable[None]] | None = None,
    content_rules: ContentRules | None = None,
) -> tuple[VideoSummary, "Notebook | None"]:
    """Load cached topics or generate and save a validated list.

    Look up topics by source, video ID, and trimmed, case-folded language. On a cache
    miss, extract topics in one request and validate them before saving.

    Args:
        client: Authenticated NotebookLM client.
        ref: Media reference identifying the source and cache key.
        use_youtube_audio: Whether to upload audio if a YouTube notebook is needed.
        config: Language and source preparation options. Defaults to runtime settings.
        before_notebook: Optional step before a notebook is created.
        content_rules: What new topics and details must leave out, if anything.

    Returns:
        Pair containing the cache record and the temporary notebook, or ``None`` for the
            notebook on a cache hit. The caller owns deletion of a returned notebook.

    Raises:
        InvalidSummaryResponse: If cached or generated topic data is invalid.
        PermanentSummaryError: If the extraction question is rejected as
            invalid.
        SummaryRefused: If the content rules exclude the whole video.
        UnsupportedVideoSource: If the reference cannot be turned into a source URL.
        notebooklm.NotebookLMError: If a NotebookLM request fails.
        MediaError: If audio for an upload cannot be prepared.
        pymongo.errors.PyMongoError: If a cache read or write fails.
        OSError: If a file operation fails.
    """
    video_link = build_video_url(ref)
    output_language = runtime_config(config).output_language.strip()
    language_key = output_language.casefold()

    logger.info(f"Checking if video {video_link} is already in database...")
    video = await _find_saved_video(ref, output_language)
    if video and video.topics:
        video.topics = _validated_topics(video.topics)
        return video, None

    logger.info(
        f"Video {video_link} not found in database, creating notebook and adding source..."
    )

    notebook = await _create_notebook_with_source(
        client,
        ref,
        use_youtube_audio=use_youtube_audio,
        before_notebook=before_notebook,
    )
    try:
        logger.info(f"Asking notebook {notebook.id} for topics...")
        response = await _ask_notebook(
            client,
            notebook.id,
            _topic_list_prompt(
                output_language=output_language, content_rules=content_rules
            ),
            phase="topic_extraction",
            ref=ref,
            topic_count=0,
        )
        topics_objects = _parse_topics(response.answer, content_rules)

        logger.info("Saving validated topics to database...")
        if video:
            video.topics = topics_objects
        else:
            video = VideoSummary(
                source=ref.source,
                video_id=ref.video_id,
                output_language=language_key,
                topics=topics_objects,
            )

        await video.save()
        logger.info(f"Topics saved to database for video {video_link}.")
        return video, notebook
    except Exception:
        await _safe_delete_notebook(client, notebook.id)
        raise


async def get_topic_list(
    client: NotebookLMClient,
    ref: VideoRef,
    *,
    use_youtube_audio: bool = False,
    config: RuntimeConfig | None = None,
    before_notebook: Callable[[], Awaitable[None]] | None = None,
    content_rules: ContentRules | None = None,
):
    """Return the ordered topics for one video and configured language.

    On a cache miss, save the reviewed list and attempt to delete the temporary
    notebook.

    Args:
        client: Authenticated NotebookLM client.
        ref: Source and video identity to summarize.
        use_youtube_audio: Whether to upload audio if a YouTube notebook is needed.
        config: Language and source preparation options. Defaults to runtime settings.
        before_notebook: Optional step before a notebook is created.
        content_rules: What new topics and details must leave out, if anything.

    Returns:
        List of ``Topic`` objects in source order, including any cached details.

    Raises:
        InvalidSummaryResponse: If cached or generated topics are invalid.
        PermanentSummaryError: If a generation question is invalid or exceeds the byte
            budget.
        SummaryRefused: If the content rules exclude the whole video.
        UnsupportedVideoSource: If the reference cannot be turned into a source URL.
        notebooklm.NotebookLMError: If a NotebookLM request fails.
        MediaError: If audio for an upload cannot be prepared.
        pymongo.errors.PyMongoError: If a cache read or write fails.
        OSError: If a file operation fails.
    """
    logger.info(f"Getting topics from {ref}")
    video, notebook = await _get_or_create_topic_list(
        client,
        ref,
        use_youtube_audio=use_youtube_audio,
        config=config,
        before_notebook=before_notebook,
        content_rules=content_rules,
    )
    if notebook is None:
        return video.topics
    try:
        return video.topics
    finally:
        await _safe_delete_notebook(client, notebook.id)
        logger.info("Deleted temporary notebook used for topic list.")


async def get_topic_details(
    client: NotebookLMClient,
    ref: VideoRef,
    topic_index: int,
    *,
    use_youtube_audio: bool = False,
    config: RuntimeConfig | None = None,
    before_notebook: Callable[[], Awaitable[None]] | None = None,
    content_rules: ContentRules | None = None,
) -> Topic:
    """Read or generate the explanation for a single topic.

    Save newly generated detail in the language-specific cache and attempt to delete any
    temporary notebook when done.

    Args:
        client: Authenticated NotebookLM client.
        ref: Source and video identity to summarize.
        topic_index: Zero-based index within the ordered topic list.
        use_youtube_audio: Whether to upload audio if a YouTube notebook is needed.
        config: Language and source preparation options. Defaults to runtime settings.
        before_notebook: Optional step before a notebook is created.
        content_rules: What new topics and details must leave out, if anything.

    Returns:
        Copy of the selected topic with its detail.

    Raises:
        IndexError: If the topic index falls outside the topic list.
        InvalidSummaryResponse: If topics are invalid or the generated detail contains
            only citations.
        PermanentSummaryError: If a generation question is rejected or exceeds the byte
            budget.
        SummaryRefused: If the content rules exclude the whole video.
        UnsupportedVideoSource: If the reference cannot be turned into a source URL.
        notebooklm.NotebookLMError: If a NotebookLM request fails.
        MediaError: If audio for an upload cannot be prepared.
        pymongo.errors.PyMongoError: If a cache read or write fails.
        OSError: If a file operation fails.
    """
    video, notebook = await _get_or_create_topic_list(
        client,
        ref,
        use_youtube_audio=use_youtube_audio,
        config=config,
        before_notebook=before_notebook,
        content_rules=content_rules,
    )
    topics = _validated_topics(video.topics or [])

    try:
        if topic_index < 0 or topic_index >= len(topics):
            raise IndexError(f"Invalid topic index: {topic_index}")

        if topics[topic_index].detail:
            logger.info("Topic details already exist in database, returning...")
            return topics[topic_index].model_copy()

        if notebook is None:
            notebook = await _create_notebook_with_source(
                client,
                ref,
                use_youtube_audio=use_youtube_audio,
                before_notebook=before_notebook,
            )
        prompt = _topic_prompt(
            topics,
            topic_index,
            output_language=runtime_config(config).output_language,
            content_rules=content_rules,
        )
        logger.info("Asking notebook for topic details...")
        response = await _ask_notebook(
            client,
            notebook.id,
            prompt,
            phase="topic_detail",
            ref=ref,
            topic_count=len(topics),
        )

        logger.info("Parsing response and saving details to database...")
        detail = _clean_topic_detail(response.answer)
        await video.set({f"topics.{topic_index}.detail": detail})
        logger.info("Topic detail saved to database.")
        return Topic(name=topics[topic_index].name, detail=detail)
    finally:
        if notebook is not None:
            await _safe_delete_notebook(client, notebook.id)
            logger.info("Deleted temporary notebook used for topic details.")


async def get_topic_details_all(
    client: NotebookLMClient,
    ref: VideoRef,
    *,
    use_youtube_audio: bool = False,
    config: RuntimeConfig | None = None,
    before_notebook: Callable[[], Awaitable[None]] | None = None,
    content_rules: ContentRules | None = None,
) -> list[Topic]:
    """Return details for all topics, filling in missing explanations.

    Reuse saved details and write newly generated details in one update, even if
    generation fails partway through. Attempt to delete any temporary notebook when done.

    Args:
        client: Authenticated NotebookLM client.
        ref: Source and video identity to summarize.
        use_youtube_audio: Whether to upload audio if a YouTube notebook is needed.
        config: Language and source preparation options. Defaults to runtime settings.
        before_notebook: Optional step before a notebook is created.
        content_rules: What new topics and details must leave out, if anything.

    Returns:
        Ordered copies of the topics with their details.

    Raises:
        InvalidSummaryResponse: If topics are invalid or a generated detail contains
            only citations.
        PermanentSummaryError: If a generation question is rejected or exceeds the byte
            budget.
        SummaryRefused: If the content rules exclude the whole video.
        UnsupportedVideoSource: If the reference cannot be turned into a source URL.
        notebooklm.NotebookLMError: If a NotebookLM request fails.
        MediaError: If audio for an upload cannot be prepared.
        pymongo.errors.PyMongoError: If a cache read or write fails.
        OSError: If a file operation fails.
    """
    video, notebook = await _get_or_create_topic_list(
        client,
        ref,
        use_youtube_audio=use_youtube_audio,
        config=config,
        before_notebook=before_notebook,
        content_rules=content_rules,
    )
    topics = _validated_topics(video.topics or [])

    if notebook is None and any(not topic.detail for topic in topics):
        notebook = await _create_notebook_with_source(
            client,
            ref,
            use_youtube_audio=use_youtube_audio,
            before_notebook=before_notebook,
        )

    results = []
    detail_updates: dict[str, str] = {}
    generation_complete = False
    try:
        for i, topic in enumerate(topics):
            detail = topic.detail
            if not detail:
                prompt = _topic_prompt(
                    topics,
                    i,
                    output_language=runtime_config(config).output_language,
                    content_rules=content_rules,
                )
                logger.info(f"Asking notebook for details on topic: '{topic.name}'...")

                response = await _ask_notebook(
                    client,
                    notebook.id,
                    prompt,
                    phase="topic_detail",
                    ref=ref,
                    topic_count=len(topics),
                )
                detail = _clean_topic_detail(response.answer)
                detail_updates[f"topics.{i}.detail"] = detail

            results.append(Topic(name=topic.name, detail=detail))

        generation_complete = True
        return results
    finally:
        try:
            if detail_updates:
                await video.set(detail_updates)
        except Exception:
            if generation_complete:
                raise
            logger.exception(
                "Failed to save partial topic details for %s.", ref.video_id
            )
        finally:
            if notebook is not None:
                await _safe_delete_notebook(client, notebook.id)
                logger.info("Deleted temporary notebook used for topic details.")


async def _safe_delete_notebook(client: NotebookLMClient, notebook_id: str) -> None:
    """Attempt to delete a temporary notebook and log API failures.

    Args:
        client: Authenticated NotebookLM client.
        notebook_id: Temporary notebook to remove.
    """
    try:
        await client.notebooks.delete(notebook_id)
    except Exception:
        logger.exception(
            "Failed to delete temporary NotebookLM resource %s",
            notebook_id,
            extra={"context": {"notebook_id": notebook_id}},
        )
