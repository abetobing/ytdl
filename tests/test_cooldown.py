from concurrent.futures import CancelledError, ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import format_datetime
from io import BytesIO
import multiprocessing
from threading import Barrier, Event

import pytest
from yt_dlp.networking.common import Response
from yt_dlp.networking.exceptions import HTTPError

from ytdl.cooldown import CooldownController, is_bot_check, retry_after_delay
from ytdl.models import CooldownStopped, StorageError
from ytdl.storage import SharedLog


class Clock:
    def __init__(self):
        self.wall = 1_700_000_000.0
        self.elapsed = 0.0
        self.waits = []

    def now(self):
        return self.wall

    def monotonic(self):
        return self.elapsed

    def wait(self, event, seconds):
        self.waits.append(seconds)
        if event.is_set():
            return True
        self.wall += seconds
        self.elapsed += seconds
        return False


def http_error(status=429, retry_after=None):
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    return HTTPError(Response(BytesIO(b""), "http://localhost/media", headers, status))


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def shared(tmp_path, clock):
    directory = tmp_path / "shared-controller"
    directory.mkdir(mode=0o2770)
    path = directory / "ytdl.sqlite3"
    path.touch(mode=0o660)
    return SharedLog(path, now=clock.now)


def controller(shared, clock, reports=None, run="run", wait=None):
    return CooldownController(
        shared, run, "job", report=(reports if reports is not None else []).append,
        now=clock.now, monotonic=clock.monotonic, wait=wait or clock.wait,
    )


def events(shared, code):
    with shared.transaction(write=False) as connection:
        return [dict(row) for row in connection.execute(
            "SELECT * FROM events WHERE code=? ORDER BY id", (code,),
        )]


@pytest.mark.parametrize(("header", "expected"), [
    (None, 300), ("", 300), ("0", 300), ("60", 300), ("600", 600),
    (" 900 ", 900), ("-100", 300), ("1.5", 300), ("invalid", 300),
    ("9" * 5000, 300),
])
def test_retry_after_minimum_and_invalid_values(header, expected):
    assert retry_after_delay(header, 1_700_000_000) == expected


def test_retry_after_http_date_and_past_dates():
    now = 1_700_000_000
    future = format_datetime(datetime.fromtimestamp(now + 800, timezone.utc), usegmt=True)
    past = format_datetime(datetime.fromtimestamp(now - 800, timezone.utc), usegmt=True)
    assert retry_after_delay(future, now) == 800
    assert retry_after_delay(past, now) == 300


@pytest.mark.parametrize("message", [
    "YouTube is requiring a captcha challenge before playback",
    "Sign in to confirm you’re not a bot", "SIGN IN TO CONFIRM YOU'RE NOT A BOT",
    "Our systems have detected unusual traffic from your computer network",
    "CAPTCHA required", "Please complete the captcha", "Verify you are human",
])
def test_precise_bot_diagnostics(message):
    assert is_bot_check(message)


@pytest.mark.parametrize("message", [
    "Sign in to confirm your age", "Sign in to view this private video",
    "This video requires login", "challenge solving failed", "EJS challenge warning",
    "A video description with CAPTCHA history", "Loading captcha.js",
    "A challenge is required", "Sign in to continue",
])
def test_ordinary_access_and_challenge_warnings_are_not_bot_checks(message):
    assert not is_bot_check(message)


def test_429_persists_deadline_and_waits_once(shared, clock):
    reports = []
    gate = controller(shared, clock, reports)
    admitted = gate.before_request()
    failure = http_error(retry_after="600")
    assert gate.observe_http(failure, admitted, phase="media", item_key="1:abcdefghijk")
    assert gate.before_request() == 1
    assert clock.elapsed == 600
    assert max(clock.waits) <= 1
    assert len(events(shared, "http_error")) == 1
    assert len(events(shared, "cooldown_started")) == 1
    assert events(shared, "http_error")[0]["retry_at_utc"] == clock.wall
    assert len([line for line in reports if line.startswith("YouTube cooldown:")]) == 1
    assert reports[-1] == "Cooldown ended; retrying interrupted work once."
    # Re-observing nested wrappers cannot restart the completed recovery.
    assert gate.observe_http(failure, admitted, phase="media", item_key=None)
    assert len(events(shared, "http_error")) == 1
    assert clock.elapsed == 600


