"""Discord permissions needed to post results."""

import discord

_PERMISSION_LABELS = {
    "view_channel": "View Channel",
    "send_messages": "Send Messages",
    "create_public_threads": "Create Public Threads",
    "send_messages_in_threads": "Send Messages in Threads",
}


class MissingPermissionsError(RuntimeError):
    """Signal that the bot may not post a result in its destination."""


def in_configured_server(channel, guild_id: int | None) -> bool:
    """Check that a channel does not belong to a different server.

    Args:
        channel: Discord destination.
        guild_id: Configured server ID, or ``None`` to accept any server.

    Returns:
        ``False`` only when the channel's server is known to be another one.
    """
    guild = getattr(channel, "guild", None)
    return guild_id is None or guild is None or guild.id == guild_id


def bot_permissions(channel) -> discord.Permissions | None:
    """Read the bot's cached permissions in a channel or thread.

    Args:
        channel: Discord destination.

    Returns:
        Effective permissions, or ``None`` if they cannot be determined.
    """
    member = getattr(getattr(channel, "guild", None), "me", None)
    if member is None:
        return None
    try:
        return channel.permissions_for(member)
    except discord.ClientException:
        # A thread may be resolved even when its parent channel is missing from cache.
        return None


def missing_permissions(
    channel, permissions: discord.Permissions | None, *, opens_thread: bool
) -> list[str]:
    """List the required permissions that the bot lacks in a destination.

    Args:
        channel: Discord destination, used to decide which permissions apply.
        permissions: The bot's permissions there, or ``None`` when unknown.
        opens_thread: Whether the result may need a new thread. Ignored for threads
            and for channels that do not support them.

    Returns:
        Display names of the missing permissions. Empty when permissions are unknown,
            so Discord decides.
    """
    if permissions is None:
        return []
    if not permissions.view_channel:
        # Discord denies everything else in a hidden channel.
        return [_PERMISSION_LABELS["view_channel"]]
    if isinstance(channel, discord.Thread):
        required = ["send_messages_in_threads"]
    else:
        required = ["send_messages"]
        if opens_thread and isinstance(channel, discord.TextChannel):
            required += ["create_public_threads", "send_messages_in_threads"]
    return [
        _PERMISSION_LABELS[name] for name in required if not getattr(permissions, name)
    ]
