from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from ytdl import cli, storage
from ytdl.models import AppError, Capabilities

URL = "https://www.youtube.com/watch?v=gFZhuyXWHR0"
INFO = {"id": "gFZhuyXWHR0", "channel": "Channel", "title": "Clip", "formats": [
    {"format_id": "v", "url": "https://example.test/video", "vcodec": "avc1", "acodec": "none", "height": 360, "ext": "mp4"},
    {"format_id": "a", "url": "https://example.test/audio", "vcodec": "none", "acodec": "mp4a", "ext": "m4a"},
]}
CAPS = Capabilities("ffmpeg", "ffprobe", "deno",
                    frozenset({"libmp3lame", "pcm_s24le", "flac", "aac", "libopus"}),
                    frozenset({"aac"}), frozenset({"mp4", "matroska", "mp3", "wav", "flac", "ipod", "opus"}))


def save_download(info, selection, destination, capabilities, report, *, session, cancel=None):
    destination.mkdir(parents=True, exist_ok=True)
    path = destination / f"{info['id']}.{selection.extension}"
    path.write_bytes(b"local test media")
    return path


@pytest.mark.parametrize("inputs,expected", [(["", "0", "9", "unknown", "²", "2"], "audio"), ([" AuDiO "], "audio"), (["1"], "video")])
def test_reprompts_invalid_choices(inputs, expected, capsys):
    with patch("builtins.input", side_effect=inputs):
        assert cli.prompt_choice("Media type", ("video", "audio")) == expected
    assert capsys.readouterr().out.count("Invalid selection") == len(inputs) - 1


@pytest.mark.parametrize("inputs,kind,ext,quality,prompt", [
    (["video", "mp4", "360p"], "video", "mp4", 360, "Video resolution"),
    (["audio", "mp3", "128 kbps"], "audio", "mp3", 128, "Audio bitrate"),
    (["audio", "wav"], "audio", "wav", None, None),
    (["audio", "flac"], "audio", "flac", None, None),
])
def test_full_prompt_order_and_actual_saved_path(inputs, kind, ext, quality, prompt, capsys):
    result = Path.home() / "Downloads" / f"Channel - Clip - gFZhuyXWHR0 (1).{ext}"
    result.parent.mkdir(parents=True)
    result.write_bytes(b"local test media")
    with patch.object(cli, "inspect_tools", return_value=CAPS), patch.object(cli, "fetch_metadata", return_value=INFO), patch.object(cli, "download", return_value=result) as download, patch("builtins.input", side_effect=inputs) as input_mock:
        assert cli.main([URL]) == 0
    output = capsys.readouterr().out
    assert output.index("Media type") < output.index("Output format") < output.index("Downloading") < output.index("Saved:")
    if prompt:
        assert output.index("Output format") < output.index(prompt) < output.index("Downloading")
    else:
        assert "Bitrate selection does not apply" in output
        assert "Audio bitrate" not in output
    if kind == "audio" and quality:
        assert "cannot restore quality" in output
    assert input_mock.call_count == len(inputs)
    selection = download.call_args.args[1]
    assert (selection.kind, selection.extension, selection.height if kind == "video" else selection.bitrate) == (kind, ext, quality)
    assert download.call_args.args[2] == Path.home() / "Downloads"
    assert f"Saved: {result}" in output


def test_argument_errors_and_help(capsys):
    assert cli.main([]) == 2
    assert "youtube-url" in capsys.readouterr().err
    assert cli.main(["--help"]) == 0
    assert "~/Downloads" in capsys.readouterr().out
    assert cli.main(["https://youtube.com/@channel"]) == 1
    assert "Saved:" not in capsys.readouterr().out


@pytest.mark.parametrize("error", [EOFError(), KeyboardInterrupt()])
def test_cancelled_input_has_no_traceback(error, capsys):
    with patch.object(cli, "inspect_tools", return_value=CAPS), patch.object(cli, "fetch_metadata", return_value=INFO), patch("builtins.input", side_effect=error):
        assert cli.main([URL]) == 130
    output = capsys.readouterr()
    assert "Cancelled." in output.err and "Traceback" not in output.err
    assert "Saved:" not in output.out


@pytest.mark.parametrize("stage", ["inspect_tools", "fetch_metadata", "download"])
def test_runtime_errors_never_report_success(stage, capsys):
    with patch.object(cli, "inspect_tools", return_value=CAPS), patch.object(cli, "fetch_metadata", return_value=INFO), patch.object(cli, "download"), patch("builtins.input", side_effect=["video", "mp4", "360p"]):
        with patch.object(cli, stage, side_effect=AppError("failed operation")):
            assert cli.main([URL]) == 1
    output = capsys.readouterr()
    assert "Error: failed operation" in output.err
    assert "Saved:" not in output.out and "Traceback" not in output.err


