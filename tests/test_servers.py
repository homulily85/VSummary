"""Which servers a bot serves and where it posts their automatic summaries."""

import pytest

from vsummary.servers import SingleServerPolicy
from vsummary.settings import RuntimeConfig, SettingsError


async def test_single_server_policy_serves_only_the_configured_server():
    policy = SingleServerPolicy(
        RuntimeConfig(discord_guild_id=789, auto_summary_channel_id=123)
    )

    assert policy.guild_id == 789
    assert policy.serves(789)
    assert not policy.serves(111)
    assert not policy.serves(None)
    assert await policy.auto_summary_channel_id(789) == 123
    assert await policy.auto_summary_channel_id(111) is None
    assert await policy.before_generation(object()) is None
    assert policy.content_rules is None


def test_single_server_policy_requires_a_server():
    with pytest.raises(SettingsError, match="discord.guild_id is required"):
        SingleServerPolicy(RuntimeConfig())
