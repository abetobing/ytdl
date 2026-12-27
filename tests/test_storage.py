"""Local-only durable storage and calendar-boundary regressions."""

from contextlib import contextmanager
from datetime import date, datetime, timezone
import json
import multiprocessing
import os
from pathlib import Path
from types import SimpleNamespace
import sqlite3
import stat
import time
from zoneinfo import ZoneInfo

import pytest

from ytdl import storage
from ytdl.models import AppError, DownloadRequest, StorageError


def provision(path: Path) -> Path:
    path.parent.mkdir(mode=0o2770, parents=True)
    if os.name != "nt":
        path.parent.chmod(0o2770)
    path.touch(mode=0o660)
    if os.name != "nt":
        path.chmod(0o660)
    return path


@pytest.fixture
def log_path(tmp_path):
    return provision(tmp_path / "shared-log" / "ytdl.sqlite3")


@pytest.fixture
def log(log_path):
    return storage.SharedLog(log_path, now=lambda: 1000.0)


@pytest.fixture
def journal(tmp_path):
    return storage.JobJournal(tmp_path / "private-state" / "resume.sqlite3")


@pytest.fixture
def output_request():
    return DownloadRequest("audio", "wav", None)


def _write_events(path, prefix, ready):
    log = storage.SharedLog(Path(path))
    ready.wait(5)
    log.append_event(code="http_error", run_id=prefix, event_key="same-http-failure", http_status=403)
    for index in range(20):
        with log.transaction() as connection:
            generation = connection.execute("SELECT generation FROM coordinator WHERE id=1").fetchone()[0]
            connection.execute("UPDATE coordinator SET generation=? WHERE id=1", (generation + 1,))
            log.append_event(code="http_error", run_id=prefix, event_key=f"{prefix}-{index}",
                             http_status=403, connection=connection)


@pytest.mark.parametrize("shared,private", [
    ("/Library/Logs/ytdl", "/Users/person/Library/Application Support/ytdl"),
    ("/var/log/ytdl", "/home/person/.local/state/ytdl"),
    (r"C:\ProgramData\ytdl\Logs", r"C:\Users\person\AppData\Local\ytdl"),
])
def test_platform_paths_delegate_without_creating_directories(monkeypatch, shared, private):
    calls = []

    def site(app, **kwargs):
        calls.append(("site", app, kwargs))
        return shared

    def user(app, **kwargs):
        calls.append(("user", app, kwargs))
        return private

    monkeypatch.setattr(storage.platformdirs, "site_log_dir", site)
    monkeypatch.setattr(storage.platformdirs, "user_state_dir", user)
    assert storage.shared_log_path() == Path(shared) / "ytdl.sqlite3"
    assert storage.private_state_path() == Path(private) / "resume.sqlite3"
    assert calls == [("site", "ytdl", {"appauthor": False, "ensure_exists": False}),
                     ("user", "ytdl", {"appauthor": False, "ensure_exists": False})]


def test_shared_store_requires_provisioning_and_never_creates_missing_path(tmp_path):
    path = tmp_path / "not-provisioned" / "ytdl.sqlite3"
    with pytest.raises(StorageError) as failure:
        storage.SharedLog(path)
    assert str(path.resolve()) in str(failure.value)
    assert "administrator" in str(failure.value)
    assert not path.parent.exists()
    if os.name != "nt":
        assert "2770" in str(failure.value) and "0660" in str(failure.value)
        assert "ytdl-users" in str(failure.value)
    path.parent.mkdir(mode=0o700)
    with pytest.raises(StorageError):
        storage.SharedLog(path)
    assert not path.exists()


@pytest.mark.parametrize("target", ["file", "directory"])
@pytest.mark.parametrize("mode", [0o000, 0o440, 0o777])
@pytest.mark.skipif(os.name == "nt", reason="POSIX permission policy")
def test_unsafe_or_unwritable_shared_permissions_fail_closed(log_path, target, mode):
    path = log_path if target == "file" else log_path.parent
    old = stat.S_IMODE(path.stat().st_mode)
    path.chmod(mode)
    try:
        with pytest.raises(StorageError, match="shared log"):
            storage.SharedLog(log_path)
    finally:
        path.chmod(old)


