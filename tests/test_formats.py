from dataclasses import replace

import pytest

from ytdl.formats import (
    AUDIO_SPECS, VIDEO_MUXERS, available_options, normalize_codec,
    playable_formats, select_download,
)
from ytdl.models import AppError, Capabilities


@pytest.fixture
def tools():
    return Capabilities(
        "ffmpeg", "ffprobe", "deno",
        frozenset({"libmp3lame", "pcm_s24le", "aac", "flac", "libopus"}),
        frozenset({"aac", "opus", "vorbis", "mp3float", "flac", "alac", "pcm_s16le"}),
        frozenset({"mp4", "webm", "matroska", "mp3", "wav", "ipod", "flac", "opus"}),
    )


def source(identifier, video="none", audio="none", height=None, **extra):
    return dict(format_id=identifier, url=f"https://example.invalid/{identifier}",
                vcodec=video, acodec=audio, height=height, **extra)


def metadata(*sources):
    return {"formats": list(sources)}


@pytest.mark.parametrize("extension,video,audio", [
    ("mp4", "avc1.640028", "mp4a.40.2"),
    ("webm", "vp09.00.41.08", "opus"),
    ("mkv", "hev1.1.6.L93.B0", "flac"),
])
def test_every_video_menu_choice_selects_exact_original_sources(tools, extension, video, audio):
    lower = source("low", video, height=360)
    higher = source("high", video, height=1080)
    sound = source("sound", audio=audio)
    info = metadata(lower, higher, sound)
    option = next(o for o in available_options(info, tools, "video") if o.extension == extension)
    assert option.quality_kind == "resolution"
    assert option.qualities == (1080, 360)
    for height, expected in ((360, lower), (1080, higher)):
        selected = select_download(info, tools, "video", extension, height)
        assert selected.height == height
        assert selected.bitrate is None
        assert selected.sources[0] is expected
        assert selected.sources[1] is sound


def test_video_menu_order_and_best_source_order_not_numeric_bitrate(tools):
    worse = source("worse", "av01.0.08M.08", height=720, tbr=9000)
    best = source("best", "av01.0.08M.08", height=720, tbr=100)
    aac_worse = source("aac-worse", audio="aac", abr=300)
    aac_best = source("aac-best", audio="aac", abr=128)
    opus = source("opus", audio="opus")
    info = metadata(worse, best, aac_worse, aac_best, opus)
    assert [o.extension for o in available_options(info, tools, "video")] == ["mp4", "webm", "mkv"]
    for extension, expected_audio in (("mp4", aac_best), ("webm", opus), ("mkv", opus)):
        selection = select_download(info, tools, "video", extension, 720)
        assert selection.sources[0] is best
        assert selection.sources[1] is expected_audio


@pytest.mark.parametrize("extension,video,audio", [
    ("mp4", "hvc1.1.6.L93.B0", "aac"),
    ("webm", "vp8", "vorbis"),
    ("mkv", "h264", "mp3"),
])
def test_combined_sources_work_without_separate_streams(tools, extension, video, audio):
    combined = source("combined", video, audio, 480)
    selection = select_download(metadata(combined), tools, "video", extension, 480)
    assert len(selection.sources) == 1
    assert selection.sources[0] is combined


def test_combined_and_separate_video_compete_by_original_order(tools):
    combined = source("combined", "h264", "aac", 720)
    video = source("video", "h264", height=720)
    audio = source("audio", audio="aac")
    assert select_download(metadata(video, audio, combined), tools, "video", "mp4", 720).sources == (combined,)
    selected = select_download(metadata(combined, video, audio), tools, "video", "mp4", 720)
    assert selected.sources == (video, audio)


def test_silent_source_permits_video_only(tools):
    video = source("silent", "av1", height=360)
    for option in available_options(metadata(video), tools, "video"):
        assert select_download(metadata(video), tools, "video", option.extension, 360).sources == (video,)


