"""Real CLI/HTTP/FFmpeg checks; only YouTube metadata extraction is substituted."""

from contextlib import contextmanager
import errno
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import pty
import re
import select
import shutil
import subprocess
import sys
from threading import Thread
from time import monotonic

import pytest

ID = "testclip001"
SECOND_ID = "testclip002"
PLAYLIST_URL = "https://www.youtube.com/playlist?list=PL_silent_fixture"


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


@pytest.fixture(scope="module")
def media_server(tmp_path_factory):
    for name in ("ffmpeg", "ffprobe", "deno"):
        assert shutil.which(name), f"Integration tests require {name} on PATH"
    root = tmp_path_factory.mktemp("media")
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
        "color=c=blue:s=320x180:r=10:d=1", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an", str(root / "video.mp4"),
    ], check=True, timeout=10)
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
        "color=c=blue:s=1920x1080:r=2:d=1", "-c:v", "libx264", "-preset", "ultrafast",
        "-pix_fmt", "yuv420p", "-an", str(root / "video1080.mp4"),
    ], check=True, timeout=10)
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
        "anullsrc=r=44100:cl=stereo", "-t", "1", "-c:a", "aac", str(root / "audio.m4a"),
    ], check=True, timeout=10)
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root)))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        yield {"id": ID, "title": "Silent Clip", "channel": "Tést% Creator", "duration": 1,
               "extractor": "youtube", "extractor_key": "Youtube", "webpage_url": f"https://www.youtube.com/watch?v={ID}",
               "formats": [
                   {"format_id": "v", "url": f"{base}/video.mp4", "ext": "mp4", "protocol": "http", "vcodec": "avc1.64000c", "acodec": "none", "height": 180, "width": 320, "fps": 10},
                   {"format_id": "hd", "url": f"{base}/video1080.mp4", "ext": "mp4", "protocol": "http", "vcodec": "avc1", "acodec": "none", "height": 1080, "width": 1920, "fps": 2},
                   {"format_id": "a", "url": f"{base}/audio.m4a", "ext": "m4a", "protocol": "http", "vcodec": "none", "acodec": "mp4a.40.2", "asr": 44100, "audio_channels": 2},
               ]}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@contextmanager
def terminal(command, environment):
    master, slave = pty.openpty()
    process = subprocess.Popen(command, stdin=slave, stdout=slave, stderr=slave, env=environment, start_new_session=True)
    os.close(slave)
    try:
        yield master, process
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=3)
        os.close(master)


def drive_cli(environment, answers, arguments=(), *, url=None, expected_status=0):
    executable = Path(sys.executable).parent / "ytdl"
    assert executable.is_file(), "Install the package into the test environment first"
    with terminal([str(executable), url or f"https://www.youtube.com/watch?v={ID}", *arguments], environment) as (master, process):
        transcript = bytearray()
        deadline = monotonic() + 20
        cursor = 0

        def receive():
            remaining = deadline - monotonic()
            assert remaining > 0, f"Terminal timed out:\n{transcript.decode(errors='replace')}"
            readable, _, _ = select.select([master], [], [], remaining)
            assert readable, f"No terminal output:\n{transcript.decode(errors='replace')}"
            try:
                block = os.read(master, 65536)
            except OSError as exc:
                if exc.errno == errno.EIO:
                    return False
                raise
            transcript.extend(block)
            return bool(block)

        for answer in answers:
            while b"Choose: " not in transcript[cursor:]:
                assert receive(), transcript.decode(errors="replace")
            cursor = transcript.index(b"Choose: ", cursor) + len(b"Choose: ")
            os.write(master, answer.encode() + b"\n")
        while receive():
            if arguments:
                assert b"Choose: " not in transcript, "Noninteractive invocation requested input"
        process.wait(timeout=3)
        output = transcript.decode(errors="replace")
        assert process.returncode == expected_status, output
        if expected_status == 0:
            assert "Saved:" in output, output
        return output


