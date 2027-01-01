"""Pause, alert, and recovery when the NotebookLM login stops working."""

import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from notebooklm import (
    ChatError,
    NetworkError,
    NotebookLMError,
    RateLimitError,
    ServerError,
)
from summary_fakes import FakeNotebookClient, make_worker_job

from vsummary.model.channel import JobStatus
from vsummary.services import notebook_login
from vsummary.services.notebook_login import NotebookLoginExpired
from vsummary.services.notebook_quota import check_quota, quota_guard
from vsummary.settings import RuntimeConfig

# notebooklm-py raises this unwrapped when it cannot recover a rejected login.
REJECTED = httpx.HTTPStatusError(
    "HTTP 401",
    request=httpx.Request("POST", "https://notebook.google.com"),
    response=httpx.Response(401),
)
EXPIRED = ValueError("Authentication expired. Preview: 'private page'")


def make_client(usage_error=None, refresh_error=None):
    usage = AsyncMock(
        side_effect=usage_error, return_value=SimpleNamespace(enabled=False)
    )
    return SimpleNamespace(
        settings=SimpleNamespace(get_usage=usage),
        refresh_auth=AsyncMock(side_effect=refresh_error),
    )


def restore_login(client):
    client.settings.get_usage.side_effect = None
    client.refresh_auth.side_effect = None


def end_pause(monkeypatch):
    now = datetime.now(UTC) - timedelta(seconds=1)
    monkeypatch.setattr(notebook_login.login_status, "retry_at", now)


def messages(caplog, level):
    return [r.getMessage() for r in caplog.records if r.levelno == level]


@pytest.mark.parametrize("error", [REJECTED, NotebookLMError("rejected")])
async def test_expired_login_pauses_work_and_alerts_once(monkeypatch, caplog, error):
    client = make_client(error, EXPIRED)
    before = datetime.now(UTC)

    with pytest.raises(NotebookLoginExpired) as first:
        await check_quota(client)
    assert 300 <= (first.value.retry_at - before).total_seconds() < 301

    # Other jobs wait for the same check instead of contacting Google again.
    with pytest.raises(NotebookLoginExpired) as second:
        await check_quota(client)
    assert second.value.retry_at == first.value.retry_at
    client.settings.get_usage.assert_awaited_once()
    client.refresh_auth.assert_awaited_once()

    end_pause(monkeypatch)
    with pytest.raises(NotebookLoginExpired):
        await check_quota(client)
    assert client.settings.get_usage.await_count == 2

    [alert] = messages(caplog, logging.ERROR)
    assert "notebooklm login --master-token --account EMAIL" in alert
    assert "Authentication expired." in alert
    assert "private page" not in caplog.text


async def test_work_resumes_once_after_the_login_is_fixed(monkeypatch, caplog):
    client = make_client(REJECTED, EXPIRED)
    with pytest.raises(NotebookLoginExpired):
        await check_quota(client)

    restore_login(client)
    end_pause(monkeypatch)
    await check_quota(client)
    await check_quota(client)

    resumed = "NotebookLM login works again; summaries are resuming."
    assert messages(caplog, logging.WARNING) == [resumed]


@pytest.mark.parametrize(
    "refresh_error", [None, httpx.ConnectError("offline"), TimeoutError()]
)
async def test_unproven_login_failures_do_not_pause(refresh_error):
    client = make_client(REJECTED, refresh_error)
    await check_quota(client)
    client.refresh_auth.assert_awaited_once()
    assert notebook_login.login_status.retry_at is None


@pytest.mark.parametrize(
    "error", [NetworkError("offline"), RateLimitError("slow"), ServerError("503")]
)
async def test_service_errors_do_not_check_the_login(error):
    client = make_client(error, EXPIRED)
    await check_quota(client)
    client.refresh_auth.assert_not_awaited()


@pytest.mark.parametrize("error", [REJECTED, ChatError("authentication expired")])
async def test_login_expiring_during_a_request_pauses(error):
    client = make_client()
    with pytest.raises(NotebookLoginExpired):
        async with quota_guard(client):
            client.settings.get_usage.side_effect = REJECTED
            client.refresh_auth.side_effect = EXPIRED
            raise error


@pytest.mark.usefixtures("fake_storage")
@pytest.mark.parametrize("operation", ["automatic", "topics", "detail", "all"])
async def test_expired_login_keeps_jobs_queued_without_using_retries(operation, caplog):
    client = FakeNotebookClient()
    client.settings.get_usage.side_effect = REJECTED
    client.refresh_auth.side_effect = EXPIRED
    cog, job = make_worker_job(client, RuntimeConfig(), operation)
    job.retry_count = retries = cog.config.source_retry_limit - 1

    if operation == "automatic":
        await cog._generate_for_job(job)
    else:
        await cog._generate(job)

    assert job.status is JobStatus.QUEUED
    assert job.next_attempt_at == notebook_login.login_status.retry_at
    assert (job.retry_count, job.youtube_audio_fallback) == (retries, False)
    assert job.claimed_by is None
    assert not job.failure_notice
    assert not client.created
    assert len(messages(caplog, logging.ERROR)) == 1
