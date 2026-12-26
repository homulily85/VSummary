from types import SimpleNamespace
from unittest.mock import Mock

import discord
import pytest

from vsummary.util.permissions import bot_permissions, missing_permissions

ALL = {
    "view_channel": True,
    "send_messages": True,
    "create_public_threads": True,
    "send_messages_in_threads": True,
}
THREADS = ["Create Public Threads", "Send Messages in Threads"]


@pytest.mark.parametrize(
    ("kind", "denied", "opens_thread", "expected"),
    [
        (discord.TextChannel, [], True, []),
        (discord.TextChannel, list(ALL), True, ["View Channel"]),
        (discord.TextChannel, ["send_messages"], False, ["Send Messages"]),
        (
            discord.TextChannel,
            ["send_messages", "create_public_threads"],
            True,
            ["Send Messages", "Create Public Threads"],
        ),
        (discord.TextChannel, list(ALL)[2:], True, THREADS),
        (discord.TextChannel, list(ALL)[2:], False, []),
        (discord.VoiceChannel, list(ALL)[2:], True, []),
        (discord.Thread, ["send_messages", "create_public_threads"], True, []),
        (discord.Thread, ["send_messages_in_threads"], False, THREADS[1:]),
    ],
)
def test_missing_permissions_depend_on_destination(
    kind, denied, opens_thread, expected
):
    permissions = discord.Permissions(**{**ALL, **dict.fromkeys(denied, False)})

    assert (
        missing_permissions(Mock(spec=kind), permissions, opens_thread=opens_thread)
        == expected
    )


def test_unknown_permissions_are_left_to_discord():
    channel = SimpleNamespace(guild=SimpleNamespace(me=None))
    assert bot_permissions(channel) is None
    assert bot_permissions(SimpleNamespace()) is None

    channel.guild.me = object()
    channel.permissions_for = Mock(side_effect=discord.ClientException("no parent"))
    assert bot_permissions(channel) is None
    assert missing_permissions(channel, None, opens_thread=True) == []
