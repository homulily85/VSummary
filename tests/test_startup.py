"""Application startup, server lock, and readiness checks."""

import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from discord_fakes import FakeInteraction, make_text_channel

import vsummary.main as main_module
from vsummary.bot import Bot
from vsummary.settings import RuntimeConfig, Settings, SettingsError


async def sample_command(interaction: discord.Interaction):
    """Stand in for an application command."""


def make_bot(**config):
    return Bot(
        notebook_client=object(),
        settings=RuntimeConfig(**{"discord_guild_id": 789, **config}),
        holodex=SimpleNamespace(aclose=AsyncMock()),
    )


@pytest.mark.asyncio
async def test_bot_setup_loads_all_cogs_and_syncs_commands_to_one_server(monkeypatch):
    bot = make_bot()
    loaded = []
    load_extension = AsyncMock(side_effect=lambda cog: loaded.append(cog))
    synced = []

    async def sync(*, guild=None):
        names = [command.name for command in bot.tree.get_commands(guild=guild)]
        synced.append((guild and guild.id, names))
        for command in bot.tree.get_commands(guild=guild):
            payload = command.to_dict(bot.tree)
            assert payload["contexts"] is payload["integration_types"] is None

    bot.tree.add_command(
        discord.app_commands.Command(
            name="sample", description="Sample", callback=sample_command
        )
    )
    monkeypatch.setattr(bot, "load_extension", load_extension)
    monkeypatch.setattr(bot.tree, "sync", sync)

    await bot.setup_hook()

    assert loaded == [
        "vsummary.cogs.misc.version",
        "vsummary.cogs.misc.quota",
        "vsummary.cogs.manualsummary.manualsummary",
        "vsummary.cogs.summarizer.summarizer",
        "vsummary.cogs.summarizer.cache",
        "vsummary.cogs.autosummary.autosummary",
    ]
    # The empty global sync removes commands registered by earlier versions.
    assert synced == [(789, ["sample"]), (None, [])]
    await bot.close()


@pytest.mark.asyncio
async def test_bot_reuses_holodex_managed_by_startup():
    holodex = SimpleNamespace(aclose=AsyncMock())
    bot = Bot(
        notebook_client=object(),
        settings=RuntimeConfig(discord_guild_id=789),
        holodex=holodex,
    )
    try:
        assert bot.holodex is holodex
        assert bot.summary_service.client is bot.notebook_client
        assert bot.summary_service.config is not None
    finally:
        await bot.close()
    holodex.aclose.assert_not_awaited()


@pytest.mark.asyncio
async def test_startup_requires_all_credentials(monkeypatch, caplog, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main_module, "load_dotenv", lambda: None)
    monkeypatch.setattr(main_module, "configure_logging", lambda _: None)
    monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    monkeypatch.delenv("MONGODB_URI", raising=False)
    monkeypatch.delenv("HOLODEX_API_KEY", raising=False)
    mongo_client = Mock(side_effect=AssertionError("Startup reached MongoDB"))
    monkeypatch.setattr(main_module, "AsyncMongoClient", mongo_client)

    with pytest.raises(SystemExit) as missing_token:
        await main_module.async_main()

    assert missing_token.value.code == 1

    monkeypatch.setenv("DISCORD_TOKEN", "token")

    with pytest.raises(SystemExit) as missing_uri:
        await main_module.async_main()

    assert missing_uri.value.code == 1

    monkeypatch.setenv("MONGODB_URI", "mongodb://localhost")

    with pytest.raises(SystemExit) as missing_holodex_key:
        await main_module.async_main()

    assert missing_holodex_key.value.code == 1
    assert "HOLODEX_API_KEY is required" in caplog.text

    monkeypatch.setenv("HOLODEX_API_KEY", "test-holodex-key")

    with pytest.raises(SystemExit) as missing_guild:
        await main_module.async_main()

    assert missing_guild.value.code == 1
    assert "discord.guild_id is required" in caplog.text
    mongo_client.assert_not_called()


