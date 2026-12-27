"""YouTube metadata, local capabilities, and staged media processing."""

from collections.abc import Callable
from concurrent.futures import CancelledError
from pathlib import Path
import json
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore, Event
from time import monotonic
from typing import Any
from urllib.parse import parse_qs, urlsplit

from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

from .formats import AUDIO_SPECS, VIDEO_MUXERS, playable_formats
from .models import AppError, Capabilities, Selection
from .naming import publish_file

_HOSTS = frozenset({
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "youtu.be", "www.youtu.be",
})
_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")
_PLAYLIST_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_PROCESSING = BoundedSemaphore(1)


def normalize_url(value: str) -> str:
    """Accept an explicit video or playlist, never searches or channels."""
    try:
        url = urlsplit(value.strip())
        if (url.scheme not in {"http", "https"} or url.hostname not in _HOSTS
                or url.username is not None or url.password is not None
                or url.port not in {None, 80 if url.scheme == "http" else 443}):
            raise ValueError("unsupported URL")
        path = url.path.rstrip("/")
        if path == "/playlist" and url.hostname not in {"youtu.be", "www.youtu.be"}:
            values = parse_qs(url.query).get("list", [])
            playlist_id = values[0] if len(values) == 1 else ""
            if not _PLAYLIST_ID.fullmatch(playlist_id):
                raise ValueError("missing playlist ID")
            return f"https://www.youtube.com/playlist?list={playlist_id}"
        if url.hostname in {"youtu.be", "www.youtu.be"}:
            video_id = path.removeprefix("/")
        elif path == "/watch":
            values = parse_qs(url.query).get("v", [])
            video_id = values[0] if len(values) == 1 else ""
        else:
            match = re.fullmatch(r"/(?:shorts|embed|live)/([^/]+)", path)
            video_id = match[1] if match else ""
        if not _ID.fullmatch(video_id):
            raise ValueError("missing video ID")
    except ValueError as exc:
        raise AppError("Provide a YouTube video URL with an 11-character video ID or a playlist URL with a list ID; channels are not supported.") from exc
    return f"https://www.youtube.com/watch?v={video_id}"


def is_playlist_url(url: str) -> bool:
    return urlsplit(url).path == "/playlist"


def _capability_names(executable: str, kind: str) -> frozenset[str]:
    try:
        result = subprocess.run(
            [executable, "-hide_banner", f"-{kind}"],
            capture_output=True, text=True, check=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AppError(f"Cannot inspect FFmpeg {kind}: {exc}") from exc
    names = set()
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) >= 2 and "=" not in fields:
            flags = fields[0]
            if (kind == "muxers" and flags == "E") or (
                kind != "muxers" and re.fullmatch(r"[VAS.][A-Z.]{5}", flags)
            ):
                names.update(fields[1].split(","))
    return frozenset(names)


def inspect_tools() -> Capabilities:
    paths = {name: shutil.which(name) for name in ("ffmpeg", "ffprobe", "deno")}
    missing = [name for name, path in paths.items() if path is None]
    if missing:
        guidance = "Install with: brew install ffmpeg deno" if sys.platform == "darwin" else (
            "Install FFmpeg/ffprobe from https://ffmpeg.org/download.html and Deno from "
            "https://docs.deno.com/runtime/getting_started/installation/"
        )
        raise AppError(f"Missing required tools: {', '.join(missing)}. {guidance}")
    return Capabilities(
        ffmpeg=paths["ffmpeg"], ffprobe=paths["ffprobe"], deno=paths["deno"],
        encoders=_capability_names(paths["ffmpeg"], "encoders"),
        decoders=_capability_names(paths["ffmpeg"], "decoders"),
        muxers=_capability_names(paths["ffmpeg"], "muxers"),
    )


class _Logger:
    def debug(self, message: str) -> None:
        pass

    def info(self, message: str) -> None:
        pass

    def warning(self, message: str) -> None:
        print(f"Warning: {message}", file=sys.stderr)

    def error(self, message: str) -> None:
        # yt-dlp raises DownloadError with this message; the CLI prints it once.
        pass


