"""Fixtures shared across test files."""

import pytest
from summary_fakes import FakeFollowedChannel, FakeSummaryJob, FakeVideoRecord

import vsummary.util.summarizer as summarizer_util
from vsummary.cogs.autosummary import commands, polling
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