@pytest.mark.asyncio
async def test_startup_rejects_invalid_injected_holodex_key(monkeypatch, caplog):
    monkeypatch.setattr(main_module, "load_dotenv", lambda: None)
    monkeypatch.setattr(main_module, "configure_logging", lambda _: None)
    mongo_client = Mock(side_effect=AssertionError("Startup reached MongoDB"))
    monkeypatch.setattr(main_module, "AsyncMongoClient", mongo_client)

    settings = Settings(
        discord_token="token",
        mongodb_uri="mongodb://localhost",
        holodex_api_key="private-key\ninvalid",
        discord_guild_id=789,
    )

    with pytest.raises(SystemExit) as error:
        await main_module.async_main(settings)

    assert error.value.code == 1
    assert "HOLODEX_API_KEY" in caplog.text
    assert "private-key" not in caplog.text
    mongo_client.assert_not_called()


@pytest.mark.asyncio
async def test_startup_configures_timezone_aware_mongodb_datetimes(monkeypatch):
    class FakeMongoClient:
        def __init__(self, uri, **kwargs):
            self.uri = uri
            self.kwargs = kwargs

        def __getitem__(self, name):
            return name

        async def close(self):
            pass

    mongo_client = None

    def make_client(uri, **kwargs):
        nonlocal mongo_client
        mongo_client = FakeMongoClient(uri, **kwargs)
        return mongo_client

    monkeypatch.setattr(main_module, "AsyncMongoClient", make_client)
    monkeypatch.setattr(
        main_module,
        "init_beanie",
        AsyncMock(side_effect=RuntimeError("stop after client setup")),
    )

    with pytest.raises(RuntimeError, match="stop after client setup"):
        await main_module.async_main(
            Settings(
                discord_token="token",
                mongodb_uri="mongodb://localhost",
                holodex_api_key="test-holodex-key",
                discord_guild_id=789,
            )
        )

    assert mongo_client is not None
    assert mongo_client.uri == "mongodb://localhost"
    assert mongo_client.kwargs == {"tz_aware": True}
    assert (
        main_module.AutoSummaryTopicPolicy
        in (main_module.init_beanie.await_args.kwargs["document_models"])
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bot_error", [None, RuntimeError("Discord failed"), SettingsError("wrong server")]
)
async def test_startup_wires_and_closes_external_clients(monkeypatch, bot_error):
    events = []
    database = object()

    class FakeMongoClient:
        close = AsyncMock()

        def __getitem__(self, name):
            return database

    mongo_client = FakeMongoClient()

    async def initialize(**kwargs):
        assert kwargs["database"] is database
        assert not kwargs.get("allow_index_dropping", False)
        events.append("initialize")

    @asynccontextmanager
    async def notebook_session(*, keepalive=None):
        assert keepalive == 600
        events.append("notebook")
        yield object()

    bot = SimpleNamespace(start=AsyncMock(side_effect=bot_error), close=AsyncMock())
    make_bot = Mock(return_value=bot)
    monkeypatch.setattr(main_module, "load_dotenv", lambda: None)
    monkeypatch.setattr(main_module, "configure_logging", lambda _: None)
    monkeypatch.setattr(
        main_module, "AsyncMongoClient", lambda *args, **kwargs: mongo_client
    )
    monkeypatch.setattr(main_module, "init_beanie", initialize)
    monkeypatch.setattr(
        main_module, "NotebookLMClient", SimpleNamespace(from_storage=notebook_session)
    )
    monkeypatch.setattr(main_module, "Bot", make_bot)
    settings = Settings(
        discord_token="token",
        mongodb_uri="mongodb://localhost",
        holodex_api_key="test-holodex-key",
        discord_guild_id=789,
    )

    if bot_error is None:
        await main_module.async_main(settings)
    else:
        expected = SystemExit if isinstance(bot_error, SettingsError) else RuntimeError
        with pytest.raises(expected):
            await main_module.async_main(settings)

    assert events == ["initialize", "notebook"]
    holodex = make_bot.call_args.kwargs["holodex"]
    assert holodex._client.headers["X-APIKEY"] == settings.holodex_api_key
    assert holodex._client.is_closed
    bot.start.assert_awaited_once_with("token")
    bot.close.assert_awaited_once()
    mongo_client.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("options", "level", "text"),
    [
        ({}, logging.INFO, "has the required permissions"),
        ({"threads": False}, logging.ERROR, "Create Public Threads"),
        ({"embeds": False}, logging.WARNING, "Embed Links"),
        (None, logging.ERROR, "not found"),
    ],
)
async def test_bot_reports_channel_permissions_when_ready(
    monkeypatch, caplog, options, level, text
):
    channel = None if options is None else make_text_channel(**options)[0]
    bot = Bot(
        notebook_client=object(),
        settings=RuntimeConfig(discord_guild_id=789, auto_summary_channel_id=123),
        holodex=SimpleNamespace(aclose=AsyncMock()),
    )
    monkeypatch.setattr(Bot, "guilds", [make_guild(789)])
    monkeypatch.setattr(bot, "get_channel", lambda _: channel)
    try:
        with caplog.at_level(logging.INFO, logger="vsummary.bot"):
            await bot.on_ready()
    finally:
        await bot.close()

    records = [r for r in caplog.records if r.name == "vsummary.bot"]
    assert [record.levelno for record in records] == [level]
    assert text in records[0].getMessage()


