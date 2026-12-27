from concurrent.futures import CancelledError, ThreadPoolExecutor
import json
from pathlib import Path
from subprocess import CalledProcessError, TimeoutExpired
from threading import Event, Lock
from unittest.mock import MagicMock, patch

import pytest
from yt_dlp.utils import DownloadError

from ytdl import backend, transport
from ytdl.models import AppError, Capabilities, Selection

ID = "gFZhuyXWHR0"


@pytest.fixture
def caps():
    return Capabilities("ffmpeg", "ffprobe", "deno", frozenset(), frozenset(), frozenset())


@pytest.fixture
def metadata():
    return {"id": ID, "title": "Clip", "channel": "Channel", "formats": [
        {"format_id": "v", "url": "https://example.test/video", "ext": "mp4", "height": 360,
         "vcodec": "avc1.64001e", "acodec": "none"},
        {"format_id": "a", "url": "https://example.test/audio", "ext": "m4a",
         "vcodec": "none", "acodec": "mp4a.40.2"},
    ]}


@pytest.mark.parametrize("value", [
    f"https://www.youtube.com/watch?v={ID}", f"http://youtube.com/watch?v={ID}&list=PL123",
    f"https://music.youtube.com/watch?v={ID}", f"https://m.youtube.com/shorts/{ID}",
    f"https://youtube.com/embed/{ID}", f"https://youtube.com/live/{ID}",
    f"https://youtu.be/{ID}?si=tracking", f"https://www.youtu.be/{ID}/",
    f"https://www.youtube.com:443/watch?v={ID}",
])
def test_normalizes_only_explicit_videos(value):
    assert backend.normalize_url(value) == f"https://www.youtube.com/watch?v={ID}"


@pytest.mark.parametrize("value", [
    "invalid", "https://youtube.com/@channel",
    f"https://youtube.com.evil.test/watch?v={ID}", f"https://evil.test/youtube.com/watch?v={ID}",
    f"ftp://youtube.com/watch?v={ID}", f"https://user@youtube.com/watch?v={ID}",
    f"https://youtube.com:81/watch?v={ID}", f"https://youtube.com:bad/watch?v={ID}",
    f"https://youtu.be/{ID}/extra", "https://youtube.com/watch?v=short",
    f"https://youtube.com/watch?v={ID}&v={ID}", "https://[invalid/watch?v=bad",
])
def test_rejects_invalid_urls(value):
    with pytest.raises(AppError, match="YouTube video URL"):
        backend.normalize_url(value)


@pytest.mark.parametrize("missing", ["ffmpeg", "ffprobe", "deno"])
def test_missing_dependency_is_actionable(missing):
    with patch.object(backend.shutil, "which", side_effect=lambda name: None if name == missing else name):
        with pytest.raises(AppError, match=missing):
            backend.inspect_tools()


def test_parses_ffmpeg_capability_tables():
    tables = ["Encoders:\n A....D aac AAC\n A..... libmp3lame MP3\n V..... libx264 H264\n", 
              "Decoders:\n A....D aac AAC\n A....D opus Opus\n",
              "File formats:\n  E mp4 MP4\n  E matroska,webm MKV\n"]
    with patch.object(backend.shutil, "which", side_effect=lambda name: name):
        with patch.object(backend.subprocess, "run", side_effect=[MagicMock(stdout=t) for t in tables]) as run:
            result = backend.inspect_tools()
    assert result.encoders == {"aac", "libmp3lame", "libx264"}
    assert result.decoders == {"aac", "opus"}
    assert result.muxers == {"mp4", "matroska", "webm"}
    assert run.call_count == 3


def test_capability_failure_is_not_ignored():
    with patch.object(backend.shutil, "which", return_value="tool"):
        with patch.object(backend.subprocess, "run", side_effect=CalledProcessError(1, "ffmpeg")):
            with pytest.raises(AppError, match="inspect FFmpeg"):
                backend.inspect_tools()


def test_extracts_once_without_downloading(caps, metadata, run_session):
    with patch.object(transport, "GuardedYoutubeDL") as factory:
        client = factory.return_value.__enter__.return_value
        client.extract_info.return_value = metadata
        assert backend.fetch_metadata("url", caps, session=run_session) == metadata
        client.extract_info.assert_called_once_with("url", download=False)
        opts = factory.call_args.args[0]
        assert opts["noplaylist"] and not opts["ignoreerrors"]
        assert opts["remote_components"] == []


