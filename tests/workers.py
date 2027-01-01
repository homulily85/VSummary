"""Build summary workers with their real constructors and fake services."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from vsummary.cogs.autosummary.worker import AutoSummaryWorker
from vsummary.cogs.manualsummary.manualsummary import ManualSummary, SavedSummaries
from vsummary.util.video_work import VideoWorkCoordinator


class FakeServerPolicy:
    """Serve servers given with the channel for their automatic summaries."""

    guild_id = None
    content_rules = None

    def __init__(self, channels=None):
        self.channels = {789: 123} if channels is None else channels
        self.before_generation = AsyncMock(return_value=None)

    def serves(self, guild_id):
        return guild_id in self.channels

    async def auto_summary_channel_id(self, guild_id):
        return self.channels[guild_id]


def make_worker_bot(**overrides):
    """Build the bot services that workers use, replacing any given by name."""
    services = {
        "fetch_channel": None,
        "message_rate_limiter": None,
        "settings": None,
        "policy": FakeServerPolicy(),
        "holodex": AsyncMock(get_video_topic=AsyncMock(return_value=None)),
        "summary_service": SimpleNamespace(summarize=AsyncMock()),
        "notebook_client": object(),
        "video_work": VideoWorkCoordinator(),
    }
    return SimpleNamespace(**{**services, **overrides})


def make_auto_worker(bot=None, *, worker_id="worker", **services):
    """Build an idle automatic worker from a bot, or from ``make_worker_bot`` options."""
    return _make_worker(AutoSummaryWorker, bot, worker_id, services)


def make_manual_worker(bot=None, *, worker_id="worker", **services):
    """Build an idle manual worker from a bot, or from ``make_worker_bot`` options."""
    return _make_worker(ManualSummary, bot, worker_id, services, start_worker=False)


def make_saved_worker(bot=None, *, worker_id="saved-worker", **services):
    """Build an idle worker for requests whose results are already saved."""
    return _make_worker(SavedSummaries, bot, worker_id, services, start_worker=False)


def _make_worker(worker_type, bot, worker_id, services, **options):
    if bot is not None and services:
        raise TypeError("pass either a bot or its services")
    worker = worker_type(bot or make_worker_bot(**services), **options)
    worker.worker_id = worker_id
    return worker