def test_403_threshold_is_shared_and_counts_distinct_requests(shared, clock):
    first = controller(shared, clock, run="first")
    other = controller(SharedLog(shared.path, now=clock.now), clock, run="other")
    failure = http_error(403)
    assert not first.observe_http(failure, 0, phase="metadata", item_key=None)
    assert not first.observe_http(failure, 0, phase="metadata", item_key=None)
    assert not other.observe_http(http_error(403), 0, phase="listing", item_key=None)
    assert first.observe_http(http_error(403), 0, phase="media", item_key=None)
    assert len(events(shared, "http_error")) == 3
    assert shared.snapshot()["generation"] == 1


def test_403_window_is_rolling_not_reset_by_success(shared, clock):
    gate = controller(shared, clock)
    assert not gate.observe_http(http_error(403), 0, phase="metadata", item_key=None)
    clock.wall += 61
    assert gate.before_request() == 0
    assert not gate.observe_http(http_error(403), 0, phase="metadata", item_key=None)
    assert not gate.observe_http(http_error(403), 0, phase="metadata", item_key=None)
    assert gate.observe_http(http_error(403), 0, phase="metadata", item_key=None)


def test_pre_generation_responses_coalesce_and_extend(shared, clock):
    reports = []
    first = controller(shared, clock, reports, run="first")
    second = controller(shared, clock, run="second")
    assert first.before_request() == second.before_request() == 0
    assert first.observe_http(http_error(), 0, phase="media", item_key=None)
    assert second.observe_http(http_error(retry_after="600"), 0, phase="media", item_key=None)
    assert shared.snapshot()["generation"] == 1
    assert len(events(shared, "cooldown_started")) == 1
    assert len(events(shared, "cooldown_extended")) == 1
    assert first.before_request() == 1
    assert clock.elapsed == 600
    assert len([line for line in reports if line.startswith("YouTube cooldown:")]) == 2


def test_recurrence_stops_without_second_wait_and_preserves_shared_gate(shared, clock):
    gate = controller(shared, clock)
    gate.observe_http(http_error(), 0, phase="media", item_key=None)
    generation = gate.before_request()
    elapsed = clock.elapsed
    with pytest.raises(CooldownStopped, match="Resume later with --resume"):
        gate.observe_http(http_error(retry_after="900"), generation, phase="media", item_key=None)
    assert clock.elapsed == elapsed
    assert shared.snapshot()["until_utc"] == clock.wall + 900
    assert len(events(shared, "run_stopped")) == 1
    with pytest.raises(CooldownStopped):
        gate.before_request()


def test_inherited_cooldown_is_a_gate_not_used_recovery(shared, clock):
    first = controller(shared, clock, run="first")
    first.observe_http(http_error(), 0, phase="media", item_key=None)
    fresh = controller(shared, clock, run="fresh")
    inherited_generation = fresh.before_request()
    assert inherited_generation == 1
    assert fresh.observe_http(http_error(), inherited_generation, phase="media", item_key=None)
    assert fresh.before_request() == 2
    assert clock.elapsed == 600


def test_active_invocation_uses_recovery_for_another_users_cooldown(shared, clock):
    active = controller(shared, clock, run="active")
    active.before_request()
    other = controller(shared, clock, run="other")
    other.observe_http(http_error(), 0, phase="media", item_key=None)
    generation = active.before_request()
    assert clock.elapsed == 300
    with pytest.raises(CooldownStopped):
        active.observe_http(http_error(), generation, phase="media", item_key=None)