@pytest.mark.parametrize("sound", [
    source("opus", audio="opus"),
    source("unknown", audio="unrecognized"),
    source("combined", "vp9", "opus", 480),
])
def test_video_never_silently_discards_present_audio(tools, sound):
    info = metadata(source("video", "h264", height=720), sound)
    with pytest.raises(AppError, match="not available"):
        select_download(info, tools, "video", "mp4", 720)


@pytest.mark.parametrize("extension,video,audio", [
    ("mp4", "vp9", "aac"), ("mp4", "h264", "opus"),
    ("webm", "h264", "opus"), ("webm", "vp9", "aac"),
    ("mkv", "theora", "opus"), ("mkv", "h264", "alac"),
])
def test_incompatible_combined_container_is_not_offered(tools, extension, video, audio):
    with pytest.raises(AppError, match="not available"):
        select_download(metadata(source("bad", video, audio, 720)), tools, "video", extension, 720)


def test_duplicate_and_unknown_heights_do_not_create_qualities(tools):
    info = metadata(*(source(str(index), "h264", height=height)
                      for index, height in enumerate((None, 0, -1, True, "720", 720, 720, 1080))))
    assert available_options(info, tools, "video")[0].qualities == (1080, 720)
    assert select_download(info, tools, "video", "mp4", 720).sources[0] is info["formats"][6]
    for quality in (None, 480, 2160, True, 720.0):
        with pytest.raises(AppError, match="quality"):
            select_download(info, tools, "video", "mp4", quality)


def test_unknown_height_cannot_become_an_invented_resolution(tools):
    with pytest.raises(AppError, match="No achievable video"):
        available_options(metadata(source("unknown", "h264")), tools, "video")


@pytest.mark.parametrize("extension,expected", [
    ("mp3", (128, 192, 256, 320)), ("wav", ()),
    ("m4a", (128, 192, 256)), ("flac", ()),
    ("opus", (96, 128, 160, 192)),
])
def test_all_audio_quality_menus_match_exact_selections(tools, extension, expected):
    sound = source("audio", audio="opus")
    info = metadata(sound)
    options = available_options(info, tools, "audio")
    assert [o.extension for o in options] == ["mp3", "wav", "m4a", "flac", "opus"]
    option = next(o for o in options if o.extension == extension)
    assert option.qualities == expected
    assert option.quality_kind == ("bitrate" if expected else "source")
    for bitrate in expected or (None,):
        selection = select_download(info, tools, "audio", extension, bitrate)
        assert selection.bitrate == bitrate
        assert selection.height is None
        assert selection.sources[0] is sound
    for invalid in ((None, 1000, True, 128.0) if expected else (128, 0)):
        with pytest.raises(AppError, match="quality"):
            select_download(info, tools, "audio", extension, invalid)


def test_audio_only_wins_over_larger_combined_and_best_order_wins(tools):
    first = source("first", audio="aac", abr=320)
    last = source("last", audio="opus", abr=64)
    combined = source("combined", "h264", "aac", 1080, tbr=10000)
    selected = select_download(metadata(first, last, combined), tools, "audio", "mp3", 128)
    assert selected.sources[0] is last


def test_audio_falls_back_to_best_decodable_combined(tools):
    bad_audio = source("bad", audio="unknown")
    first = source("first", "h264", "aac", 360)
    last = source("last", "vp9", "opus", 1080)
    selected = select_download(metadata(first, bad_audio, last), tools, "audio", "wav", None)
    assert selected.sources[0] is last


@pytest.mark.parametrize("codec,decoder", [
    ("mp4a.40.2", "aac"), ("aac", "aac_fixed"),
    ("opus", "opus"), ("opus", "libopus"),
    ("vorbis", "vorbis"), ("vorbis", "libvorbis"),
    ("mp3", "mp3"), ("mp3", "mp3float"),
    ("flac", "flac"), ("alac", "alac"),
    ("pcm_s16le", "pcm_s16le"), ("pcm_s24be", "pcm_s24be"),
])
def test_supported_source_decoders(tools, codec, decoder):
    only_decoder = replace(tools, decoders=frozenset({decoder}))
    sound = source("sound", audio=codec)
    assert select_download(metadata(sound), only_decoder, "audio", "flac", None).sources[0] is sound


