"""The interactive terminal command."""

import argparse
from collections.abc import Sequence
from pathlib import Path
import sys
from typing import cast

from .backend import download, fetch_metadata, inspect_tools, normalize_url
from .formats import available_options, select_download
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


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ytdl", usage="%(prog)s <youtube-url>",
        description="Download a YouTube video as video or audio using interactive choices.",
        epilog="Files are saved to ~/Downloads. Download only material you are authorized to save. Requires FFmpeg, ffprobe, and Deno.",
    )
    parser.add_argument("youtube_url", metavar="youtube-url", help="URL of one YouTube video (not a playlist)")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code)
    try:
        url = normalize_url(args.youtube_url)
        capabilities = inspect_tools()
        print("Retrieving video information...", flush=True)
        info = fetch_metadata(url, capabilities)
        print(f"Video: {info.get('title') or info['id']}")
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
            quality_label = chosen
        elif option.quality_kind == "bitrate":
            print("Bitrate is an encoding target. A higher bitrate cannot restore quality absent from the source.")
            labels = tuple(f"{rate} kbps" for rate in option.qualities)
            chosen = prompt_choice("Audio bitrate", labels)
            quality = option.qualities[labels.index(chosen)]
            quality_label = chosen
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