def _ydl_options(capabilities: Capabilities) -> dict[str, Any]:
    return {
        "noplaylist": True, "ignoreerrors": False, "quiet": True,
        "logger": _Logger(), "js_runtimes": {"deno": {"path": capabilities.deno}},
        "remote_components": [], "socket_timeout": 20,
        "retries": 2, "fragment_retries": 2, "concurrent_fragment_downloads": 1,
    }


def fetch_metadata(url: str, capabilities: Capabilities) -> dict[str, Any]:
    try:
        with YoutubeDL(_ydl_options(capabilities)) as ydl:
            info = ydl.extract_info(url, download=False)
    except (DownloadError, OSError) as exc:
        raise AppError(f"Cannot retrieve video metadata: {exc}") from exc
    if not info or info.get("_type", "video") != "video":
        raise AppError("The URL did not return a single available video.")
    if info.get("is_live") or info.get("live_status") in {"is_live", "is_upcoming", "post_live"}:
        raise AppError("Ongoing, upcoming, and not-yet-processed live streams are not supported.")
    if info.get("availability") in {"private", "premium_only", "subscriber_only", "needs_auth"}:
        raise AppError("This video requires restricted access; access restrictions will not be bypassed.")
    if not _ID.fullmatch(str(info.get("id", ""))):
        raise AppError("The video metadata has no valid YouTube video ID.")
    formats = playable_formats(info)
    if not formats:
        raise AppError("No accessible, non-DRM audio or video streams are available.")
    info["formats"] = formats
    return info


