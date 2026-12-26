"""Discord and saved-job doubles shared by the delivery tests."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord

from vsummary.model.channel import DetailHeading, SummaryJob


def reload_job(job):
    """Copy a job the way a later claim would read it from MongoDB."""
    values = job.model_dump()
    values["detail_headings"] = [
        DetailHeading(**heading) for heading in values["detail_headings"]
    ]
    values["claimed_by"] = "worker"
    return SummaryJob.model_construct(**values)


def make_text_channel(*, threads=True, embeds=True):
    """Build a text channel whose starter message can open a recorded thread."""
    thread = SimpleNamespace(send=AsyncMock())
    message = SimpleNamespace(id=999, create_thread=AsyncMock(return_value=thread))
    channel = Mock(spec=discord.TextChannel)
    channel.guild = SimpleNamespace(id=789, me=object())
    channel.permissions_for = lambda _: discord.Permissions(
        view_channel=True,
        send_messages=True,
        embed_links=embeds,
        create_public_threads=threads,
        send_messages_in_threads=threads,
    )
    channel.send = AsyncMock(return_value=message)
    channel.get_partial_message = Mock(return_value=message)
    return channel, message, thread