@pytest.fixture
def isolated_cli(tmp_path, media_server):
    home = tmp_path / "home"
    home.mkdir()
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    metadata = tmp_path / "metadata.json"
    metadata.write_text(json.dumps(media_server), encoding="utf-8")
    (hooks / "sitecustomize.py").write_text(
        "import json, os\n"
        "from contextlib import contextmanager\n"
        "from urllib.parse import parse_qs, urlsplit\n"
        "from ytdl import backend, playlists\n"
        "from ytdl.models import AppError\n"
        "def payload():\n"
        "    with open(os.environ['YTDL_TEST_METADATA'], encoding='utf-8') as f:\n"
        "        return json.load(f)\n"
        "def fixture_metadata(url, capabilities):\n"
        "    data = payload()\n"
        "    if 'playlist' not in data:\n"
        "        return data\n"
        "    if data['playlist'].get('_test_error'):\n"
        "        raise AssertionError('Private playlist fetched video metadata')\n"
        "    video_id = parse_qs(urlsplit(url).query)['v'][0]\n"
        "    info = data['videos'][video_id]\n"
        "    if info.get('_test_error'):\n"
        "        raise AppError(info['_test_error'])\n"
        "    return info\n"
        "@contextmanager\n"
        "def fixture_playlist(url, capabilities):\n"
        "    info = payload()['playlist']\n"
        "    if info.get('_test_error'):\n"
        "        raise AppError(info['_test_error'])\n"
        "    info['entries'] = iter(info['entries'])\n"
        "    yield info\n"
        "backend.fetch_metadata = fixture_metadata\n"
        "playlists.open_playlist = fixture_playlist\n", encoding="utf-8",
    )
    environment = dict(os.environ, HOME=str(home), PYTHONPATH=str(hooks), YTDL_TEST_METADATA=str(metadata), PYTHONUNBUFFERED="1")
    return environment, home / "Downloads"


@pytest.mark.parametrize("kind,extension,quality", [
    ("video", "mp4", "180p"), ("video", "mkv", "180p"),
    ("audio", "mp3", "128 kbps"), ("audio", "wav", None),
    ("audio", "m4a", "192 kbps"), ("audio", "flac", None), ("audio", "opus", "128 kbps"),
])
def test_installed_cli_downloads_and_processes_real_media(isolated_cli, kind, extension, quality):
    environment, destination = isolated_cli
    answers = ["invalid", kind, extension] + ([quality] if quality else [])
    output = drive_cli(environment, answers)
    expected = destination / f"Tést% Creator - Silent Clip - {ID}.{extension}"
    assert expected.is_file()
    assert f"Saved: {expected}" in output
    assert "Invalid selection" in output
    assert output.index("Media type") < output.index("Output format") < output.index("Processing...") < output.index("Saved:")
    assert not list(destination.glob(".ytdl-*"))
    result = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(expected)], capture_output=True, text=True, check=True, timeout=5)
    info = json.loads(result.stdout)
    streams = info["streams"]
    audio = [s for s in streams if s["codec_type"] == "audio"]
    assert len(audio) == 1
    if kind == "video":
        video = [s for s in streams if s["codec_type"] == "video"]
        assert len(video) == 1 and video[0]["height"] == 180
        assert video[0]["codec_name"] == "h264"
        if extension == "mp4":
            assert "mp4" in info["format"]["format_name"]
        else:
            assert "matroska" in info["format"]["format_name"]
        original = expected.read_bytes()
        repeat = drive_cli(environment, [kind, extension, quality])
        collision = expected.with_name(f"Tést% Creator - Silent Clip - {ID} (1).{extension}")
        assert f"Saved: {collision}" in repeat and collision.is_file()
        assert expected.read_bytes() == original
    else:
        assert all(s["codec_type"] != "video" for s in streams)
        assert "Video resolution" not in output
        if quality:
            assert "Audio bitrate" in output
        else:
            assert "Audio bitrate" not in output and "Bitrate selection does not apply" in output
        if extension == "mp3":
            assert audio[0]["codec_name"] == "mp3"
            assert abs(int(audio[0]["bit_rate"]) - 128000) <= 1000
        elif extension == "wav":
            assert audio[0]["codec_name"].startswith("pcm_")
        elif extension == "opus":
            assert audio[0]["codec_name"] == "opus" and audio[0]["sample_rate"] == "48000"
        elif extension == "m4a":
            assert audio[0]["codec_name"] == "aac" and "mp4" in info["format"]["format_name"]
        else:
            assert audio[0]["codec_name"] == "flac"
    assert not list(destination.glob(".ytdl-*"))


