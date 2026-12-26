"""Prepare public Twitch VOD audio as M4A for NotebookLM."""

from contextlib import AbstractAsyncContextManager
from pathlib import Path

from vsummary.util.audio import (
    MediaUnavailableError,
    extract_audio,
    temporary_audio,
)
from vsummary.util.video import VideoRef, build_video_url


def _require_vod(info: object) -> dict:
    """Return yt-dlp metadata, or raise ``MediaUnavailableError`` if there is none."""
    if not isinstance(info, dict):
        raise MediaUnavailableError("Twitch VOD is unavailable or cannot be accessed")
    return info


def _download(url: str, directory: str) -> Path:
    """Download a Twitch VOD as M4A. Failed downloads may be retried."""
    return extract_audio(
        url, directory, label="Twitch", check_info=_require_vod, retry_failures=True
    )


def download_twitch_audio(ref: VideoRef) -> AbstractAsyncContextManager[Path]:
    """Prepare Twitch VOD audio that is deleted when the context exits.

    Args:
        ref: Normalized Twitch VOD reference.

    Returns:
        Context manager yielding the M4A path. Entering it raises ``MediaError`` if the
            audio cannot be prepared.

    Raises:
        ValueError: If the reference is for another source.
    """
    if ref.source != "twitch":
        raise ValueError("Twitch audio can only be downloaded for Twitch references")
    return temporary_audio(_download, build_video_url(ref))