@pytest.mark.asyncio
async def test_bot_checks_log_channel_and_skips_unset_channels(monkeypatch, caplog):
    channel, _, _ = make_text_channel(threads=False, embeds=False)
    monkeypatch.setattr(Bot, "get_channel", lambda _self, _id: channel)
    monkeypatch.setattr(Bot, "guilds", [make_guild(789)])
    for channel_id, count in ((None, 0), (456, 1)):
        caplog.clear()
        bot = Bot(
            notebook_client=object(),
            settings=RuntimeConfig(
                discord_guild_id=789, discord_log_channel_id=channel_id
            ),
            holodex=SimpleNamespace(aclose=AsyncMock()),
        )
        with caplog.at_level(logging.INFO, logger="vsummary.bot"):
            await bot.on_ready()
        await bot.close()
        records = [r for r in caplog.records if r.name == "vsummary.bot"]
        assert [record.levelno for record in records] == [logging.INFO] * count


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [discord.Forbidden, discord.NotFound])
async def test_bot_setup_explains_an_unreachable_server(monkeypatch, error_type):
    bot = make_bot()
    error = error_type(SimpleNamespace(status=403, reason="error"), {"code": 50001})
    monkeypatch.setattr(bot, "load_extension", AsyncMock())
    monkeypatch.setattr(bot.tree, "sync", AsyncMock(side_effect=error))

    with pytest.raises(SettingsError, match="discord.guild_id"):
        await bot.setup_hook()

    bot.tree.sync.assert_awaited_once()
    await bot.close()


def test_bot_requires_a_server():
    with pytest.raises(SettingsError, match="discord.guild_id is required"):
        make_bot(discord_guild_id=None)


class ManyServers:
    """Serve servers 1 and 2, as a bot for several servers would."""

    guild_id = None

    def serves(self, guild_id):
        return guild_id in {1, 2}


def make_shared_bot(**options):
    return Bot(
        notebook_client=object(),
        settings=RuntimeConfig(),
        holodex=SimpleNamespace(aclose=AsyncMock()),
        policy=ManyServers(),
        **options,
    )


async def test_bot_for_many_servers_registers_server_only_commands(monkeypatch):
    bot = make_shared_bot(extensions=("custom.extension",))
    bot.tree.add_command(
        discord.app_commands.Command(
            name="sample", description="Sample", callback=sample_command
        )
    )
    monkeypatch.setattr(bot, "load_extension", AsyncMock())
    monkeypatch.setattr(bot.tree, "sync", AsyncMock())

    await bot.setup_hook()

    bot.load_extension.assert_awaited_once_with("custom.extension")
    bot.tree.sync.assert_awaited_once_with()
    [command] = bot.tree.get_commands()
    payload = command.to_dict(bot.tree)
    # Discord numbers both the server context and the server install as 0.
    assert payload["contexts"] == payload["integration_types"] == [0]
    await bot.close()


