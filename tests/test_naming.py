from concurrent.futures import ThreadPoolExecutor
import errno
import os
from pathlib import Path
from threading import Barrier
import unicodedata

import pytest

from ytdl.models import AppError, Selection
from ytdl.naming import build_filename, publish_file


VIDEO_ID = "Abc_12-xyZ9"


def selection(kind="video", extension="mp4"):
    return Selection(kind=kind, extension=extension, height=None, bitrate=None, sources=())


@pytest.mark.parametrize(
    ("kind", "extension", "expected"),
    [
        ("audio", "mp3", f"Artist - Track - {VIDEO_ID}.mp3"),
        ("video", "mp4", f"Channel - Title - {VIDEO_ID}.mp4"),
    ],
)
def test_metadata_priorities(kind, extension, expected):
    info = {
        "id": VIDEO_ID,
        "artist": "Artist",
        "channel": "Channel",
        "uploader": "Uploader",
        "track": "Track",
        "title": "Title",
    }
    assert build_filename(info, kind, extension) == expected


@pytest.mark.parametrize(
    ("kind", "fields", "creator", "title"),
    [
        ("audio", {"artist": "Artist", "track": "Track"}, "Artist", "Track"),
        ("audio", {"channel": "Channel", "title": "Title"}, "Channel", "Title"),
        ("audio", {"uploader": "Uploader"}, "Uploader", VIDEO_ID),
        ("audio", {}, "Unknown Artist", VIDEO_ID),
        ("audio", {"artist": " \t", "channel": "Channel", "track": "\n", "title": "Title"}, "Channel", "Title"),
        ("audio", {"artist": None, "channel": "", "uploader": "Uploader"}, "Uploader", VIDEO_ID),
        ("video", {"channel": "Channel", "title": "Title"}, "Channel", "Title"),
        ("video", {"channel": " ", "uploader": "Uploader", "title": ""}, "Uploader", VIDEO_ID),
        ("video", {"artist": "Not the creator", "track": "Not the title"}, "Unknown Channel", VIDEO_ID),
        ("video", {}, "Unknown Channel", VIDEO_ID),
        ("video", {"channel": "...", "uploader": "Uploader", "title": "..."}, "Uploader", VIDEO_ID),
    ],
)
def test_metadata_fallbacks(kind, fields, creator, title):
    assert build_filename({"id": VIDEO_ID, **fields}, kind, "mkv") == f"{creator} - {title} - {VIDEO_ID}.mkv"


def test_unicode_is_normalized_without_losing_percent_or_ordinary_unicode():
    result = build_filename(
        {"id": VIDEO_ID, "artist": "  Cafe\u0301 日本 % .", "track": " 演奏 🎥 ."},
        "audio",
        "flac",
    )
    assert result == f"Café 日本 % - 演奏 🎥 - {VIDEO_ID}.flac"
    assert unicodedata.is_normalized("NFC", result)


def test_traversal_reserved_and_control_characters_are_safe():
    result = build_filename(
        {
            "id": VIDEO_ID,
            "channel": '../../evil\\name<>:"|?*\x00\n\x7f',
            "title": " ../..\\payload\t ",
        },
        "video",
        "mp4",
    )
    assert result == f"_.._evil_name__________ - _.._payload_ - {VIDEO_ID}.mp4"
    assert Path(result).name == result
    assert not any(char in result for char in '/\\<>:"|?*\x00\n\t\x7f')


@pytest.mark.parametrize("counter", [0, 1, 12, 123456789])
@pytest.mark.parametrize(
    ("creator", "title"),
    [
        ("界🎥" * 100, "é演" * 100),
        ("A", "界" * 400),
        ("界" * 400, "T"),
        ("long." * 200, "long." * 200),
    ],
)
def test_utf8_limit_preserves_id_extension_and_collision_suffix(creator, title, counter):
    result = build_filename(
        {"id": VIDEO_ID, "channel": creator, "title": title}, "video", "webm", counter
    )
    suffix = f" ({counter})" if counter else ""
    assert result.endswith(f" - {VIDEO_ID}{suffix}.webm")
    assert len(result.encode("utf-8")) <= 240
    assert result.encode("utf-8").decode("utf-8") == result
    assert "�" not in result
    assert Path(result).name == result


@pytest.mark.parametrize("video_id", [None, "", "../escape12", "too-short", "a" * 12, "界" * 11])
def test_invalid_id_cannot_be_mangled_into_a_filename(video_id):
    with pytest.raises(AppError, match="video ID"):
        build_filename({"id": video_id}, "video", "mp4")


@pytest.mark.parametrize("extension", ["../mp4", "a/b", "a\\b", ".mp4", "", "mp4\x00"])
def test_invalid_extension_cannot_escape_destination(extension):
    with pytest.raises(AppError, match="extension"):
        build_filename({"id": VIDEO_ID}, "video", extension)


