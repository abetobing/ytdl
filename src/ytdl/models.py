"""Contracts shared by the terminal, selection, and download layers."""

from dataclasses import dataclass
from typing import Any, Literal

MediaKind = Literal["video", "audio"]


class AppError(Exception):
    """An expected failure suitable for presentation without a traceback."""


class RunStopped(AppError):
    """A failure that must stop the whole invocation, not just one video."""


class CooldownStopped(RunStopped):
    """YouTube blocked the invocation after its one recovery cycle."""


class StorageError(RunStopped):
    """Durable coordination or private progress cannot be used safely."""


class BotCheckDetected(AppError):
    """A confirmed bot check for the session recovery boundary."""


@dataclass(frozen=True)
class Capabilities:
    ffmpeg: str
    ffprobe: str
    deno: str
    encoders: frozenset[str]
    decoders: frozenset[str]
    muxers: frozenset[str]


@dataclass(frozen=True)
class OutputFormat:
    extension: str
    quality_kind: Literal["resolution", "bitrate", "source"]
    qualities: tuple[int, ...]


@dataclass(frozen=True)
class Selection:
    kind: MediaKind
    extension: str
    height: int | None
    bitrate: int | None
    sources: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class DownloadRequest:
    """Reusable output preferences, independent of any video's source streams."""

    kind: MediaKind
    extension: str
    quality: int | None
    allow_lower: bool = False


@dataclass(frozen=True)
class BulkResult:
    total: int
    succeeded: int
    failed: int