@pytest.mark.parametrize("arguments,extension,height,bitrate,lower_only", [
    (["--format=mp3", "--bitrate=192"], "mp3", None, 192, False),
    (["--format=mp4", "--resolution=1080"], "mp4", 1080, None, False),
    (["-f", "mp3", "-b", "192"], "mp3", None, 192, False),
    (["-f", "mp4", "-r", "1080"], "mp4", 1080, None, False),
    (["--audio"], "mp3", None, 192, False),
    (["--audio", "-b", "256"], "mp3", None, 256, False),
    (["--video"], "mp4", 1080, None, False),
    (["--video"], "mp4", 180, None, True),
    (["--video", "-r", "180"], "mp4", 180, None, False),
])
def test_explicit_flags_download_real_media_without_prompts(isolated_cli, arguments, extension, height, bitrate, lower_only):
    environment, destination = isolated_cli
    if lower_only:
        metadata = Path(environment["YTDL_TEST_METADATA"])
        info = json.loads(metadata.read_text(encoding="utf-8"))
        info["formats"] = [source for source in info["formats"] if source.get("height", 0) < 1080]
        metadata.write_text(json.dumps(info), encoding="utf-8")
    output = drive_cli(environment, [], arguments)
    expected = destination / f"Tést% Creator - Silent Clip - {ID}.{extension}"
    assert f"Saved: {expected}" in output
    assert "Choose: " not in output and "Media type" not in output and "Output format" not in output
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(expected)],
        capture_output=True, text=True, check=True, timeout=5,
    )
    info = json.loads(result.stdout)
    audio = [s for s in info["streams"] if s["codec_type"] == "audio"]
    video = [s for s in info["streams"] if s["codec_type"] == "video"]
    assert len(audio) == 1
    if extension == "mp3":
        assert not video and audio[0]["codec_name"] == "mp3"
        assert abs(int(audio[0]["bit_rate"]) - bitrate * 1000) <= 1000
    else:
        assert len(video) == 1 and video[0]["height"] == height
        assert "mp4" in info["format"]["format_name"]
    assert not list(destination.glob(".ytdl-*"))


@pytest.fixture
def playlist_cli(isolated_cli):
    environment, destination = isolated_cli
    metadata = Path(environment["YTDL_TEST_METADATA"])
    original = json.loads(metadata.read_text(encoding="utf-8"))
    videos = {}
    for video_id, suffix in ((ID, "One"), (SECOND_ID, "Two")):
        info = dict(original)
        info.update(
            id=video_id,
            title=f"Silent Clip {suffix}",
            artist="Fixture Artist",
            track=f"Silent Track {suffix}",
            webpage_url=f"https://www.youtube.com/watch?v={video_id}",
        )
        if video_id == SECOND_ID:
            info["formats"] = [source for source in info["formats"] if source.get("height", 0) < 1080]
        videos[video_id] = info
    payload = {
        "playlist": {
            "_type": "playlist",
            "id": "PL_silent_fixture",
            "title": "Silent Local Playlist",
            "availability": "public",
            "entries": [{"_type": "url", "id": video_id, "ie_key": "Youtube"} for video_id in videos],
        },
        "videos": videos,
    }
    metadata.write_text(json.dumps(payload), encoding="utf-8")
    return environment, destination / payload["playlist"]["title"], payload


def write_playlist_payload(environment, payload):
    Path(environment["YTDL_TEST_METADATA"]).write_text(json.dumps(payload), encoding="utf-8")


def assert_playlist_files(destination, output, extension, *, heights=None, bitrate=None):
    expected = []
    for index, (video_id, suffix) in enumerate(((ID, "One"), (SECOND_ID, "Two"))):
        stem = (
            f"Fixture Artist - Silent Track {suffix}"
            if extension == "mp3"
            else f"Tést% Creator - Silent Clip {suffix}"
        )
        path = destination / f"{stem} - {video_id}.{extension}"
        expected.append(path)
        assert path.is_file(), output
        assert output.count(f"Saved: {path}") == 1, output
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
            capture_output=True, text=True, check=True, timeout=5,
        )
        info = json.loads(result.stdout)
        audio = [stream for stream in info["streams"] if stream["codec_type"] == "audio"]
        video = [stream for stream in info["streams"] if stream["codec_type"] == "video"]
        assert len(audio) == 1
        if extension == "mp3":
            assert not video
            assert audio[0]["codec_name"] == "mp3"
            assert abs(int(audio[0]["bit_rate"]) - bitrate * 1000) <= 1000
            assert info["format"]["format_name"] == "mp3"
        else:
            assert len(video) == 1
            assert video[0]["codec_name"] == "h264" and video[0]["height"] == heights[index]
            assert audio[0]["codec_name"] == "aac"
            assert "mp4" in info["format"]["format_name"]
    assert set(destination.iterdir()) == set(expected), "Unexpected output or leftover staging files"


