"""The separate script that assigns existing records to a server."""

import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from beanie import init_beanie
from summary_fakes import auto_job

from vsummary import migrate
from vsummary.model.channel import (
    AutoSummaryTopicPolicy,
    FollowedChannel,
    SummaryJob,
)
from vsummary.settings import Settings

MODELS = [SummaryJob, AutoSummaryTopicPolicy, FollowedChannel]
NAMES = [model.Settings.name for model in MODELS]
OLD_INDEXES = {
    "FollowedChannel": ([("channel_id", 1)], {}),
    "AutoSummaryTopicPolicy": ([("topic_key", 1), ("effective_at", 1)], {}),
    "SummaryJob": (
        [("channel_id", 1), ("video_id", 1)],
        {
            "name": "auto_channel_video_unique",
            "partialFilterExpression": {"job_type": "auto"},
        },
    ),
}


@pytest.fixture
async def old_database(database):
    """Recreate the collections and unique indexes written by version 1.7.0."""
    now = datetime.now(UTC).replace(microsecond=0)
    job = auto_job().model_dump(exclude={"id", "guild_id"})
    records = {
        "FollowedChannel": {"channel_id": "UC1", "name": "Name", "added_at": now},
        "AutoSummaryTopicPolicy": {
            "topic_id": "Art",
            "topic_key": "art",
            "ignored": True,
            "effective_at": now,
        },
        "SummaryJob": {**job, "status": job["status"].value},
    }
    for name, (keys, options) in OLD_INDEXES.items():
        await database.drop_collection(name)
        await database[name].create_index(keys, unique=True, **options)
        await database[name].insert_one(records[name])
    return database


async def load_models(database):
    await init_beanie(database=database, document_models=MODELS)


async def test_old_records_work_after_the_script(old_database):
    assert await migrate.assign_server(old_database, 789) == dict.fromkeys(NAMES, 1)
    await load_models(old_database)

    for model in MODELS:
        [record] = await model.find().to_list()
        assert record.guild_id == 789
    # The old unique indexes would refuse the same channel in a second server.
    await auto_job(guild_id=111).insert()


async def test_script_can_run_again_and_keeps_other_servers(old_database):
    await old_database.FollowedChannel.update_one({}, {"$set": {"guild_id": 111}})

    first = await migrate.assign_server(old_database, 789)
    second = await migrate.assign_server(old_database, 789)

    assert first["FollowedChannel"] == 0
    assert second == dict.fromkeys(NAMES, 0)
    assert (await old_database.FollowedChannel.find_one())["guild_id"] == 111


async def test_script_works_after_the_new_version_already_started(old_database):
    await load_models(old_database)
    for name in NAMES:
        assert "guild_id" not in await old_database[name].find_one()

    await migrate.assign_server(old_database, 789)
    await load_models(old_database)

    assert len(await FollowedChannel.find({"guild_id": 789}).to_list()) == 1
    await auto_job(guild_id=111).insert()


async def test_script_accepts_an_empty_database(database):
    for name in NAMES:
        await database.drop_collection(name)
    assert await migrate.assign_server(database, 789) == dict.fromkeys(NAMES, 0)


def make_settings(**values):
    return Settings(
        discord_token="token",
        mongodb_uri="mongodb://localhost",
        holodex_api_key="key",
        **values,
    )


def test_script_requires_a_server_before_connecting(monkeypatch, caplog):
    connect = Mock()
    monkeypatch.setattr(migrate, "load_settings", make_settings)
    monkeypatch.setattr(migrate, "AsyncMongoClient", connect)

    with pytest.raises(SystemExit) as error:
        migrate.main()

    assert error.value.code == 1
    assert "discord.guild_id is required" in caplog.text
    connect.assert_not_called()


def test_script_reports_updates_and_closes_the_client(monkeypatch, caplog):
    client = Mock(close=AsyncMock())
    client.__getitem__ = Mock(return_value=SimpleNamespace())
    monkeypatch.setattr(
        migrate, "load_settings", lambda: make_settings(discord_guild_id=789)
    )
    monkeypatch.setattr(migrate, "AsyncMongoClient", lambda *_, **__: client)
    assign = AsyncMock(return_value={"FollowedChannel": 2})
    monkeypatch.setattr(migrate, "assign_server", assign)

    with caplog.at_level(logging.INFO):
        migrate.main()

    assign.assert_awaited_once_with(client.__getitem__.return_value, 789)
    assert "FollowedChannel: 2" in caplog.text
    client.close.assert_awaited_once()
