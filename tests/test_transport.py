from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from concurrent.futures import CancelledError
from threading import Event, Thread
from types import SimpleNamespace
import wave

import pytest
from yt_dlp import YoutubeDL
from yt_dlp.downloader.common import FileDownloader
from yt_dlp.downloader.dash import DashSegmentsFD
from yt_dlp.downloader.hls import HlsFD
from yt_dlp.downloader.http import HttpFD
from yt_dlp.networking.common import Request, Response
from yt_dlp.networking.exceptions import HTTPError
from yt_dlp.utils import DownloadError, ExtractorError

from ytdl import transport
from ytdl.cooldown import CooldownController
from ytdl.models import AppError, BotCheckDetected, Capabilities, CooldownStopped, RunStopped, StorageError
from ytdl.storage import SharedLog


class VirtualClock:
    def __init__(self):
        self.wall = 1_700_000_000.0
        self.elapsed = 0.0
        self.waits = []

    def wait(self, event, seconds):
        self.waits.append(seconds)
        if event.is_set():
            return True
        self.wall += seconds
        self.elapsed += seconds
        return False


@pytest.fixture
def guarded(tmp_path):
    directory = tmp_path / "transport-shared"
    directory.mkdir(mode=0o2770)
    path = directory / "ytdl.sqlite3"
    path.touch(mode=0o660)
    clock = VirtualClock()
    shared = SharedLog(path, now=lambda: clock.wall)
    reports = []
    controller = CooldownController(
        shared, "run", "job", report=reports.append,
        now=lambda: clock.wall, monotonic=lambda: clock.elapsed, wait=clock.wait,
    )
    session = SimpleNamespace(controller=controller, checkpoint=controller.checkpoint, current_item_key=None)
    return SimpleNamespace(session=session, shared=shared, clock=clock, reports=reports)


def client(guarded, phase="metadata", operation="operation", options=None):
    return transport.GuardedYoutubeDL(
        {"quiet": True, "no_warnings": True, **(options or {})},
        session=guarded.session, phase=phase, operation_key=operation,
    )


def response(content=b"", *, status=200, content_type="application/octet-stream", headers=None, url="http://localhost/media"):
    return Response(BytesIO(content), url, {"Content-Type": content_type, **(headers or {})}, status)


def event_count(guarded, code):
    with guarded.shared.transaction(write=False) as connection:
        return connection.execute("SELECT count(*) FROM events WHERE code=?", (code,)).fetchone()[0]


def test_options_preserve_defaults_and_gate_streaming_progress(guarded):
    capabilities = Capabilities("ffmpeg", "ffprobe", "deno", frozenset(), frozenset(), frozenset())
    options = transport.build_options(capabilities, session=guarded.session)
    assert options["retries"] == options["fragment_retries"] == 2
    assert options["js_runtimes"] == {"deno": {"path": "deno"}}
    assert options["external_downloader"] == {"m3u8": "native", "dash": "native"}
    assert options["hls_prefer_native"] is True
    assert not {"http_headers", "user_agent", "nocheckcertificate", "impersonate"} & options.keys()
    failure = HTTPError(response(status=429))
    guarded.session.controller.observe_http(failure, 0, phase="media", item_key=None)
    options["progress_hooks"][0]({"status": "downloading"})
    assert guarded.clock.elapsed == 300


def test_typed_429_is_closed_and_replayed_once_after_server_deadline(guarded, monkeypatch):
    denied = response(status=429, headers={"Retry-After": "600"})
    valid = response(b"silent media")
    admissions = []

    def send(self, req):
        admissions.append(guarded.clock.elapsed)
        if len(admissions) == 1:
            raise HTTPError(denied)
        assert denied.closed
        return valid

    monkeypatch.setattr(YoutubeDL, "urlopen", send)
    with client(guarded, phase="media") as ydl:
        assert ydl.urlopen(Request("http://localhost/media")).read() == b"silent media"
    assert admissions == [0, 600]
    assert event_count(guarded, "http_error") == 1


def test_recurrent_block_stops_without_a_third_request(guarded, monkeypatch):
    admissions = []
    responses = []

    def send(self, req):
        admissions.append(guarded.clock.elapsed)
        denied = response(status=429)
        responses.append(denied)
        raise HTTPError(denied)

    monkeypatch.setattr(YoutubeDL, "urlopen", send)
    with client(guarded) as ydl:
        with pytest.raises(CooldownStopped, match="Resume later with --resume"):
            ydl.urlopen(Request("http://localhost/media"))
    assert admissions == [0, 300]
    assert all(item.closed for item in responses)
    assert event_count(guarded, "run_stopped") == 1


