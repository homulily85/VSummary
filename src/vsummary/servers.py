"""Decide which Discord servers a bot serves and how each one is configured."""

from typing import Protocol

from vsummary.model.channel import SummaryJob
from vsummary.settings import RuntimeConfig, SettingsError
from vsummary.util.summarizer import ContentRules


class ServerPolicy(Protocol):
    """Answer the questions whose answers depend on the server.

    Attributes:
        guild_id: The only server the bot serves, or ``None`` if it can serve many.
            Commands are then registered globally, for server installs only.
        content_rules: What new summaries must leave out, or ``None`` for no rules.
    """

    guild_id: int | None
    content_rules: ContentRules | None

    def serves(self, guild_id: int | None) -> bool:
        """Tell whether the bot works in a server. Direct messages have no ID."""

    async def auto_summary_channel_id(self, guild_id: int) -> int | None:
        """Return the channel for a server's automatic summaries, if it has one."""

    async def before_generation(self, job: SummaryJob) -> None:
        """Approve NotebookLM work for a job whose result is not cached.

        Raise ``GenerationDeferred`` to run the job later, or ``SummaryRefused`` to end
        it. Retries and partly cached videos can call this again, so count work by job
        ID.
        """


class SingleServerPolicy:
    """Serve only the server set by ``discord.guild_id``."""

    content_rules = None

    def __init__(self, config: RuntimeConfig):
        """Read the server and its channel from the configuration.

        Args:
            config: Operational settings with the server and automatic summary channel.

        Raises:
            SettingsError: If no server is configured.
        """
        if config.discord_guild_id is None:
            raise SettingsError("discord.guild_id is required in config.toml")
        self.guild_id = config.discord_guild_id
        self._channel_id = config.auto_summary_channel_id

    def serves(self, guild_id: int | None) -> bool:
        """Tell whether this is the configured server."""
        return guild_id == self.guild_id

    async def auto_summary_channel_id(self, guild_id: int) -> int | None:
        """Return the configured channel for the configured server only."""
        return self._channel_id if self.serves(guild_id) else None

    async def before_generation(self, job: SummaryJob) -> None:
        """Allow every job."""
