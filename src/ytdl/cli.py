"""Interactive and noninteractive terminal workflows."""

import argparse
from collections.abc import Sequence
from pathlib import Path
import re
import sys
from typing import cast

from .backend import download, fetch_metadata, inspect_tools, normalize_url
from .formats import AUDIO_SPECS, VIDEO_MUXERS, available_options, select_download
from .models import AppError, MediaKind
from .naming import build_filename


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
    match = re.fullmatch(r"([1-9][0-9]*)p", value, flags=re.IGNORECASE)
    if match is None:
        raise argparse.ArgumentTypeError("use a positive height followed by p, e.g. 1080p")
    return int(match[1])


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ytdl",
        description="Download a YouTube video as video or audio. Omit --format for interactive choices.",
        epilog="Files are saved to ~/Downloads. Download only material you are authorized to save. Requires FFmpeg, ffprobe, and Deno.",
    )
    parser.add_argument("youtube_url", metavar="youtube-url", help="URL of one YouTube video (not a playlist)")
    parser.add_argument(
        "--format", choices=(*AUDIO_SPECS, *VIDEO_MUXERS), type=str.lower,
        help="output format; disables all prompts and infers audio or video",
    )
    quality_args = parser.add_mutually_exclusive_group()
    quality_args.add_argument("--bitrate", type=int, metavar="KBPS", help="audio encoding bitrate, e.g. 192")
    quality_args.add_argument("--resolution", type=_resolution, metavar="HEIGHTp", help="exact video resolution, e.g. 1080p")
    try:
        args = parser.parse_args(argv)
        if args.format is None:
            if args.bitrate is not None or args.resolution is not None:
                parser.error("--bitrate and --resolution require --format")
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
                parser.error(f"--format={args.format} requires --resolution, e.g. 1080p")
    except SystemExit as exc:
        return int(exc.code)
    try:
        url = normalize_url(args.youtube_url)
        capabilities = inspect_tools()
        print("Retrieving video information...", flush=True)
        info = fetch_metadata(url, capabilities)
        print(f"Video: {info.get('title') or info['id']}")
        if args.format is None:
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
        else:
            kind = "audio" if args.format in AUDIO_SPECS else "video"
            extension = args.format
            options = available_options(info, capabilities, kind)
        option = next((option for option in options if option.extension == extension), None)
        if option is None:
            raise AppError(f"The {extension} format is not available for {kind}.")
        quality = None
        if option.quality_kind == "resolution":
            if args.format is None:
                labels = tuple(f"{height}p" for height in option.qualities)
                chosen = prompt_choice("Video resolution", labels)
                quality = option.qualities[labels.index(chosen)]
            else:
                quality = args.resolution
            quality_label = f"{quality}p"
        elif option.quality_kind == "bitrate":
            print("Bitrate is an encoding target. A higher bitrate cannot restore quality absent from the source.")
            if args.format is None:
                labels = tuple(f"{rate} kbps" for rate in option.qualities)
                chosen = prompt_choice("Audio bitrate", labels)
                quality = option.qualities[labels.index(chosen)]
            else:
                quality = args.bitrate
            quality_label = f"{quality} kbps"
        else:
            print("Bitrate selection does not apply to this format; preserve source quality as far as the output permits.")
            print("Lossless encoding cannot restore information missing from the source.")
            quality_label = "source quality"
        selection = select_download(info, capabilities, kind, extension, quality)
        destination = Path.home() / "Downloads"
        print(f"\nDownloading {kind}: {extension}, {quality_label}")
        print(f"Destination: {destination / build_filename(info, kind, extension)} (numeric suffix if needed)")
        print("Processing: stream-copy/remux; no video re-encoding." if kind == "video" else
              f"Processing: extract/convert audio to {extension}; no video track.")
        path = download(info, selection, destination, capabilities, print)
        print(f"Saved: {path}")
        return 0
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled.", file=sys.stderr)
        return 130
    except AppError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