@pytest.mark.parametrize("changes", [
    {"_type": "playlist"}, {"is_live": True}, {"live_status": "is_upcoming"},
    {"live_status": "post_live"}, {"availability": "needs_auth"},
    {"availability": "private"}, {"id": "bad"}, {"formats": []},
])
def test_rejects_unavailable_metadata(caps, metadata, changes, run_session):
    metadata.update(changes)
    with patch.object(transport, "GuardedYoutubeDL") as factory:
        factory.return_value.__enter__.return_value.extract_info.return_value = metadata
        with pytest.raises(AppError):
            backend.fetch_metadata("url", caps, session=run_session)


@pytest.mark.parametrize("result", [None, {}])
def test_missing_metadata(caps, result, run_session):
    with patch.object(transport, "GuardedYoutubeDL") as factory:
        factory.return_value.__enter__.return_value.extract_info.return_value = result
        with pytest.raises(AppError, match="single available video"):
            backend.fetch_metadata("url", caps, session=run_session)


def test_drm_and_storyboards_are_excluded(caps, metadata, run_session):
    metadata["formats"][0]["has_drm"] = True
    metadata["formats"].append({"format_id": "storyboard", "url": "https://example.test/image", "ext": "mhtml",
                                "vcodec": "none", "acodec": "none"})
    with patch.object(transport, "GuardedYoutubeDL") as factory:
        factory.return_value.__enter__.return_value.extract_info.return_value = metadata
        result = backend.fetch_metadata("url", caps, session=run_session)
    assert [f["format_id"] for f in result["formats"]] == ["a"]


@pytest.mark.parametrize("error", [DownloadError("unavailable"), OSError("network failed")])
def test_extraction_failure(caps, error, run_session):
    with patch.object(transport, "GuardedYoutubeDL") as factory:
        factory.return_value.__enter__.return_value.extract_info.side_effect = error
        with pytest.raises(AppError, match="Cannot retrieve video metadata"):
            backend.fetch_metadata("url", caps, session=run_session)


def fake_download(factory, *, fail=False, interrupt=False):
    def construct(opts, **kwargs):
        client = MagicMock()
        def process(info, download):
            if interrupt:
                raise KeyboardInterrupt
            if fail:
                raise DownloadError("network failed")
            path = Path(opts["outtmpl"].replace("%(ext)s", info["formats"][0]["ext"]))
            path.write_bytes(b"source")
            opts["progress_hooks"][0]({"status": "finished", "filename": str(path)})
            return info
        client.__enter__.return_value = client
        client.process_ie_result.side_effect = process
        return client
    factory.side_effect = construct


def fake_processor(command, report):
    Path(command[-1]).write_bytes(b"processed media")


def test_exact_streams_and_safe_publication(caps, metadata, tmp_path, run_session):
    selection = Selection("video", "mp4", 360, None, tuple(metadata["formats"]))
    metadata["requested_formats"] = [metadata["formats"][0]]
    messages = []
    with patch.object(transport, "GuardedYoutubeDL") as factory, patch.object(backend, "_run_processor", side_effect=fake_processor) as processor:
        fake_download(factory)
        result = backend.download(metadata, selection, tmp_path / "Downloads", caps, messages.append, session=run_session)
    assert result.name == f"Channel - Clip - {ID}.mp4"
    assert result.read_bytes() == b"processed media"
    assert list(result.parent.iterdir()) == [result]
    assert [call.args[0]["format"] for call in factory.call_args_list] == ["v", "a"]
    command = processor.call_args.args[0]
    assert command.count("-i") == 2
    assert "0:v:0" in command and "1:a:0" in command
    assert command[command.index("-c") + 1] == "copy"
    assert command.count("-threads") == 3
    assert all(command[index + 1] == "1" for index, value in enumerate(command) if value in {"-threads", "-filter_threads"})
    assert "Processing..." in messages
    assert metadata["requested_formats"]  # processing did not mutate the caller's selection