def test_ordinary_403_keeps_typed_failure_and_every_inspected_byte(guarded, monkeypatch):
    content = b"ordinary forbidden message\n" * 1000
    original = response(content, status=403, content_type="text/plain")
    error = HTTPError(original)

    def send(self, req):
        raise error

    monkeypatch.setattr(YoutubeDL, "urlopen", send)
    with client(guarded) as ydl:
        with pytest.raises(HTTPError) as caught:
            ydl.urlopen(Request("http://localhost/media"))
    assert caught.value is error
    assert error.response.read() == content
    assert not original.closed
    error.close()
    assert original.closed
    assert guarded.clock.elapsed == 0


@pytest.mark.parametrize("content_type", ["text/html; charset=utf-8", "text/plain", "application/json"])
def test_media_captcha_prefix_triggers_session_recovery_without_unsafe_replay(guarded, monkeypatch, content_type):
    original = response(b"<p>Verify you are human</p>", content_type=content_type)
    monkeypatch.setattr(YoutubeDL, "urlopen", lambda self, req: original)
    with client(guarded, phase="media") as ydl:
        with pytest.raises(BotCheckDetected):
            ydl.urlopen(Request("http://localhost/media"))
    assert original.closed
    assert event_count(guarded, "bot_check") == 1
    assert guarded.clock.elapsed == 0
    assert guarded.session.controller.before_request() == 1
    assert guarded.clock.elapsed == 300


def test_error_body_captcha_also_records_one_http_failure(guarded, monkeypatch):
    original = response(b"CAPTCHA required", status=403, content_type="text/html")

    def send(self, req):
        raise HTTPError(original)

    monkeypatch.setattr(YoutubeDL, "urlopen", send)
    with client(guarded) as ydl:
        with pytest.raises(BotCheckDetected):
            ydl.urlopen(Request("http://localhost/watch"))
    assert event_count(guarded, "http_error") == event_count(guarded, "bot_check") == 1
    assert original.closed


def test_watch_page_descriptions_are_not_scanned_as_diagnostics(guarded, monkeypatch):
    original = response(b"<title>CAPTCHA required: a documentary</title>", content_type="text/html")
    monkeypatch.setattr(YoutubeDL, "urlopen", lambda self, req: original)
    with client(guarded) as ydl:
        returned = ydl.urlopen(Request("http://localhost/watch"))
    assert returned is original
    assert returned.read().startswith(b"<title>")
    assert event_count(guarded, "bot_check") == 0


def test_prefix_inspection_is_bounded_and_media_bytes_are_preserved(guarded, monkeypatch):
    content = b"ordinary CAPTCHA word\n" * 2000 + b"verify you are human"
    original = response(content, content_type="text/plain")
    monkeypatch.setattr(YoutubeDL, "urlopen", lambda self, req: original)
    with client(guarded, phase="media") as ydl:
        returned = ydl.urlopen(Request("http://localhost/media"))
        assert original.fp.tell() == 16 * 1024
        assert returned.read(0) == b""
        first = returned.read(3)
        middle = bytearray(11)
        assert returned.readinto(middle) == len(middle)
        assert first + bytes(middle) + returned.read() == content
        assert returned.status == original.status
        assert returned.url == original.url
        assert returned.headers is original.headers
        assert returned.extensions is original.extensions
        returned.close()
        assert original.closed


def test_prefix_response_retains_bytes_when_inspection_autocloses_source():
    class AutoClosingResponse(Response):
        def read(self, amt=None):
            content = super().read(amt)
            if self.fp.tell() == len(b"complete response"):
                self.close()
            return content

    original = AutoClosingResponse(BytesIO(b"complete response"), "http://localhost/media", {})
    prefix = original.read(16 * 1024)
    assert original.closed
    replay = transport.PrefixResponse(original, prefix)
    assert replay.read(4) == b"comp"
    assert not replay.closed
    assert replay.read() == b"lete response"
    assert replay.closed