def test_unavailable_branch_returns_to_media_menu(capsys):
    audio_only = dict(INFO, formats=[INFO["formats"][1]])
    with patch.object(cli, "inspect_tools", return_value=CAPS), patch.object(cli, "fetch_metadata", return_value=audio_only), patch.object(cli, "download", side_effect=save_download), patch("builtins.input", side_effect=["video", "audio", "wav"]):
        assert cli.main([URL]) == 0
    output = capsys.readouterr().out
    assert "Choose audio instead" in output
    assert output.count("Media type") == 2


def test_no_compatible_formats_fails(capsys):
    caps = Capabilities("ffmpeg", "ffprobe", "deno", frozenset(), frozenset(), frozenset())
    with patch.object(cli, "inspect_tools", return_value=caps), patch.object(cli, "fetch_metadata", return_value=INFO), patch("builtins.input", return_value="video"):
        assert cli.main([URL]) == 1
    assert "No achievable video formats" in capsys.readouterr().err


@pytest.mark.parametrize("arguments,kind,extension,quality", [
    (["--format=mp3", "--bitrate=192"], "audio", "mp3", 192),
    (["--format", "mp3", "--bitrate", "192"], "audio", "mp3", 192),
    (["--format=MP3", "--bitrate=192"], "audio", "mp3", 192),
    (["--format=mp4", "--resolution=1080"], "video", "mp4", 1080),
    (["--format", "mp4", "--resolution", "1080"], "video", "mp4", 1080),
    (["--format=mkv", "--resolution=1080"], "video", "mkv", 1080),
    (["--format=m4a", "--bitrate=192"], "audio", "m4a", 192),
    (["--format=opus", "--bitrate=128"], "audio", "opus", 128),
    (["--format=wav"], "audio", "wav", None),
    (["--format=flac"], "audio", "flac", None),
    (["-f", "mp3", "-b", "192"], "audio", "mp3", 192),
    (["-f", "mp4", "-r", "1080"], "video", "mp4", 1080),
    (["--format=mp3", "-b", "192"], "audio", "mp3", 192),
    (["--format=mp3", "-b192"], "audio", "mp3", 192),
    (["--format=mp4", "-r", "1080"], "video", "mp4", 1080),
    (["--format=mp4", "-r1080"], "video", "mp4", 1080),
    (["--audio"], "audio", "mp3", 192),
    (["--audio", "-b", "256"], "audio", "mp3", 256),
    (["--audio", "--bitrate=128"], "audio", "mp3", 128),
    (["--audio", "--format=m4a"], "audio", "m4a", 192),
    (["--audio", "--format=wav"], "audio", "wav", None),
    (["--audio", "--format=flac"], "audio", "flac", None),
    (["--video"], "video", "mp4", 1080),
    (["--video", "-r", "1080"], "video", "mp4", 1080),
    (["--video", "--format=mkv"], "video", "mkv", 1080),
])
def test_explicit_arguments_download_exact_quality_without_input(arguments, kind, extension, quality, capsys):
    info = dict(INFO, formats=[*INFO["formats"], dict(INFO["formats"][0], format_id="hd", height=1080)])
    saved = Path.home() / "Downloads" / f"Channel - Clip - gFZhuyXWHR0.{extension}"
    saved.parent.mkdir(parents=True)
    saved.write_bytes(b"local test media")
    with patch.object(cli, "inspect_tools", return_value=CAPS), patch.object(cli, "fetch_metadata", return_value=info), patch.object(cli, "download", return_value=saved) as download, patch("builtins.input", side_effect=AssertionError("Unexpected prompt")) as input_mock:
        assert cli.main([URL, *arguments]) == 0
    selection = download.call_args.args[1]
    assert selection.kind == kind and selection.extension == extension
    assert (selection.height if kind == "video" else selection.bitrate) == quality
    assert selection.sources[0]["format_id"] == ("hd" if kind == "video" else "a")
    input_mock.assert_not_called()
    output = capsys.readouterr().out
    assert "Media type" not in output and "Output format" not in output and "Choose:" not in output
    assert f"Saved: {saved}" in output


