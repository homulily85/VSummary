"""Assign records saved before version 1.8.0 to the configured Discord server.

Owners run this once as ``vsummary-migrate`` while the bot is stopped. The bot never
runs it.
"""

import asyncio
import logging

from pymongo import AsyncMongoClient
from pymongo.errors import PyMongoError

from vsummary.settings import SettingsError, load_settings

logger = logging.getLogger(__name__)

# Unique indexes that would keep two servers from following the same channel or topic.
_OLD_INDEXES = {
    "SummaryJob": "auto_channel_video_unique",
    "AutoSummaryTopicPolicy": "topic_key_1_effective_at_1",
    "FollowedChannel": "channel_id_1",
}


async def assign_server(database, guild_id: int) -> dict[str, int]:
    """Set the server on records without one and drop the outdated indexes.

    Running this again is safe, also after an interruption. Records that already have a
    server are left alone. The bot creates the new indexes when it starts.

    Args:
        database: Asynchronous PyMongo database used by the bot.
        guild_id: Discord server that receives the records.

    Returns:
        Number of updated records by collection.

    Raises:
        pymongo.errors.PyMongoError: If MongoDB cannot complete an operation.
    """
    updated = {}
    for name, old_index in _OLD_INDEXES.items():
        collection = database[name]
        # Update first: until then, the old index still prevents duplicates.
        result = await collection.update_many(
            {"guild_id": {"$exists": False}}, {"$set": {"guild_id": guild_id}}
        )
        updated[name] = result.modified_count
        if old_index in await collection.index_information():
            await collection.drop_index(old_index)
    return updated


async def _migrate() -> None:
    """Connect with the bot's settings, update the database, and report the result."""
    settings = load_settings()
    guild_id = settings.discord_guild_id
    if guild_id is None:
        raise SettingsError("discord.guild_id is required in config.toml")
    client = AsyncMongoClient(settings.mongodb_uri, tz_aware=True)
    try:
        updated = await assign_server(client[settings.mongodb_database], guild_id)
    finally:
        await client.close()
    for name, count in updated.items():
        logger.info("%s: %s records assigned to server %s", name, count, guild_id)
    logger.info("Migration finished. You can start the bot.")


def main() -> None:
    """Run the migration as the console entry point.

    Raises:
        SystemExit: If the settings are invalid or MongoDB reports an error.
    """
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        asyncio.run(_migrate())
    except (SettingsError, PyMongoError) as exc:
        logger.error("Migration stopped: %s", exc)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
