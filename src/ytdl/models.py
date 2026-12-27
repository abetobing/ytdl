"""Contracts shared by the terminal, selection, and download layers."""

from dataclasses import dataclass
from typing import Any, Literal

MediaKind = Literal["video", "audio"]


class AppError(Exception):
    """An expected failure suitable for presentation without a traceback."""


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
