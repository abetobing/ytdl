"""Real CLI/HTTP/FFmpeg checks; only YouTube metadata extraction is substituted."""

from contextlib import contextmanager
from datetime import date, datetime, time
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
import signal
import sqlite3
import subprocess
import sys
from threading import Event, Lock, Thread
from time import monotonic
from urllib.request import urlopen

import pytest

ID = "testclip001"
SECOND_ID = "testclip002"
PLAYLIST_URL = "https://www.youtube.com/playlist?list=PL_silent_fixture"

# Only initial YouTube metadata/listing, storage roots, and time are replaced.
# All media requests still go through the production guarded yt-dlp transport.
CLI_HOOKS = r'''
import atexit
import json
import os
from pathlib import Path
from threading import Lock
import time
from urllib.parse import parse_qs, urlsplit

from yt_dlp.utils import DownloadError
from ytdl import backend, storage, transport
from ytdl.models import AppError
from ytdl.session import RunSession

storage.shared_log_path = lambda: Path(os.environ["YTDL_TEST_SHARED"])
storage.private_state_path = lambda: Path(os.environ["YTDL_TEST_PRIVATE"])

clock_path = Path(os.environ["YTDL_TEST_CLOCK"])
clock = json.loads(clock_path.read_text()) if clock_path.exists() else {
    "wall": time.time(), "mono": 0.0, "waited": 0.0,
}
clock_lock = Lock()

def save_clock():
    temporary = clock_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(clock))
    temporary.replace(clock_path)

atexit.register(save_clock)
save_clock()
original_init = RunSession.__init__

def fixture_init(self, shared, journal, job, **kwargs):
    shared.now = lambda: clock["wall"]
    def wait(event, seconds):
        if os.environ.get("YTDL_TEST_REAL_WAIT"):
            return event.wait(seconds)
        if event.is_set():
            return True
        with clock_lock:
            clock["wall"] += seconds
            clock["mono"] += seconds
            clock["waited"] += seconds
            save_clock()
        return event.is_set()
    kwargs.update(now=lambda: clock["wall"], monotonic=lambda: clock["mono"], wait=wait)
    original_init(self, shared, journal, job, **kwargs)

RunSession.__init__ = fixture_init

def payload():
    with open(os.environ["YTDL_TEST_METADATA"], encoding="utf-8") as source:
        return json.load(source)

def fixture_metadata(url, capabilities, *, session):
    session.checkpoint()
    data = payload()
    if "playlist" not in data:
        return data
    if data["playlist"].get("_test_error"):
        raise AssertionError("Private playlist fetched video metadata")
    video_id = parse_qs(urlsplit(url).query)["v"][0]
    info = data["videos"][video_id]
    if info.get("_test_error"):
        raise AppError(info["_test_error"])
    return info

listing_attempts = 0

def fixture_extraction(self, url, *args, **kwargs):
    global listing_attempts
    data = payload()
    if "playlist" not in data:
        raise AssertionError("Unexpected extraction outside initial playlist listing")
    info = data["playlist"]
    if info.get("_test_error"):
        raise AppError(info["_test_error"])
    listing_attempts += 1
    with open(os.environ["YTDL_TEST_CLOCK"] + ".listings", "a") as log:
        log.write(str(listing_attempts) + "\n")
    entries = info["entries"]
    attempt = listing_attempts
    def listing():
        yield entries[0]
        if info.get("_test_late_bot") and (attempt == 1 or info.get("_test_repeat_bot")):
            if attempt == 1:
                assert os.read(int(os.environ["YTDL_TEST_LISTING_FD"]), 1) == b"1"
            raise DownloadError("YouTube is requiring a captcha challenge before playback")
        yield from entries[1:]
    info["entries"] = listing()
    return info

backend.fetch_metadata = fixture_metadata
transport.GuardedYoutubeDL.extract_info = fixture_extraction
'''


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
def terminal(command, environment, *, pass_fds=()):
    master, slave = pty.openpty()
    process = subprocess.Popen(command, stdin=slave, stdout=slave, stderr=slave, env=environment, start_new_session=True, pass_fds=pass_fds)
    os.close(slave)
    try:
        yield master, process
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=3)
        os.close(master)