def test_second_shared_generation_stops_recovered_invocation_before_admission(shared, clock):
    active = controller(shared, clock, run="active")
    active.before_request()
    first = controller(shared, clock, run="first")
    first.observe_http(http_error(), 0, phase="media", item_key=None)
    active.before_request()
    second = controller(shared, clock, run="second")
    generation = second.before_request()
    second.observe_http(http_error(), generation, phase="media", item_key=None)
    elapsed = clock.elapsed
    with pytest.raises(CooldownStopped):
        active.before_request()
    assert clock.elapsed == elapsed
    assert any(row["run_id"] == "active" for row in events(shared, "run_stopped"))


def test_newly_scheduled_minimum_uses_monotonic_clock(shared, clock):
    jumped = False

    def wait(event, seconds):
        nonlocal jumped
        if not jumped:
            clock.wall += 3600
            jumped = True
        return clock.wait(event, seconds)

    gate = controller(shared, clock, wait=wait)
    gate.observe_http(http_error(), 0, phase="media", item_key=None)
    gate.before_request()
    assert clock.elapsed == 300


def test_cancel_is_prompt_and_wait_has_no_database_lock(shared, clock):
    cancel = Event()

    def wait(event, seconds):
        with shared.transaction() as connection:
            connection.execute("UPDATE coordinator SET reason=? WHERE id=1", ("still accessible",))
        assert event is cancel
        cancel.set()
        return True

    gate = controller(shared, clock, wait=wait)
    gate.observe_http(http_error(), 0, phase="media", item_key=None)
    with pytest.raises(CancelledError):
        gate.before_request(cancel)
    assert clock.elapsed == 0


def test_database_failure_is_fatal_to_sibling_requests(shared, clock, monkeypatch):
    gate = controller(shared, clock)
    failure = StorageError("shared log unavailable")

    def broken():
        raise failure

    monkeypatch.setattr(shared, "snapshot", broken)
    with pytest.raises(StorageError) as caught:
        gate.before_request()
    assert caught.value is failure
    with pytest.raises(StorageError):
        gate.checkpoint()


def test_bot_operation_deduplicates_but_new_post_recovery_operation_stops(shared, clock):
    gate = controller(shared, clock)
    gate.before_request()
    for _ in range(2):
        gate.observe_bot_check("CAPTCHA required", operation_key="extract", phase="metadata", item_key=None)
    assert len(events(shared, "bot_check")) == 1
    gate.before_request()
    with pytest.raises(CooldownStopped):
        gate.observe_bot_check("CAPTCHA required", operation_key="retry", phase="metadata", item_key=None)


def test_simultaneous_workers_have_one_generation_and_notice(shared, clock):
    reports = []
    gate = controller(shared, clock, reports)
    barrier = Barrier(2)

    def fail():
        barrier.wait()
        return gate.observe_http(http_error(), 0, phase="media", item_key=None)

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda _: fail(), range(2)))
    assert results == [True, True]
    assert shared.snapshot()["generation"] == 1
    assert len(events(shared, "cooldown_started")) == 1
    assert len(reports) == 1


def _process_block(path, barrier, queue):
    try:
        shared = SharedLog(path, now=lambda: 1_700_000_000.0)
        gate = CooldownController(
            shared, str(multiprocessing.current_process().pid), "job",
            report=lambda _: None, now=lambda: 1_700_000_000.0,
        )
        barrier.wait(timeout=5)
        queue.put(gate.observe_http(http_error(), 0, phase="media", item_key=None))
    except BaseException as error:
        queue.put(repr(error))


def test_independent_processes_create_one_shared_generation(shared):
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    queue = context.Queue()
    processes = [context.Process(target=_process_block, args=(shared.path, barrier, queue)) for _ in range(2)]
    try:
        for process in processes:
            process.start()
        assert [queue.get(timeout=10), queue.get(timeout=10)] == [True, True]
        for process in processes:
            process.join(timeout=5)
            assert process.exitcode == 0
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
        queue.close()
    assert shared.snapshot()["generation"] == 1
    assert len(events(shared, "http_error")) == 2
    assert len(events(shared, "cooldown_started")) == 1
