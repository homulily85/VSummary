"""Fixtures shared across test files."""

import pytest
from summary_fakes import FakeFollowedChannel, FakeSummaryJob, FakeVideoRecord

import vsummary.cogs.autosummary.autosummary as autosummary_module
import vsummary.util.summarizer as summarizer_util


@pytest.fixture
def fake_storage(monkeypatch):
    """Replace the MongoDB documents with empty in-memory records."""
    FakeVideoRecord.records = []
    FakeSummaryJob.records = []
    FakeSummaryJob.deleted_queries = []
    FakeFollowedChannel.records = []
    FakeFollowedChannel.find_one_result = None
    monkeypatch.setattr(summarizer_util, "VideoSummary", FakeVideoRecord)
    monkeypatch.setattr(autosummary_module, "FollowedChannel", FakeFollowedChannel)
    monkeypatch.setattr(autosummary_module, "SummaryJob", FakeSummaryJob)
