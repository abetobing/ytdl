"""Interactive and noninteractive terminal workflows."""

import argparse
from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path
import re
import sys
from typing import Any, cast

from .backend import download, fetch_metadata, inspect_tools, is_playlist_url, normalize_url
from .formats import AUDIO_SPECS, VIDEO_MUXERS, available_options, select_request
from .models import AppError, BotCheckDetected, Capabilities, CooldownStopped, DownloadRequest, MediaKind, RunStopped, StorageError
from .naming import build_filename, create_playlist_directory
from .playlists import download_playlist, open_playlist
from .session import RunSession
from . import storage


def prompt_choice(label: str, choices: Sequence[str]) -> str:
    print(f"\n{label}")
    for index, choice in enumerate(choices, 1):
        print(f"  {index}. {choice}")
    while True:
        value = input("Choose: ").strip().casefold()
        for index, choice in enumerate(choices, 1):
            if value == str(index) or value == choice.casefold():
                return choice
        print("Invalid selection. Choose one of the listed options.")


def _resolution(value: str) -> int:
    if re.fullmatch(r"[1-9][0-9]*", value) is None:
        raise argparse.ArgumentTypeError("use a positive height in digits only, e.g. 1080 (no p suffix)")
    return int(value)


def _audio_notice(has_bitrate: bool) -> None:
    if has_bitrate:
        print("Bitrate is an encoding target. A higher bitrate cannot restore quality absent from the source.")
    else:
        print("Bitrate selection does not apply to this format; preserve source quality as far as the output permits.")
        print("Lossless encoding cannot restore information missing from the source.")


def _choose_request(info: dict[str, Any], capabilities: Capabilities) -> DownloadRequest:
    """Prompt once; these preferences may then be applied to every playlist item."""
    while True:
        kind = cast(MediaKind, prompt_choice("Media type", ("video", "audio")))
        try:
            options = available_options(info, capabilities, kind)
            break
        except AppError as exc:
            other: MediaKind = "audio" if kind == "video" else "video"
            try:
                available_options(info, capabilities, other)
            except AppError:
                raise exc
            print(str(exc))
            print(f"Choose {other} instead.")
    extension = prompt_choice("Output format", tuple(option.extension for option in options))
    option = next(option for option in options if option.extension == extension)
    quality = None
    if option.quality_kind == "resolution":
        labels = tuple(f"{height}p" for height in option.qualities)
        chosen = prompt_choice("Video resolution", labels)
        quality = option.qualities[labels.index(chosen)]
    elif option.quality_kind == "bitrate":
        _audio_notice(True)
        labels = tuple(f"{rate} kbps" for rate in option.qualities)
        chosen = prompt_choice("Audio bitrate", labels)
        quality = option.qualities[labels.index(chosen)]
    else:
        _audio_notice(False)
    return DownloadRequest(kind, extension, quality)


def _failure_day(value: str) -> date:
    try:
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is None:
            raise ValueError()
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("use a valid calendar date as YYYY-MM-DD") from exc