@pytest.mark.parametrize("failure", ["download", "processing", "publication", "interrupt"])
def test_failures_leave_no_incomplete_file(caps, metadata, tmp_path, failure, run_session):
    selection = Selection("video", "mp4", 360, None, tuple(metadata["formats"]))
    with patch.object(transport, "GuardedYoutubeDL") as factory, patch.object(backend, "_run_processor", side_effect=fake_processor), patch.object(backend, "publish_file", wraps=backend.publish_file) as publish:
        fake_download(factory, fail=failure == "download", interrupt=failure == "interrupt")
        if failure == "processing":
            backend._run_processor.side_effect = AppError("FFmpeg processing failed")
        if failure == "publication":
            publish.side_effect = AppError("Cannot publish")
        with pytest.raises(KeyboardInterrupt if failure == "interrupt" else AppError):
            backend.download(metadata, selection, tmp_path / "Downloads", caps, lambda _: None, session=run_session)
    assert list((tmp_path / "Downloads").iterdir()) == []


def test_unwritable_destination_fails_before_download(caps, metadata, tmp_path, run_session):
    destination = tmp_path / "not-a-directory"
    destination.write_text("keep")
    selection = Selection("video", "mp4", 360, None, tuple(metadata["formats"]))
    with patch.object(transport, "GuardedYoutubeDL") as factory:
        with pytest.raises(AppError, match="destination|download", check=lambda e: "not-a-directory" in str(e)):
            backend.download(metadata, selection, destination, caps, lambda _: None, session=run_session)
        factory.assert_not_called()
    assert destination.read_text() == "keep"


@pytest.mark.parametrize("extension,bitrate,codec,rate,channels,expected", [
    ("mp3", 320, "aac", 24000, 6, ["-ar", "48000", "-ac", "2"]),
    ("opus", 128, "aac", 44100, 2, ["-ar", "48000"]),
    ("wav", None, "pcm_s16le", 44100, 2, ["-c:a", "copy"]),
    ("flac", None, "flac", 44100, 2, ["-c:a", "copy"]),
    ("m4a", 192, "aac", 48000, 2, ["-b:a", "192k"]),
])
def test_audio_arguments(caps, metadata, tmp_path, extension, bitrate, codec, rate, channels, expected, run_session):
    selection = Selection("audio", extension, None, bitrate, (metadata["formats"][1],))
    probe = {"streams": [{"codec_name": codec, "sample_rate": str(rate), "channels": channels, "channel_layout": "5.1" if channels > 2 else "stereo"}]}
    rates = "48000 24000 16000 12000 8000" if extension == "opus" else "48000 44100 32000 24000 22050 16000 12000 11025 8000"
    encoder_help = f"Supported sample rates: {rates}\nSupported channel layouts: mono stereo\n"
    with patch.object(transport, "GuardedYoutubeDL") as factory, patch.object(backend, "_run_processor", side_effect=fake_processor) as processor, patch.object(backend.subprocess, "run", side_effect=[MagicMock(stdout=json.dumps(probe)), MagicMock(stdout=encoder_help, stderr="")]):
        fake_download(factory)
        result = backend.download(metadata, selection, tmp_path, caps, lambda _: None, session=run_session)
    command = processor.call_args.args[0]
    assert result.suffix == f".{extension}"
    assert "-vn" in command and "0:a:0" in command
    for i in range(0, len(expected), 2):
        assert command[command.index(expected[i]) + 1] == expected[i + 1]
    assert ("-b:a" in command) == (bitrate is not None)


def test_processor_failure_and_cancellation():
    with patch.object(backend.subprocess, "Popen") as popen:
        process = popen.return_value
        process.returncode = 1
        process.communicate.return_value = (None, "invalid media")
        with pytest.raises(AppError, match="invalid media"):
            backend._run_processor(["ffmpeg"], lambda _: None)
    with patch.object(backend.subprocess, "Popen") as popen:
        process = popen.return_value
        process.communicate.side_effect = [KeyboardInterrupt, (None, "")]
        with pytest.raises(KeyboardInterrupt):
            backend._run_processor(["ffmpeg"], lambda _: None)
        process.terminate.assert_called_once()
        assert process.communicate.call_count == 2