@pytest.mark.parametrize("target", ["file", "directory"])
def test_shared_symlinks_are_rejected(tmp_path, target):
    actual = provision(tmp_path / "actual" / "ytdl.sqlite3")
    if target == "file":
        link = actual.parent / "linked.sqlite3"
        link.symlink_to(actual)
    else:
        directory = tmp_path / "linked"
        directory.symlink_to(actual.parent, target_is_directory=True)
        link = directory / actual.name
    with pytest.raises(StorageError, match="symlink/reparse"):
        storage.SharedLog(link)
    assert actual.read_bytes() == b""


@pytest.mark.parametrize("target", ["file", "directory"])
def test_windows_reparse_points_are_rejected_before_open(log_path, monkeypatch, target):
    original = Path.lstat
    blocked = log_path if target == "file" else log_path.parent

    def lstat(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        if path == blocked:
            return SimpleNamespace(st_mode=result.st_mode, st_file_attributes=0x400)
        return result

    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(StorageError, match="symlink/reparse"):
        storage.SharedLog(log_path)
    assert log_path.read_bytes() == b""


def test_windows_setup_guidance_names_group_acl_not_posix_modes(log_path, monkeypatch):
    # Use a proxy, not global os.name, so pathlib continues to address real local files.
    monkeypatch.setattr(storage, "os", SimpleNamespace(name="nt"))
    log_path.unlink()
    with pytest.raises(StorageError) as failure:
        storage.SharedLog(log_path)
    message = str(failure.value)
    assert "Modify access" in message
    assert "not Everyone" in message
    assert str(log_path) in message


@pytest.mark.skipif(os.name == "nt", reason="POSIX access check")
def test_os_access_denial_fails_before_database_changes(log_path, monkeypatch):
    monkeypatch.setattr(storage.os, "access", lambda *args: False)
    with pytest.raises(StorageError, match="accessible"):
        storage.SharedLog(log_path)
    assert log_path.read_bytes() == b""


def test_shared_nonregular_file_rejected(tmp_path):
    directory = tmp_path / "logs"
    directory.mkdir(mode=0o700)
    with pytest.raises(StorageError, match="regular file"):
        storage.SharedLog(directory)


@pytest.mark.parametrize("contents", [b"not a SQLite database", b"SQLite format 3\x00" + b"broken" * 40])
def test_corrupt_shared_database_is_not_replaced(log_path, contents):
    log_path.write_bytes(contents)
    with pytest.raises(StorageError, match="shared log"):
        storage.SharedLog(log_path)
    assert log_path.read_bytes() == contents


def test_newer_schema_refused_without_mutation(log_path):
    with sqlite3.connect(log_path) as connection:
        connection.execute("PRAGMA user_version=9")
        connection.execute("CREATE TABLE future(value TEXT)")
        connection.execute("INSERT INTO future VALUES('retain')")
    with pytest.raises(StorageError, match="newer"):
        storage.SharedLog(log_path)
    with sqlite3.connect(log_path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 9
        assert connection.execute("SELECT * FROM future").fetchall() == [("retain",)]


def test_unversioned_nonempty_database_refused(log_path):
    with sqlite3.connect(log_path) as connection:
        connection.execute("CREATE TABLE unrelated(value)")
    with pytest.raises(StorageError, match="unversioned"):
        storage.SharedLog(log_path)


def test_invalid_version_one_schema_refused(log_path):
    with sqlite3.connect(log_path) as connection:
        connection.execute("CREATE TABLE events(id INTEGER)")
        connection.execute("PRAGMA user_version=1")
    with pytest.raises(StorageError, match="schema"):
        storage.SharedLog(log_path)


@pytest.mark.parametrize("generation,deadline", [(-1, 0), (0, -1), (0, float("inf")), (0.5, 0)])
def test_invalid_coordinator_never_admits_work(log, generation, deadline):
    with log.transaction() as connection:
        connection.execute("UPDATE coordinator SET generation=?,until_utc=?", (generation, deadline))
    with pytest.raises(StorageError, match="invalid cooldown"):
        storage.SharedLog(log.path)


def test_distinct_processes_write_atomically_and_deduplicate(log_path):
    storage.SharedLog(log_path)
    context = multiprocessing.get_context("spawn")
    ready = context.Event()
    children = [context.Process(target=_write_events, args=(str(log_path), str(index), ready)) for index in range(2)]
    try:
        for child in children:
            child.start()
        ready.set()
        for child in children:
            child.join(15)
            assert child.exitcode == 0
    finally:
        for child in children:
            if child.is_alive():
                child.terminate()
                child.join(5)
    shared = storage.SharedLog(log_path)
    assert shared.snapshot()["generation"] == 40
    with shared.transaction(write=False) as connection:
        assert connection.execute("SELECT count(*) FROM events").fetchone()[0] == 41


def test_caller_transaction_rolls_back_event_and_coordinator_together(log):
    with pytest.raises(RuntimeError, match="abort"):
        with log.transaction() as connection:
            log.append_event(code="cooldown_started", run_id="run", event_key="rolled-back", connection=connection)
            connection.execute("UPDATE coordinator SET generation=1,until_utc=1300,reason='HTTP 429' WHERE id=1")
            raise RuntimeError("abort")
    assert log.snapshot()["generation"] == 0
    assert log.append_event(code="http_error", run_id="run", event_key="rolled-back")
    assert not log.append_event(code="http_error", run_id="run", event_key="rolled-back")


def test_transactions_close_on_success_error_and_rollback(log):
    with log.transaction() as completed:
        assert completed.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert completed.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert completed.execute("PRAGMA synchronous").fetchone()[0] == 2
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        completed.execute("SELECT 1")
    with pytest.raises(StorageError):
        with log.transaction() as failed:
            failed.execute("not valid SQL")
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        failed.execute("SELECT 1")
    assert log.snapshot()["generation"] == 0


def test_locked_store_is_actionable_and_recovers_after_unlock(log_path, monkeypatch):
    log = storage.SharedLog(log_path)
    original = storage.sqlite3.connect

    @contextmanager
    def lock():
        connection = original(log_path, isolation_level=None)
        connection.execute("BEGIN EXCLUSIVE")
        try:
            yield
        finally:
            connection.rollback()
            connection.close()

    # Override only the per-connection timeout statement, not storage semantics.
    class FastConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if sql == "PRAGMA busy_timeout=5000":
                sql = "PRAGMA busy_timeout=20"
            return super().execute(sql, parameters)

    def connect(*args, **kwargs):
        kwargs["factory"] = FastConnection
        return original(*args, **kwargs)

    monkeypatch.setattr(storage.sqlite3, "connect", connect)
    with lock():
        with pytest.raises(StorageError, match="locked") as failure:
            log.append_event(code="http_error", run_id="run")
        assert str(log_path) in str(failure.value)
    assert log.append_event(code="http_error", run_id="run")


def test_shared_event_details_do_not_leak_request_data_or_paths(log):
    with log.transaction() as connection:
        log.append_event(code="http_error", run_id="run", phase="media", http_status=429,
                         detail="GET https://media.example/v?token=secret /Users/private/video.wav\nAuthorization: Bearer secret",
                         connection=connection)
        log.append_event(code="item_failed", run_id="run", detail="x" * 1000 + "\n\t", connection=connection)
    with log.transaction(write=False) as connection:
        first, second = connection.execute("SELECT * FROM events ORDER BY id").fetchall()
    assert "secret" not in first["detail"]
    assert "media.example" not in first["detail"]
    assert "/Users/private" not in first["detail"]
    assert "\n" not in first["detail"]
    assert len(second["detail"]) == 512
    assert first["owner"]
    assert first["ts_utc"] == 1000


def test_readonly_reporting_never_initializes_empty_database(log_path):
    with pytest.raises(StorageError, match="not been initialized"):
        storage.SharedLog(log_path, readonly=True)
    assert log_path.read_bytes() == b""


def test_missing_readonly_report_is_an_error_not_an_empty_history(tmp_path):
    path = tmp_path / "missing" / "ytdl.sqlite3"
    with pytest.raises(StorageError, match="shared log"):
        storage.SharedLog(path, readonly=True)
    assert not path.parent.exists()


def test_readonly_reporting_never_mutates_initialized_database(log):
    log.append_event(code="item_failed", run_id="run", ts_utc=1000)
    original = log.path.read_bytes()
    before = log.path.stat().st_mtime_ns
    readonly = storage.SharedLog(log.path, readonly=True)
    assert [row["code"] for row in readonly.failures(date(1970, 1, 1), timezone.utc)] == ["item_failed"]
    with pytest.raises(StorageError, match="read-only"):
        readonly.append_event(code="http_error", run_id="no")
    assert log.path.read_bytes() == original
    assert log.path.stat().st_mtime_ns == before


@pytest.mark.parametrize("day,hours", [(date(2026, 3, 8), 23), (date(2026, 11, 1), 25)])
def test_dst_day_bounds_use_both_midnights(day, hours):
    zone = ZoneInfo("America/New_York")
    start, end = storage.failure_day_bounds(day, zone)
    assert end - start == hours * 3600
    assert datetime.fromtimestamp(start, zone).isoformat().startswith(str(day) + "T00:00:00")
    assert datetime.fromtimestamp(end, zone).hour == 0


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="requires OS timezone switching")
def test_default_day_bounds_do_not_use_current_fixed_offset(monkeypatch):
    previous = os.environ.get("TZ")
    try:
        monkeypatch.setenv("TZ", "America/New_York")
        time.tzset()
        assert storage.failure_day_bounds(date(2026, 3, 8))[1] - storage.failure_day_bounds(date(2026, 3, 8))[0] == 23 * 3600
        assert storage.failure_day_bounds(date(2026, 11, 1))[1] - storage.failure_day_bounds(date(2026, 11, 1))[0] == 25 * 3600
    finally:
        if previous is None:
            monkeypatch.delenv("TZ", raising=False)
        else:
            monkeypatch.setenv("TZ", previous)
        time.tzset()


@pytest.mark.parametrize("day", [date(2026, 3, 8), date(2026, 11, 1)])
def test_failure_reporting_includes_fractional_end_and_excludes_next_midnight(log, day):
    zone = ZoneInfo("America/New_York")
    start, end = storage.failure_day_bounds(day, zone)
    for name, timestamp in (("before", start - .001), ("start", start), ("last", end - .001), ("after", end)):
        log.append_event(code="http_error", run_id=name, ts_utc=timestamp)
    log.append_event(code="item_completed", run_id="not-failure", ts_utc=start + 1)
    with log.transaction() as connection:
        connection.execute("UPDATE coordinator SET generation=1,until_utc=?,reason='HTTP 429'", (end + 300,))
    assert [row["run_id"] for row in log.failures(day, zone)] == ["start", "last"]
    assert log.snapshot()["until_utc"] == end + 300


def test_report_pagination_releases_database_before_yielding(log):
    timestamp = datetime(2026, 6, 1, tzinfo=timezone.utc).timestamp()
    with log.transaction() as connection:
        for index in range(405):
            log.append_event(code="http_error", run_id=str(index), event_key=str(index),
                             ts_utc=timestamp, connection=connection)
    iterator = log.failures(date(2026, 6, 1), timezone.utc)
    first = next(iterator)
    # A slow report consumer must not retain a read lock against another participant.
    with sqlite3.connect(log.path, timeout=.02, isolation_level=None) as connection:
        connection.execute("BEGIN EXCLUSIVE")
        connection.execute("UPDATE coordinator SET reason='writer proceeded'")
        connection.commit()
    rows = [first, *iterator]
    assert [row["run_id"] for row in rows] == [str(index) for index in range(405)]
    assert list(log.failures(date(2026, 6, 2), timezone.utc)) == []


def test_journal_is_private_and_does_not_persist_extracted_metadata(journal, output_request):
    job = journal.create_job("https://www.youtube.com/watch?v=abcdefghijk", output_request)
    assert json.loads(job["request_json"]) == {"kind": "audio", "extension": "wav", "quality": None, "allow_lower": False}
    assert journal.get_job(job["job_id"]) == job
    if os.name != "nt":
        assert stat.S_IMODE(journal.path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(journal.path.stat().st_mode) == 0o600


@pytest.mark.parametrize("target", ["file", "directory"])
def test_private_symlink_rejected_without_creating_target_file(tmp_path, target):
    target_dir = tmp_path / "target"
    target_dir.mkdir(mode=0o700)
    if target == "directory":
        linked = tmp_path / "linked"
        linked.symlink_to(target_dir, target_is_directory=True)
        path = linked / "resume.sqlite3"
    else:
        actual = target_dir / "actual.sqlite3"
        actual.touch(mode=0o600)
        path = target_dir / "resume.sqlite3"
        path.symlink_to(actual)
    with pytest.raises(StorageError, match="symlink/reparse"):
        storage.JobJournal(path)
    if target == "directory":
        assert not (target_dir / "resume.sqlite3").exists()
    else:
        assert actual.read_bytes() == b""


@pytest.mark.skipif(os.name == "nt", reason="POSIX private permissions")
def test_insecure_private_directory_refused_without_creating_database(tmp_path):
    directory = tmp_path / "state"
    directory.mkdir(mode=0o755)
    with pytest.raises(StorageError, match="0700"):
        storage.JobJournal(directory / "resume.sqlite3")
    assert not (directory / "resume.sqlite3").exists()


def test_private_unknown_schema_and_corruption_fail_closed(tmp_path):
    path = tmp_path / "state" / "resume.sqlite3"
    journal = storage.JobJournal(path)
    with journal.transaction() as connection:
        connection.execute("PRAGMA user_version=22")
    with pytest.raises(StorageError, match="newer"):
        storage.JobJournal(path)
    path.write_bytes(b"corrupt")
    with pytest.raises(StorageError, match="private download state"):
        storage.JobJournal(path)


def test_resume_chooses_latest_unfinished_matching_options(journal, output_request):
    url = "https://www.youtube.com/watch?v=abcdefghijk"
    older = journal.create_job(url, output_request)
    other = journal.create_job(url, DownloadRequest("video", "mp4", 720))
    complete = journal.create_job(url, output_request)
    journal.update_job(older["job_id"], updated_utc=10)
    journal.update_job(other["job_id"], updated_utc=20, status="interrupted")
    journal.update_job(complete["job_id"], updated_utc=30, status="complete")
    assert journal.find_resume(url, output_request)["job_id"] == older["job_id"]
    assert journal.find_resume(url, None)["job_id"] == other["job_id"]
    with pytest.raises(AppError, match="Resume options do not match the saved job; omit --resume"):
        journal.find_resume(url, DownloadRequest("audio", "mp3", 128))
    with pytest.raises(AppError, match="No unfinished"):
        journal.find_resume("https://www.youtube.com/watch?v=other000000", None)


def test_resume_can_supply_preferences_after_stopping_before_choice(journal, output_request):
    job = journal.create_job("url", None)
    assert journal.find_resume("url", output_request)["job_id"] == job["job_id"]
    journal.update_job(job["job_id"], request_json=json.dumps({"allow_lower": False, "quality": None,
                                                           "extension": "wav", "kind": "audio"}))
    assert journal.find_resume("url", output_request)["job_id"] == job["job_id"]


def test_completed_jobs_are_never_resumed(journal, output_request):
    job = journal.create_job("url", output_request)
    journal.update_job(job["job_id"], status="complete")
    with pytest.raises(AppError, match="No unfinished"):
        journal.find_resume("url", output_request)


def test_private_progress_tracks_duplicate_positions_and_requeues_without_deleting(journal, output_request, tmp_path):
    job = journal.create_job("url", output_request)
    identifier = job["job_id"]
    first = tmp_path / "one.wav"
    first.write_bytes(b"local silent test fixture")
    journal.start_item(identifier, "1:abcdefghijk", "abcdefghijk", 1)
    journal.complete_item(identifier, "1:abcdefghijk", first)
    journal.start_item(identifier, "2:abcdefghijk", "abcdefghijk", 2)
    journal.fail_item(identifier, "2:abcdefghijk", "unavailable")
    completed = journal.get_item(identifier, "1:abcdefghijk")
    assert completed["status"] == "complete"
    assert completed["size"] == first.stat().st_size
    assert completed["mtime_ns"] == first.stat().st_mtime_ns
    assert completed["path"] == str(first)
    assert journal.get_item(identifier, "2:abcdefghijk")["status"] == "failed"
    assert journal.get_item(identifier, "missing") is None
    journal.start_item(identifier, "1:abcdefghijk", "abcdefghijk", 1)
    pending = journal.get_item(identifier, "1:abcdefghijk")
    assert pending["status"] == "pending"
    assert pending["path"] is None and pending["size"] is None and pending["mtime_ns"] is None
    assert first.read_bytes() == b"local silent test fixture"
    journal.complete_item(identifier, "1:abcdefghijk", first)
    journal.update_job(identifier, output_dir=str(tmp_path), status="interrupted")
    assert journal.get_job(identifier)["output_dir"] == str(tmp_path)


@pytest.mark.parametrize("kind", ["empty", "directory", "symlink", "missing"])
def test_completion_requires_positive_regular_nonsymlink_file(journal, output_request, tmp_path, kind):
    identifier = journal.create_job("url", output_request)["job_id"]
    journal.start_item(identifier, "1:abcdefghijk", "abcdefghijk", 1)
    path = tmp_path / "output"
    if kind == "empty":
        path.touch()
    elif kind == "directory":
        path.mkdir()
    elif kind == "symlink":
        actual = tmp_path / "real.wav"
        actual.write_bytes(b"bytes")
        path.symlink_to(actual)
    with pytest.raises(StorageError):
        journal.complete_item(identifier, "1:abcdefghijk", path)
    assert journal.get_item(identifier, "1:abcdefghijk")["status"] == "pending"


def test_unknown_job_and_unstarted_item_do_not_silently_lose_progress(journal, output_request, tmp_path):
    with pytest.raises(StorageError, match="does not exist"):
        journal.get_job("missing")
    with pytest.raises(StorageError, match="does not exist"):
        journal.update_job("missing", status="failed")
    with pytest.raises(StorageError, match="does not exist"):
        journal.start_item("missing", "1:abcdefghijk", "abcdefghijk", 1)
    identifier = journal.create_job("url", output_request)["job_id"]
    with pytest.raises(StorageError, match="not been started"):
        journal.fail_item(identifier, "missing", "failed")
    path = tmp_path / "output.wav"
    path.write_bytes(b"bytes")
    with pytest.raises(StorageError, match="not been started"):
        journal.complete_item(identifier, "missing", path)
    with pytest.raises(ValueError, match="Unsupported"):
        journal.update_job(identifier, input_url="replacement")
    assert journal.get_job(identifier)["input_url"] == "url"


@pytest.mark.parametrize("value", [
    '{"kind":"audio","extension":"wav","quality":true,"allow_lower":false}',
    '{"kind":"audio","extension":"wav","quality":null,"allow_lower":"false"}',
    '{"kind":"audio","extension":"wav","quality":null,"allow_lower":false,"cookies":"secret"}',
    "not json",
])
def test_invalid_preference_update_cannot_corrupt_existing_job(journal, output_request, value):
    job = journal.create_job("url", output_request)
    with pytest.raises(StorageError):
        journal.update_job(job["job_id"], request_json=value)
    assert journal.get_job(job["job_id"])["request_json"] == job["request_json"]


def test_corrupted_saved_preferences_are_not_guessed(journal, output_request):
    job = journal.create_job("url", output_request)
    with journal.transaction() as connection:
        connection.execute("UPDATE jobs SET request_json=?", ('{"cookies":"secret"}',))
    with pytest.raises(StorageError, match="preferences"):
        journal.find_resume("url", None)