@pytest.mark.parametrize("arguments,message", [
    (["--bitrate=192"], "require --format"),
    (["--resolution=1080"], "require --format"),
    (["--format=mp3"], "requires --bitrate"),
    (["--format=mp4"], "requires --resolution"),
    (["--format=mp3", "--resolution=1080"], "only valid for video"),
    (["--format=mp4", "--bitrate=192"], "only valid for audio"),
    (["--format=wav", "--bitrate=192"], "does not accept --bitrate"),
    (["--format=flac", "--bitrate=192"], "does not accept --bitrate"),
    (["--format=unknown", "--bitrate=192"], "invalid choice"),
    (["--format=mp3", "--bitrate=191"], "requires --bitrate"),
    (["--format=mp3", "--bitrate=0"], "requires --bitrate"),
    (["--format=mp3", "--bitrate=-1"], "requires --bitrate"),
    (["--format=mp3", "--bitrate=192k"], "invalid int value"),
    (["--format=mp3", "--bitrate=192.5"], "invalid int value"),
    (["--format=mp4", "--resolution=0"], "positive height"),
    (["--format=mp4", "--resolution=-1080"], "positive height"),
    (["--format=mp4", "--resolution=1080p"], "positive height"),
    (["--format=mp4", "--resolution=1080P"], "positive height"),
    (["--format=mp4", "--resolution=1080.5"], "positive height"),
    (["--format=mp4", "--resolution=1080i"], "positive height"),
    (["--format=mp3", "--bitrate=192", "--resolution=1080"], "not allowed with argument"),
    (["--audio", "--video"], "not allowed with argument"),
    (["--audio", "--format=mp4"], "requires an audio output format"),
    (["--video", "--format=mp3"], "requires a video output format"),
    (["--audio", "-r", "1080"], "only valid for video"),
    (["--video", "-b", "192"], "only valid for audio"),
    (["--audio", "--format=wav", "-b", "192"], "does not accept --bitrate"),
    (["--audio", "-b", "0"], "requires --bitrate"),
    (["--video", "-r", "1080p"], "positive height"),
    (["-b", "192"], "require --format"),
    (["-r", "1080"], "require --format"),
])
def test_invalid_flags_fail_before_network_or_prompts(arguments, message, capsys):
    with patch.object(cli, "inspect_tools") as inspect, patch("builtins.input", side_effect=AssertionError("Unexpected prompt")) as input_mock, patch.object(cli, "download") as download:
        assert cli.main([URL, *arguments]) == 2
    output = capsys.readouterr()
    assert message in output.err
    assert "Saved:" not in output.out
    input_mock.assert_not_called()
    inspect.assert_not_called()
    download.assert_not_called()


@pytest.mark.parametrize("arguments,caps,message", [
    (["--format=mp4", "--resolution=1080"], CAPS, "selected quality is not available"),
    (["--format=mp3", "--bitrate=192"],
     Capabilities("ffmpeg", "ffprobe", "deno", CAPS.encoders - {"libmp3lame"}, CAPS.decoders, CAPS.muxers),
     "mp3 format is not available"),
    (["--format=webm", "--resolution=360"], CAPS, "webm format is not available"),
    (["--video", "-r", "1080"], CAPS, "selected quality is not available"),
    (["--audio"],
     Capabilities("ffmpeg", "ffprobe", "deno", CAPS.encoders - {"libmp3lame"}, CAPS.decoders, CAPS.muxers),
     "mp3 format is not available"),
    (["--video"],
     Capabilities("ffmpeg", "ffprobe", "deno", CAPS.encoders, CAPS.decoders, CAPS.muxers - {"mp4"}),
     "mp4 format is not available"),
])
def test_unavailable_explicit_requests_never_fallback_or_prompt(arguments, caps, message, capsys):
    with patch.object(cli, "inspect_tools", return_value=caps), patch.object(cli, "fetch_metadata", return_value=INFO), patch.object(cli, "download") as download, patch("builtins.input", side_effect=AssertionError("Unexpected prompt")) as input_mock:
        assert cli.main([URL, *arguments]) == 1
    output = capsys.readouterr()
    assert message in output.err
    assert "Saved:" not in output.out
    input_mock.assert_not_called()
    download.assert_not_called()


@pytest.mark.parametrize("heights,arguments,expected", [
    ([360, 1080, 720, 2160], ["--video"], 1080),
    ([2160, 360, 720], ["--video"], 720),
    ([360], ["--video"], 360),
    ([1080], ["--video"], 1080),
    ([720, 2160], ["--video", "-r", "720"], 720),
    ([720, 2160], ["--video", "--format=mkv"], 720),
])
def test_video_shortcut_selects_highest_compatible_height_under_default(heights, arguments, expected, capsys):
    video = INFO["formats"][0]
    info = dict(INFO, formats=[
        *(dict(video, height=height, format_id=f"v{height}") for height in heights),
        INFO["formats"][1],
    ])
    with patch.object(cli, "inspect_tools", return_value=CAPS), patch.object(cli, "fetch_metadata", return_value=info), patch.object(cli, "download", side_effect=save_download) as download, patch("builtins.input", side_effect=AssertionError("Unexpected prompt")) as input_mock:
        assert cli.main([URL, *arguments]) == 0
    selection = download.call_args.args[1]
    assert selection.height == expected
    assert selection.sources[0]["height"] == expected
    assert selection.kind == "video"
    input_mock.assert_not_called()
    assert "Choose:" not in capsys.readouterr().out