def _check_cancel(cancel: Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise CancelledError()


def _run_processor(
    command: list[str], report: Callable[[str], None], *, cancel: Event | None = None,
) -> None:
    """Wait for FFmpeg, ensuring cancellation never leaves a child running."""
    _check_cancel(cancel)
    process = subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE, text=True,
    )
    try:
        if cancel is None:
            _, errors = process.communicate()
        else:
            while True:
                _check_cancel(cancel)
                try:
                    _, errors = process.communicate(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    continue
    except BaseException:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
        try:
            process.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
        raise
    if process.returncode:
        raise AppError(f"FFmpeg processing failed: {(errors or 'unknown error')[-2000:].strip()}")


def _audio_arguments(source: Path, selection: Selection, capabilities: Capabilities) -> list[str]:
    probe = subprocess.run(
        [capabilities.ffprobe, "-v", "error", "-select_streams", "a:0",
         "-show_streams", "-of", "json", str(source)],
        capture_output=True, text=True, check=True, timeout=10,
    )
    try:
        streams = json.loads(probe.stdout).get("streams", [])
    except (ValueError, AttributeError) as exc:
        raise AppError("Cannot inspect the downloaded audio stream.") from exc
    if not streams:
        raise AppError("The downloaded source contains no audio stream.")
    audio = streams[0]
    codec = audio.get("codec_name", "")
    pcm_wav = {"pcm_u8", "pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le", "pcm_f64le"}
    if (selection.extension == "wav" and codec in pcm_wav) or (
        selection.extension == "flac" and codec == "flac"
    ):
        return ["-c:a", "copy"]

    encoder = AUDIO_SPECS[selection.extension][0]
    args = ["-c:a", encoder]
    if selection.bitrate is not None:
        args += ["-b:a", f"{selection.bitrate}k"]
    help_result = subprocess.run(
        [capabilities.ffmpeg, "-hide_banner", "-h", f"encoder={encoder}"],
        capture_output=True, text=True, check=True, timeout=10,
    )
    details = help_result.stdout + help_result.stderr
    rate_match = re.search(r"Supported sample rates:\s*([^\n]+)", details)
    supported_rates = {int(rate) for rate in rate_match[1].split()} if rate_match else set()
    rate = int(audio.get("sample_rate") or 0)
    if ((supported_rates and rate not in supported_rates)
            or (selection.extension == "mp3" and selection.bitrate > 160
                and rate not in {32000, 44100, 48000})):
        args += ["-ar", "48000"]
    layout_match = re.search(r"Supported channel layouts:\s*([^\n]+)", details)
    if layout_match and audio.get("channel_layout") not in layout_match[1].split():
        args += ["-ac", "2"]
    elif selection.extension == "opus" and int(audio.get("channels") or 0) > 8:
        args += ["-ac", "2"]
    return args


def download(
    info: dict[str, Any], selection: Selection, destination: Path,
    capabilities: Capabilities, report: Callable[[str], None], *, cancel: Event | None = None,
) -> Path:
    """Download exact source streams, process privately, then publish atomically."""
    _check_cancel(cancel)
    try:
        destination = destination.expanduser().absolute()
        destination.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".ytdl-", dir=destination) as temporary:
            staging = Path(temporary)
            paths = []
            for index, source in enumerate(selection.sources):
                _check_cancel(cancel)
                completed: list[Path] = []
                last_update = 0.0

                def progress(event: dict[str, Any]) -> None:
                    nonlocal last_update
                    _check_cancel(cancel)
                    if event["status"] == "finished":
                        completed.append(Path(event["filename"]))
                        report(f"Downloaded source {index + 1}/{len(selection.sources)}.")
                    elif event["status"] == "downloading" and monotonic() - last_update >= 0.5:
                        total = event.get("total_bytes") or event.get("total_bytes_estimate")
                        downloaded = event.get("downloaded_bytes", 0)
                        amount = f"{100 * downloaded / total:.1f}%" if total else f"{downloaded:,} bytes"
                        report(f"Downloading source {index + 1}/{len(selection.sources)}: {amount}")
                        last_update = monotonic()

                options = _ydl_options(capabilities)
                options.update({
                    "format": str(source["format_id"]),
                    "outtmpl": str(staging / f"source-{index}").replace("%", "%%") + ".%(ext)s",
                    "progress_hooks": [progress], "fixup": "never", "postprocessors": [],
                    "ffmpeg_location": str(Path(capabilities.ffmpeg).parent),
                })
                working = {key: value for key, value in info.items() if key not in {
                    "requested_formats", "requested_downloads", "format", "format_id", "url",
                    "ext", "protocol", "filepath", "_filename",
                }}
                working["formats"] = [source]
                with YoutubeDL(options) as ydl:
                    ydl.process_ie_result(working, download=True)
                if not completed or not completed[-1].is_file():
                    raise AppError("The source download did not produce a completed file.")
                paths.append(completed[-1])

            output = staging / f"completed.{selection.extension}"
            command = [capabilities.ffmpeg, "-hide_banner", "-loglevel", "error", "-filter_threads", "1", "-nostdin", "-n"]
            for path in paths:
                command += ["-threads", "1", "-i", str(path)]
            if selection.kind == "video":
                command += ["-map", "0:v:0"]
                audio_index = next(
                    (i for i, source in enumerate(selection.sources)
                     if source.get("acodec") not in {None, "", "none"}), None,
                )
                if audio_index is not None:
                    command += ["-map", f"{audio_index}:a:0"]
                command += ["-c", "copy", "-f", VIDEO_MUXERS[selection.extension]]
            else:
                command += ["-map", "0:a:0", "-vn"]
                command += _audio_arguments(paths[0], selection, capabilities)
                command += ["-f", AUDIO_SPECS[selection.extension][1]]
            command += ["-threads", "1", str(output)]
            report("Processing...")
            _check_cancel(cancel)
            while not _PROCESSING.acquire(timeout=0.1):
                _check_cancel(cancel)
            try:
                _check_cancel(cancel)
                if cancel is None:
                    _run_processor(command, report)
                else:
                    _run_processor(command, report, cancel=cancel)
            finally:
                _PROCESSING.release()
            if not output.is_file() or output.stat().st_size == 0:
                raise AppError("Processing did not produce a completed media file.")
            _check_cancel(cancel)
            return publish_file(output, destination, info, selection)
    except (DownloadError, OSError, subprocess.SubprocessError) as exc:
        raise AppError(f"Cannot download or process media in {destination}: {exc}") from exc
