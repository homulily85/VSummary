"""Download media audio as M4A files that NotebookLM accepts."""

import asyncio
import logging
import shutil
import tempfile
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import yt_dlp

logger = logging.getLogger(__name__)

MAX_AUDIO_BYTES = 190 * 1024**2


class MediaError(RuntimeError):
    """Signal a media failure that may succeed when retried."""


class MediaUnavailableError(MediaError):
    """Signal a media failure that should not be retried."""


def audio_options(output_template: Path | None = None) -> dict:
    """Build yt-dlp options, adding M4A conversion when given an output template."""
    options = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "format": "bestaudio/best",
    }
    if output_template is not None:
        options["outtmpl"] = str(output_template)
        options["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "m4a",
                "preferredquality": "64",
            }
        ]
    return options


def extract_audio(
    url: str,
    directory: str,
    *,
    label: str,
    check_info: Callable[[object], dict],
    retry_failures: bool,
) -> Path:
    """Download one recording and convert its audio to M4A.

    Args:
        url: Public media URL.
        directory: Empty directory for the audio file.
        label: Source name used in logs and errors.
        check_info: Validates yt-dlp metadata and returns it. Raises
            ``MediaUnavailableError`` for a recording that cannot be used.
        retry_failures: Whether a failed download or conversion may be retried.

    Returns:
        Path to the single M4A file in the directory.

    Raises:
        MediaUnavailableError: If FFmpeg is missing, the recording cannot be used, the
            audio exceeds the size limit, or a failure should not be retried.
        MediaError: If a retryable download or conversion fails or has no single output.
        OSError: If the output cannot be inspected on disk.
    """
    if shutil.which("ffmpeg") is None:
        raise MediaUnavailableError(f"ffmpeg is required to process {label} audio.")
    failure = MediaError if retry_failures else MediaUnavailableError
    try:
        with yt_dlp.YoutubeDL(
            audio_options(Path(directory) / "audio.%(ext)s")
        ) as downloader:
            info = check_info(downloader.extract_info(url, download=False))
            logger.info("Downloading %s audio for %s.", label, info.get("id"))
            downloader.process_info(info)
    except (yt_dlp.utils.DownloadError, yt_dlp.utils.PostProcessingError) as exc:
        raise failure(f"{label} audio download or conversion failed: {exc}") from exc
    paths = list(Path(directory).glob("*.m4a"))
    if len(paths) != 1:
        raise failure(f"{label} audio download did not produce one M4A file.")
    if paths[0].stat().st_size > MAX_AUDIO_BYTES:
        raise MediaUnavailableError(f"{label} audio exceeds NotebookLM's upload limit.")
    logger.info("Prepared %s audio for %s.", label, info.get("id"))
    return paths[0]


@asynccontextmanager
async def temporary_audio(
    download: Callable[[str, str], Path], url: str
) -> AsyncIterator[Path]:
    """Run a blocking download in a thread and delete its files afterwards.

    Args:
        download: Function taking the URL and an output directory.
        url: Public media URL.

    Yields:
        Path to the audio file, valid until the context exits.
    """
    with tempfile.TemporaryDirectory(prefix="vsummary-audio-") as directory:
        yield await asyncio.to_thread(download, url, directory)
