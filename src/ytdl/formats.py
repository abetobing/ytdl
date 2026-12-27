"""Derive menus and exact source selections from metadata and local tools."""

from typing import Any

from .models import AppError, Capabilities, DownloadRequest, MediaKind, OutputFormat, Selection

AUDIO_SPECS: dict[str, tuple[str, str, tuple[int, ...]]] = {
    "mp3": ("libmp3lame", "mp3", (128, 192, 256, 320)),
    "wav": ("pcm_s24le", "wav", ()),
    "m4a": ("aac", "ipod", (128, 192, 256)),
    "flac": ("flac", "flac", ()),
    "opus": ("libopus", "opus", (96, 128, 160, 192)),
}
VIDEO_MUXERS = {"mp4": "mp4", "webm": "webm", "mkv": "matroska"}
_VIDEO_CODECS = {
    "mp4": frozenset({"h264", "hevc", "av1"}),
    "webm": frozenset({"vp8", "vp9", "av1"}),
    "mkv": frozenset({"h264", "hevc", "av1", "vp8", "vp9"}),
}
_AUDIO_CODECS = {
    "mp4": frozenset({"aac"}),
    "webm": frozenset({"opus", "vorbis"}),
    "mkv": frozenset({"aac", "opus", "vorbis", "mp3", "flac"}),
}
_CODEC_ALIASES = {
    "avc1": "h264", "avc3": "h264", "h264": "h264",
    "hvc1": "hevc", "hev1": "hevc", "h265": "hevc", "hevc": "hevc",
    "av01": "av1", "av1": "av1", "vp09": "vp9", "vp9": "vp9",
    "vp08": "vp8", "vp8": "vp8", "mp4a": "aac", "aac": "aac",
    "mp3float": "mp3",
}
_DECODERS = {
    "aac": frozenset({"aac", "aac_fixed"}),
    "opus": frozenset({"opus", "libopus"}),
    "vorbis": frozenset({"vorbis", "libvorbis"}),
    "mp3": frozenset({"mp3", "mp3float"}),
    "flac": frozenset({"flac"}),
    "alac": frozenset({"alac"}),
}


def normalize_codec(value: str | None) -> str:
    """Normalize yt-dlp codec prefixes; absent codecs become ``none``."""
    if not value:
        return "none"
    codec = value.strip().lower().split(".", 1)[0]
    return _CODEC_ALIASES.get(codec, codec) or "none"


def playable_formats(info: dict[str, Any]) -> list[dict[str, Any]]:
    """Return original non-DRM media dictionaries in yt-dlp source order."""
    return [
        source for source in info.get("formats", ()) or ()
        if isinstance(source, dict)
        and source.get("url")
        and str(source.get("format_id") or "").strip()
        and not source.get("has_drm")
        and source.get("protocol") != "mhtml"
        and source.get("ext") not in {"mhtml", "jpg", "jpeg", "png", "webp", "gif"}
        and any(normalize_codec(source.get(key)) not in {"none", "images", "image", "sb"}
                for key in ("vcodec", "acodec"))
    ]


def _decodable(source: dict[str, Any], capabilities: Capabilities) -> bool:
    codec = normalize_codec(source.get("acodec"))
    if codec.startswith("pcm_"):
        return codec in capabilities.decoders
    return bool(_DECODERS.get(codec, frozenset()) & capabilities.decoders)


def _candidates(
    info: dict[str, Any], capabilities: Capabilities, kind: MediaKind,
) -> dict[str, dict[int | None, tuple[dict[str, Any], ...]]]:
    sources = playable_formats(info)
    audio = [s for s in sources if normalize_codec(s.get("acodec")) != "none"]
    candidates: dict[str, dict[int | None, tuple[dict[str, Any], ...]]] = {}
    if kind == "audio":
        decodable = [s for s in audio if _decodable(s, capabilities)]
        audio_only = [s for s in decodable if normalize_codec(s.get("vcodec")) == "none"]
        if decodable:
            best = (audio_only or decodable)[-1]
            for extension, (encoder, muxer, bitrates) in AUDIO_SPECS.items():
                if encoder in capabilities.encoders and muxer in capabilities.muxers:
                    candidates[extension] = {q: (best,) for q in bitrates or (None,)}
    elif kind == "video":
        for extension, muxer in VIDEO_MUXERS.items():
            if muxer not in capabilities.muxers:
                continue
            audio_only = [
                s for s in audio if normalize_codec(s.get("vcodec")) == "none"
                and normalize_codec(s.get("acodec")) in _AUDIO_CODECS[extension]
            ]
            heights = {}
            for source in sources:
                height = source.get("height")
                if type(height) is not int or height <= 0:
                    continue
                if normalize_codec(source.get("vcodec")) not in _VIDEO_CODECS[extension]:
                    continue
                acodec = normalize_codec(source.get("acodec"))
                if acodec in _AUDIO_CODECS[extension]:
                    selected = (source,)
                elif acodec == "none" and audio_only:
                    selected = (source, audio_only[-1])
                elif acodec == "none" and not audio:
                    selected = (source,)
                else:
                    continue
                heights[height] = selected
            if heights:
                candidates[extension] = heights
    else:
        raise AppError(f"Unsupported media type: {kind}.")
    return candidates


def available_options(
    info: dict[str, Any], capabilities: Capabilities, kind: MediaKind,
) -> tuple[OutputFormat, ...]:
    candidates = _candidates(info, capabilities, kind)
    if not candidates:
        raise AppError(
            f"No achievable {kind} formats: source codecs, resolutions, or installed "
            "FFmpeg encoders, decoders, and muxers are incompatible."
        )
    return tuple(
        OutputFormat(extension, "resolution", tuple(sorted(qualities, reverse=True)))
        if kind == "video" else
        OutputFormat(extension, "bitrate" if AUDIO_SPECS[extension][2] else "source",
                     AUDIO_SPECS[extension][2])
        for extension, qualities in candidates.items()
    )


def select_download(
    info: dict[str, Any], capabilities: Capabilities, kind: MediaKind,
    extension: str, quality: int | None,
) -> Selection:
    candidates = _candidates(info, capabilities, kind)
    qualities = candidates.get(extension)
    if qualities is None:
        raise AppError(f"The {extension} format is not available for {kind}.")
    if (quality is not None and type(quality) is not int) or quality not in qualities:
        raise AppError(f"The selected quality is not available for {extension}.")
    return Selection(
        kind, extension, quality if kind == "video" else None,
        quality if kind == "audio" else None, qualities[quality],
    )


def select_request(
    info: dict[str, Any], capabilities: Capabilities, request: DownloadRequest,
) -> Selection:
    """Resolve reusable preferences against this video's compatible streams."""
    quality = request.quality
    if request.allow_lower:
        options = available_options(info, capabilities, request.kind)
        option = next((item for item in options if item.extension == request.extension), None)
        if option is None:
            raise AppError(f"The {request.extension} format is not available for {request.kind}.")
        quality = next((height for height in option.qualities if height <= request.quality), None)
        if quality is None:
            raise AppError(f"No {request.extension} video resolution at or below {request.quality} is available.")
    return select_download(info, capabilities, request.kind, request.extension, quality)