def drive_cli(environment, answers, arguments=(), *, url=None, expected_status=0,
              on_output=None, pass_fds=(), expect_saved=True):
    executable = Path(sys.executable).parent / "ytdl"
    assert executable.is_file(), "Install the package into the test environment first"
    command = [str(executable), *([] if url is False else [url or f"https://www.youtube.com/watch?v={ID}"]), *arguments]
    with terminal(command, environment, pass_fds=pass_fds) as (master, process):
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
            if on_output is not None:
                on_output(transcript.decode(errors="replace"), process)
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
        if expected_status == 0 and expect_saved:
            assert "Saved:" in output, output
        return output


@pytest.fixture
def isolated_cli(tmp_path, media_server):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    metadata = tmp_path / "metadata.json"
    metadata.write_text(json.dumps(media_server), encoding="utf-8")
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o2770, exist_ok=True)
    shared.chmod(0o2770)
    database = shared / "ytdl.sqlite3"
    database.touch(mode=0o660)
    database.chmod(0o660)
    (hooks / "sitecustomize.py").write_text(CLI_HOOKS, encoding="utf-8")
    environment = dict(
        os.environ, HOME=str(home), PYTHONPATH=str(hooks),
        YTDL_TEST_METADATA=str(metadata), PYTHONUNBUFFERED="1",
        YTDL_TEST_SHARED=str(database), YTDL_TEST_PRIVATE=str(tmp_path / "private" / "resume.sqlite3"),
        YTDL_TEST_CLOCK=str(tmp_path / "clock.json"),
    )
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


@contextmanager
def scripted_media(environment, media_server, responses):
    """Serve real silent bytes after a deterministic sequence of HTTP responses."""
    audio_url = next(source["url"] for source in media_server["formats"] if source["format_id"] == "a")
    with urlopen(audio_url, timeout=3) as response:
        audio = response.read()
    requests = []
    lock = Lock()
    gates = [
        specification["gate"] for sequence in responses.values() for specification in sequence
        if specification.get("gate") is not None
    ]

    class Handler(QuietHandler):
        def do_GET(self):
            with lock:
                sequence = responses.setdefault(self.path, [])
                specification = sequence.pop(0) if sequence else {}
                clock = json.loads(Path(environment["YTDL_TEST_CLOCK"]).read_text())
                requests.append((self.path, clock["wall"]))
            gate = specification.get("gate")
            if gate is not None and not gate.wait(10):
                self.send_error(504, "Test driver did not release the response")
                return
            status = specification.get("status", 200)
            body = specification.get("body", audio if status == 200 else b"rate limited")
            self.send_response(status)
            self.send_header("Content-Type", specification.get("content_type", "audio/mp4"))
            self.send_header("Content-Length", str(len(body)))
            if "retry_after" in specification:
                self.send_header("Retry-After", specification["retry_after"])
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests
    finally:
        # Release handlers even when an assertion in the driver fails.
        for gate in gates:
            gate.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def use_audio_source(info, url):
    source = next(source for source in info["formats"] if source["format_id"] == "a")
    info["formats"] = [dict(source, url=url)]


def read_events(environment):
    with sqlite3.connect(environment["YTDL_TEST_SHARED"]) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute("SELECT * FROM events ORDER BY id")]


def assert_real_mp3(path):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)],
        capture_output=True, text=True, check=True, timeout=5,
    )
    streams = json.loads(result.stdout)["streams"]
    assert len(streams) == 1 and streams[0]["codec_name"] == "mp3"
    assert path.stat().st_size > 0