async def test_bot_for_many_servers_stays_only_where_it_is_allowed(monkeypatch):
    served, other = make_guild(1), make_guild(3)
    monkeypatch.setattr(Bot, "guilds", [served, other])
    bot = make_shared_bot()

    await bot.on_ready()

    served.leave.assert_not_awaited()
    other.leave.assert_awaited_once()
    for guild_id, allowed in ((1, True), (2, True), (3, False), (None, False)):
        interaction = FakeInteraction()
        interaction.guild_id = guild_id
        assert await bot.tree.interaction_check(interaction) is allowed
    await bot.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("guild_id", "configured", "allowed"),
    [(789, 789, True), (111, 789, False), (None, 789, False)],
)
async def test_commands_only_run_in_the_configured_server(
    guild_id, configured, allowed
):
    bot = make_bot(discord_guild_id=configured)
    interaction = FakeInteraction()
    interaction.guild_id = guild_id

    assert await bot.tree.interaction_check(interaction) is allowed

    if allowed:
        assert interaction.response.sent is None
    else:
        assert "server" in interaction.response.sent
        assert interaction.response.sent_kwargs == {"ephemeral": True}
    await bot.close()


def make_guild(guild_id, **kwargs):
    return SimpleNamespace(id=guild_id, name="Server", leave=AsyncMock(**kwargs))


@pytest.mark.asyncio
async def test_bot_leaves_other_servers(monkeypatch, caplog):
    error = discord.HTTPException(SimpleNamespace(status=500, reason="error"), "down")
    home, failing, other = (
        make_guild(789),
        make_guild(1, side_effect=error),
        make_guild(2),
    )
    monkeypatch.setattr(Bot, "guilds", [home, failing, other])
    bot = make_bot()

    await bot.on_ready()

    home.leave.assert_not_awaited()
    failing.leave.assert_awaited_once()
    other.leave.assert_awaited_once()
    assert "Could not leave server 1" in caplog.text

    joined = make_guild(3)
    await bot.on_guild_join(joined)
    await bot.on_guild_join(home)
    joined.leave.assert_awaited_once()
    home.leave.assert_not_awaited()
    await bot.close()


@pytest.mark.asyncio
async def test_bot_leaves_nothing_when_its_own_server_is_absent(monkeypatch, caplog):
    other = make_guild(2)
    monkeypatch.setattr(Bot, "guilds", [other])
    bot = make_bot()

    await bot.on_ready()

    other.leave.assert_not_awaited()
    assert "not a member of the configured server 789" in caplog.text
    await bot.close()


@pytest.mark.asyncio
async def test_bot_reports_a_channel_in_another_server(monkeypatch, caplog):
    channel, _, _ = make_text_channel()
    channel.guild.id = 111
    bot = make_bot(auto_summary_channel_id=123)
    monkeypatch.setattr(bot, "get_channel", lambda _: channel)

    bot._report_channel_permissions()

    assert "Auto-summary channel 123 is not in the configured server" in caplog.text
    await bot.close()


@pytest.mark.asyncio
async def test_bot_connects_without_reading_messages(caplog):
    async with make_bot() as bot:
        intents = bot.intents
        assert intents.guilds
        assert not intents.messages
        assert not (intents.message_content or intents.members or intents.presences)
    assert "message content intent" not in caplog.text


async def test_run_bot_uses_the_given_policy_extensions_and_models(monkeypatch):
    @asynccontextmanager
    async def notebook_session(**_):
        yield object()

    bot = SimpleNamespace(start=AsyncMock(), close=AsyncMock())
    make_bot = Mock(return_value=bot)
    initialize = AsyncMock()
    client = Mock(close=AsyncMock())
    client.__getitem__ = Mock()
    monkeypatch.setattr(main_module, "configure_logging", lambda _: None)
    monkeypatch.setattr(main_module, "AsyncMongoClient", lambda *_, **__: client)
    monkeypatch.setattr(main_module, "init_beanie", initialize)
    monkeypatch.setattr(
        main_module, "NotebookLMClient", SimpleNamespace(from_storage=notebook_session)
    )
    monkeypatch.setattr(main_module, "Bot", make_bot)
    policy, model = ManyServers(), object()
    settings = Settings(
        discord_token="token", mongodb_uri="mongodb://localhost", holodex_api_key="key"
    )

    await main_module.run_bot(
        settings, policy=policy, extensions=("custom",), extra_models=[model]
    )

    assert make_bot.call_args.kwargs["policy"] is policy
    assert make_bot.call_args.kwargs["extensions"] == ("custom",)
    models = initialize.await_args.kwargs["document_models"]
    assert main_module.SummaryJob in models
    assert models[-1] is model
