"""Accessible playlist discovery and bounded, resumable bulk downloads."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from itertools import chain
import os
from pathlib import Path
import re
from threading import Event, Lock
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from yt_dlp.utils import DownloadError

from . import backend, formats, transport
from .models import AppError, BotCheckDetected, BulkResult, Capabilities, DownloadRequest, RunStopped

if TYPE_CHECKING:
    from .session import RunSession

_PRIVATE = "Youtube playlist is private access, make sure playlist is public"
_RESTRICTED = frozenset({"private", "needs_auth", "premium_only", "subscriber_only", "needs_subscription", "premium", "subscriber"})
_PRIVATE_ERROR = re.compile(r"\bprivate\b|\b(?:sign|log)[ -]?in\b|\bauthentication\b|\b(?:members?|subscribers?)[ -]only\b|\bpremium\b", re.IGNORECASE)
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")


def _listing_error(error: Exception) -> AppError:
    if isinstance(error, DownloadError) and _PRIVATE_ERROR.search(str(error)):
        return AppError(_PRIVATE)
    return AppError(f"Cannot retrieve playlist entries: {error}")


def _entries(entries: Iterator[Any], *, session: RunSession) -> Iterator[Any]:
    while True:
        session.checkpoint()
        try:
            entry = next(entries)
        except StopIteration:
            return
        except (DownloadError, OSError) as exc:
            transport.observe_error(exc, session=session, phase="pagination", operation_key=str(uuid4()))
            raise _listing_error(exc) from exc
        yield entry


def _prepare_playlist(info: dict[str, Any]) -> dict[str, Any]:
    if not info or info.get("_type") not in {"playlist", "multi_video"}:
        raise AppError("The URL did not return an accessible YouTube playlist.")
    if info.get("availability") in _RESTRICTED:
        raise AppError(_PRIVATE)
    raw = info.get("entries")
    entries = iter(()) if raw is None else iter(raw)
    try:
        first = next(entries)
    except StopIteration:
        raise AppError("The YouTube playlist is empty or has no accessible entries.") from None
    info["entries"] = chain((first,), entries)
    return info


@contextmanager
def open_playlist(url: str, capabilities: Capabilities, *, session: RunSession) -> Iterator[dict[str, Any]]:
    try:
        with session.extraction(
            url, capabilities, phase="playlist", prepare=_prepare_playlist,
            options={"noplaylist": False, "extract_flat": "in_playlist", "lazy_playlist": True},
        ) as info:
            info["entries"] = _entries(iter(info["entries"]), session=session)
            yield info
    except (RunStopped, BotCheckDetected):
        raise
    except (DownloadError, OSError) as exc:
        raise _listing_error(exc) from exc


def _metadata(entry: Any, capabilities: Capabilities, *, session: RunSession) -> dict[str, Any]:
    if not isinstance(entry, dict):
        raise AppError("This playlist entry is unavailable.")
    entry_type = entry.get("_type", "video")
    if entry_type in {"playlist", "multi_video"} or "entries" in entry:
        raise AppError("Nested playlists are not supported as video entries.")
    if entry_type not in {"video", "url", "url_transparent"} or entry.get("availability") in {"unavailable", "deleted"}:
        raise AppError("This playlist video is unavailable or has been deleted.")
    if entry.get("availability") in _RESTRICTED or entry.get("title") == "[Private video]":
        raise AppError("This playlist video is private or requires restricted access; make it public before downloading.")
    if entry.get("title") == "[Deleted video]":
        raise AppError("This playlist video has been deleted.")
    video_id = entry.get("id")
    if not isinstance(video_id, str) or not _VIDEO_ID.fullmatch(video_id):
        raise AppError("This playlist entry has no valid YouTube video ID.")
    return backend.fetch_metadata(f"https://www.youtube.com/watch?v={video_id}", capabilities, session=session)


def _identity(index: int, entry: Any) -> tuple[str, str | None]:
    video_id = entry.get("id") if isinstance(entry, dict) else None
    if not isinstance(video_id, str) or not _VIDEO_ID.fullmatch(video_id):
        video_id = None
    return f"{index}:{video_id or 'unavailable'}", video_id


def download_playlist(
    playlist: dict[str, Any], capabilities: Capabilities, destination: Path,
    request: DownloadRequest | None, choose: Callable[[dict[str, Any]], DownloadRequest],
    report: Callable[[str], None], *, session: RunSession,
) -> BulkResult:
    workers = min(2, os.cpu_count() or 1)
    cancel = Event()
    report_lock = Lock()
    total = succeeded = failed = 0
    exhausted = False
    entries = iter(playlist["entries"])
    pending = set()
    executor = None

    def emit(index: int, message: str) -> None:
        with report_lock:
            report(f"[{index}] {message}")

    def advance() -> tuple[int, Any] | None:
        nonlocal total, failed, exhausted
        session.checkpoint(cancel)
        try:
            entry = next(entries)
        except StopIteration:
            exhausted = True
            return None
        except (RunStopped, BotCheckDetected):
            raise
        except (AppError, DownloadError, OSError) as exc:
            total += 1
            failed += 1
            exhausted = True
            error = exc if isinstance(exc, AppError) else _listing_error(exc)
            key = f"{total}:listing"
            session.start_item(key, None, total)
            session.fail_item(key, error)
            emit(total, f"Error: Playlist enumeration failed: {error}")
            return None
        total += 1
        return total, entry

    def process(index: int, entry: Any, cached: dict[str, Any] | None = None) -> bool:
        key, video_id = _identity(index, entry)
        with session.item_scope(key, video_id, index, cancel=cancel):
            try:
                session.checkpoint(cancel)
                if session.is_complete(key):
                    emit(index, f"Skipped verified completed file: {session.completed_path(key)}")
                    return True
                session.start_item(key, video_id, index)
                info = cached if cached is not None else _metadata(entry, capabilities, session=session)
                session.checkpoint(cancel)
                selection = formats.select_request(info, capabilities, request)
                if request.kind == "video" and request.allow_lower and selection.height != request.quality:
                    emit(index, f"Using {selection.height}p (requested {request.quality}p).")
                path = backend.download(
                    info, selection, destination, capabilities,
                    lambda message: emit(index, message), session=session, cancel=cancel,
                )
                session.complete_item(key, path)
                emit(index, f"Saved: {path}")
                return True
            except (RunStopped, BotCheckDetected):
                raise
            except AppError as exc:
                session.fail_item(key, exc)
                emit(index, f"Error: {exc}")
                return False

    try:
        cached_first = None
        while request is None:
            item = advance()
            if item is None:
                return BulkResult(total, succeeded, failed)
            index, entry = item
            key, video_id = _identity(index, entry)
            with session.item_scope(key, video_id, index, cancel=cancel):
                session.start_item(key, video_id, index)
                try:
                    info = _metadata(entry, capabilities, session=session)
                except (RunStopped, BotCheckDetected):
                    raise
                except AppError as exc:
                    failed += 1
                    session.fail_item(key, exc)
                    emit(index, f"Error: {exc}")
                    continue
                request = choose(info)
                session.set_request(request)
                cached_first = (index, entry, info)

        executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ytdl-playlist")
        if cached_first is not None:
            index, entry, info = cached_first
            pending.add(executor.submit(process, index, entry, info))
        while pending or not exhausted:
            session.checkpoint(cancel)
            while len(pending) < workers and not exhausted:
                item = advance()
                if item is None:
                    break
                index, entry = item
                pending.add(executor.submit(process, index, entry))
            if not pending:
                break
            finished, pending = wait(pending, return_when=FIRST_COMPLETED)
            session.checkpoint(cancel)
            for future in finished:
                if future.result():
                    succeeded += 1
                else:
                    failed += 1
        return BulkResult(total, succeeded, failed)
    except BaseException:
        cancel.set()
        for future in pending:
            future.cancel()
        raise
    finally:
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)
