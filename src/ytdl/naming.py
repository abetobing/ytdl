"""Metadata-based filenames and atomic, non-overwriting publication."""

import os
from pathlib import Path
import re
from typing import Any, Mapping
import unicodedata

from .models import AppError, MediaKind, Selection


_MAX_FILENAME_BYTES = 240
_UNSAFE_CHARACTERS = frozenset('/\\<>:"|?*')
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")
_EXTENSION = re.compile(r"[A-Za-z0-9]+\Z")


def _component(value: str) -> str:
    normalized = unicodedata.normalize("NFC", value)
    return "".join(
        "_" if character in _UNSAFE_CHARACTERS
        or unicodedata.category(character) in {"Cc", "Cs"}
        else character
        for character in normalized
    ).strip(" .")


def _metadata(info: Mapping[str, Any], fields: tuple[str, ...], fallback: str) -> str:
    for field in fields:
        value = info.get(field)
        if isinstance(value, str) and value.strip():
            cleaned = _component(value)
            if cleaned:
                return cleaned
    return fallback


def build_filename(
    info: Mapping[str, Any], kind: MediaKind, extension: str, counter: int = 0
) -> str:
    """Build one safe component, retaining the complete video ID and suffix."""
    video_id = info.get("id")
    if not isinstance(video_id, str) or not _VIDEO_ID.fullmatch(video_id):
        raise AppError("Cannot name the download: metadata has no valid YouTube video ID.")
    if not _EXTENSION.fullmatch(extension):
        raise AppError("Cannot name the download: invalid output extension.")
    if counter < 0:
        raise ValueError("The collision counter must not be negative.")

    if kind == "audio":
        creator = _metadata(info, ("artist", "channel", "uploader"), "Unknown Artist")
        title = _metadata(info, ("track", "title"), video_id)
    else:
        creator = _metadata(info, ("channel", "uploader"), "Unknown Channel")
        title = _metadata(info, ("title",), video_id)

    suffix = f" ({counter})" if counter else ""
    ending = f" - {video_id}{suffix}.{extension}"
    budget = _MAX_FILENAME_BYTES - len(ending.encode("utf-8")) - len(" - ")
    if budget < 2:
        raise AppError("Cannot name the download: output extension or collision suffix is too long.")

    creator_bytes = creator.encode("utf-8")
    title_bytes = title.encode("utf-8")
    if len(creator_bytes) + len(title_bytes) > budget:
        creator_budget = min(len(creator_bytes), budget // 2)
        title_budget = min(len(title_bytes), budget - creator_budget)
        creator_budget = min(len(creator_bytes), budget - title_budget)
        creator = creator_bytes[:creator_budget].decode("utf-8", errors="ignore").rstrip(" .")
        title = title_bytes[:title_budget].decode("utf-8", errors="ignore").rstrip(" .")

    filename = f"{creator} - {title}{ending}"
    if Path(filename).name != filename or "/" in filename or "\\" in filename:
        raise AppError("Cannot name the download: metadata did not produce a single filename.")
    return filename


def create_playlist_directory(destination: Path, info: Mapping[str, Any]) -> Path:
    """Create a fresh, safe folder without following existing entries or symlinks."""
    name = _metadata(info, ("title", "id"), "YouTube playlist").encode("utf-8")
    try:
        destination.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise AppError(f"Cannot create playlist destination {destination}: {error}") from error
    counter = 0
    while True:
        suffix = f" ({counter})" if counter else ""
        stem = name[:_MAX_FILENAME_BYTES - len(suffix.encode("utf-8"))].decode("utf-8", errors="ignore").rstrip(" .")
        candidate = destination / f"{stem}{suffix}"
        try:
            candidate.mkdir()
        except FileExistsError:
            counter += 1
        except OSError as error:
            raise AppError(f"Cannot create playlist directory {candidate}: {error}") from error
        else:
            return candidate


def publish_file(
    staged: Path, destination: Path, info: Mapping[str, Any], selection: Selection
) -> Path:
    """Atomically publish a completed file without replacing any existing entry."""
    counter = 0
    while True:
        candidate = destination / build_filename(info, selection.kind, selection.extension, counter)
        try:
            os.link(staged, candidate)
        except FileExistsError:
            counter += 1
        except OSError as error:
            raise AppError(f"Could not publish download to {candidate}: {error}") from error
        else:
            return candidate
