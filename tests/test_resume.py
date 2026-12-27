"""Private, stat-verified resume without network access or real media."""

from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import contextmanager
import os
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest

from ytdl import backend, cli, naming, session as session_module, storage
from ytdl.models import AppError, Capabilities, CooldownStopped, DownloadRequest, StorageError
from ytdl.session import RunSession


VIDEO_ID = "gFZhuyXWHR0"
OTHER_ID = "abcdefghijk"
URL = f"https://www.youtube.com/watch?v={VIDEO_ID}"
PLAYLIST_URL = "https://www.youtube.com/playlist?list=PL_resume_test"
REQUEST = DownloadRequest("audio", "mp3", 192)
KEY = f"1:{VIDEO_ID}"
CAPS = Capabilities(
    "ffmpeg", "ffprobe", "deno", frozenset({"libmp3lame"}),
    frozenset({"aac"}), frozenset({"mp3"}),
)


def record_file(session, *, key=KEY, video_id=VIDEO_ID, ordinal=1, name="first.mp3"):
    session.start_item(key, video_id, ordinal)
    path = session.output_dir / name
    path.write_bytes(b"synthetic local output")
    session.complete_item(key, path)
    return path


def quiet_open(url=URL, request=REQUEST, *, resume=False):
    return RunSession.open(url, request, resume=resume, report=lambda message: None)


def test_resume_reuses_private_job_destination_preferences_and_new_invocation(isolated_storage):
    destination = isolated_storage["downloads"] / "Original playlist"
    with quiet_open(request=None) as original:
        original.set_request(REQUEST)
        original.set_destination(destination)
        path = record_file(original)
        job_id, run_id = original.job_id, original.run_id

    with quiet_open(request=None, resume=True) as resumed:
        assert resumed.job_id == job_id
        assert resumed.run_id != run_id
        assert resumed.request == REQUEST
        assert resumed.output_dir == destination.resolve()
        with resumed.item_scope(KEY, VIDEO_ID, 1):
            assert resumed.is_complete(KEY)
            assert resumed.completed_path(KEY) == path
        assert resumed.skipped == 1
        assert resumed.journal.get_item(job_id, KEY)["status"] == "complete"
        resumed.finish(True)

    assert path.read_bytes() == b"synthetic local output"
    assert storage.JobJournal(isolated_storage["private"]).get_job(job_id)["status"] == "complete"
    with pytest.raises(AppError, match="No unfinished download job"):
        with quiet_open(resume=True):
            pytest.fail("A completed job must not be selected for resume")


@pytest.mark.parametrize("change", ["missing", "size", "mtime", "empty", "directory", "symlink"])
def test_changed_completed_output_requeues_without_deleting_output(run_session, change):
    path = record_file(run_session)
    saved = path.stat()
    replacement = None
    if change == "missing":
        path.unlink()
    elif change == "size":
        path.write_bytes(b"longer replacement synthetic output")
        os.utime(path, ns=(saved.st_atime_ns, saved.st_mtime_ns))
    elif change == "mtime":
        os.utime(path, ns=(saved.st_atime_ns, saved.st_mtime_ns + 1_000_000_000))
    elif change == "empty":
        path.write_bytes(b"")
    elif change == "directory":
        path.unlink()
        path.mkdir()
    else:
        replacement = path.with_name("replacement.mp3")
        replacement.write_bytes(path.read_bytes())
        os.utime(replacement, ns=(saved.st_atime_ns, saved.st_mtime_ns))
        path.unlink()
        path.symlink_to(replacement)

    assert not run_session.is_complete(KEY)
    assert run_session.skipped == 0
    run_session.start_item(KEY, VIDEO_ID, 1)
    row = run_session.journal.get_item(run_session.job_id, KEY)
    assert row["status"] == "pending"
    assert row["path"] is None and row["size"] is None and row["mtime_ns"] is None
    if change == "missing":
        assert not path.exists()
    elif change == "directory":
        assert path.is_dir()
    elif change == "symlink":
        assert path.is_symlink()
        assert replacement.read_bytes() == b"synthetic local output"
    else:
        assert path.is_file()