@pytest.mark.parametrize("url", [
    "https://www.youtube.com/playlist?list=PL123",
    "https://music.youtube.com/playlist?list=OLAK5uy_test&si=tracking",
    "https://m.youtube.com/playlist/?list=WL",
])
def test_normalizes_playlist_urls(url):
    normalized = backend.normalize_url(url)
    assert normalized.startswith("https://www.youtube.com/playlist?list=")
    assert "&" not in normalized
    assert backend.is_playlist_url(normalized)


@pytest.mark.parametrize("url", [
    "https://youtube.com/playlist", "https://youtube.com/playlist?list=",
    "https://youtube.com/playlist?list=PL1&list=PL2",
    "https://youtube.com/playlist?list=../unsafe",
    "https://youtube.com/playlist?list=" + "x" * 129,
    "https://youtu.be/playlist?list=PL123",
])
def test_invalid_playlist_urls_are_rejected(url):
    with pytest.raises(AppError, match="playlist URL"):
        backend.normalize_url(url)


def test_cancellation_during_processing_terminates_child():
    cancel = Event()
    with patch.object(backend.subprocess, "Popen") as popen:
        process = popen.return_value

        def communicate(timeout=None):
            if not cancel.is_set():
                cancel.set()
                raise TimeoutExpired("ffmpeg", timeout)
            return None, ""

        process.communicate.side_effect = communicate
        with pytest.raises(CancelledError):
            backend._run_processor(["ffmpeg"], lambda _: None, cancel=cancel)
        process.terminate.assert_called_once()
        assert process.communicate.call_count == 2


def test_pre_cancelled_download_creates_no_files(caps, metadata, tmp_path, run_session):
    cancel = Event()
    cancel.set()
    selection = Selection("video", "mp4", 360, None, tuple(metadata["formats"]))
    with patch.object(transport, "GuardedYoutubeDL") as factory:
        with pytest.raises(CancelledError):
            backend.download(metadata, selection, tmp_path / "Downloads", caps, lambda _: None, cancel=cancel, session=run_session)
    factory.assert_not_called()
    assert not (tmp_path / "Downloads").exists()


def test_parallel_downloads_serialize_cpu_processing(caps, metadata, tmp_path, run_session):
    state = {"active": 0, "peak": 0, "ready": 0}
    lock = Lock()
    both_ready = Event()
    release = Event()
    selection = Selection("video", "mp4", 360, None, tuple(metadata["formats"]))

    def report(message):
        if message == "Processing...":
            with lock:
                state["ready"] += 1
                if state["ready"] == 2:
                    both_ready.set()

    def process(command, report):
        with lock:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
        try:
            assert release.wait(2), "processing was never released"
            Path(command[-1]).write_bytes(b"processed")
        finally:
            with lock:
                state["active"] -= 1

    with patch.object(transport, "GuardedYoutubeDL") as factory, patch.object(backend, "_run_processor", side_effect=process):
        fake_download(factory)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(backend.download, metadata, selection, tmp_path / str(index), caps, report, session=run_session) for index in range(2)]
            try:
                assert both_ready.wait(2), "both downloads should finish before processing is released"
            finally:
                release.set()
            outputs = [future.result(timeout=2) for future in futures]
    assert state["peak"] == 1
    assert all(path.read_bytes() == b"processed" for path in outputs)
    assert not list(tmp_path.glob("**/.ytdl-*"))


def test_cancellation_while_waiting_for_processing_slot(caps, metadata, tmp_path, run_session):
    cancel = Event()
    ready = Event()
    selection = Selection("video", "mp4", 360, None, tuple(metadata["formats"]))
    with patch.object(transport, "GuardedYoutubeDL") as factory, patch.object(backend, "_run_processor") as processor:
        fake_download(factory)
        with backend._PROCESSING:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(
                    backend.download, metadata, selection, tmp_path / "media", caps,
                    lambda message: ready.set() if message == "Processing..." else None,
                    cancel=cancel, session=run_session,
                )
                try:
                    assert ready.wait(2)
                finally:
                    cancel.set()
                with pytest.raises(CancelledError):
                    future.result(timeout=2)
        processor.assert_not_called()
    assert list((tmp_path / "media").iterdir()) == []