def assert_playlist_summary(output, *, total, succeeded, failed):
    for label, count in (("total", total), ("downloaded", succeeded), ("failed", failed)):
        assert re.search(
            rf"(?:\b{label}\s*[:=]?\s*{count}\b|\b{count}\s+{label}\b)",
            output,
            re.IGNORECASE,
        ), output


@pytest.mark.parametrize("arguments,extension,heights,bitrate", [
    (["--audio"], "mp3", None, 192),
    (["--video"], "mp4", (1080, 180), None),
])
def test_playlist_flags_download_each_real_item(playlist_cli, arguments, extension, heights, bitrate):
    environment, destination, _ = playlist_cli
    output = drive_cli(environment, [], arguments, url=PLAYLIST_URL)
    assert "Choose: " not in output
    assert "Media type" not in output and "Output format" not in output
    assert_playlist_summary(output, total=2, succeeded=2, failed=0)
    assert_playlist_files(destination, output, extension, heights=heights, bitrate=bitrate)
    assert f"Download complete, media stored at {destination}\n" in output.replace("\r\n", "\n")
    assert set(destination.parent.iterdir()) == {destination}


@pytest.mark.parametrize("kind,extension,quality,heights,bitrate", [
    ("audio", "mp3", "128 kbps", None, 128),
    ("video", "mp4", "180p", (180, 180), None),
])
def test_interactive_playlist_prompts_once_and_applies_choice_to_all_items(
    playlist_cli, kind, extension, quality, heights, bitrate,
):
    environment, destination, _ = playlist_cli
    output = drive_cli(environment, [kind, extension, quality], url=PLAYLIST_URL)
    assert output.count("Media type") == 1, output
    assert output.count("Output format") == 1, output
    assert output.count("Audio bitrate" if kind == "audio" else "Video resolution") == 1, output
    assert output.count("Choose: ") == 3, output
    assert output.index("Media type") < output.index("Output format") < output.index("Processing...")
    assert_playlist_summary(output, total=2, succeeded=2, failed=0)
    assert_playlist_files(destination, output, extension, heights=heights, bitrate=bitrate)
    assert f"Download complete, media stored at {destination}" in output


def test_private_playlist_stops_before_prompts_or_downloads(playlist_cli):
    environment, destination, payload = playlist_cli
    error = "Youtube playlist is private access, make sure playlist is public"
    payload["playlist"]["_test_error"] = error
    payload["playlist"]["availability"] = "private"
    write_playlist_payload(environment, payload)
    output = drive_cli(environment, [], url=PLAYLIST_URL, expected_status=1)
    assert f"Error: {error}" in output
    assert "Saved:" not in output and "Processing..." not in output and "Choose: " not in output
    assert "Download complete, media stored at" not in output
    assert not destination.exists()


def test_playlist_partial_failure_keeps_successful_real_downloads(playlist_cli):
    environment, destination, payload = playlist_cli
    private_id = "testclip003"
    payload["playlist"]["entries"].insert(1, {
        "_type": "url", "id": private_id, "ie_key": "Youtube", "availability": "private",
    })
    payload["videos"][private_id] = {"_test_error": "Video is private"}
    write_playlist_payload(environment, payload)
    output = drive_cli(environment, [], ["--audio"], url=PLAYLIST_URL, expected_status=1)
    assert "private" in output.casefold(), output
    assert "Choose: " not in output
    assert_playlist_summary(output, total=3, succeeded=2, failed=1)
    assert_playlist_files(destination, output, "mp3", bitrate=192)
    assert f"Partial download, media stored at {destination}" in output
    assert "Download complete, media stored at" not in output