def test_counter_suffix_and_invalid_negative_counter():
    info = {"id": VIDEO_ID, "channel": "Creator", "title": "Title"}
    assert build_filename(info, "video", "mkv", 2) == f"Creator - Title - {VIDEO_ID} (2).mkv"
    with pytest.raises(ValueError, match="negative"):
        build_filename(info, "video", "mkv", -1)


def test_publication_uses_hard_link_and_keeps_staging_for_owner_cleanup(tmp_path):
    staged = tmp_path / "staged.mp4"
    staged.write_bytes(b"completed media")
    destination = tmp_path / "Downloads"
    destination.mkdir()
    info = {"id": VIDEO_ID, "channel": "Creator", "title": "Title"}
    published = publish_file(staged, destination, info, selection())
    assert published == destination / f"Creator - Title - {VIDEO_ID}.mp4"
    assert published.read_bytes() == b"completed media"
    assert os.stat(published).st_ino == os.stat(staged).st_ino
    staged.unlink()
    assert published.read_bytes() == b"completed media"


def test_existing_files_get_incrementing_collision_suffixes(tmp_path):
    staged = tmp_path / "staged"
    staged.write_bytes(b"new")
    destination = tmp_path / "Downloads"
    destination.mkdir()
    info = {"id": VIDEO_ID}
    first = destination / build_filename(info, "audio", "wav")
    second = destination / build_filename(info, "audio", "wav", 1)
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    published = publish_file(staged, destination, info, selection("audio", "wav"))
    assert published == destination / build_filename(info, "audio", "wav", 2)
    assert published.read_bytes() == b"new"
    assert first.read_bytes() == b"first"
    assert second.read_bytes() == b"second"


@pytest.mark.parametrize("broken", [False, True])
def test_symlink_is_a_collision_even_if_its_target_does_not_exist(tmp_path, broken):
    staged = tmp_path / "staged"
    staged.write_bytes(b"new")
    destination = tmp_path / "Downloads"
    destination.mkdir()
    info = {"id": VIDEO_ID}
    target = tmp_path / "target"
    if not broken:
        target.write_bytes(b"original target")
    existing = destination / build_filename(info, "video", "mp4")
    existing.symlink_to(target)
    published = publish_file(staged, destination, info, selection())
    assert published == destination / build_filename(info, "video", "mp4", 1)
    assert existing.is_symlink()
    assert existing.readlink() == target
    if not broken:
        assert target.read_bytes() == b"original target"
    else:
        assert not target.exists()


def test_competing_publications_are_both_preserved(tmp_path, monkeypatch):
    destination = tmp_path / "Downloads"
    destination.mkdir()
    staged = [tmp_path / "one", tmp_path / "two"]
    staged[0].write_bytes(b"first payload")
    staged[1].write_bytes(b"second payload")
    info = {"id": VIDEO_ID}
    initial = destination / build_filename(info, "video", "mp4")
    synchronize = Barrier(2, timeout=5)
    real_link = os.link

    def competing_link(source, target):
        if target == initial:
            synchronize.wait()
        real_link(source, target)

    monkeypatch.setattr("ytdl.naming.os.link", competing_link)
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(publish_file, source, destination, info, selection()) for source in staged]
        published = [future.result(timeout=10) for future in futures]
    assert set(published) == {initial, destination / build_filename(info, "video", "mp4", 1)}
    assert {path.read_bytes() for path in published} == {b"first payload", b"second payload"}


def test_failed_publication_reports_cause_and_preserves_existing_file(tmp_path, monkeypatch):
    destination = tmp_path / "Downloads"
    destination.mkdir()
    staged = tmp_path / "staged"
    staged.write_bytes(b"new payload")
    info = {"id": VIDEO_ID}
    existing = destination / build_filename(info, "video", "mp4")
    existing.write_bytes(b"existing payload")
    real_link = os.link

    def deny_new_link(source, target):
        if target == existing:
            real_link(source, target)
        raise PermissionError(errno.EACCES, "Permission denied", str(target))

    monkeypatch.setattr("ytdl.naming.os.link", deny_new_link)
    with pytest.raises(AppError, match="Could not publish.*Permission denied") as captured:
        publish_file(staged, destination, info, selection())
    assert isinstance(captured.value.__cause__, PermissionError)
    assert existing.read_bytes() == b"existing payload"
    assert staged.read_bytes() == b"new payload"
    assert set(destination.iterdir()) == {existing}


def test_missing_destination_does_not_create_it_or_use_a_fallback(tmp_path):
    staged = tmp_path / "staged"
    staged.write_bytes(b"new")
    destination = tmp_path / "missing"
    with pytest.raises(AppError, match="Could not publish") as captured:
        publish_file(staged, destination, {"id": VIDEO_ID}, selection())
    assert isinstance(captured.value.__cause__, FileNotFoundError)
    assert not destination.exists()
    assert staged.read_bytes() == b"new"
    assert set(tmp_path.iterdir()) == {staged}