@pytest.mark.parametrize("kind", ["empty", "directory"])
def test_matching_stat_record_still_requires_positive_regular_file(run_session, kind):
    path = record_file(run_session)
    path.unlink()
    if kind == "empty":
        path.touch()
    else:
        path.mkdir()
    current = path.stat()
    # Even an internally consistent private row cannot authorize a non-media file.
    with run_session.journal.transaction() as connection:
        connection.execute(
            "UPDATE items SET size=?,mtime_ns=? WHERE job_id=? AND item_key=?",
            (current.st_size, current.st_mtime_ns, run_session.job_id, KEY),
        )
    assert not run_session.is_complete(KEY)
    assert path.exists()


@pytest.mark.parametrize("new_key", [f"2:{VIDEO_ID}", f"1:{OTHER_ID}", "1:unavailable"])
def test_changed_ordinal_or_video_identity_does_not_skip(run_session, new_key):
    path = record_file(run_session)
    assert not run_session.is_complete(new_key)
    assert run_session.skipped == 0
    ordinal, video_id = new_key.split(":", 1)
    run_session.start_item(new_key, None if video_id == "unavailable" else video_id, int(ordinal))
    assert run_session.journal.get_item(run_session.job_id, KEY)["status"] == "complete"
    assert run_session.journal.get_item(run_session.job_id, new_key)["status"] == "pending"
    assert path.read_bytes() == b"synthetic local output"


@pytest.mark.parametrize("error", [KeyboardInterrupt(), CancelledError(), CooldownStopped("blocked again")])
def test_interrupted_job_preserves_completed_media_and_requeues_pending(isolated_storage, error):
    destination = isolated_storage["downloads"] / "Interrupted"
    pending_key = f"2:{OTHER_ID}"
    with pytest.raises(type(error)):
        with quiet_open() as session:
            session.set_destination(destination)
            path = record_file(session)
            session.start_item(pending_key, OTHER_ID, 2)
            job_id = session.job_id
            raise error

    journal = storage.JobJournal(isolated_storage["private"])
    assert journal.get_job(job_id)["status"] == "interrupted"
    assert path.read_bytes() == b"synthetic local output"
    with quiet_open(request=None, resume=True) as resumed:
        assert resumed.job_id == job_id
        assert resumed.output_dir == destination
        assert resumed.is_complete(KEY)
        assert not resumed.is_complete(pending_key)
        assert resumed.journal.get_item(job_id, pending_key)["status"] == "pending"


@pytest.mark.parametrize("failure_at", ["shared_event", "private_completion"])
def test_storage_failure_stops_sibling_work_and_preserves_published_files(isolated_storage, monkeypatch, failure_at):
    second_key = f"2:{OTHER_ID}"
    failure = StorageError("durable storage became unavailable")
    with pytest.raises(StorageError, match="durable storage became unavailable"):
        with quiet_open() as session:
            session.set_destination(isolated_storage["downloads"] / "Storage failure")
            first = record_file(session)
            session.start_item(second_key, OTHER_ID, 2)
            second = session.output_dir / "second.mp3"
            second.write_bytes(b"published before state failure")
            job_id = session.job_id

            def fail(*args, **kwargs):
                raise failure

            with monkeypatch.context() as patcher:
                if failure_at == "shared_event":
                    patcher.setattr(session.shared, "append_event", fail)
                else:
                    patcher.setattr(session.journal, "complete_item", fail)
                with pytest.raises(StorageError) as caught:
                    session.complete_item(second_key, second)
                assert caught.value is failure
                with pytest.raises(StorageError) as checkpoint:
                    session.checkpoint()
                assert checkpoint.value is failure
                with pytest.raises(StorageError):
                    session.start_item("3:unavailable", None, 3)
            raise failure

    assert first.read_bytes() == b"synthetic local output"
    assert second.read_bytes() == b"published before state failure"
    with quiet_open(resume=True) as resumed:
        assert resumed.job_id == job_id
        assert resumed.is_complete(KEY)
        assert resumed.is_complete(second_key) is (failure_at == "shared_event")
        assert resumed.journal.get_item(job_id, "3:unavailable") is None