def _show_failures(day: date) -> int:
    log = storage.SharedLog(storage.shared_log_path(), readonly=True)
    requests = items = stopped = count = 0

    def text(value):
        if value is None:
            return "-"
        return str(value).replace("\\", "\\\\").replace("\t", "\\t").replace("\r", "\\r").replace("\n", "\\n")

    def timestamp(value):
        if value is None:
            return "-"
        try:
            return datetime.fromtimestamp(value).astimezone().isoformat()
        except (ValueError, OverflowError, TypeError) as exc:
            raise StorageError("The shared failure log contains an invalid timestamp.") from exc

    for row in log.failures(day):
        if not count:
            print("timestamp\towner\trun\tjob\titem\tphase\tstatus\treason\tretry_at")
        print("\t".join(map(text, (
            timestamp(row["ts_utc"]), row["owner"], row["run_id"], row["job_id"],
            row["item_key"], row["phase"], row["http_status"] if row["http_status"] is not None else row["code"],
            row["detail"] or row["code"], timestamp(row["retry_at_utc"]),
        ))))
        count += 1
        requests += row["code"] in {"http_error", "bot_check"}
        items += row["code"] == "item_failed"
        stopped += row["code"] == "run_stopped"
    if count:
        print(f"Request failures: {requests}; item failures: {items}; stopped runs: {stopped}.")
    else:
        print(f"No failures recorded for {day.isoformat()}.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ytdl",
        description="Download a YouTube video as video or audio. Omit --format, --audio, and --video for interactive choices.",
        epilog="Files are saved to ~/Downloads. Download only material you are authorized to save. Requires FFmpeg, ffprobe, and Deno.",
    )
    parser.add_argument("youtube_url", nargs="?", metavar="youtube-url", help="URL of a YouTube video or accessible playlist")
    parser.add_argument("--resume", action="store_true", help="resume the latest matching unfinished job in its original directory")
    parser.add_argument("--failures", nargs="?", const=date.today(), type=_failure_day, metavar="YYYY-MM-DD", help="inspect shared failures for a local calendar day (default: today); no download")
    parser.add_argument(
        "--format", "-f", choices=(*AUDIO_SPECS, *VIDEO_MUXERS), type=str.lower,
        help="output format; disables all prompts and infers audio or video",
    )
    media_args = parser.add_mutually_exclusive_group()
    media_args.add_argument("--audio", action="store_true", help="audio only, without prompts; defaults to MP3 at 192 kbps")
    media_args.add_argument("--video", action="store_true", help="video without prompts; defaults to MP4 at 1080 pixels or the highest available lower resolution")
    quality_args = parser.add_mutually_exclusive_group()
    quality_args.add_argument("--bitrate", "-b", type=int, metavar="KBPS", help="audio encoding bitrate, e.g. 192")
    quality_args.add_argument("--resolution", "-r", type=_resolution, metavar="HEIGHT", help="exact video height in pixels, e.g. 1080 (no p suffix)")
    try:
        args = parser.parse_args(argv)
        if args.failures is not None:
            if args.youtube_url or args.resume or args.format or args.audio or args.video or args.bitrate is not None or args.resolution is not None:
                parser.error("--failures cannot be combined with a URL or download options")
        elif args.youtube_url is None:
            parser.error("youtube-url is required for downloads and --resume")
        default_resolution = args.video and args.resolution is None
        if args.audio:
            if args.format is not None and args.format not in AUDIO_SPECS:
                parser.error("--audio requires an audio output format")
            args.format = args.format or "mp3"
            if args.bitrate is None and AUDIO_SPECS[args.format][2]:
                args.bitrate = 192
        elif args.video:
            if args.format is not None and args.format not in VIDEO_MUXERS:
                parser.error("--video requires a video output format")
            args.format = args.format or "mp4"
            if default_resolution:
                args.resolution = 1080
        if args.format is None:
            if args.bitrate is not None or args.resolution is not None:
                parser.error("--bitrate and --resolution require --format, --audio, or --video")
        elif args.format in AUDIO_SPECS:
            if args.resolution is not None:
                parser.error("--resolution is only valid for video formats")
            bitrates = AUDIO_SPECS[args.format][2]
            if bitrates and args.bitrate not in bitrates:
                parser.error(f"--format={args.format} requires --bitrate with one of: {', '.join(map(str, bitrates))}")
            if not bitrates and args.bitrate is not None:
                parser.error(f"--format={args.format} does not accept --bitrate")
        else:
            if args.bitrate is not None:
                parser.error("--bitrate is only valid for audio formats")
            if args.resolution is None:
                parser.error(f"--format={args.format} requires --resolution, e.g. 1080")
    except SystemExit as exc:
        return int(exc.code)
    try:
        if args.failures is not None:
            return _show_failures(args.failures)
        url = normalize_url(args.youtube_url)
        request = None
        if args.format is not None:
            kind: MediaKind = "audio" if args.format in AUDIO_SPECS else "video"
            request = DownloadRequest(
                kind, args.format, args.bitrate if kind == "audio" else args.resolution,
                allow_lower=default_resolution,
            )
        with RunSession.open(url, request, resume=args.resume, report=print) as session:
            capabilities = inspect_tools()
            request = session.request
            destination = session.output_dir or Path.home() / "Downloads"
            if is_playlist_url(url):
                for attempt in range(2):
                    session.skipped = 0
                    try:
                        print("Checking playlist access...", flush=True)
                        with open_playlist(url, capabilities, session=session) as playlist:
                            if session.output_dir is None:
                                destination = create_playlist_directory(destination, playlist)
                            session.set_destination(destination)
                            destination = session.output_dir
                            print(f"Playlist: {playlist.get('title') or playlist.get('id', 'YouTube playlist')}")
                            print("Choices apply to every item. Using at most two download workers and one single-threaded FFmpeg conversion.")
                            if request is not None and request.kind == "audio":
                                _audio_notice(request.quality is not None)
                            result = download_playlist(
                                playlist, capabilities, destination, request,
                                lambda info: _choose_request(info, capabilities), session.report,
                                session=session,
                            )
                        break
                    except BotCheckDetected as exc:
                        if attempt:
                            stopped = CooldownStopped("YouTube blocking recurred after cooldown; download stopped. Resume later with --resume.")
                            session.controller.stop(stopped)
                            raise stopped from exc
                        session.controller.before_request(session.cancel)
                        request = session.request
                        destination = session.output_dir or destination
                session.finish(not result.failed)
                print(f"Playlist complete: {result.succeeded} downloaded, {result.failed} failed ({result.total} total).")
                if session.skipped:
                    print(f"Skipped {session.skipped} verified completed item(s).")
                if not result.failed:
                    print(f"Download complete, media stored at {destination}")
                elif result.succeeded:
                    print(f"Partial download, media stored at {destination}")
                return 1 if result.failed else 0

            session.set_destination(destination)
            destination = session.output_dir
            video_id = url.rsplit("=", 1)[1]
            key = f"1:{video_id}"
            with session.item_scope(key, video_id, 1):
                if session.is_complete(key):
                    path = session.completed_path(key)
                    session.finish(True)
                    print(f"Skipped verified completed file: {path}")
                    print(f"Saved: {path}")
                    return 0
                session.start_item(key, video_id, 1)
                try:
                    print("Retrieving video information...", flush=True)
                    info = fetch_metadata(url, capabilities, session=session)
                    print(f"Video: {info.get('title') or info['id']}")
                    if request is None:
                        request = _choose_request(info, capabilities)
                        session.set_request(request)
                    elif request.kind == "audio":
                        _audio_notice(request.quality is not None)
                    selection = select_request(info, capabilities, request)
                    if request.allow_lower and selection.height < request.quality:
                        print(f"{request.quality}p unavailable; using {selection.height}p.")
                    quality_label = (
                        f"{selection.height}p" if selection.kind == "video" else
                        f"{selection.bitrate} kbps" if selection.bitrate is not None else "source quality"
                    )
                    print(f"\nDownloading {selection.kind}: {selection.extension}, {quality_label}")
                    print(f"Destination: {destination / build_filename(info, selection.kind, selection.extension)} (numeric suffix if needed)")
                    print("Processing: stream-copy/remux; no video re-encoding." if selection.kind == "video" else
                          f"Processing: extract/convert audio to {selection.extension}; no video track.")
                    path = download(info, selection, destination, capabilities, session.report, session=session)
                    session.complete_item(key, path)
                except (RunStopped, BotCheckDetected):
                    raise
                except AppError as exc:
                    session.fail_item(key, exc)
                    raise
                session.finish(True)
                print(f"Saved: {path}")
                return 0
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled.", file=sys.stderr)
        return 130
    except AppError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
