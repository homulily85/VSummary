"""Fixtures shared across test files."""

import os
import uuid

import pytest
from beanie import init_beanie
from pymongo import AsyncMongoClient
from summary_fakes import FakeFollowedChannel, FakeSummaryJob, FakeVideoRecord

import vsummary.util.summarizer as summarizer_util
from vsummary.cogs.autosummary import commands, polling
from vsummary.model.channel import (
    AutoSummaryTopicPolicy,
    FollowedChannel,
    SummaryJob,
)
from vsummary.model.video import VideoSummary
from vsummary.services.notebook_login import login_status


@pytest.fixture(autouse=True)
def working_notebook_login(monkeypatch):
    """Start each test without a login pause left by another test."""
    monkeypatch.setattr(login_status, "retry_at", None)


@pytest.fixture
def fake_storage(monkeypatch):
    """Replace the MongoDB documents with empty in-memory records."""
    FakeVideoRecord.records = []
    FakeSummaryJob.records = []
    FakeSummaryJob.deleted_queries = []
    FakeFollowedChannel.records = []
    FakeFollowedChannel.find_one_result = None
    monkeypatch.setattr(summarizer_util, "VideoSummary", FakeVideoRecord)
    for module in (commands, polling):
        monkeypatch.setattr(module, "FollowedChannel", FakeFollowedChannel)
        monkeypatch.setattr(module, "SummaryJob", FakeSummaryJob)


@pytest.fixture
async def database():
    """Create a disposable database, or skip without ``MONGODB_TEST_URI``."""
    uri = os.environ.get("MONGODB_TEST_URI")
    if not uri:
        pytest.skip("Set MONGODB_TEST_URI to a disposable MongoDB server")
    client = AsyncMongoClient(uri, tz_aware=True)
    database = client["vsummary_test_" + uuid.uuid4().hex]
    try:
        await init_beanie(
            database=database,
            document_models=[
                SummaryJob,
                AutoSummaryTopicPolicy,
                FollowedChannel,
                VideoSummary,
            ],
        )
        yield database
    finally:
        try:
            await client.drop_database(database.name)
        finally:
            await client.close()