@pytest.mark.parametrize("saved_request,mismatch", [
    (REQUEST, DownloadRequest("audio", "mp3", 320)),
    (REQUEST, DownloadRequest("audio", "flac", None)),
    (REQUEST, DownloadRequest("video", "mp4", 1080)),
    (DownloadRequest("video", "mp4", 1080), DownloadRequest("video", "mp4", 1080, allow_lower=True)),
])
def test_resume_rejects_mismatched_explicit_options_without_mutating_job(isolated_storage, saved_request, mismatch):
    with quiet_open(request=saved_request) as session:
        session.set_destination(isolated_storage["downloads"] / "Saved")
        path = record_file(session)
        job_id = session.job_id
    with pytest.raises(AppError, match="Resume options do not match the saved job; omit --resume"):
        with quiet_open(request=mismatch, resume=True):
            pytest.fail("Mismatched options must not resume a job")
    row = storage.JobJournal(isolated_storage["private"]).get_item(job_id, KEY)
    assert row["status"] == "complete" and Path(row["path"]) == path
    assert path.read_bytes() == b"synthetic local output"


def test_resume_matches_older_options_but_implicit_resume_selects_latest_unfinished(isolated_storage):
    other_request = DownloadRequest("audio", "flac", None)
    with quiet_open() as older:
        older_id = older.job_id
    with quiet_open(request=other_request) as newer:
        newer_id = newer.job_id
    journal = storage.JobJournal(isolated_storage["private"])
    journal.update_job(older_id, updated_utc=10.0)
    journal.update_job(newer_id, updated_utc=20.0)
    with quiet_open(request=None, resume=True) as latest:
        assert latest.job_id == newer_id
        assert latest.request == other_request
    with quiet_open(resume=True) as matching:
        assert matching.job_id == older_id
        assert matching.request == REQUEST


def test_resume_can_save_choices_for_an_unconfigured_job(isolated_storage):
    with quiet_open(request=None) as original:
        job_id = original.job_id
        assert original.request is None
    with quiet_open(resume=True) as resumed:
        assert resumed.job_id == job_id
        assert resumed.request == REQUEST
    with quiet_open(request=None, resume=True) as reopened:
        assert reopened.request == REQUEST


def test_missing_resume_job_never_creates_a_job_or_destination(isolated_storage):
    with pytest.raises(AppError, match="No unfinished download job matches this URL"):
        with quiet_open(resume=True):
            pytest.fail("Resume must not silently start a new job")
    journal = storage.JobJournal(isolated_storage["private"])
    with journal.transaction(write=False) as connection:
        assert connection.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
    assert not isolated_storage["downloads"].exists()


def test_resume_is_private_even_when_shared_audit_contains_another_users_job(isolated_storage, monkeypatch, tmp_path):
    with quiet_open() as original:
        original.set_destination(isolated_storage["downloads"] / "Owner only")
        path = record_file(original)
        job_id = original.job_id
    other_home = tmp_path / "other-home"
    (other_home / "Downloads").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: other_home))
    monkeypatch.setattr(storage, "private_state_path", lambda: tmp_path / "other-private" / "resume.sqlite3")
    with pytest.raises(AppError, match="No unfinished download job"):
        with quiet_open(resume=True):
            pytest.fail("Shared audit rows must not authorize another user's job")
    assert path.read_bytes() == b"synthetic local output"
    owner_journal = storage.JobJournal(isolated_storage["private"])
    assert owner_journal.get_item(job_id, KEY)["status"] == "complete"
    with storage.SharedLog(isolated_storage["shared"]).transaction(write=False) as connection:
        assert connection.execute(
            "SELECT 1 FROM events WHERE job_id=? AND code='item_completed'", (job_id,),
        ).fetchone() is not None


