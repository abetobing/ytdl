"""Invocation-wide network recovery and private, resumable progress."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import asdict
import json
import os
from pathlib import Path
import stat
from threading import Event, Lock
import time
from typing import Any, TypeVar
from uuid import uuid4

import portalocker
from yt_dlp.utils import DownloadError

from . import storage, transport
from .cooldown import CooldownController
from .models import (
    AppError, BotCheckDetected, Capabilities, CooldownStopped, DownloadRequest,
    RunStopped, StorageError,
)

T = TypeVar("T")


def _link(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        return bool(getattr(path.lstat(), "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
    except FileNotFoundError:
        return False


def _request(value: str | None) -> DownloadRequest | None:
    if value is None:
        return None
    try:
        data = json.loads(value)
        request = DownloadRequest(**data)
        from .formats import AUDIO_SPECS, VIDEO_MUXERS
        valid = AUDIO_SPECS if request.kind == "audio" else VIDEO_MUXERS if request.kind == "video" else {}
        if (request.extension not in valid or type(request.allow_lower) is not bool
                or (request.quality is not None and (type(request.quality) is not int or request.quality <= 0))
                or (request.allow_lower and request.kind != "video")):
            raise ValueError("invalid preferences")
        return request
    except (ValueError, TypeError) as exc:
        raise StorageError("The saved download preferences are invalid.") from exc


class RunSession:
    def __init__(
        self, shared: storage.SharedLog, journal: storage.JobJournal, job: dict[str, Any], *,
        report: Callable[[str], None] = print,
        now: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        wait: Callable[[Event, float], bool] | None = None,
    ):
        self.shared = shared
        self.journal = journal
        self.job_id = job["job_id"]
        self.run_id = str(uuid4())
        self.request = _request(job["request_json"])
        self.output_dir = Path(job["output_dir"]) if job["output_dir"] else None
        self.cancel = Event()
        self.skipped = 0
        self._finished = False
        self._output_lock = Lock()
        self._skip_lock = Lock()
        self._report = report
        self._item = ContextVar(f"ytdl_item_{self.run_id}", default=(None, None, 0, None))
        self.controller = CooldownController(
            shared, self.run_id, self.job_id, report=self.report,
            now=now, monotonic=monotonic, wait=wait,
        )
        if self.output_dir is not None:
            self.output_dir = self._safe_path(self.output_dir)
        self._event("run_started")

    @classmethod
    @contextmanager
    def open(
        cls, input_url: str, request: DownloadRequest | None, *,
        resume: bool = False, report: Callable[[str], None] = print,
    ) -> Iterator[RunSession]:
        shared = storage.SharedLog(storage.shared_log_path())
        journal = storage.JobJournal(storage.private_state_path())
        job = journal.find_resume(input_url, request) if resume else journal.create_job(input_url, request)
        lock_path = journal.path.parent / f"{job['job_id']}.lock"
        if _link(lock_path):
            raise StorageError("The private job lock must not be a symlink or reparse point.")
        lock = portalocker.Lock(str(lock_path), mode="a", timeout=1, check_interval=0.05)
        try:
            lock.acquire()
        except portalocker.exceptions.LockException as exc:
            raise AppError("This download job is already running.") from exc
        except OSError as exc:
            raise StorageError(f"Cannot lock private download state: {exc}") from exc
        try:
            if os.name != "nt":
                os.chmod(lock_path, 0o600)
            session = cls(shared, journal, job, report=report)
            if session.request is None and request is not None:
                session.set_request(request)
            journal.update_job(session.job_id, status="running")
            try:
                yield session
            except BaseException as exc:
                session.cancel.set()
                try:
                    interrupted = isinstance(exc, (EOFError, KeyboardInterrupt, CancelledError, RunStopped, BotCheckDetected))
                    journal.update_job(session.job_id, status="interrupted" if interrupted else "failed")
                    session._event("run_cancelled" if isinstance(exc, (EOFError, KeyboardInterrupt, CancelledError)) else "run_stopped", detail=type(exc).__name__)
                except StorageError as state_error:
                    session.report(f"Warning: progress could not be updated: {state_error}")
                raise
            finally:
                if not session._finished and not session.cancel.is_set():
                    journal.update_job(session.job_id, status="interrupted")
        finally:
            lock.release()

    def report(self, message: str) -> None:
        with self._output_lock:
            self._report(message)

    @property
    def current_item_key(self) -> str | None:
        return self._item.get()[0]

    @property
    def current_cancel(self) -> Event:
        return self._item.get()[3] or self.cancel

    @contextmanager
    def item_scope(
        self, item_key: str, video_id: str | None, ordinal: int, *, cancel: Event | None = None,
    ) -> Iterator[None]:
        token = self._item.set((item_key, video_id, ordinal, cancel))
        try:
            yield
        finally:
            self._item.reset(token)

    def checkpoint(self, cancel: Event | None = None) -> None:
        self.controller.checkpoint(cancel or self.current_cancel)
        if self.cancel.is_set():
            raise CancelledError()

    def _event(self, code: str, *, detail: str | None = None, item_key: str | None = None) -> None:
        try:
            self.shared.append_event(
                code=code, run_id=self.run_id, job_id=self.job_id,
                item_key=item_key or self.current_item_key,
                phase="item" if item_key or self.current_item_key else "run", detail=detail,
            )
        except StorageError as exc:
            self.controller.stop(exc)
            raise

    def _state(self, action: Callable[[], T]) -> T:
        try:
            return action()
        except StorageError as exc:
            self.controller.stop(exc)
            raise

    def set_request(self, request: DownloadRequest) -> None:
        self._state(lambda: self.journal.update_job(self.job_id, request_json=json.dumps(asdict(request), sort_keys=True)))
        self.request = request

    def _safe_path(self, value: Path) -> Path:
        downloads = (Path.home() / "Downloads").absolute()
        root = downloads.resolve()
        path = value.absolute()
        try:
            base = downloads if path.is_relative_to(downloads) else root
            relative = path.relative_to(base)
        except ValueError as exc:
            raise StorageError("The saved destination must be inside the current user's Downloads directory.") from exc
        cursor = base
        for part in relative.parts:
            cursor = cursor / part
            if _link(cursor):
                raise StorageError("The saved destination contains a symlink or reparse point.")
        resolved = path.resolve()
        if not resolved.is_relative_to(root):
            raise StorageError("The saved destination escapes the current user's Downloads directory.")
        return resolved

    def set_destination(self, path: Path) -> None:
        destination = self._safe_path(path)
        try:
            destination.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StorageError(f"Cannot use the saved download directory: {exc}") from exc
        self._state(lambda: self.journal.update_job(self.job_id, output_dir=str(destination)))
        self.output_dir = destination

    def is_complete(self, item_key: str) -> bool:
        item = self._state(lambda: self.journal.get_item(self.job_id, item_key))
        if not item or item["status"] != "complete" or not item["path"] or self.output_dir is None:
            return False
        path = Path(item["path"])
        if _link(path):
            return False
        safe = self._safe_path(path)
        if not safe.is_relative_to(self.output_dir):
            raise StorageError("A saved media path is outside its download directory.")
        try:
            result = safe.stat()
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise StorageError(f"Cannot inspect a saved media file: {exc}") from exc
        complete = stat.S_ISREG(result.st_mode) and result.st_size > 0 and result.st_size == item["size"] and result.st_mtime_ns == item["mtime_ns"]
        if complete:
            with self._skip_lock:
                self.skipped += 1
        return complete

    def completed_path(self, item_key: str) -> Path:
        item = self._state(lambda: self.journal.get_item(self.job_id, item_key))
        return Path(item["path"])

    def start_item(self, item_key: str, video_id: str | None, ordinal: int) -> None:
        self.checkpoint()
        self._state(lambda: self.journal.start_item(self.job_id, item_key, video_id, ordinal))

    def complete_item(self, item_key: str, path: Path) -> None:
        self.checkpoint()
        safe = self._safe_path(path)
        if self.output_dir is None or not safe.is_relative_to(self.output_dir):
            raise StorageError("A completed media path is outside the job's destination.")
        self._state(lambda: self.journal.complete_item(self.job_id, item_key, safe))
        self._event("item_completed", item_key=item_key)

    def fail_item(self, item_key: str, error: Exception) -> None:
        # Shared history gets categories, never filenames, signed URLs or raw FFmpeg output.
        text = str(error).lower()
        category = next((name for name in ("private", "unavailable", "permission", "network", "format", "processing") if name in text), type(error).__name__)
        self._state(lambda: self.journal.fail_item(self.job_id, item_key, category))
        self._event("item_failed", detail=category, item_key=item_key)

    def finish(self, success: bool) -> None:
        self.checkpoint()
        self._state(lambda: self.journal.update_job(self.job_id, status="complete" if success else "failed"))
        self._event("run_completed", detail="complete" if success else "partial")
        self._finished = True

    def _recover(self, error: Exception, *, operation_key: str, phase: str, item_key: str | None, attempt: int) -> bool:
        self.checkpoint()
        try:
            if not isinstance(error, BotCheckDetected):
                transport.observe_error(
                    error, session=self, phase=phase,
                    operation_key=operation_key, item_key=item_key,
                )
                return False
        except BotCheckDetected:
            pass
        if attempt:
            stopped = CooldownStopped("YouTube blocking recurred after cooldown; download stopped. Resume later with --resume.")
            self.controller.stop(stopped)
            raise stopped from error
        self.controller.before_request(self.current_cancel)
        return True

    @contextmanager
    def extraction(
        self, url: str, capabilities: Capabilities, *, phase: str,
        options: dict[str, Any] | None = None, item_key: str | None = None,
        prepare: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> Iterator[dict[str, Any]]:
        for attempt in range(2):
            operation_key = str(uuid4())
            params = transport.build_options(capabilities, session=self)
            params.update(options or {})
            with ExitStack() as clients:
                try:
                    client = clients.enter_context(transport.GuardedYoutubeDL(
                        params, session=self, phase=phase, operation_key=operation_key,
                        item_key=item_key or self.current_item_key,
                    ))
                    self.checkpoint()
                    info = client.extract_info(url, download=False)
                    self.checkpoint()
                    if prepare is not None:
                        info = prepare(info)
                except (BotCheckDetected, DownloadError, OSError) as exc:
                    clients.close()
                    if self._recover(exc, operation_key=operation_key, phase=phase, item_key=item_key, attempt=attempt):
                        continue
                    raise
                yield info
                return

    def run_network(
        self, capabilities: Capabilities, action: Callable[[transport.GuardedYoutubeDL], T], *,
        phase: str, item_key: str | None = None, options: dict[str, Any] | None = None,
    ) -> T:
        for attempt in range(2):
            operation_key = str(uuid4())
            params = transport.build_options(capabilities, session=self)
            params.update(options or {})
            try:
                with transport.GuardedYoutubeDL(
                    params, session=self, phase=phase, operation_key=operation_key,
                    item_key=item_key or self.current_item_key,
                ) as client:
                    self.checkpoint()
                    result = action(client)
                    self.checkpoint()
                    return result
            except (BotCheckDetected, DownloadError, OSError) as exc:
                if self._recover(exc, operation_key=operation_key, phase=phase, item_key=item_key, attempt=attempt):
                    continue
                raise
        raise AssertionError("Network recovery exhausted without a result")
