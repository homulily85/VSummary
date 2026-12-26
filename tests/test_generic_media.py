from unittest.mock import MagicMock

import pytest
import yt_dlp

from vsummary.util import generic_media
from vsummary.util.video import VideoRef


def _downloader(monkeypatch, info):
    monkeypatch.setattr(generic_media, "_ensure_public_host", lambda _: None)
    downloader = MagicMock()
    downloader.__enter__.return_value = downloader
    downloader.extract_info.return_value = info
    monkeypatch.setattr(generic_media.yt_dlp, "YoutubeDL", lambda _: downloader)
    return downloader


def test_inspect_accepts_single_public_media(monkeypatch):
    downloader = _downloader(
        monkeypatch,
        {"id": "123", "title": "Talk", "uploader": "Speaker", "_type": "video"},
    )

    metadata = generic_media.inspect_media("https://vimeo.com/123")

    assert metadata.title == "Talk"
    assert metadata.channel_name == "Speaker"
    downloader.extract_info.assert_called_once_with(
        "https://vimeo.com/123", download=False
    )


@pytest.mark.parametrize("source", ["generic_media", "twitch", "x_space"])
def test_all_audio_backends_use_fixed_format_bitrate_and_size(
    monkeypatch, tmp_path, source
):
    from importlib import import_module

    module = import_module(f"vsummary.util.{source}")
    monkeypatch.setattr(module.shutil, "which", lambda _: "/usr/bin/ffmpeg")
    if source == "generic_media":
        monkeypatch.setattr(module, "_ensure_public_host", lambda _: None)
    downloader = MagicMock()
    downloader.__enter__.return_value = downloader
    downloader.extract_info.return_value = {
        "id": "1OwxWwQOPlNxQ",
        "extractor_key": "TwitterSpaces",
        "live_status": "was_live",
        "formats": [{"url": "https://example.test/audio"}],
    }
    options = []
    monkeypatch.setattr(
        module.yt_dlp, "YoutubeDL", lambda value: options.append(value) or downloader
    )
    output = tmp_path / "audio.m4a"
    with output.open("wb") as stream:
        stream.truncate(190 * 1024**2)
    assert module._download("https://example.test/media", str(tmp_path)) == output
    with output.open("ab") as stream:
        stream.write(b"a")
    with pytest.raises(RuntimeError, match="upload limit"):
        module._download("https://example.test/media", str(tmp_path))
    assert options[0]["format"] == "bestaudio/best"
    assert options[0]["postprocessors"][0]["preferredquality"] == "64"


@pytest.mark.parametrize(
    "info",
    [
        {"_type": "playlist", "entries": [{"id": "one"}]},
        {"_type": "multi_video", "entries": [{"id": "one"}]},
        {"id": "live", "live_status": "is_live"},
        {"id": "soon", "live_status": "is_upcoming"},
    ],
)
def test_inspect_rejects_collections_and_live_media(monkeypatch, info):
    _downloader(monkeypatch, info)
    with pytest.raises(generic_media.GenericMediaUnavailableError):
        generic_media.inspect_media("https://example.com/media")


def test_inspect_wraps_unexpected_extractor_failure(monkeypatch):
    downloader = _downloader(monkeypatch, {"id": "one"})
    downloader.extract_info.side_effect = ValueError("extractor changed")

    with pytest.raises(generic_media.GenericMediaError, match="inspect"):
        generic_media.inspect_media("https://example.com/media")


def test_download_converts_one_media_and_checks_result(monkeypatch, tmp_path):
    monkeypatch.setattr(generic_media.shutil, "which", lambda _: "/usr/bin/ffmpeg")
    downloader = _downloader(monkeypatch, {"id": "123", "title": "Talk"})
    output = tmp_path / "audio.m4a"
    output.write_bytes(b"audio")

    assert generic_media._download("https://vimeo.com/123", str(tmp_path)) == output
    downloader.process_info.assert_called_once_with({"id": "123", "title": "Talk"})
    downloader.download.assert_not_called()


def test_download_failure_is_not_retryable(monkeypatch, tmp_path):
    monkeypatch.setattr(generic_media.shutil, "which", lambda _: "/usr/bin/ffmpeg")
    downloader = _downloader(monkeypatch, {"id": "123"})
    downloader.process_info.side_effect = yt_dlp.utils.DownloadError("HTTP 503")

    with pytest.raises(generic_media.GenericMediaUnavailableError):
        generic_media._download("https://vimeo.com/123", str(tmp_path))


def test_dns_resolving_to_private_network_is_rejected(monkeypatch):
    monkeypatch.setattr(
        generic_media.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [(None, None, None, None, ("10.0.0.2", 443))],
    )

    with pytest.raises(generic_media.GenericMediaUnavailableError, match="Private"):
        generic_media._ensure_public_host("https://media.example.org/item")


@pytest.mark.asyncio
@pytest.mark.parametrize("consumer_fails", [False, True])
async def test_youtube_audio_download_uses_canonical_url_and_cleans_up(
    monkeypatch, consumer_fails
):
    def download(url, directory):
        from pathlib import Path

        assert url == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        path = Path(directory) / "audio.m4a"
        path.write_bytes(b"audio")
        return path

    monkeypatch.setattr(generic_media, "_download", download)
    ref = VideoRef(source="youtube", video_id="dQw4w9WgXcQ")
    prepared = []
    try:
        async with generic_media.download_generic_audio(ref) as audio:
            prepared.append(audio)
            assert audio.read_bytes() == b"audio"
            if consumer_fails:
                raise RuntimeError("upload failed")
    except RuntimeError:
        assert consumer_fails
    assert not prepared[0].parent.exists()
