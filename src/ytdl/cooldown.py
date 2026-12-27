"""Fail-closed, cross-process request admission and one bounded recovery cycle."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import CancelledError
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
import re
from threading import Event, RLock, local
import time
from typing import TYPE_CHECKING
from uuid import uuid4

from .models import CooldownStopped, RunStopped, StorageError

if TYPE_CHECKING:
    from yt_dlp.networking.exceptions import HTTPError
    from .storage import SharedLog

_STOP_MESSAGE = (
    "YouTube blocking recurred after cooldown; download stopped. Resume later with --resume."
)
_BOT_PATTERNS = tuple(re.compile(pattern) for pattern in (
    r"youtube is requiring a captcha challenge before playback",
    r"sign\s+in\s+to\s+confirm\s+you(?:'re|\s+are)\s+not\s+a\s+bot",
    r"our systems have detected unusual traffic",
    r"\bcaptcha\s+required\b",
    r"\bcomplete\s+the\s+captcha\b",
    r"\bverify\s+you\s+are\s+human\b",
))


def is_bot_check(message: str) -> bool:
    """Recognize explicit service diagnostics, not ordinary login/EJS warnings."""
    normalized = message.casefold().replace("\u2019", "'").replace("\u2018", "'")
    return any(pattern.search(normalized) for pattern in _BOT_PATTERNS)


def retry_after_delay(value: str | None, now: float) -> float:
    """Parse Retry-After without allowing a missing/invalid value below five minutes."""
    if not value:
        return 300.0
    value = value.strip()
    if re.fullmatch(r"[0-9]+", value):
        try:
            delay = float(int(value))
        except (ValueError, OverflowError):
            return 300.0
    else:
        try:
            deadline = parsedate_to_datetime(value)
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
            delay = deadline.timestamp() - now
        except (ValueError, TypeError, OverflowError):
            return 300.0
    return max(300.0, delay) if math.isfinite(delay) else 300.0


class CooldownController:
    def __init__(
        self, shared: SharedLog, run_id: str, job_id: str, *,
        report: Callable[[str], None], now: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        wait: Callable[[Event, float], bool] | None = None,
    ):
        self.shared = shared
        self.run_id = run_id
        self.job_id = job_id
        self._report = report
        self._now = now
        self._monotonic = monotonic
        self._wait = wait or (lambda event, seconds: event.wait(seconds))
        self._lock = RLock()
        self._wake = Event()
        self._context = local()
        self._fatal: RunStopped | None = None
        self._cycle_generation: int | None = None
        self._recovered = False
        self._admitted = False
        self._minimum_until = 0.0
        self._notices: dict[int, float] = {}

    def stop(self, error: RunStopped) -> None:
        """Remember fatal state locally even when the shared database is unavailable."""
        with self._lock:
            if self._fatal is None:
                self._fatal = error
            self._wake.set()

    def checkpoint(self, cancel: Event | None = None) -> None:
        with self._lock:
            fatal = self._fatal
        if fatal is not None:
            raise fatal
        if cancel is not None and cancel.is_set():
            raise CancelledError()

    def _notice(self, generation: int, until: float, reason: str) -> None:
        with self._lock:
            previous = self._notices.get(generation)
            if previous is not None and previous >= until:
                return
            self._notices[generation] = until
        deadline = datetime.fromtimestamp(until).astimezone().isoformat()
        self._report(
            f"YouTube cooldown: {reason}. Pausing all YouTube requests until {deadline}."
        )

    def before_request(self, cancel: Event | None = None) -> int:
        while True:
            self.checkpoint(cancel)
            try:
                snapshot = self.shared.snapshot()
            except StorageError as error:
                self.stop(error)
                raise
            generation = snapshot["generation"]
            until = snapshot["until_utc"]
            with self._lock:
                minimum = self._minimum_until
            remaining = max(until - self._now(), minimum - self._monotonic())
            with self._lock:
                repeated_shared_block = (
                    remaining > 0 and self._cycle_generation is not None
                    and self._recovered and generation > self._cycle_generation
                )
                if remaining > 0 and self._admitted and self._cycle_generation is None:
                    self._cycle_generation = generation
            if repeated_shared_block:
                error = CooldownStopped(_STOP_MESSAGE)
                self.stop(error)
                self.shared.append_event(
                    code="run_stopped", run_id=self.run_id, job_id=self.job_id,
                    phase="network", retry_at_utc=until, detail=_STOP_MESSAGE,
                    event_key=f"stopped:{self.run_id}:{generation}", ts_utc=self._now(),
                )
                raise error
            if remaining <= 0:
                announce = False
                with self._lock:
                    self.checkpoint(cancel)
                    self._admitted = True
                    if self._cycle_generation is not None and not self._recovered:
                        self._recovered = True
                        announce = True
                if announce:
                    self._report("Cooldown ended; retrying interrupted work once.")
                self._context.generation = generation
                return generation
            self._notice(generation, until, snapshot["reason"])
            # A bounded wait also refreshes other processes' extensions. No DB or
            # thread lock is held while waiting; cancellation wins before admission.
            self._wait(cancel if cancel is not None else self._wake, min(1.0, remaining))

    def observe_http(
        self, error: HTTPError, generation: int, *, phase: str, item_key: str | None,
    ) -> bool:
        self.checkpoint()
        observations = getattr(error, "_ytdl_cooldown_observations", None)
        if observations is None:
            observations = {}
            error._ytdl_cooldown_observations = observations
        with self._lock:
            if self.run_id in observations:
                return observations[self.run_id]
            event_key = getattr(error, "_ytdl_event_key", None)
            if event_key is None:
                event_key = str(uuid4())
                error._ytdl_event_key = event_key
            now = self._now()
            delay = retry_after_delay(error.response.get_header("Retry-After"), now)
            result = self._observe(
                event_key, generation, phase=phase, item_key=item_key,
                status=error.status, bot=False, delay=delay, now=now,
            )
            observations[self.run_id] = result
            return result

    def observe_bot_check(
        self, message: str, *, operation_key: str, phase: str, item_key: str | None,
    ) -> None:
        self.checkpoint()
        with self._lock:
            generation = getattr(self._context, "generation", None)
            if generation is None:
                try:
                    generation = self.shared.snapshot()["generation"]
                except StorageError as error:
                    self.stop(error)
                    raise
            self._observe(
                f"bot:{self.run_id}:{operation_key}", generation,
                phase=phase, item_key=item_key, status=None, bot=True,
                delay=300.0, now=self._now(),
            )

    def _observe(
        self, event_key: str, generation: int, *, phase: str,
        item_key: str | None, status: int | None, bot: bool, delay: float, now: float,
    ) -> bool:
        reason = "confirmed CAPTCHA/bot check" if bot else f"HTTP {status}"
        snapshot = None
        stopped = False
        try:
            with self.shared.transaction() as connection:
                inserted = self.shared.append_event(
                    code="bot_check" if bot else "http_error", run_id=self.run_id,
                    job_id=self.job_id, item_key=item_key, phase=phase,
                    http_status=status, detail=reason, event_key=event_key,
                    ts_utc=now, connection=connection,
                )
                if not inserted:
                    row = connection.execute(
                        "SELECT retry_at_utc FROM events WHERE event_key=?", (event_key,),
                    ).fetchone()
                    return row["retry_at_utc"] is not None
                trigger = bot or status == 429
                if status == 403:
                    count = connection.execute(
                        "SELECT count(*) FROM events WHERE code=? AND http_status=? "
                        "AND ts_utc>=? AND ts_utc<=?",
                        ("http_error", 403, now - 60.0, now),
                    ).fetchone()[0]
                    trigger = count >= 3
                if not trigger:
                    return False
                current = connection.execute(
                    "SELECT generation, until_utc, reason FROM coordinator WHERE id=1",
                ).fetchone()
                next_generation = current["generation"]
                active = current["until_utc"] > now
                coalesced = generation < next_generation or active
                if not coalesced:
                    next_generation += 1
                until = max(current["until_utc"], now + delay)
                changed = until > current["until_utc"]
                connection.execute(
                    "UPDATE coordinator SET generation=?, until_utc=?, reason=? WHERE id=1",
                    (next_generation, until, reason),
                )
                connection.execute(
                    "UPDATE events SET retry_at_utc=? WHERE event_key=?", (until, event_key),
                )
                if not coalesced or changed:
                    self.shared.append_event(
                        code="cooldown_extended" if coalesced else "cooldown_started",
                        run_id=self.run_id, job_id=self.job_id, item_key=item_key,
                        phase=phase, retry_at_utc=until, detail=reason,
                        ts_utc=now, connection=connection,
                    )
                stopped = (
                    self._cycle_generation is not None and self._recovered
                    and generation >= self._cycle_generation
                )
                if stopped:
                    self.shared.append_event(
                        code="run_stopped", run_id=self.run_id, job_id=self.job_id,
                        phase=phase, item_key=item_key, retry_at_utc=until,
                        detail=_STOP_MESSAGE, ts_utc=now, connection=connection,
                    )
                snapshot = (next_generation, until, reason)
        except StorageError as error:
            self.stop(error)
            raise
        if stopped:
            error = CooldownStopped(_STOP_MESSAGE)
            self.stop(error)
            raise error
        if self._cycle_generation is None:
            self._cycle_generation = snapshot[0]
        self._minimum_until = max(self._minimum_until, self._monotonic() + delay)
        self._notice(*snapshot)
        return True
