"""Composition and lifecycle of the Discord client and its shared services."""

import logging
from collections.abc import Sequence

import discord
from discord import app_commands
from discord.ext import commands
from notebooklm import NotebookLMClient

from vsummary.logging import DiscordLogHandler, log_event
from vsummary.servers import ServerPolicy, SingleServerPolicy
from vsummary.settings import Settings, SettingsError, runtime_config
from vsummary.util.discord import DiscordMessageRateLimiter
from vsummary.util.holodex import HolodexClient
from vsummary.util.permissions import (
    bot_permissions,
    in_configured_server,
    missing_permissions,
)
from vsummary.util.summarizer import NotebookLMSummaryService
from vsummary.util.video_work import VideoWorkCoordinator

logger = logging.getLogger(__name__)

DEFAULT_EXTENSIONS = (
    "vsummary.cogs.misc.version",
    "vsummary.cogs.misc.quota",
    "vsummary.cogs.manualsummary.manualsummary",
    "vsummary.cogs.summarizer.summarizer",
    "vsummary.cogs.summarizer.cache",
    "vsummary.cogs.autosummary.autosummary",
)


class ServerCommandTree(app_commands.CommandTree["Bot"]):
    """Run application commands only in servers that the bot serves."""

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        """Refuse commands from direct messages and other servers.

        With one server, this only catches global commands left by an earlier version
        until Discord removes them.

        Args:
            interaction: Incoming application command.

        Returns:
            Whether the command may run.

        Raises:
            discord.HTTPException: If the refusal cannot be sent.
        """
        if self.client.policy.serves(interaction.guild_id):
            return True
        await interaction.response.send_message(
            "This bot only works in a server it was set up for.", ephemeral=True
        )
        return False