def test_missing_decoder_omits_all_audio_but_does_not_prevent_stream_copy(tools):
    info = metadata(source("combined", "h264", "aac", 720))
    no_decoders = replace(tools, decoders=frozenset())
    with pytest.raises(AppError, match="No achievable audio"):
        available_options(info, no_decoders, "audio")
    assert select_download(info, no_decoders, "video", "mp4", 720).height == 720


@pytest.mark.parametrize("extension", AUDIO_SPECS)
@pytest.mark.parametrize("missing", ["encoder", "muxer"])
def test_missing_audio_processing_capability_omits_format(tools, extension, missing):
    encoder, muxer, _ = AUDIO_SPECS[extension]
    tools = replace(tools, **({"encoders": tools.encoders - {encoder}} if missing == "encoder"
                              else {"muxers": tools.muxers - {muxer}}))
    info = metadata(source("audio", audio="aac"))
    assert extension not in [o.extension for o in available_options(info, tools, "audio")]
    with pytest.raises(AppError, match="not available"):
        select_download(info, tools, "audio", extension, None)


@pytest.mark.parametrize("extension,muxer", VIDEO_MUXERS.items())
def test_missing_video_muxer_omits_container(tools, extension, muxer):
    info = metadata(source("video", "av1", height=720))
    tools = replace(tools, muxers=tools.muxers - {muxer})
    assert extension not in [o.extension for o in available_options(info, tools, "video")]
    with pytest.raises(AppError, match="not available"):
        select_download(info, tools, "video", extension, 720)


@pytest.mark.parametrize("info", [{}, {"formats": None}, {"formats": []}])
@pytest.mark.parametrize("kind", ["video", "audio"])
def test_empty_media_reports_clear_error(tools, info, kind):
    with pytest.raises(AppError, match=f"No achievable {kind}"):
        available_options(info, tools, kind)


def test_playable_filter_preserves_source_identity_and_order():
    audio = source("audio", audio="aac")
    video = source("video", "h264", height=720)
    rejected = [
        source("drm", "h264", has_drm=True),
        source("storyboard", "images", protocol="mhtml"),
        source("image", "images", ext="jpg"),
        source("sb", "sb"), source("empty"),
        dict(audio, url=""), dict(audio, format_id=""), {}, None,
    ]
    result = playable_formats(metadata(audio, *rejected, video))
    assert len(result) == 2
    assert result[0] is audio
    assert result[1] is video
    assert playable_formats({"formats": None}) == []


def test_drm_audio_does_not_prevent_genuinely_playable_silent_video(tools):
    video = source("silent", "h264", height=480)
    drm = source("drm", audio="aac", has_drm=True)
    assert select_download(metadata(video, drm), tools, "video", "mp4", 480).sources == (video,)


@pytest.mark.parametrize("value,expected", [
    (None, "none"), ("", "none"), ("NONE", "none"),
    (" avc1.640028 ", "h264"), ("avc3.4d401e", "h264"),
    ("hvc1.1.6.L93.B0", "hevc"), ("hev1.1.6.L93.B0", "hevc"),
    ("av01.0.08M.08", "av1"), ("vp09.00.41.08", "vp9"),
    ("vp08.00", "vp8"), ("mp4a.40.2", "aac"),
    ("pcm_s24le", "pcm_s24le"), ("mp3float", "mp3"), ("unknown", "unknown"),
])
def test_codec_prefix_normalization(value, expected):
    assert normalize_codec(value) == expected


def test_unsupported_media_branch_rejected(tools):
    with pytest.raises(AppError, match="Unsupported media"):
        available_options({}, tools, "image")
