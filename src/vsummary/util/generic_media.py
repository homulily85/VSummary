"""Validation, metadata lookup, and M4A extraction for generic public media."""

import asyncio
import socket
from contextlib import AbstractAsyncContextManager
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

import yt_dlp

from vsummary.util.audio import (
    MediaError,
    MediaUnavailableError,
    audio_options,
    extract_audio,
    temporary_audio,
)
from vsummary.util.video import VideoRef, build_video_url, normalize_public_url
from vsummary.util.video_metadata import VideoMetadata


def _ensure_public_host(url: str) -> None:
    """Resolve the media hostname and require public addresses.

    Args:
        url: Candidate public HTTP(S) URL.

    Raises:
        UnsupportedVideoSource: If the URL fails local validation.
        MediaUnavailableError: If DNS resolution fails or any address is non-public.
    """
    normalized = normalize_public_url(url)
    parsed = urlsplit(normalized)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        addresses = socket.getaddrinfo(parsed.hostname, port)
    except OSError as exc:
        raise MediaUnavailableError("Could not resolve the media host.") from exc
    if not addresses or any(
        not ip_address(entry[4][0]).is_global for entry in addresses
    ):
        raise MediaUnavailableError("Private network media URLs are not supported.")


def _require_one_finished_media(info: object) -> dict:
    """Validate that extracted metadata describes one completed recording.

    Args:
        info: Raw metadata returned by yt-dlp.

    Returns:
        Original metadata dictionary after validation.

    Raises:
        MediaUnavailableError: If metadata lacks an ID, represents multiple
            items, or indicates an upcoming, live, or unfinished item.
    """
    if not isinstance(info, dict):
        raise MediaUnavailableError("The URL does not contain accessible media.")
    if info.get("_type") in {"playlist", "multi_video"} or "entries" in info:
        raise MediaUnavailableError("Provide a URL for one media item, not a playlist.")
    if (
        info.get("live_status") in {"is_live", "is_upcoming", "post_live"}
        or info.get("is_live") is True
    ):
        raise MediaUnavailableError("Only completed recordings are supported.")
    if not info.get("id"):
        raise MediaUnavailableError("The URL does not contain accessible media.")
    return info


def inspect_media(url: str) -> VideoMetadata | None:
    """Check access to one public recording and extract its display metadata.

    Args:
        url: Public media URL to inspect without downloading audio.

    Returns:
        Trimmed title with an optional channel name, or ``None`` if the recording has no
            usable title.

    Raises:
        UnsupportedVideoSource: If the URL fails local validation.
        MediaUnavailableError: If the host is unknown or non-public, or the recording
            is inaccessible or unsupported.
        MediaError: If another inspection operation fails.
    """
    _ensure_public_host(url)
    try:
        with yt_dlp.YoutubeDL(audio_options()) as downloader:
            info = _require_one_finished_media(
                downloader.extract_info(url, download=False)
            )
    except MediaUnavailableError:
        raise
    except yt_dlp.utils.DownloadError as exc:
        raise MediaUnavailableError(f"Could not access media: {exc}") from exc
    except Exception as exc:
        raise MediaError("Could not inspect this media URL.") from exc
    title = info.get("title")
    channel = info.get("channel") or info.get("uploader") or info.get("artist")
    if isinstance(title, str) and title.strip():
        return VideoMetadata(
            title=title.strip(),
            channel_name=channel.strip()
            if isinstance(channel, str) and channel.strip()
            else None,
        )
    return None


async def inspect_generic_media(ref: VideoRef) -> VideoMetadata | None:
    """Inspect a media reference in a worker thread.

    Args:
        ref: Reference that can be converted to a public media URL.

    Returns:
        Available display metadata, or ``None`` if the recording has no usable title.

    Raises:
        UnsupportedVideoSource: If the reference or its URL is unsupported.
        MediaUnavailableError: If the recording cannot be accessed or used.
        MediaError: If another inspection operation fails.
    """
    return await asyncio.to_thread(inspect_media, build_video_url(ref))


def _download(url: str, directory: str) -> Path:
    """Download one finished item as M4A. Failures are permanent.

    Reject private hosts before yt-dlp makes any request.
    """
    _ensure_public_host(url)
    return extract_audio(
        url,
        directory,
        label="Media",
        check_info=_require_one_finished_media,
        retry_failures=False,
    )


def download_generic_audio(ref: VideoRef) -> AbstractAsyncContextManager[Path]:
    """Prepare generic media or YouTube fallback audio, deleted when the context exits.

    Args:
        ref: Generic or YouTube reference to download.

    Returns:
        Context manager yielding the M4A path. Entering it raises
            ``MediaUnavailableError`` if the audio cannot be prepared.

    Raises:
        ValueError: If the reference is for a different source.
        UnsupportedVideoSource: If the reference lacks a supported URL.
    """
    if ref.source not in {"yt_dlp", "youtube"}:
        raise ValueError("Generic audio requires a yt-dlp or YouTube reference.")
    return temporary_audio(_download, build_video_url(ref))