def test_cancelled_request_is_never_sent(guarded, monkeypatch):
    cancel = Event()
    cancel.set()
    guarded.session.current_cancel = cancel
    sent = []
    monkeypatch.setattr(YoutubeDL, "urlopen", lambda *args: sent.append(True))
    with client(guarded) as ydl:
        with pytest.raises(CancelledError):
            ydl.urlopen(Request("http://localhost/media"))
    assert not sent


def test_upstream_return_cannot_hide_local_fatal_state(guarded, monkeypatch):
    original = response(b"completed response")
    fatal = StorageError("shared database disappeared")

    def send(self, req):
        guarded.session.controller.stop(fatal)
        return original

    monkeypatch.setattr(YoutubeDL, "urlopen", send)
    with client(guarded) as ydl:
        with pytest.raises(StorageError):
            ydl.urlopen(Request("http://localhost/media"))
    assert original.closed


def test_prefix_response_handles_line_reads_and_negative_sizes():
    original = response(b"third\nfourth\n")
    replay = transport.PrefixResponse(original, b"first\nsecond\n")
    assert replay.readline() == b"first\n"
    assert replay.readline() == b"second\n"
    assert replay.read(-1) == b"third\nfourth\n"
    replay.close()
    assert original.closed


@pytest.mark.parametrize("hook", ["report_warning", "report_error"])
def test_precise_diagnostic_hooks_precede_generic_access_handling(guarded, hook):
    with client(guarded) as ydl:
        with pytest.raises(BotCheckDetected):
            getattr(ydl, hook)("Sign in to confirm you’re not a bot")
    assert event_count(guarded, "bot_check") == 1


def test_ejs_and_private_signin_warnings_do_not_pause(guarded):
    with client(guarded) as ydl:
        ydl.report_warning("EJS challenge solving failed")
        ydl.report_warning("Sign in to view this private video")
    assert event_count(guarded, "bot_check") == 0


def test_nested_typed_error_is_observed_once_with_cycle_protection(guarded):
    http = HTTPError(response(status=403))
    extractor = ExtractorError("unavailable", cause=http)
    wrapped = DownloadError("cannot extract", exc_info=(ExtractorError, extractor, None))
    http.__context__ = wrapped
    assert not transport.observe_error(wrapped, session=guarded.session, phase="metadata", operation_key="extract")
    assert not transport.observe_error(extractor, session=guarded.session, phase="metadata", operation_key="extract")
    assert event_count(guarded, "http_error") == 1
    assert guarded.shared.snapshot()["generation"] == 0


def test_rendered_http_error_is_not_counted_as_another_request(guarded):
    assert not transport.observe_error(
        DownloadError("HTTP Error 403: Forbidden"), session=guarded.session,
        phase="metadata", operation_key="extract",
    )
    assert event_count(guarded, "http_error") == 0


def test_nested_bot_and_run_stopped_are_not_converted_to_item_failures(guarded):
    bot = DownloadError("unavailable", exc_info=(Exception, ExtractorError("CAPTCHA required"), None))
    with pytest.raises(BotCheckDetected):
        transport.observe_error(bot, session=guarded.session, phase="metadata", operation_key="extract")
    fatal = StorageError("database disappeared")
    wrapped = ExtractorError("unavailable", cause=fatal)
    with pytest.raises(StorageError) as caught:
        transport.observe_error(wrapped, session=guarded.session, phase="metadata", operation_key="other")
    assert caught.value is fatal
    with pytest.raises(StorageError):
        guarded.session.checkpoint()


def test_streaming_request_body_is_not_replayed(guarded, monkeypatch):
    attempts = []
    denied = response(status=429)

    def send(self, req):
        attempts.append(req)
        raise HTTPError(denied)

    monkeypatch.setattr(YoutubeDL, "urlopen", send)
    req = SimpleNamespace(url="http://localhost/media", data=iter([b"body"]))
    with client(guarded) as ydl:
        with pytest.raises(RunStopped, match="cannot be safely replayed"):
            ydl.urlopen(req)
    assert len(attempts) == 1
    assert denied.closed


@pytest.mark.parametrize("downloader", [HttpFD, HlsFD, DashSegmentsFD])
def test_only_guardable_native_downloader_classes_are_admitted(guarded, monkeypatch, downloader):
    seen = []
    monkeypatch.setattr(transport, "get_suitable_downloader", lambda *args, **kwargs: downloader)
    monkeypatch.setattr(YoutubeDL, "dl", lambda self, *args, **kwargs: seen.append(args) or True)
    with client(guarded, phase="media") as ydl:
        assert ydl.dl("output", {"url": "http://localhost/media"})
    assert len(seen) == 1


