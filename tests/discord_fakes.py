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


class FakeResponse:
    def __init__(self):
        self.deferred = []
        self.sent = None
        self.sent_kwargs = None

    async def defer(self, **kwargs):
        self.deferred.append(kwargs)

    async def send_message(self, content, **kwargs):
        self.sent = content
        self.sent_kwargs = kwargs


class FakeFollowup:
    def __init__(self):
        self.messages = []

    async def send(self, content, **kwargs):
        self.messages.append((content, kwargs))


class FakeInteraction:
    def __init__(self):
        self.response = FakeResponse()
        self.followup = FakeFollowup()
        self.edited_views = []
        self.guild_id = 789
        self.channel_id = 123
        self.channel = Mock(spec=discord.TextChannel)
        self.app_permissions = discord.Permissions.all()
        self.user = SimpleNamespace(id=456)

    async def edit_original_response(self, **kwargs):
        self.edited_views.append(kwargs)


class FakeChannelTarget:
    def __init__(self):
        self.messages = []

    async def send(self, content, *, embed=None, **_kwargs):
        self.messages.append(embed.description if embed else content)