@pytest.mark.parametrize("blocking_response,expected_code,delay", [
    ({"status": 429, "retry_after": "600"}, "http_error", 600),
    ({"status": 200, "content_type": "text/html",
      "body": b"<html>Sign in to confirm you're not a bot</html>"}, "bot_check", 300),
])
def test_terminal_guard_recovers_once_with_real_media(
    isolated_cli, media_server, blocking_response, expected_code, delay,
):
    environment, destination = isolated_cli
    info = json.loads(Path(environment["YTDL_TEST_METADATA"]).read_text())
    with scripted_media(environment, media_server, {"/guarded.m4a": [blocking_response]}) as (base, requests):
        use_audio_source(info, f"{base}/guarded.m4a")
        write_playlist_payload(environment, info)
        output = drive_cli(environment, [], ["--audio"])
    assert [path for path, _ in requests] == ["/guarded.m4a", "/guarded.m4a"]
    assert requests[1][1] - requests[0][1] >= delay
    assert output.count("YouTube cooldown:") == 1
    assert output.count("Cooldown ended; retrying interrupted work once.") == 1
    assert output.count("Saved:") == 1
    saved = list(destination.glob("*.mp3"))
    assert len(saved) == 1
    assert_real_mp3(saved[0])
    events = read_events(environment)
    failures = [event for event in events if event["code"] == expected_code]
    assert len(failures) == 1
    starts = [event for event in events if event["code"] == "cooldown_started"]
    assert len(starts) == 1
    assert starts[0]["retry_at_utc"] - failures[0]["ts_utc"] >= delay
    assert json.loads(Path(environment["YTDL_TEST_CLOCK"]).read_text())["waited"] >= delay
    with sqlite3.connect(environment["YTDL_TEST_SHARED"]) as connection:
        generation, until = connection.execute("SELECT generation, until_utc FROM coordinator").fetchone()
    assert generation == 1 and until == starts[0]["retry_at_utc"]
    assert not list(destination.glob(".ytdl-*"))


def test_terminal_second_http_block_stops_without_success(isolated_cli, media_server):
    environment, destination = isolated_cli
    info = json.loads(Path(environment["YTDL_TEST_METADATA"]).read_text())
    block = {"status": 429, "retry_after": "600"}
    with scripted_media(environment, media_server, {"/blocked.m4a": [block, block]}) as (base, requests):
        use_audio_source(info, f"{base}/blocked.m4a")
        write_playlist_payload(environment, info)
        output = drive_cli(environment, [], ["--audio"], expected_status=1)
    assert len(requests) == 2
    assert requests[1][1] - requests[0][1] >= 600
    assert "YouTube blocking recurred after cooldown; download stopped." in output
    assert "Saved:" not in output and "Download complete" not in output
    assert not list(destination.glob("*.mp3"))
    assert not list(destination.glob(".ytdl-*"))
    events = read_events(environment)
    assert len([event for event in events if event["code"] == "http_error"]) == 2
    assert any(event["code"] == "run_stopped" for event in events)
    assert json.loads(Path(environment["YTDL_TEST_CLOCK"]).read_text())["waited"] == 600


def test_terminal_failures_needs_no_url_tools_or_network(isolated_cli):
    from ytdl.storage import SharedLog

    environment, destination = isolated_cli
    today = date.today()
    timestamp = datetime.combine(today, time(12)).timestamp()
    shared = SharedLog(Path(environment["YTDL_TEST_SHARED"]))
    shared.append_event(
        code="http_error", run_id="terminal-report", phase="media", http_status=429,
        detail="HTTP 429", ts_utc=timestamp,
    )
    # Metadata access would fail, and no executable discovery can succeed.
    Path(environment["YTDL_TEST_METADATA"]).unlink()
    environment["PATH"] = str(destination / "no-tools")
    output = drive_cli(
        environment, [], ["--failures", today.isoformat()], url=False, expect_saved=False,
    )
    assert "timestamp\towner\trun\tjob\titem\tphase\tstatus\treason\tretry_at" in output
    assert "terminal-report" in output and "429" in output
    assert "Saved:" not in output and "Processing..." not in output
    assert not destination.exists()
    assert not Path(environment["YTDL_TEST_PRIVATE"]).exists()