def test_external_downloader_is_rejected_before_it_runs(guarded, monkeypatch):
    class ExternalFD(FileDownloader):
        pass

    monkeypatch.setattr(transport, "get_suitable_downloader", lambda *args, **kwargs: ExternalFD)
    invoked = []
    monkeypatch.setattr(YoutubeDL, "dl", lambda *args, **kwargs: invoked.append(True))
    with client(guarded, phase="media") as ydl:
        with pytest.raises(AppError, match="external network downloader"):
            ydl.dl("output", {"url": "http://localhost/media"})
    assert not invoked


def test_test_download_dispatch_cannot_bypass_native_guard(guarded, monkeypatch):
    invoked = []
    monkeypatch.setattr(YoutubeDL, "dl", lambda *args, **kwargs: invoked.append(True))
    with client(guarded, phase="media", options={"hls_prefer_native": True}) as ydl:
        with pytest.raises(AppError, match="external network downloader"):
            ydl.dl("output", {"url": "http://localhost/index.m3u8", "protocol": "m3u8"}, test=True)
    assert not invoked


def test_native_hls_ffmpeg_delegation_warning_is_rejected(guarded):
    with client(guarded, phase="media") as ydl:
        with pytest.raises(AppError, match="external network downloader"):
            ydl.report_warning("Unsupported features; extraction will be delegated to ffmpeg")


def _silent_wav():
    stream = BytesIO()
    with wave.open(stream, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(8000)
        output.writeframes(b"\0\0" * 800)
    return stream.getvalue()


@contextmanager
def local_server(callback):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            status, headers, body = callback(self.path)
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_real_http_media_429_has_one_replay_and_valid_silent_output(guarded, tmp_path):
    content = _silent_wav()
    admissions = []

    def serve(path):
        admissions.append(guarded.clock.elapsed)
        if len(admissions) == 1:
            return 429, {"Retry-After": "600", "Content-Type": "text/plain"}, b"Too many requests"
        return 200, {"Content-Type": "audio/wav"}, content

    destination = tmp_path / "silent.wav"
    with local_server(serve) as url:
        with client(guarded, phase="media") as ydl:
            success, _ = ydl.dl(str(destination), {
                "url": url + "/silent.wav", "protocol": "http", "ext": "wav",
            })
    assert success
    assert admissions == [0, 600]
    assert destination.read_bytes() == content
    with wave.open(str(destination), "rb") as output:
        assert output.getnframes() == 800
        assert output.readframes(800) == b"\0\0" * 800
    assert event_count(guarded, "http_error") == 1
    assert guarded.shared.snapshot()["until_utc"] == guarded.clock.wall


@pytest.mark.parametrize("protocol", ["hls", "dash"])
def test_native_manifest_and_fragment_requests_use_guard(guarded, tmp_path, protocol):
    admissions = []
    fragment_attempts = 0
    content = b"silent-local-fragment"

    def serve(path):
        nonlocal fragment_attempts
        admissions.append((path, guarded.clock.elapsed))
        if path == "/index.m3u8":
            return 200, {"Content-Type": "application/vnd.apple.mpegurl"}, (
                b"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nfragment.ts\n#EXT-X-ENDLIST\n"
            )
        fragment_attempts += 1
        if fragment_attempts == 1:
            return 429, {"Content-Type": "text/plain"}, b"slow down"
        return 200, {"Content-Type": "application/octet-stream"}, content

    destination = tmp_path / f"fragment-{protocol}.bin"
    with local_server(serve) as url:
        if protocol == "hls":
            info = {"url": url + "/index.m3u8", "protocol": "m3u8_native", "ext": "ts"}
        else:
            info = {
                "url": url + "/fragment.m4s", "protocol": "http_dash_segments", "ext": "mp4",
                "fragments": [{"url": url + "/fragment.m4s"}],
            }
        with client(guarded, phase="media", options={"hls_prefer_native": True}) as ydl:
            success, _ = ydl.dl(str(destination), info)
    assert success
    assert destination.read_bytes() == content
    assert fragment_attempts == 2
    assert [elapsed for path, elapsed in admissions if path.startswith("/fragment")] == [0, 300]
    assert event_count(guarded, "http_error") == 1