class Bot(commands.Bot):
    """Host the Discord extensions and provide their shared application services.

    The server policy decides where the bot works. It leaves any other server. By
    default, it serves only the server set by ``discord.guild_id``.

    Attributes:
        notebook_client: Authenticated NotebookLM client supplied by the application.
        settings: Injected settings or ``None`` when using runtime defaults.
        policy: Decides which servers the bot serves and how.
        startup_extensions: Modules loaded at startup, which provide the commands and workers.
        holodex: Shared Holodex client managed by the application.
        summary_service: NotebookLM summary generator and cache interface.
        discord_log_handler: Optional sink started when Discord is ready.
        video_work: Process-local coordinator for per-video summary and cache work.
        message_rate_limiter: Shared limiter used by Discord send helpers.
    """

    def __init__(
        self,
        notebook_client: NotebookLMClient,
        settings: Settings | None = None,
        *,
        holodex: HolodexClient,
        discord_log_handler: DiscordLogHandler | None = None,
        policy: ServerPolicy | None = None,
        extensions: Sequence[str] = DEFAULT_EXTENSIONS,
    ):
        """Initialize Discord and compose the services used by the cogs.

        Args:
            notebook_client: Authenticated NotebookLM client managed by the caller.
            settings: Application settings. When omitted, use the runtime defaults.
            holodex: Shared Holodex client managed by the caller.
            discord_log_handler: Optional handler for forwarding log events to Discord.
            policy: Server policy. When omitted, serve only the configured server.
            extensions: Modules to load. When omitted, load every built-in feature.

        Raises:
            SettingsError: If the policy is omitted and no server is configured.
        """
        self.policy = policy or SingleServerPolicy(runtime_config(settings))
        self.startup_extensions = extensions
        intents = discord.Intents.default()
        # Slash commands arrive as interactions, so the bot never reads messages.
        intents.messages = False
        options = {}
        if self.policy.guild_id is None:
            # Global commands must exclude user installs and direct messages.
            options = {
                "allowed_installs": app_commands.AppInstallationType(
                    guild=True, user=False
                ),
                "allowed_contexts": app_commands.AppCommandContext(
                    guild=True, dm_channel=False, private_channel=False
                ),
            }
        super().__init__(
            command_prefix=(), intents=intents, tree_cls=ServerCommandTree, **options
        )
        self.notebook_client = notebook_client
        self.settings = settings
        self.holodex = holodex
        self.summary_service = NotebookLMSummaryService(
            notebook_client, config=runtime_config(settings)
        )
        self.discord_log_handler = discord_log_handler
        self.video_work = VideoWorkCoordinator()
        self.message_rate_limiter = DiscordMessageRateLimiter(
            runtime_config(settings).discord_send_interval_seconds
        )

    async def close(self):
        """Stop Discord logging, close cogs, and disconnect.

        Shutdown awaits each close operation in order, so errors from a close operation
        propagate to the caller.
        """
        if self.discord_log_handler is not None:
            await self.discord_log_handler.stop()
        for cog in tuple(self.cogs.values()):
            close = getattr(cog, "close", None)
            if close is not None:
                await close()
        await super().close()

    async def on_ready(self):
        """Start the Discord log sink, check the channels, and leave other servers."""
        if self.discord_log_handler is not None:
            await self.discord_log_handler.start(self)
        self._report_channel_permissions()
        guild_id = self.policy.guild_id
        if guild_id is not None and all(guild.id != guild_id for guild in self.guilds):
            # Leave nothing in case the configured ID is wrong.
            logger.error(
                "The bot is not a member of the configured server %s.", guild_id
            )
            return
        for guild in tuple(self.guilds):
            await self._leave_other_server(guild)

    async def on_guild_join(self, guild: discord.Guild):
        """Leave a newly joined server unless the bot serves it."""
        await self._leave_other_server(guild)

    async def _leave_other_server(self, guild: discord.Guild):
        """Leave a server that this bot does not serve, logging any failure."""
        if self.policy.serves(guild.id):
            return
        try:
            await guild.leave()
        except discord.HTTPException as exc:
            logger.error("Could not leave server %s: %s", guild.id, exc)
        else:
            logger.warning(
                "Left server %s (%s): this bot does not serve it.", guild.id, guild.name
            )

    def _report_channel_permissions(self):
        """Log whether the bot can post in each configured channel."""
        config = runtime_config(self.settings)
        for label, channel_id, posts_results in (
            ("Auto-summary", config.auto_summary_channel_id, True),
            ("Log", config.discord_log_channel_id, False),
        ):
            if channel_id is None:
                continue
            channel = self.get_channel(channel_id)
            permissions = bot_permissions(channel)
            missing = missing_permissions(
                channel, permissions, opens_thread=posts_results
            )
            level = logging.ERROR
            if channel is None:
                outcome = "was not found"
            elif not in_configured_server(channel, self.policy.guild_id):
                outcome = "is not in the configured server"
            elif missing:
                outcome = f"is missing required permissions: {', '.join(missing)}"
            elif permissions is None:
                level = logging.WARNING
                outcome = "permissions could not be checked"
            elif posts_results and not permissions.embed_links:
                level = logging.WARNING
                outcome = "is missing Embed Links; results will be sent as plain text"
            else:
                level = logging.INFO
                outcome = "has the required permissions"
            log_event(
                logger,
                level,
                "%s channel %s %s.",
                label,
                channel_id,
                outcome,
                discord_channel_id=channel_id,
            )

    async def setup_hook(self):
        """Load the extensions and register their commands.

        For one server, register them only there. An empty global sync removes commands
        registered by earlier versions. Otherwise, register them globally. Either way,
        they are unavailable in direct messages.

        Raises:
            SettingsError: If the configured server cannot be reached.
            discord.ext.commands.ExtensionError: If an extension cannot be loaded.
            discord.HTTPException: If Discord rejects or cannot complete the command
                sync.
        """
        for extension in self.startup_extensions:
            await self.load_extension(extension)

        guild_id = self.policy.guild_id
        if guild_id is None:
            await self.tree.sync()
            return
        guild = discord.Object(guild_id)
        self.tree.copy_global_to(guild=guild)
        try:
            await self.tree.sync(guild=guild)
        except (discord.Forbidden, discord.NotFound) as exc:
            raise SettingsError(
                f"could not register commands in server {guild_id}. Check "
                "discord.guild_id and invite the bot there with the bot and "
                "applications.commands scopes"
            ) from exc
        self.tree.clear_commands(guild=None)
        await self.tree.sync()
