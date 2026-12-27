"""Accessible playlist discovery and bounded, cooperative bulk downloads."""

from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError, FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
from itertools import chain
import os
from pathlib import Path
import re
from threading import Event, Lock
from typing import Any

from yt_dlp.utils import DownloadError

from . import backend, formats
from .models import AppError, BulkResult, Capabilities, DownloadRequest

_PRIVATE = "Youtube playlist is private access, make sure playlist is public"
_RESTRICTED = frozenset({
    "private", "needs_auth", "premium_only", "subscriber_only",
    "needs_subscription", "premium", "subscriber",
})
_PRIVATE_ERROR = re.compile(
    r"\bprivate\b|\b(?:sign|log)[ -]?in\b|\bauthentication\b|"
    r"\b(?:members?|subscribers?)[ -]only\b|\bpremium\b", re.IGNORECASE,
)
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")


def _listing_error(error: Exception) -> AppError:
    if isinstance(error, DownloadError) and _PRIVATE_ERROR.search(str(error)):
        return AppError(_PRIVATE)
    return AppError(f"Cannot retrieve playlist entries: {error}")


def _entries(entries: Iterator[Any]) -> Iterator[Any]:
    while True:
        try:
            entry = next(entries)
        except StopIteration:
            return
        except (DownloadError, OSError) as exc:
            raise _listing_error(exc) from exc
        yield entry


@contextmanager
def open_playlist(url: str, capabilities: Capabilities) -> Iterator[dict[str, Any]]:
    """Probe accessibility without materializing entries or closing their extractor."""
    options = backend._ydl_options(capabilities)
    options.update(noplaylist=False, extract_flat="in_playlist", lazy_playlist=True)
    with ExitStack() as stack:
        try:
            ydl = stack.enter_context(backend.YoutubeDL(options))
            info = ydl.extract_info(url, download=False)
            if not info or info.get("_type") not in {"playlist", "multi_video"}:
                raise AppError("The URL did not return an accessible YouTube playlist.")
            if info.get("availability") in _RESTRICTED:
                raise AppError(_PRIVATE)
            raw_entries = info.get("entries")
            entries = _entries(iter(()) if raw_entries is None else iter(raw_entries))
            try:
                first = next(entries)
            except StopIteration:
                raise AppError("The YouTube playlist is empty or has no accessible entries.") from None
        except (DownloadError, OSError) as exc:
            raise _listing_error(exc) from exc
        info["entries"] = chain((first,), entries)
        yield info


def _metadata(entry: Any, capabilities: Capabilities) -> dict[str, Any]:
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
    return backend.fetch_metadata(f"https://www.youtube.com/watch?v={video_id}", capabilities)


def download_playlist(
    playlist: dict[str, Any],
    capabilities: Capabilities,
    destination: Path,
    request: DownloadRequest | None,
    choose: Callable[[dict[str, Any]], DownloadRequest],
    report: Callable[[str], None],
) -> BulkResult:
    """Apply one request lazily; at most two items can be in flight at once."""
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
        try:
            entry = next(entries)
        except StopIteration:
            exhausted = True
            return None
        except (AppError, DownloadError, OSError) as exc:
            total += 1
            failed += 1
            exhausted = True
            error = exc if isinstance(exc, AppError) else _listing_error(exc)
            emit(total, f"Error: Playlist enumeration failed: {error}")
            return None
        total += 1
        return total, entry

    def check_cancelled() -> None:
        if cancel.is_set():
            raise CancelledError()

    def process(index: int, entry: Any, cached: dict[str, Any] | None = None) -> bool:
        try:
            check_cancelled()
            info = cached if cached is not None else _metadata(entry, capabilities)
            check_cancelled()
            selection = formats.select_request(info, capabilities, request)
            if request.kind == "video" and request.allow_lower and selection.height != request.quality:
                emit(index, f"Using {selection.height}p (requested {request.quality}p).")
            check_cancelled()
            path = backend.download(
                info, selection, destination, capabilities,
                lambda message: emit(index, message), cancel=cancel,
            )
            emit(index, f"Saved: {path}")
            return True
        except AppError as exc:
            emit(index, f"Error: {exc}")
            return False

    try:
        cached_first = None
        while request is None:
            item = advance()
            if item is None:
                return BulkResult(total, succeeded, failed)
            index, entry = item
            try:
                info = _metadata(entry, capabilities)
            except AppError as exc:
                failed += 1
                emit(index, f"Error: {exc}")
                continue
            request = choose(info)
            cached_first = (index, info)

        executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ytdl-playlist")
        if cached_first is not None:
            index, info = cached_first
            pending.add(executor.submit(process, index, None, info))
        while pending or not exhausted:
            while len(pending) < workers and not exhausted:
                item = advance()
                if item is None:
                    break
                index, entry = item
                pending.add(executor.submit(process, index, entry))
            if not pending:
                break
            finished, pending = wait(pending, return_when=FIRST_COMPLETED)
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
