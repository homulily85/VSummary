"""Detect an expired NotebookLM login and pause generation until it works again."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import httpx
from notebooklm import NetworkError, NotebookLMError, RateLimitError, ServerError

logger = logging.getLogger(__name__)
LOGIN_TIMEOUT_SECONDS = 60
LOGIN_RECHECK_SECONDS = 300


class GenerationDeferred(Exception):
    """Delay generation without consuming the job's retry budget.

    Attributes:
        reason: Short explanation, which ``/queue`` shows to users.
        retry_at: UTC time of the next attempt.
    """

    def __init__(self, reason: str, retry_at: datetime):
        self.reason = reason
        self.retry_at = retry_at
        super().__init__(f"{reason}; retry at {retry_at.isoformat()}")


class NotebookLoginExpired(GenerationDeferred):
    """Defer generation until the operator signs in to NotebookLM again."""

    def __init__(self, retry_at: datetime):
        super().__init__("NotebookLM login expired", retry_at)


class LoginStatus:
    """Remember a failed login so that only one job at a time checks it again.

    Attributes:
        retry_at: Next check while the login is not working, otherwise ``None``.
    """

    def __init__(self) -> None:
        self.retry_at: datetime | None = None

    def raise_if_paused(self) -> None:
        """Raise a deferral until the next login check is due."""
        if self.retry_at is not None and datetime.now(UTC) < self.retry_at:
            raise NotebookLoginExpired(self.retry_at)

    def mark_working(self) -> None:
        """Announce the end of a pause."""
        if self.retry_at is not None:
            self.retry_at = None
            logger.warning("NotebookLM login works again; summaries are resuming.")

    def mark_expired(self, exc: ValueError) -> NotebookLoginExpired:
        """Alert the operator once per pause and return the deferral to raise."""
        if self.retry_at is None:
            logger.error(
                "NotebookLM login is not working; summaries are paused. Sign in again "
                "with `notebooklm login --master-token --account EMAIL`. For Docker, set "
                "NOTEBOOKLM_HOME to the mounted .notebooklm directory. Restarting the bot is not needed. Reason: %s",
                # Leave out the page text that some errors include.
                str(exc).split(" Preview:")[0],
            )
        self.retry_at = datetime.now(UTC) + timedelta(seconds=LOGIN_RECHECK_SECONDS)
        return NotebookLoginExpired(self.retry_at)


# One bot process uses one NotebookLM account.
login_status = LoginStatus()


async def check_login(client, error: Exception) -> None:
    """Test the login after a failed request.

    A failed request does not show whether the login caused it. Refreshing the login
    does, and it also loads a login that the operator has replaced on disk.

    Args:
        client: Authenticated NotebookLM client.
        error: Error raised by the failed request.

    Raises:
        NotebookLoginExpired: If NotebookLM rejects the login.
    """
    if isinstance(error, (NetworkError, RateLimitError, ServerError)):
        return
    try:
        async with asyncio.timeout(LOGIN_TIMEOUT_SECONDS):
            await client.refresh_auth()
    except ValueError as exc:
        raise login_status.mark_expired(exc) from exc
    except (NotebookLMError, httpx.HTTPError, TimeoutError) as exc:
        logger.warning("Could not check NotebookLM login (%s).", type(exc).__name__)
        return
    login_status.mark_working()
