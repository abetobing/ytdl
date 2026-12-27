"""Short-lived SQLite transactions for shared coordination and private progress."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict
from datetime import date, datetime, time as datetime_time, timedelta, tzinfo
import getpass
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from typing import Callable, Iterator
from uuid import uuid4

import platformdirs

from .models import AppError, DownloadRequest, StorageError

_VERSION = 1
_FAILURE_CODES = ("http_error", "bot_check", "item_failed", "run_stopped")
_EVENT_CODES = frozenset(("run_started", "http_error", "bot_check", "cooldown_started",
                          "cooldown_extended", "run_stopped", "item_completed", "item_failed",
                          "run_cancelled", "run_completed"))
_SHARED_SCHEMA = (
    "CREATE TABLE events (id INTEGER PRIMARY KEY, event_key TEXT NOT NULL UNIQUE, "
    "ts_utc REAL NOT NULL, run_id TEXT NOT NULL, job_id TEXT, owner TEXT NOT NULL, "
    "item_key TEXT, phase TEXT NOT NULL, code TEXT NOT NULL, http_status INTEGER, "
    "retry_at_utc REAL, detail TEXT)",
    "CREATE INDEX events_time ON events(ts_utc, id)",
    "CREATE INDEX events_code_time ON events(code, ts_utc)",
    "CREATE TABLE coordinator (id INTEGER PRIMARY KEY CHECK(id=1), generation INTEGER NOT NULL, "
    "until_utc REAL NOT NULL, reason TEXT NOT NULL)",
    "INSERT INTO coordinator VALUES(1, 0, 0, '')",
)
_PRIVATE_SCHEMA = (
    "CREATE TABLE jobs (job_id TEXT PRIMARY KEY, input_url TEXT NOT NULL, request_json TEXT, "
    "output_dir TEXT, created_utc REAL NOT NULL, updated_utc REAL NOT NULL, "
    "status TEXT NOT NULL CHECK(status IN ('running','interrupted','failed','complete')))",
    "CREATE INDEX jobs_url_time ON jobs(input_url, updated_utc)",
    "CREATE TABLE items (job_id TEXT NOT NULL, item_key TEXT NOT NULL, video_id TEXT, "
    "ordinal INTEGER NOT NULL, status TEXT NOT NULL CHECK(status IN ('pending','complete','failed')), "
    "path TEXT, size INTEGER, mtime_ns INTEGER, error_code TEXT, PRIMARY KEY(job_id, item_key))",
)
_SHARED_COLUMNS = {
    "events": {"id", "event_key", "ts_utc", "run_id", "job_id", "owner", "item_key", "phase",
               "code", "http_status", "retry_at_utc", "detail"},
    "coordinator": {"id", "generation", "until_utc", "reason"},
}
_PRIVATE_COLUMNS = {
    "jobs": {"job_id", "input_url", "request_json", "output_dir", "created_utc", "updated_utc", "status"},
    "items": {"job_id", "item_key", "video_id", "ordinal", "status", "path", "size", "mtime_ns", "error_code"},
}


def shared_log_path() -> Path:
    return Path(platformdirs.site_log_dir("ytdl", appauthor=False, ensure_exists=False)) / "ytdl.sqlite3"


def private_state_path() -> Path:
    return Path(platformdirs.user_state_dir("ytdl", appauthor=False, ensure_exists=False)) / "resume.sqlite3"


def failure_day_bounds(day: date, zone: tzinfo | None = None) -> tuple[float, float]:
    """Resolve both calendar midnights independently, including local DST changes."""
    start = datetime.combine(day, datetime_time.min, tzinfo=zone)
    end = datetime.combine(day + timedelta(days=1), datetime_time.min, tzinfo=zone)
    return start.timestamp(), end.timestamp()


def _unsafe(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _clean(value: str, *, limit: int = 512) -> str:
    """Keep diagnostics useful without copying request secrets or local paths."""
    value = re.sub(r"(?i)\b(?:https?|file)://\S+", "[redacted URL]", str(value))
    value = re.sub(r"(?i)\b(?:authorization|proxy-authorization|cookie|set-cookie|headers?|body)\s*[:=].*",
                   "[redacted request data]", value, flags=re.DOTALL)
    value = re.sub(r"(?<![\w:])(?:[A-Za-z]:[\\/]|/|~[/\\])[^\s,;]*", "[redacted path]", value)
    return "".join(" " if ord(char) < 32 or 127 <= ord(char) < 160 else char for char in value)[:limit]


def _owner() -> str:
    name = getpass.getuser()
    return f"{name} (uid {os.getuid()})" if hasattr(os, "getuid") else name


def _request_json(request: DownloadRequest | None) -> str | None:
    return None if request is None else json.dumps(asdict(request), sort_keys=True, separators=(",", ":"))


def _normalized_request(raw: str | None) -> dict | None:
    if raw is None:
        return None
    value = json.loads(raw)
    if not isinstance(value, dict) or set(value) != {"kind", "extension", "quality", "allow_lower"}:
        raise ValueError("Invalid saved output preferences")
    request = DownloadRequest(**value)
    if request.kind not in {"video", "audio"} or not isinstance(request.extension, str) or not request.extension:
        raise ValueError("Invalid saved output preferences")
    if request.quality is not None and (type(request.quality) is not int or request.quality <= 0):
        raise ValueError("Invalid saved output quality")
    if type(request.allow_lower) is not bool:
        raise ValueError("Invalid saved output preferences")
    return asdict(request)


class _Database:
    path: Path
    readonly = False
    shared = False

    def _error(self, error: object) -> StorageError:
        try:
            path = self.path.resolve(strict=False)
        except (OSError, RuntimeError):
            path = self.path.absolute()
        if self.shared:
            if os.name == "nt":
                guidance = ("Ask an administrator to provision this application directory and database with "
                            "inherited Modify access for the intended local-user group, not Everyone.")
            else:
                guidance = ("Ask an administrator to provision the ytdl-users group, application directory "
                            "mode 2770 and database mode 0660, and add participating users to that group.")
            return StorageError(f"Cannot use shared log {path}: {error}. {guidance} Do not run downloads as root.")
        return StorageError(f"Cannot use private download state {path}: {error}. Check your private state directory and permissions.")

    def _validate_path(self) -> None:
        parent = self.path.parent.lstat()
        info = self.path.lstat()
        if _unsafe(parent) or not stat.S_ISDIR(parent.st_mode):
            raise OSError("the application directory must be a real directory, not a symlink/reparse point")
        if _unsafe(info) or not stat.S_ISREG(info.st_mode):
            raise OSError("the database must be a regular file, not a symlink/reparse point")
        if os.name != "nt":
            for target, entry in ((self.path.parent, parent), (self.path, info)):
                mode = stat.S_IMODE(entry.st_mode)
                if mode & (0o007 if self.shared else 0o077):
                    raise OSError(f"unsafe {'shared' if self.shared else 'private'} permissions")
                required = os.R_OK | (0 if self.readonly else os.W_OK)
                if target == self.path.parent:
                    required |= os.X_OK
                # Check mode as well: elevated processes can pass os.access on mode 000.
                if not mode & 0o444 or (not self.readonly and not mode & 0o222) or not os.access(target, required):
                    raise PermissionError("the database and application directory must be accessible")
                if not self.shared and hasattr(os, "getuid") and entry.st_uid != os.getuid():
                    raise PermissionError("private state must belong to the current user")

    def _connect(self) -> sqlite3.Connection:
        self._validate_path()
        uri = self.path.absolute().as_uri() + ("?mode=ro" if self.readonly else "?mode=rw")
        connection = sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout=5000")
            if self.readonly:
                if connection.execute("PRAGMA journal_mode").fetchone()[0].lower() != "delete":
                    raise sqlite3.DatabaseError("the database must use DELETE journal mode")
            else:
                connection.execute("PRAGMA journal_mode=DELETE")
            connection.execute("PRAGMA synchronous=FULL")
            return connection
        except BaseException:
            connection.close()
            raise

    @contextmanager
    def transaction(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        connection = None
        try:
            if self.readonly and write:
                raise sqlite3.OperationalError("the failure log was opened read-only")
            connection = self._connect()
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield connection
            connection.commit()
        except (sqlite3.Error, OSError) as error:
            raise self._error(error) from error
        finally:
            if connection is not None:
                try:
                    if connection.in_transaction:
                        connection.rollback()
                finally:
                    connection.close()

    def _initialize(self, schema: tuple[str, ...], columns: dict[str, set[str]]) -> None:
        with self.transaction(write=not self.readonly) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version > _VERSION:
                raise self._error(f"schema version {version} is newer than supported version {_VERSION}; upgrade ytdl")
            if version == 0 and not self.readonly:
                tables = connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
                if tables:
                    raise self._error("unversioned nonempty database; refusing to guess its schema")
                for statement in schema:
                    connection.execute(statement)
                connection.execute("PRAGMA user_version=1")
            elif version != _VERSION:
                raise self._error("the database has not been initialized; run a download after administrator provisioning")
            for table, expected in columns.items():
                # Table names are constants owned by this module, never caller data.
                actual = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
                if actual != expected:
                    raise self._error(f"invalid {table} schema")


class SharedLog(_Database):
    shared = True

    def __init__(self, path: Path, *, now: Callable[[], float] = time.time, readonly: bool = False):
        self.path = Path(path).absolute()
        self.now = now
        self.readonly = readonly
        self._initialize(_SHARED_SCHEMA, _SHARED_COLUMNS)
        self.snapshot()

    def append_event(self, *, code: str, run_id: str, job_id: str | None = None,
                     owner: str | None = None, item_key: str | None = None, phase: str = "run",
                     http_status: int | None = None, retry_at_utc: float | None = None,
                     detail: str | None = None, event_key: str | None = None,
                     ts_utc: float | None = None, connection: sqlite3.Connection | None = None) -> bool:
        if code not in _EVENT_CODES:
            raise ValueError(f"Unknown event code: {code}")
        timestamp = self.now() if ts_utc is None else ts_utc
        if not math.isfinite(timestamp) or (retry_at_utc is not None and not math.isfinite(retry_at_utc)):
            raise self._error("nonfinite event timestamp")
        values = (event_key or str(uuid4()), timestamp, _clean(run_id),
                  None if job_id is None else _clean(job_id), _clean(_owner() if owner is None else owner),
                  None if item_key is None else _clean(item_key), _clean(phase), code,
                  http_status, retry_at_utc, None if detail is None else _clean(detail))
        if connection is None:
            with self.transaction() as own:
                return self._insert_event(own, values)
        try:
            return self._insert_event(connection, values)
        except sqlite3.Error as error:
            raise self._error(error) from error

    @staticmethod
    def _insert_event(connection: sqlite3.Connection, values: tuple) -> bool:
        cursor = connection.execute(
            "INSERT OR IGNORE INTO events(event_key,ts_utc,run_id,job_id,owner,item_key,phase,code,http_status,retry_at_utc,detail) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)", values)
        try:
            return cursor.rowcount == 1
        finally:
            cursor.close()

    def snapshot(self) -> dict:
        with self.transaction(write=False) as connection:
            row = connection.execute("SELECT generation,until_utc,reason FROM coordinator WHERE id=1").fetchone()
            if row is None:
                raise self._error("missing cooldown coordinator")
            generation, deadline = row["generation"], row["until_utc"]
            if (type(generation) is not int or generation < 0 or not isinstance(deadline, (int, float))
                    or not math.isfinite(deadline) or deadline < 0 or not isinstance(row["reason"], str)):
                raise self._error("invalid cooldown coordinator")
            return dict(row)

    def failures(self, day: date, zone: tzinfo | None = None) -> Iterator[dict]:
        start, end = failure_day_bounds(day, zone)
        last_time, last_id = start, 0
        while True:
            with self.transaction(write=False) as connection:
                rows = connection.execute(
                    "SELECT * FROM events INDEXED BY events_time WHERE ts_utc>=? AND ts_utc<? "
                    "AND (ts_utc>? OR (ts_utc=? AND id>?)) AND code IN (?,?,?,?) "
                    "ORDER BY ts_utc,id LIMIT 200",
                    (start, end, last_time, last_time, last_id, *_FAILURE_CODES),
                ).fetchall()
            if not rows:
                return
            for row in rows:
                yield dict(row)
            last_time, last_id = rows[-1]["ts_utc"], rows[-1]["id"]
            if len(rows) < 200:
                return


class JobJournal(_Database):
    def __init__(self, path: Path):
        self.path = Path(path).absolute()
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            parent = self.path.parent.lstat()
            if _unsafe(parent) or not stat.S_ISDIR(parent.st_mode):
                raise OSError("the private application directory must not be a symlink/reparse point")
            if os.name != "nt":
                if stat.S_IMODE(parent.st_mode) & 0o077:
                    raise PermissionError("private state directory permissions must be 0700")
                if hasattr(os, "getuid") and parent.st_uid != os.getuid():
                    raise PermissionError("private state must belong to the current user")
            # Exclusive creation plus NOFOLLOW keeps preexisting paths untouched.
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                descriptor = os.open(self.path, flags, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(descriptor)
        except OSError as error:
            raise self._error(error) from error
        self._initialize(_PRIVATE_SCHEMA, _PRIVATE_COLUMNS)

    def create_job(self, input_url: str, request: DownloadRequest | None) -> dict:
        timestamp = time.time()
        job = {"job_id": str(uuid4()), "input_url": input_url, "request_json": _request_json(request),
               "output_dir": None, "created_utc": timestamp, "updated_utc": timestamp, "status": "running"}
        _normalized_request(job["request_json"])
        with self.transaction() as connection:
            connection.execute("INSERT INTO jobs(job_id,input_url,request_json,output_dir,created_utc,updated_utc,status) "
                               "VALUES(:job_id,:input_url,:request_json,:output_dir,:created_utc,:updated_utc,:status)", job)
        return job

    def find_resume(self, input_url: str, request: DownloadRequest | None) -> dict:
        expected = None if request is None else asdict(request)
        with self.transaction(write=False) as connection:
            cursor = connection.execute("SELECT * FROM jobs WHERE input_url=? AND status!='complete' "
                                        "ORDER BY updated_utc DESC, rowid DESC", (input_url,))
            found = False
            for row in cursor:
                found = True
                try:
                    saved = _normalized_request(row["request_json"])
                except (ValueError, TypeError) as error:
                    raise self._error(error) from error
                if request is None or expected == saved or saved is None:
                    return dict(row)
        if found and request is not None:
            raise AppError("Resume options do not match the saved job; omit --resume to start a new download.")
        raise AppError("No unfinished download job matches this URL; omit --resume to start a new download.")

    def get_job(self, job_id: str) -> dict:
        with self.transaction(write=False) as connection:
            row = connection.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                raise self._error("download job does not exist")
            return dict(row)

    def update_job(self, job_id: str, **fields) -> None:
        if not fields.keys() <= {"request_json", "output_dir", "status", "updated_utc"}:
            raise ValueError("Unsupported job update")
        if "request_json" in fields:
            try:
                _normalized_request(fields["request_json"])
            except (ValueError, TypeError) as error:
                raise self._error(error) from error
        if "status" in fields and fields["status"] not in {"running", "interrupted", "failed", "complete"}:
            raise ValueError("Invalid job status")
        fields.setdefault("updated_utc", time.time())
        with self.transaction() as connection:
            cursor = connection.execute("UPDATE jobs SET " + ",".join(f"{key}=?" for key in fields) + " WHERE job_id=?",
                                        (*fields.values(), job_id))
            if cursor.rowcount != 1:
                raise self._error("download job does not exist")

    def get_item(self, job_id: str, item_key: str) -> dict | None:
        with self.transaction(write=False) as connection:
            row = connection.execute("SELECT * FROM items WHERE job_id=? AND item_key=?", (job_id, item_key)).fetchone()
            return None if row is None else dict(row)

    def start_item(self, job_id: str, item_key: str, video_id: str | None, ordinal: int) -> None:
        with self.transaction() as connection:
            if connection.execute("SELECT 1 FROM jobs WHERE job_id=?", (job_id,)).fetchone() is None:
                raise self._error("download job does not exist")
            connection.execute(
                "INSERT INTO items(job_id,item_key,video_id,ordinal,status) VALUES(?,?,?,?,'pending') "
                "ON CONFLICT(job_id,item_key) DO UPDATE SET video_id=excluded.video_id,ordinal=excluded.ordinal,"
                "status='pending',path=NULL,size=NULL,mtime_ns=NULL,error_code=NULL",
                (job_id, item_key, video_id, ordinal))

    def complete_item(self, job_id: str, item_key: str, path: Path) -> None:
        try:
            info = path.lstat()
            if _unsafe(info) or not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
                raise OSError("completed output must be a nonempty regular file, not a symlink/reparse point")
            values = (str(path.absolute()), info.st_size, info.st_mtime_ns, job_id, item_key)
        except OSError as error:
            raise self._error(error) from error
        with self.transaction() as connection:
            cursor = connection.execute("UPDATE items SET status='complete',path=?,size=?,mtime_ns=?,error_code=NULL "
                                        "WHERE job_id=? AND item_key=?", values)
            if cursor.rowcount != 1:
                raise self._error("download item has not been started")

    def fail_item(self, job_id: str, item_key: str, error_code: str) -> None:
        with self.transaction() as connection:
            cursor = connection.execute("UPDATE items SET status='failed',error_code=?,path=NULL,size=NULL,mtime_ns=NULL "
                                        "WHERE job_id=? AND item_key=?", (_clean(error_code), job_id, item_key))
            if cursor.rowcount != 1:
                raise self._error("download item has not been started")
