from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yt_dlp

from vsummary.util import audio
from vsummary.util.video import VideoRef

SPACE_ID = "1OwxWwQOPlNxQ"
LONG_SPACE_ID = "1JQNqeoJBeVrkm"


@pytest.mark.parametrize(
    ("value", "space_id"),
    [
        (f"https://x.com/i/spaces/{SPACE_ID}", SPACE_ID),
        (f"https://x.com/i/spaces/{LONG_SPACE_ID}", LONG_SPACE_ID),
        (f"https://mobile.twitter.com/i/spaces/{SPACE_ID}?ref=mobile", SPACE_ID),
    ],
)
def test_parse_x_space_input_accepts_direct_urls_with_mobile_hosts_and_queries(
    value, space_id
):
    from vsummary.util.x_space import XSpaceInputKind, parse_x_space_input

    parsed = parse_x_space_input(f"  {value}  ")

    assert parsed is not None
    assert parsed.original_url == value
    assert parsed.kind is XSpaceInputKind.SPACE
    assert parsed.input_id == space_id


def test_yt_dlp_reads_the_whole_id_of_a_longer_space_url():
    from yt_dlp.extractor.twitter import TwitterSpacesIE

    url = f"https://x.com/i/spaces/{LONG_SPACE_ID}"
    assert TwitterSpacesIE._match_id(url) == LONG_SPACE_ID


@pytest.mark.parametrize(
    "value",
    [
        "https://twitter.com/example/status/1234567890123456789?s=20",
        "https://m.x.com/example/status/1234567890123456789",
    ],
)
def test_parse_x_space_input_accepts_status_urls_with_mobile_hosts_and_queries(value):
    from vsummary.util.x_space import XSpaceInputKind, parse_x_space_input

    parsed = parse_x_space_input(f"  {value}  ")

    assert parsed is not None
    assert parsed.original_url == value
    assert parsed.kind is XSpaceInputKind.STATUS
    assert parsed.input_id == "1234567890123456789"


@pytest.mark.asyncio
@pytest.mark.parametrize("space_id", [SPACE_ID, LONG_SPACE_ID])
async def test_resolve_parsed_x_space_normalizes_a_status_url_to_its_archived_space(
    monkeypatch, caplog, space_id
):
    from vsummary.util import x_space

    monkeypatch.setattr(
        x_space,
        "_extract_x_space_info",
        lambda _: {
            "extractor_key": "TwitterSpaces",
            "id": space_id,
            "live_status": "was_live",
            "formats": [{"url": "https://media.example/space.m3u8"}],
        },
    )

    with caplog.at_level("INFO", logger=x_space.__name__):
        ref = await x_space.resolve_parsed_x_space(
            x_space.parse_x_space_input(
                "https://twitter.com/example/status/1234567890123456789?s=20"
            )
        )

    assert ref == VideoRef(source="x_space", video_id=space_id)
    assert f"Resolved archived X Space {space_id}." in caplog.messages


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("live_status", "message"),
    [
        ("is_upcoming", "has not started yet"),
        ("is_live", "currently live"),
        ("post_live", "ended but has not been archived yet"),
    ],
)
async def test_resolve_parsed_x_space_rejects_non_archived_states(
    monkeypatch, live_status, message
):
    from vsummary.util import x_space

    monkeypatch.setattr(
        x_space,
        "_extract_x_space_info",
        lambda _: {
            "extractor_key": "TwitterSpaces",
            "id": SPACE_ID,
            "live_status": live_status,
            "formats": [{"url": "https://media.example/space.m3u8"}],
        },
    )

    with pytest.raises(x_space.XSpaceResolutionError, match=message):
        await x_space.resolve_parsed_x_space(
            x_space.parse_x_space_input(f"https://x.com/i/spaces/{SPACE_ID}")
        )


@pytest.mark.asyncio
async def test_resolve_parsed_x_space_rejects_an_ended_space_without_a_replay(
    monkeypatch,
):
    from vsummary.util import x_space

    monkeypatch.setattr(
        x_space,
        "_extract_x_space_info",
        lambda _: {
            "extractor_key": "TwitterSpaces",
            "id": SPACE_ID,
            "live_status": "was_live",
            "formats": [],
        },
    )

    with pytest.raises(
        x_space.XSpaceResolutionError, match="ended but is not archived"
    ):
        await x_space.resolve_parsed_x_space(
            x_space.parse_x_space_input(f"https://x.com/i/spaces/{SPACE_ID}")
        )