@pytest.mark.parametrize("unsafe", ["outside_downloads", "foreign_downloads", "nested_symlink", "reparse"])
def test_resume_rejects_unsafe_saved_destination(isolated_storage, monkeypatch, tmp_path, unsafe):
    with quiet_open() as original:
        original.set_destination(isolated_storage["downloads"] / "Safe")
        job_id = original.job_id
    if unsafe == "outside_downloads":
        destination = tmp_path / "outside"
        destination.mkdir()
    elif unsafe == "foreign_downloads":
        destination = tmp_path / "another-user" / "Downloads" / "Playlist"
        destination.mkdir(parents=True)
    elif unsafe == "nested_symlink":
        target = isolated_storage["downloads"] / "Actual"
        target.mkdir()
        link = isolated_storage["downloads"] / "Alias"
        link.symlink_to(target, target_is_directory=True)
        destination = link / "Playlist"
    else:
        destination = isolated_storage["downloads"] / "Reparse"
        destination.mkdir()
        original_lstat = Path.lstat

        def reparse_lstat(path, *args, **kwargs):
            result = original_lstat(path, *args, **kwargs)
            if path == destination:
                attributes = {name: getattr(result, name) for name in dir(result) if name.startswith("st_")}
                attributes["st_file_attributes"] = 0x400
                return SimpleNamespace(**attributes)
            return result

        monkeypatch.setattr(session_module.stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400, raising=False)
        monkeypatch.setattr(Path, "lstat", reparse_lstat)
    journal = storage.JobJournal(isolated_storage["private"])
    journal.update_job(job_id, output_dir=str(destination))
    with pytest.raises(StorageError, match="Downloads|symlink|reparse"):
        with quiet_open(resume=True):
            pytest.fail("An unsafe saved destination must be rejected before work")
    assert journal.get_job(job_id)["status"] == "interrupted"


def test_saved_file_cannot_authorize_a_path_outside_its_job_destination(run_session):
    original = record_file(run_session)
    sibling = run_session.output_dir / "other-job"
    sibling.mkdir()
    # Give this job a narrower destination after recording an older output path.
    run_session.set_destination(sibling)
    with pytest.raises(StorageError, match="outside its download directory"):
        run_session.is_complete(KEY)
    assert original.read_bytes() == b"synthetic local output"


def test_same_job_lock_rejects_concurrent_resume_but_not_a_different_job(isolated_storage):
    with quiet_open() as original:
        original.set_destination(isolated_storage["downloads"] / "Locked")
        path = record_file(original)
        job_id = original.job_id
        with pytest.raises(AppError, match="This download job is already running"):
            with quiet_open(resume=True):
                pytest.fail("Two invocations must not own the same private job")
        with quiet_open() as independent:
            assert independent.job_id != job_id
            independent.finish(True)
        assert original.journal.get_job(job_id)["status"] == "running"
    with quiet_open(resume=True) as resumed:
        assert resumed.job_id == job_id
        assert resumed.is_complete(KEY)
        assert path.is_file()


def test_private_job_lock_symlink_cannot_redirect_resume(isolated_storage, tmp_path):
    with quiet_open() as original:
        original.set_destination(isolated_storage["downloads"] / "Private")
        path = record_file(original)
        job_id = original.job_id
    lock_path = isolated_storage["private"].parent / f"{job_id}.lock"
    target = tmp_path / "unrelated-lock-target"
    target.write_bytes(b"must remain untouched")
    lock_path.unlink()
    lock_path.symlink_to(target)
    with pytest.raises(StorageError, match="lock must not be a symlink or reparse point"):
        with quiet_open(resume=True):
            pytest.fail("A private lock symlink must not be followed")
    assert target.read_bytes() == b"must remain untouched"
    assert path.read_bytes() == b"synthetic local output"


