"""Guard yt-dlp's normal request director without replacing headers or TLS."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator
import sys
from typing import Any, TYPE_CHECKING
from urllib.parse import urlsplit

from yt_dlp import YoutubeDL
from yt_dlp.downloader import get_suitable_downloader
from yt_dlp.downloader.dash import DashSegmentsFD
from yt_dlp.downloader.hls import HlsFD
from yt_dlp.downloader.http import HttpFD
from yt_dlp.networking.common import Response
from yt_dlp.networking.exceptions import HTTPError

from .cooldown import is_bot_check
from .models import AppError, BotCheckDetected, RunStopped, StorageError

if TYPE_CHECKING:
    from .models import Capabilities
    from .session import RunSession

_EXTERNAL = (
    "This stream requires an external network downloader; "
    "a coordinated cooldown cannot be enforced."
)
_TEXT_TYPES = frozenset({"text/html", "text/plain", "application/json"})
_PREFIX_LIMIT = 16 * 1024


class _Logger:
    def debug(self, message: str) -> None:
        pass

    def info(self, message: str) -> None:
        pass

    def warning(self, message: str) -> None:
        print(f"Warning: {message}", file=sys.stderr)

    def error(self, message: str) -> None:
        # yt-dlp raises DownloadError; the terminal reports that failure once.
        pass


def build_options(capabilities: Capabilities, *, session: RunSession) -> dict[str, Any]:
    def progress(status: dict[str, Any]) -> None:
        session.checkpoint()
        if status.get("status") == "downloading":
            session.controller.before_request(getattr(session, "current_cancel", None))

    return {
        "noplaylist": True, "ignoreerrors": False, "quiet": True,
        "logger": _Logger(), "js_runtimes": {"deno": {"path": capabilities.deno}},
        "remote_components": [], "socket_timeout": 20,
        "retries": 2, "fragment_retries": 2, "concurrent_fragment_downloads": 1,
        "hls_prefer_native": True,
        "external_downloader": {"m3u8": "native", "dash": "native"},
        "progress_hooks": [progress],
    }


class PrefixResponse(Response):
    """Replay a bounded inspected prefix, then read directly from the real response."""

    def __init__(self, original: Response, prefix: bytes):
        super().__init__(
            original, original.url, original.headers, original.status,
            original.reason, original.extensions,
        )
        self.headers = original.headers
        self.extensions = original.extensions
        self._prefix = prefix
        self._offset = 0

    def read(self, amt: int | None = None) -> bytes:
        if self.closed:
            return self.fp.read(amt)
        if amt == 0:
            return b""
        available = len(self._prefix) - self._offset
        if not available:
            return self._read_original(amt)
        if amt is None or amt < 0:
            prefix = self._prefix[self._offset:]
            self._offset = len(self._prefix)
            return prefix + self._read_original(amt)
        count = min(amt, available)
        prefix = self._prefix[self._offset:self._offset + count]
        self._offset += count
        if count == amt:
            if self._offset == len(self._prefix) and self.fp.closed:
                self.close()
            return prefix
        return prefix + self._read_original(amt - count)

    def _read_original(self, amt: int | None) -> bytes:
        # Some adapters close at EOF while the inspected prefix is still buffered.
        # Deliver that prefix first, preserving the source's automatic closure.
        content = b"" if self.fp.closed else self.fp.read(amt)
        if self.fp.closed:
            self.close()
        return content

    def readinto(self, buffer: Any) -> int:
        content = self.read(len(buffer))
        buffer[:len(content)] = content
        return len(content)


def _exception_chain(error: BaseException) -> Iterator[BaseException]:
    pending = deque([error])
    seen: set[int] = set()
    while pending:
        current = pending.popleft()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        for name in ("cause", "__cause__", "__context__"):
            cause = getattr(current, name, None)
            if isinstance(cause, BaseException):
                pending.append(cause)
        exc_info = getattr(current, "exc_info", None)
        if isinstance(exc_info, tuple) and len(exc_info) > 1 and isinstance(exc_info[1], BaseException):
            pending.append(exc_info[1])


def observe_error(
    error: BaseException, *, session: RunSession, phase: str,
    operation_key: str, item_key: str | None = None,
) -> bool:
    """Observe structured failures without waiting or parsing rendered HTTP codes."""
    chain = tuple(_exception_chain(error))
    for current in chain:
        if isinstance(current, RunStopped):
            session.controller.stop(current)
            raise current
        if isinstance(current, BotCheckDetected):
            raise current
    key = item_key if item_key is not None else session.current_item_key
    for current in chain:
        if not isinstance(current, HTTPError):
            continue
        generation = getattr(current, "_ytdl_admitted_generation", None)
        if generation is None:
            try:
                generation = session.controller.shared.snapshot()["generation"]
            except StorageError as failure:
                session.controller.stop(failure)
                raise
        session.controller.observe_http(current, generation, phase=phase, item_key=key)
    for current in chain:
        if is_bot_check(str(current)):
            session.controller.observe_bot_check(
                str(current), operation_key=operation_key, phase=phase, item_key=key,
            )
            raise BotCheckDetected("YouTube requires a CAPTCHA/bot check.") from error
    session.checkpoint()
    return False


def _inspect_response(response: Response) -> tuple[Response, bool]:
    media_type = (response.get_header("Content-Type") or "").split(";", 1)[0].strip().lower()
    if media_type not in _TEXT_TYPES:
        return response, False
    prefix = response.read(_PREFIX_LIMIT)
    if is_bot_check(prefix.decode("utf-8", errors="replace")):
        return response, True
    return PrefixResponse(response, prefix), False


class GuardedYoutubeDL(YoutubeDL):
    def __init__(
        self, params: dict[str, Any], *, session: RunSession, phase: str,
        operation_key: str, item_key: str | None = None,
    ):
        self._session = session
        self._phase = phase
        self._operation_key = operation_key
        self._item_key = item_key
        self._media_depth = 0
        super().__init__(params)

    @property
    def _current_item(self) -> str | None:
        return self._item_key if self._item_key is not None else self._session.current_item_key

    def _bot_check(self, message: str) -> None:
        self._session.controller.observe_bot_check(
            message, operation_key=self._operation_key,
            phase=self._phase, item_key=self._current_item,
        )
        raise BotCheckDetected("YouTube requires a CAPTCHA/bot check.")

    def urlopen(self, req: Any) -> Response:
        replayed = False
        while True:
            self._session.checkpoint()
            generation = self._session.controller.before_request(
                getattr(self._session, "current_cancel", None),
            )
            try:
                response = super().urlopen(req)
            except HTTPError as error:
                error._ytdl_admitted_generation = generation
                response = error.response
                try:
                    inspected, bot = _inspect_response(response)
                    error.response = inspected
                    blocking = self._session.controller.observe_http(
                        error, generation, phase=self._phase, item_key=self._current_item,
                    )
                    if bot:
                        self._bot_check("CAPTCHA required")
                except BaseException:
                    response.close()
                    raise
                if not blocking:
                    self._session.checkpoint()
                    raise
                response.close()
                if replayed or getattr(req, "data", None) is not None and not isinstance(req.data, bytes):
                    stopped = RunStopped("The blocked request cannot be safely replayed; resume later with --resume.")
                    self._session.controller.stop(stopped)
                    raise stopped from error
                replayed = True
                continue
            try:
                url = req if isinstance(req, str) else req.url
                host = (urlsplit(url).hostname or "").lower()
                if self._media_depth or self._phase == "media" or host == "googlevideo.com" or host.endswith(".googlevideo.com"):
                    response, bot = _inspect_response(response)
                    if bot:
                        self._bot_check("CAPTCHA required")
                self._session.checkpoint()
                return response
            except BaseException:
                response.close()
                raise

    def report_warning(self, message: str, only_once: bool = False) -> None:
        self._session.checkpoint()
        if "extraction will be delegated to ffmpeg" in message.casefold():
            raise AppError(_EXTERNAL)
        if is_bot_check(message):
            self._bot_check(message)
        super().report_warning(message, only_once=only_once)
        self._session.checkpoint()

    def report_error(self, message: str, *args: Any, **kwargs: Any) -> None:
        self._session.checkpoint()
        if is_bot_check(message):
            self._bot_check(message)
        super().report_error(message, *args, **kwargs)
        self._session.checkpoint()

    def dl(self, name: str, info: dict[str, Any], subtitle: bool = False, test: bool = False) -> Any:
        self._session.checkpoint()
        # Upstream's test downloads discard configured downloader options. Check
        # that effective dispatch too, rather than approving a different class.
        params = {"test": True} if test else self.params
        downloader = get_suitable_downloader(info, params, to_stdout=name == "-")
        if downloader not in (HttpFD, HlsFD, DashSegmentsFD):
            raise AppError(_EXTERNAL)
        self._media_depth += 1
        try:
            result = super().dl(name, info, subtitle=subtitle, test=test)
            self._session.checkpoint()
            return result
        finally:
            self._media_depth -= 1