@pytest.mark.asyncio
async def test_resolve_parsed_x_space_rejects_a_status_post_without_a_space(
    monkeypatch,
):
    from vsummary.util import x_space

    monkeypatch.setattr(
        x_space,
        "_extract_x_space_info",
        lambda _: {
            "extractor_key": "Twitter",
            "id": "1234567890123456789",
            "formats": [{"url": "https://media.example/video.mp4"}],
        },
    )

    with pytest.raises(
        x_space.XPostWithoutSpaceError, match="post does not contain an X Space"
    ):
        await x_space.resolve_parsed_x_space(
            x_space.parse_x_space_input(
                "https://x.com/example/status/1234567890123456789"
            )
        )


@pytest.mark.asyncio
async def test_resolve_parsed_x_space_translates_yt_dlp_replay_disabled_errors(
    monkeypatch,
):
    from vsummary.util import x_space

    monkeypatch.setattr(
        x_space,
        "_extract_x_space_info",
        lambda _: (_ for _ in ()).throw(
            yt_dlp.utils.DownloadError("Twitter Space ended and replay is disabled")
        ),
    )

    with pytest.raises(
        x_space.XSpaceResolutionError, match="ended but is not archived"
    ):
        await x_space.resolve_parsed_x_space(
            x_space.parse_x_space_input(f"https://x.com/i/spaces/{SPACE_ID}")
        )


def test_download_x_space_audio_has_no_duration_limit_but_rejects_oversized_audio(
    monkeypatch, tmp_path
):
    from vsummary.util import x_space

    monkeypatch.setattr("shutil.which", lambda _: "/usr/bin/ffmpeg")
    downloader = MagicMock()
    downloader.__enter__.return_value = downloader
    downloader.extract_info.return_value = {
        "extractor_key": "TwitterSpaces",
        "id": SPACE_ID,
        "live_status": "was_live",
        "duration": 86_400,
        "formats": [{"url": "https://media.example/space.m3u8"}],
    }
    output = Path(tmp_path) / f"{SPACE_ID}.m4a"
    output.write_bytes(b"audio")
    monkeypatch.setattr("yt_dlp.YoutubeDL", lambda _: downloader)
    monkeypatch.setattr(audio, "MAX_AUDIO_BYTES", 1)

    with pytest.raises(audio.MediaUnavailableError, match="upload limit"):
        x_space._download(
            f"https://x.com/i/spaces/{SPACE_ID}",
            str(tmp_path),
        )

    downloader.process_info.assert_called_once_with(
        downloader.extract_info.return_value
    )


def test_download_x_space_audio_preserves_conversion_errors(monkeypatch, tmp_path):
    from vsummary.util import x_space

    monkeypatch.setattr("shutil.which", lambda _: "/usr/bin/ffmpeg")
    downloader = MagicMock()
    downloader.__enter__.return_value = downloader
    downloader.extract_info.return_value = {
        "extractor_key": "TwitterSpaces",
        "id": SPACE_ID,
        "live_status": "was_live",
        "formats": [{"url": "https://media.example/space.m3u8"}],
    }
    downloader.process_info.side_effect = yt_dlp.utils.DownloadError(
        "ERROR: Postprocessing: Conversion failed!"
    )
    monkeypatch.setattr("yt_dlp.YoutubeDL", lambda _: downloader)

    with pytest.raises(
        audio.MediaError,
        match="Postprocessing: Conversion failed!",
    ):
        x_space._download(f"https://x.com/i/spaces/{SPACE_ID}", str(tmp_path))


def test_download_x_space_audio_requires_ffmpeg(monkeypatch, tmp_path):
    from vsummary.util import x_space

    monkeypatch.setattr("shutil.which", lambda _: None)

    with pytest.raises(audio.MediaUnavailableError, match="ffmpeg"):
        x_space._download(f"https://x.com/i/spaces/{SPACE_ID}", str(tmp_path))
