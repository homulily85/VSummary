"""Discord cards and threads shared by automatic and manual summary delivery."""

from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING

import discord

from vsummary.model.channel import DetailHeading, SummaryJob
from vsummary.model.video import Topic
from vsummary.services.summary_jobs import LeaseLostError
from vsummary.util.discord import DISCORD_MESSAGE_LIMIT, send_limited, split_message
from vsummary.util.video import VIDEO_SOURCE_LABELS, VideoRef, build_video_url

if TYPE_CHECKING:
    from vsummary.bot import Bot

_EMBED_DESCRIPTION_LIMIT = 4096
_EMBED_URL_LIMIT = 2048
_THREAD_NAME_LIMIT = 100
# Longer links are dropped from text messages so splitting cannot break them.
_TEXT_URL_LIMIT = 500


def utf16_length(text: str) -> int:
    """Measure text conservatively for Discord's character budget."""
    return len(text.encode("utf-16-le")) // 2


def _split_text(text: str, limit: int) -> list[str]:
    """Split text at natural boundaries within a UTF-16 character budget."""
    chunks: list[str] = []
    for chunk in split_message(text, limit):
        if utf16_length(chunk) <= limit:
            chunks.append(chunk)
        else:
            # A code point uses at most two UTF-16 units.
            chunks.extend(split_message(chunk, limit // 2))
    return chunks


def escape_display_text(text: str) -> str:
    """Keep generated text from becoming Discord formatting or mentions."""
    return discord.utils.escape_mentions(
        discord.utils.escape_markdown(text, ignore_links=False)
    )


def short_label(value: str | None, limit: int) -> str:
    """Normalize metadata to a single line and abbreviate long labels."""
    label = " ".join((value or "").split())
    return label if len(label) <= limit else label[: limit - 1].rstrip() + "…"


def topic_count_label(count: int) -> str:
    """Describe a number of topics."""
    return f"{count} {'topic' if count == 1 else 'topics'}"


def format_detail_chunks(
    topics: Iterable[Topic], first_number: int = 1
) -> tuple[list[str], list[DetailHeading]]:
    """Split topic details into card bodies and the matching card headings.

    Args:
        topics: Topics with their explanations, in video order.
        first_number: One-based position of the first topic.

    Returns:
        Card bodies and an equally long list of headings.
    """
    chunks: list[str] = []
    headings: list[DetailHeading] = []
    for number, topic in enumerate(topics, start=first_number):
        parts = _split_text(topic.detail or "", _EMBED_DESCRIPTION_LIMIT) or [""]
        chunks.extend(parts)
        headings.extend(
            DetailHeading(
                topic_number=number,
                topic_name=topic.name,
                part=part,
                part_count=len(parts),
            )
            for part in range(1, len(parts) + 1)
        )
    return chunks, headings


def video_title(job: SummaryJob) -> str:
    """Return a short video title, or the source label when it is unknown."""
    return short_label(job.title, 100) or VIDEO_SOURCE_LABELS[job.source]


def video_url(job: SummaryJob) -> str:
    """Build the public URL of a job's video."""
    return build_video_url(
        VideoRef(source=job.source, video_id=job.video_id, url=job.source_url)
    )


def video_embed(
    job: SummaryJob, title: str, description: str | None, footer: str
) -> discord.Embed:
    """Build a result card that links to the video and names its channel."""
    url = video_url(job)
    embed = discord.Embed(
        title=title,
        url=url if len(url) <= _EMBED_URL_LIMIT else None,
        description=description,
        colour=discord.Colour.blurple(),
    )
    if channel_name := short_label(job.channel_name, 80):
        embed.set_author(name=channel_name)
    embed.set_footer(text=footer)
    return embed


def _channel_allows(channel, *permissions: str) -> bool:
    """Check cached permissions when available, otherwise let Discord decide."""
    member = getattr(getattr(channel, "guild", None), "me", None)
    if member is None:
        return True
    try:
        granted = channel.permissions_for(member)
    except discord.ClientException:
        # A thread may be resolved even when its parent channel is missing from cache.
        return True
    return all(getattr(granted, permission) for permission in permissions)


def _text_header(job: SummaryJob, title: str) -> str:
    """Format a bold title and the video link for plain-text messages."""
    url = video_url(job)
    link = f"\n<{url}>" if len(url) <= _TEXT_URL_LIMIT else ""
    return f"**{title}**{link}"


async def send_card(bot: "Bot", channel, embed: discord.Embed, text: str):
    """Post an embed, or equivalent text where embeds are not permitted.

    Args:
        bot: Bot exposing the shared message limiter.
        channel: Discord destination.
        embed: Card to post.
        text: Fallback content, split when it exceeds one message.

    Returns:
        First message posted.

    Raises:
        discord.HTTPException: If Discord cannot send the message.
    """
    mentions = discord.AllowedMentions.none()
    if _channel_allows(channel, "embed_links"):
        try:
            return await send_limited(
                bot, channel.send, None, embed=embed, allowed_mentions=mentions
            )
        except discord.Forbidden as exc:
            if exc.code != 50013:  # Missing Permissions
                raise
    messages = [
        await send_limited(bot, channel.send, chunk, allowed_mentions=mentions)
        for chunk in _split_text(text, DISCORD_MESSAGE_LIMIT)
    ]
    return messages[0]


async def send_detail_card(bot: "Bot", channel, job: SummaryJob, body: str) -> None:
    """Post the next saved part of a job's topic details.

    Args:
        bot: Bot exposing the shared message limiter.
        channel: Discord channel or thread.
        job: Job whose chunk position selects the heading.
        body: Saved detail text.

    Raises:
        discord.HTTPException: If Discord cannot send the message.
    """
    heading = job.detail_headings[job.delivery_chunk_index]
    name = escape_display_text(short_label(heading.topic_name, 100))
    title = f"{heading.topic_number}. {name}"
    video = video_title(job)
    position = f"Topic {heading.topic_number}"
    if heading.part_count > 1:
        position += f" · Part {heading.part}/{heading.part_count}"

    header = _text_header(job, title)
    footer = f"{escape_display_text(video)} · {position}"
    await send_card(
        bot,
        channel,
        video_embed(job, title, body, f"{video} · {position}"),
        f"{header}\n\n{body}\n\n{footer}",
    )


async def resolve_detail_destination(
    bot: "Bot",
    channel,
    job: SummaryJob,
    save: Callable[[SummaryJob], Awaitable[bool]],
):
    """Choose where to post details, opening or resuming a thread for several cards.

    Save the overview message before creating its thread so a retry can continue
    from it instead of posting another overview.

    Args:
        bot: Bot used to find an existing thread and send the overview.
        channel: Channel that should receive the result.
        job: Claimed job with saved headings.
        save: Ownership-checked persistence callback.

    Returns:
        Thread for the details, or the original channel for a single card or where
            threads are unavailable.

    Raises:
        discord.HTTPException: If the overview or thread cannot be created.
        LeaseLostError: If another worker claimed the job after the overview was sent.
    """
    if len(job.detail_headings) < 2:
        return channel
    if job.thread_starter_id is not None:
        # A thread shares the ID of the message that started it.
        if thread := bot.get_channel(job.thread_starter_id):
            return thread
        try:
            return await bot.fetch_channel(job.thread_starter_id)
        except discord.NotFound:
            message = channel.get_partial_message(job.thread_starter_id)
    elif isinstance(channel, discord.TextChannel) and _channel_allows(
        channel, "create_public_threads", "send_messages_in_threads"
    ):
        message = await _send_overview(bot, channel, job)
        job.thread_starter_id = message.id
        if not await save(job):
            raise LeaseLostError(str(job.id))
    else:
        return channel

    name = video_title(job)
    while utf16_length(name) > _THREAD_NAME_LIMIT:
        name = name[:-1]
    try:
        return await message.create_thread(name=name)
    except discord.Forbidden as exc:
        if exc.code != 50013:  # Missing Permissions
            raise
        return channel


async def _send_overview(bot: "Bot", channel, job: SummaryJob):
    """Post the video card that introduces a details thread."""
    title = video_title(job)
    footer = topic_count_label(sum(h.part == 1 for h in job.detail_headings))
    text = f"{_text_header(job, escape_display_text(title))}\n{footer}"
    return await send_card(bot, channel, video_embed(job, title, None, footer), text)