def test_item_scopes_restore_identity_and_do_not_overwrite_completed_rows(run_session):
    record_file(run_session)
    saved = run_session.journal.get_item(run_session.job_id, KEY)
    with run_session.item_scope(KEY, VIDEO_ID, 1):
        assert run_session.current_item_key == KEY
        with pytest.raises(ValueError, match="scope exit"):
            with run_session.item_scope(f"2:{OTHER_ID}", OTHER_ID, 2):
                assert run_session.current_item_key == f"2:{OTHER_ID}"
                raise ValueError("scope exit")
        assert run_session.current_item_key == KEY
    assert run_session.current_item_key is None
    assert run_session.journal.get_item(run_session.job_id, KEY) == saved

    barrier = Barrier(2)

    def identify(key, video_id, ordinal):
        with run_session.item_scope(key, video_id, ordinal):
            barrier.wait(timeout=5)
            identity = run_session.current_item_key
            barrier.wait(timeout=5)
        return identity, run_session.current_item_key

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(identify, KEY, VIDEO_ID, 1)
        second = workers.submit(identify, f"2:{OTHER_ID}", OTHER_ID, 2)
        assert first.result(timeout=5) == (KEY, None)
        assert second.result(timeout=5) == (f"2:{OTHER_ID}", None)
    assert run_session.current_item_key is None
    assert run_session.journal.get_item(run_session.job_id, KEY) == saved


@pytest.mark.parametrize("change", ["missing", "size", "mtime"])
def test_cli_resume_redownloads_changed_file_and_preserves_existing_publication(isolated_storage, monkeypatch, tmp_path, change):
    info = {"id": VIDEO_ID, "channel": "Channel", "title": "Synthetic", "formats": [
        {"format_id": "a", "vcodec": "none", "acodec": "mp4a", "ext": "m4a", "url": "https://example.invalid/local-only"},
    ]}
    with quiet_open() as original:
        original.set_destination(isolated_storage["downloads"])
        original_path = record_file(original, name=naming.build_filename(info, "audio", "mp3"))
        job_id = original.job_id
    if change == "missing":
        original_path.unlink()
        old_bytes = None
    elif change == "size":
        original_path.write_bytes(b"changed old output with a different size")
        old_bytes = original_path.read_bytes()
    else:
        previous = original_path.stat()
        os.utime(original_path, ns=(previous.st_atime_ns, previous.st_mtime_ns + 1_000_000_000))
        old_bytes = original_path.read_bytes()
    calls = []
    published = []

    def metadata(url, capabilities, *, session):
        assert url == URL and session.job_id == job_id
        calls.append("metadata")
        return info

    def download(info, selection, destination, capabilities, report, *, session, cancel=None):
        assert destination == isolated_storage["downloads"]
        calls.append("media")
        staged = tmp_path / "new-source"
        staged.write_bytes(b"newly published synthetic media")
        path = naming.publish_file(staged, destination, info, selection)
        staged.unlink()
        published.append(path)
        return path

    def unexpected_input(*args, **kwargs):
        pytest.fail("Resume must load the original saved choices")

    monkeypatch.setattr(cli, "inspect_tools", lambda: CAPS)
    monkeypatch.setattr(cli, "fetch_metadata", metadata)
    monkeypatch.setattr(cli, "download", download)
    monkeypatch.setattr("builtins.input", unexpected_input)
    assert cli.main([URL, "--resume"]) == 0
    assert calls == ["metadata", "media"]
    assert published[0].read_bytes() == b"newly published synthetic media"
    if change == "missing":
        assert published[0] == original_path
    else:
        assert published[0] != original_path
        assert original_path.read_bytes() == old_bytes
    journal = storage.JobJournal(isolated_storage["private"])
    assert Path(journal.get_item(job_id, KEY)["path"]) == published[0]
    assert journal.get_job(job_id)["status"] == "complete"


@pytest.mark.parametrize("input_url", [URL, f"https://youtu.be/{VIDEO_ID}"])
def test_cli_resume_skips_verified_single_video_before_metadata_or_media(isolated_storage, monkeypatch, capsys, input_url):
    with quiet_open() as original:
        original.set_destination(isolated_storage["downloads"])
        path = record_file(original)
    monkeypatch.setattr(cli, "inspect_tools", lambda: CAPS)

    def unexpected(*args, **kwargs):
        pytest.fail("A verified single-video resume must not request metadata, media, or choices")

    monkeypatch.setattr(cli, "fetch_metadata", unexpected)
    monkeypatch.setattr(cli, "download", unexpected)
    monkeypatch.setattr("builtins.input", unexpected)
    assert cli.main([input_url, "--resume"]) == 0
    output = capsys.readouterr()
    assert f"Skipped verified completed file: {path}" in output.out
    assert f"Saved: {path}" in output.out
    assert path.read_bytes() == b"synthetic local output"