def test_video_shortcut_rejects_sources_only_above_default(capsys):
    info = dict(INFO, formats=[
        dict(INFO["formats"][0], height=1440), INFO["formats"][1],
    ])
    with patch.object(cli, "inspect_tools", return_value=CAPS), patch.object(cli, "fetch_metadata", return_value=info), patch.object(cli, "download") as download, patch("builtins.input", side_effect=AssertionError("Unexpected prompt")) as input_mock:
        assert cli.main([URL, "--video"]) == 1
    output = capsys.readouterr()
    assert "at or below 1080" in output.err
    assert "Saved:" not in output.out
    download.assert_not_called()
    input_mock.assert_not_called()


@pytest.mark.parametrize("arguments", [
    ["--failures", "2025-02-29"],
    ["--failures", "2025-2-03"],
    ["--failures", "not-a-date"],
    ["--failures", "2025-12-31", URL],
    ["--failures", "2025-12-31", "--resume"],
    ["--failures", "2025-12-31", "--audio"],
    ["--failures", "2025-12-31", "--format=wav"],
    ["--failures", "2025-12-31", "--bitrate=192"],
    ["--failures", "2025-12-31", "--resolution=1080"],
])
def test_failures_invalid_or_mixed_arguments_fail_before_tools(arguments, capsys):
    with patch.object(cli, "inspect_tools") as inspect, patch.object(cli, "fetch_metadata") as fetch, patch.object(cli, "download") as download:
        assert cli.main(arguments) == 2
    assert capsys.readouterr().err
    inspect.assert_not_called()
    fetch.assert_not_called()
    download.assert_not_called()


def test_failures_report_selects_local_calendar_day_without_network(capsys):
    day = date(2025, 11, 12)
    start = datetime.combine(day, time.min).timestamp()
    end = datetime.combine(day + timedelta(days=1), time.min).timestamp()
    shared = storage.SharedLog(storage.shared_log_path())
    for timestamp, code, reason in [
        (start - 0.001, "http_error", "previous day"),
        (start, "http_error", "request failed at midnight"),
        (end - 0.001, "item_failed", "last item failed"),
        (end, "run_stopped", "next day"),
    ]:
        shared.append_event(
            code=code, run_id="report-run", job_id="report-job",
            item_key="1:gFZhuyXWHR0", owner="test-owner", phase="media",
            http_status=429 if code == "http_error" else None,
            detail=reason, ts_utc=timestamp,
        )
    with patch.object(cli, "inspect_tools") as inspect, patch.object(cli, "fetch_metadata") as fetch, patch.object(cli, "download") as download:
        assert cli.main(["--failures", day.isoformat()]) == 0
    output = capsys.readouterr()
    assert not output.err
    assert output.out.splitlines()[0] == "timestamp\towner\trun\tjob\titem\tphase\tstatus\treason\tretry_at"
    rows = [line.split("\t") for line in output.out.splitlines()[1:] if "\t" in line]
    assert len(rows) == 2
    assert all(len(row) == 9 for row in rows)
    assert all(row[1:6] == ["test-owner", "report-run", "report-job", "1:gFZhuyXWHR0", "media"] for row in rows)
    assert rows[0][7] == "request failed at midnight"
    assert rows[1][7] == "last item failed"
    assert "previous day" not in output.out and "next day" not in output.out
    inspect.assert_not_called()
    fetch.assert_not_called()
    download.assert_not_called()


@pytest.mark.parametrize("arguments,day", [
    (["--failures"], date.today().isoformat()),
    (["--failures", "2025-11-12"], "2025-11-12"),
])
def test_failures_empty_history_does_not_require_tools(arguments, day, capsys):
    storage.SharedLog(storage.shared_log_path())
    with patch.object(cli, "inspect_tools") as inspect, patch.object(cli, "fetch_metadata") as fetch:
        assert cli.main(arguments) == 0
    assert f"No failures recorded for {day}." in capsys.readouterr().out
    inspect.assert_not_called()
    fetch.assert_not_called()


def test_failures_missing_database_is_not_an_empty_history(monkeypatch, tmp_path, capsys):
    missing = tmp_path / "unprovisioned" / "ytdl.sqlite3"
    monkeypatch.setattr(storage, "shared_log_path", lambda: missing)
    with patch.object(cli, "inspect_tools") as inspect, patch.object(cli, "fetch_metadata") as fetch:
        assert cli.main(["--failures", "2025-11-12"]) == 1
    output = capsys.readouterr()
    assert str(missing) in output.err
    assert "No failures recorded" not in output.out
    inspect.assert_not_called()
    fetch.assert_not_called()