def test_terminal_interrupt_then_resume_preserves_completed_item(
    playlist_cli, media_server,
):
    environment, destination, payload = playlist_cli
    release_second = Event()
    responses = {
        "/one.m4a": [],
        "/two.m4a": [{"status": 429, "retry_after": "600", "gate": release_second}],
    }
    with scripted_media(environment, media_server, responses) as (base, requests):
        use_audio_source(payload["videos"][ID], f"{base}/one.m4a")
        use_audio_source(payload["videos"][SECOND_ID], f"{base}/two.m4a")
        write_playlist_payload(environment, payload)
        environment["YTDL_TEST_REAL_WAIT"] = "1"
        interrupted = False

        def interrupt_after_publication(output, process):
            nonlocal interrupted
            if "Saved:" in output:
                release_second.set()
            if "YouTube cooldown:" in output and not interrupted:
                interrupted = True
                process.send_signal(signal.SIGINT)

        try:
            first = drive_cli(
                environment, [], ["--audio"], url=PLAYLIST_URL, expected_status=130,
                on_output=interrupt_after_publication,
            )
        finally:
            release_second.set()
        assert interrupted and "Saved:" in first
        assert "Download complete" not in first
        completed = destination / f"Fixture Artist - Silent Track One - {ID}.mp3"
        original = completed.stat()
        assert_real_mp3(completed)
        environment.pop("YTDL_TEST_REAL_WAIT")
        resumed = drive_cli(environment, [], ["--resume"], url=PLAYLIST_URL)
    assert [path for path, _ in requests].count("/one.m4a") == 1
    assert [path for path, _ in requests].count("/two.m4a") == 2
    assert completed.stat().st_size == original.st_size
    assert completed.stat().st_mtime_ns == original.st_mtime_ns
    assert f"Saved: {completed}" not in resumed
    assert re.search(r"(?:skipped\D*1|1\s+skipped)", resumed, re.IGNORECASE), resumed
    assert_playlist_summary(resumed, total=2, succeeded=2, failed=0)
    assert f"Download complete, media stored at {destination}" in resumed
    assert set(destination.parent.iterdir()) == {destination}
    assert set(destination.iterdir()) == {
        completed, destination / f"Fixture Artist - Silent Track Two - {SECOND_ID}.mp3",
    }
    for path in destination.iterdir():
        assert_real_mp3(path)


@pytest.mark.parametrize("repeat", [False, True])
def test_terminal_lazy_pagination_bot_reopens_once(
    playlist_cli, media_server, repeat,
):
    environment, destination, payload = playlist_cli
    payload["playlist"]["_test_late_bot"] = True
    payload["playlist"]["_test_repeat_bot"] = repeat
    read_fd, write_fd = os.pipe()
    environment["YTDL_TEST_LISTING_FD"] = str(read_fd)
    released = False

    def release_listing_after_saved(output, process):
        nonlocal released
        if "Saved:" in output and not released:
            released = True
            os.write(write_fd, b"1")

    try:
        with scripted_media(environment, media_server, {}) as (base, requests):
            use_audio_source(payload["videos"][ID], f"{base}/one.m4a")
            use_audio_source(payload["videos"][SECOND_ID], f"{base}/two.m4a")
            write_playlist_payload(environment, payload)
            output = drive_cli(
                environment, [], ["--audio"], url=PLAYLIST_URL,
                expected_status=1 if repeat else 0, pass_fds=(read_fd,),
                on_output=release_listing_after_saved,
            )
    finally:
        os.close(read_fd)
        os.close(write_fd)
    assert released
    attempts = Path(environment["YTDL_TEST_CLOCK"] + ".listings").read_text().splitlines()
    assert attempts == ["1", "2"], output
    assert [path for path, _ in requests].count("/one.m4a") == 1
    first_path = destination / f"Fixture Artist - Silent Track One - {ID}.mp3"
    assert output.count(f"Saved: {first_path}") == 1
    assert_real_mp3(first_path)
    assert set(destination.parent.iterdir()) == {destination}
    if repeat:
        assert "YouTube blocking recurred after cooldown; download stopped." in output
        assert "Download complete" not in output
        assert [path for path, _ in requests].count("/two.m4a") == 0
    else:
        assert_playlist_summary(output, total=2, succeeded=2, failed=0)
        assert f"Download complete, media stored at {destination}" in output
        second_path = destination / f"Fixture Artist - Silent Track Two - {SECOND_ID}.mp3"
        assert_real_mp3(second_path)
        assert set(destination.iterdir()) == {first_path, second_path}
        assert [path for path, _ in requests].count("/two.m4a") == 1