def test_cli_playlist_resume_reuses_folder_skips_only_completed_and_normal_call_is_fresh(isolated_storage, monkeypatch, capsys):
    playlist_info = {"id": "PL_resume_test", "title": "Original playlist"}
    destination = naming.create_playlist_directory(isolated_storage["downloads"], playlist_info)
    with quiet_open(url=PLAYLIST_URL) as original:
        original.set_destination(destination)
        first_path = record_file(original)
        original.start_item(f"2:{OTHER_ID}", OTHER_ID, 2)
        original.fail_item(f"2:{OTHER_ID}", AppError("network unavailable"))
        job_id = original.job_id
    metadata_calls, media_calls, listings = [], [], []

    @contextmanager
    def listing(url, capabilities, *, session):
        assert url == PLAYLIST_URL
        listings.append(session.job_id)
        yield {"id": "PL_resume_test", "title": "Original playlist", "entries": [
            {"id": VIDEO_ID, "_type": "url"}, {"id": OTHER_ID, "_type": "url"},
        ]}

    def metadata(url, capabilities, *, session):
        video_id = url.rsplit("=", 1)[1]
        metadata_calls.append((session.job_id, video_id))
        return {"id": video_id, "title": "Synthetic", "formats": [
            {"format_id": "a", "vcodec": "none", "acodec": "mp4a", "ext": "m4a", "url": "https://example.invalid/local-only"},
        ]}

    def download(info, selection, destination, capabilities, report, *, session, cancel=None):
        assert destination == session.output_dir
        media_calls.append((session.job_id, info["id"], destination))
        path = destination / f"{info['id']}.{selection.extension}"
        assert not path.exists(), "The fake must not overwrite previously published media"
        path.write_bytes(b"new synthetic local output")
        return path

    def unexpected_input(*args, **kwargs):
        pytest.fail("Resume must reuse saved preferences without prompting")

    monkeypatch.setattr(cli, "inspect_tools", lambda: CAPS)
    monkeypatch.setattr(cli, "open_playlist", listing)
    monkeypatch.setattr(backend, "fetch_metadata", metadata)
    monkeypatch.setattr(backend, "download", download)
    monkeypatch.setattr("builtins.input", unexpected_input)
    assert cli.main([PLAYLIST_URL, "--resume"]) == 0
    output = capsys.readouterr()
    assert metadata_calls == [(job_id, OTHER_ID)]
    assert media_calls == [(job_id, OTHER_ID, destination)]
    assert listings == [job_id]
    assert "Playlist complete: 2 downloaded, 0 failed (2 total)." in output.out
    assert "Skipped 1 verified completed item(s)." in output.out
    assert f"Download complete, media stored at {destination}" in output.out
    assert first_path.read_bytes() == b"synthetic local output"
    assert (destination / f"{OTHER_ID}.mp3").read_bytes() == b"new synthetic local output"
    journal = storage.JobJournal(isolated_storage["private"])
    assert journal.get_job(job_id)["status"] == "complete"

    metadata_calls.clear()
    media_calls.clear()
    assert cli.main([PLAYLIST_URL, "--audio"]) == 0
    capsys.readouterr()
    assert {video_id for _, video_id in metadata_calls} == {VIDEO_ID, OTHER_ID}
    assert len(media_calls) == 2
    new_destinations = {path for _, _, path in media_calls}
    assert len(new_destinations) == 1
    fresh_destination = new_destinations.pop()
    assert fresh_destination != destination
    assert fresh_destination.parent == destination.parent
    assert fresh_destination.name == f"{destination.name} (1)"
    assert all(new_job_id != job_id for new_job_id, _, _ in media_calls)
    assert first_path.read_bytes() == b"synthetic local output"
    assert (destination / f"{OTHER_ID}.mp3").is_file()
