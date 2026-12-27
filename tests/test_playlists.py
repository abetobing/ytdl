from concurrent.futures import CancelledError
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Lock, Thread, current_thread, main_thread
from unittest.mock import Mock

import pytest
from yt_dlp.utils import DownloadError

from ytdl import playlists, transport
from ytdl.models import AppError, BulkResult, Capabilities, DownloadRequest, Selection

IDS = ("aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc", "ddddddddddd")
URL = "https://www.youtube.com/playlist?list=PL_example"
PRIVATE = "Youtube playlist is private access, make sure playlist is public"
REQUEST = DownloadRequest("audio", "mp3", 192)


@pytest.fixture
def caps():
    return Capabilities("ffmpeg", "ffprobe", "deno", frozenset(), frozenset(), frozenset())


@pytest.fixture
def destination(run_session):
    path = Path.home() / "Downloads" / "playlist"
    path.mkdir(parents=True)
    run_session.set_destination(path)
    return path


@pytest.fixture
def pipeline(monkeypatch):
    metadata = {
        video_id: {"id": video_id, "title": f"Clip {index}", "formats": []}
        for index, video_id in enumerate(IDS)
    }
    fetch = Mock(side_effect=lambda url, capabilities, *, session: metadata[url.rsplit("=", 1)[1]])
    select = Mock(side_effect=lambda info, capabilities, request: Selection(
        request.kind, request.extension,
        request.quality if request.kind == "video" else None,
        request.quality if request.kind == "audio" else None, (),
    ))

    def save(info, selection, destination, capabilities, report, *, session, cancel):
        report("Processing...")
        path = destination / f"{info['id']}.{selection.extension}"
        path.write_bytes(b"local test media")
        return path

    download = Mock(side_effect=save)
    monkeypatch.setattr(playlists.backend, "fetch_metadata", fetch)
    monkeypatch.setattr(playlists.formats, "select_request", select)
    monkeypatch.setattr(playlists.backend, "download", download)
    monkeypatch.setattr(playlists.os, "cpu_count", lambda: 8)
    return metadata, fetch, select, download


def listing(monkeypatch, info=None, *, error=None):
    state = {"open": False}
    extractor = Mock()
    extractor.extract_info.side_effect = error
    extractor.extract_info.return_value = info

    @contextmanager
    def client_factory(options, **kwargs):
        state["options"] = options
        state["open"] = True
        try:
            yield extractor
        finally:
            state["open"] = False

    monkeypatch.setattr(transport, "GuardedYoutubeDL", client_factory)
    return state, extractor


@pytest.mark.parametrize("availability", ["public", "unlisted", None])
@pytest.mark.parametrize("kind", ["playlist", "multi_video"])
def test_accessible_listing_stays_open_and_lazy(monkeypatch, caps, availability, kind, run_session):
    visited = []
    state = None

    def entries():
        for video_id in IDS:
            assert state["open"]
            visited.append(video_id)
            yield {"id": video_id}

    state, extractor = listing(monkeypatch, {
        "_type": kind, "availability": availability, "entries": entries(),
    })
    with playlists.open_playlist(URL, caps, session=run_session) as info:
        assert visited == [IDS[0]]
        assert state["open"]
        assert next(info["entries"]) == {"id": IDS[0]}
        assert visited == [IDS[0]]
        assert next(info["entries"]) == {"id": IDS[1]}
        assert visited == list(IDS[:2])
        options = state["options"]
        assert options["noplaylist"] is False
        assert options["extract_flat"] == "in_playlist"
        assert options["lazy_playlist"] is True
        assert options["remote_components"] == []
        assert "cookiefile" not in options
        assert "username" not in options
    assert not state["open"]
    extractor.extract_info.assert_called_once_with(URL, download=False)


@pytest.mark.parametrize("availability", [
    "private", "needs_auth", "premium_only", "subscriber_only", "needs_subscription",
])
def test_private_metadata_has_exact_error(monkeypatch, caps, availability, run_session):
    state, _ = listing(monkeypatch, {
        "_type": "playlist", "availability": availability,
        "entries": iter([{"id": IDS[0]}]),
    })
    with pytest.raises(AppError) as error:
        with playlists.open_playlist(URL, caps, session=run_session):
            pytest.fail("Restricted playlists must not be opened")
    assert str(error.value) == PRIVATE
    assert not state["open"]


@pytest.mark.parametrize("message", [
    "ERROR: This playlist is private", "Sign in to view this playlist",
    "Authentication required", "This playlist is members-only",
])
def test_private_download_error_has_exact_error(monkeypatch, caps, message, run_session):
    state, _ = listing(monkeypatch, error=DownloadError(message))
    with pytest.raises(AppError) as error:
        with playlists.open_playlist(URL, caps, session=run_session):
            pytest.fail("Inaccessible playlists must not be opened")
    assert str(error.value) == PRIVATE
    assert not state["open"]


@pytest.mark.parametrize("error", [
    DownloadError("Unable to download API page: network timed out"),
    DownloadError("This playlist does not exist"),
    DownloadError("This playlist has been deleted"), OSError("Network unreachable"),
])
def test_network_and_missing_playlist_are_not_labeled_private(monkeypatch, caps, error, run_session):
    listing(monkeypatch, error=error)
    with pytest.raises(AppError) as raised:
        with playlists.open_playlist(URL, caps, session=run_session):
            pytest.fail("Failed extraction must not yield a playlist")
    assert str(error) in str(raised.value)
    assert PRIVATE not in str(raised.value)


@pytest.mark.parametrize("info", [
    None, {}, {"_type": "video", "id": IDS[0]},
    {"_type": "playlist", "entries": []}, {"_type": "playlist"},
])
def test_invalid_and_empty_listing_fails_before_downloads(monkeypatch, caps, info, run_session):
    state, _ = listing(monkeypatch, info)
    with pytest.raises(AppError):
        with playlists.open_playlist(URL, caps, session=run_session):
            pytest.fail("Empty or invalid playlists must not start downloads")
    assert not state["open"]


@pytest.mark.parametrize("error", [DownloadError("network timed out"), DownloadError("private playlist")])
def test_first_page_failure_is_translated_and_closed(monkeypatch, caps, error, run_session):
    def entries():
        raise error
        yield

    state, _ = listing(monkeypatch, {"_type": "playlist", "entries": entries()})
    with pytest.raises(AppError) as raised:
        with playlists.open_playlist(URL, caps, session=run_session):
            pytest.fail("Pagination failed before the first entry")
    assert (str(raised.value) == PRIVATE) == ("private" in str(error))
    assert not state["open"]


def test_lazy_later_page_failure_is_translated(monkeypatch, caps, run_session):
    def entries():
        yield {"id": IDS[0]}
        raise DownloadError("API page timed out")

    state, _ = listing(monkeypatch, {"_type": "playlist", "entries": entries()})
    with playlists.open_playlist(URL, caps, session=run_session) as info:
        assert next(info["entries"])["id"] == IDS[0]
        with pytest.raises(AppError, match="API page timed out"):
            next(info["entries"])
    assert not state["open"]


def test_safe_canonical_ids_ignore_attacker_urls(caps, pipeline, destination, run_session):
    _, fetch, _, download = pipeline
    entries = [{"id": video_id, "url": "https://attacker.invalid/secret", "_type": "url"} for video_id in IDS]
    choose = Mock(side_effect=AssertionError("Flags must not prompt"))
    reports = []
    result = playlists.download_playlist({"entries": iter(entries)}, caps, destination, REQUEST, choose, reports.append, session=run_session)
    assert result == BulkResult(4, 4, 0)
    assert {call.args[0] for call in fetch.call_args_list} == {
        f"https://www.youtube.com/watch?v={video_id}" for video_id in IDS
    }
    assert download.call_count == 4
    assert all(call.kwargs["cancel"] is download.call_args.kwargs["cancel"] for call in download.call_args_list)
    assert sum("Saved: " in report for report in reports) == 4
    assert all(report.startswith("[") for report in reports)
    choose.assert_not_called()


def test_bad_entries_and_item_errors_do_not_stop_remaining_items(caps, pipeline, destination, run_session):
    metadata, fetch, select, download = pipeline
    good_fetch = fetch.side_effect

    def resolve(url, capabilities, *, session):
        if url.endswith(IDS[1]):
            raise AppError("Video no longer exists")
        return good_fetch(url, capabilities, session=session)

    fetch.side_effect = resolve
    good_select = select.side_effect

    def choose_format(info, capabilities, request):
        if info["id"] == IDS[2]:
            raise AppError("Requested format is not available")
        return good_select(info, capabilities, request)

    select.side_effect = choose_format
    entries = [
        None, {"id": IDS[0], "availability": "private"},
        {"id": IDS[0], "title": "[Deleted video]"},
        {"_type": "playlist", "entries": []},
        {"id": "invalid", "url": "https://attacker.invalid"},
        {"id": IDS[1]}, {"id": IDS[2]}, {"id": IDS[3]},
    ]
    reports = []
    result = playlists.download_playlist({"entries": iter(entries)}, caps, destination, REQUEST, Mock(), reports.append, session=run_session)
    assert result == BulkResult(8, 1, 7)
    assert fetch.call_count == 3
    assert download.call_count == 1
    assert download.call_args.args[0] is metadata[IDS[3]]
    assert sum("Error: " in report for report in reports) == 7
    assert any(report.startswith("[8] Saved: ") for report in reports)


def test_download_failure_reports_actual_cause_and_continues(caps, pipeline, destination, run_session):
    _, _, _, download = pipeline
    save = download.side_effect

    def fail_first(info, *args, **kwargs):
        if info["id"] == IDS[0]:
            raise AppError("Cannot publish media: disk full")
        return save(info, *args, **kwargs)

    download.side_effect = fail_first
    reports = []
    result = playlists.download_playlist(
        {"entries": iter({"id": video_id} for video_id in IDS[:2])},
        caps, destination, REQUEST, Mock(), reports.append,
     session=run_session)
    assert result == BulkResult(2, 1, 1)
    assert "[1] Error: Cannot publish media: disk full" in reports
    assert not any(report.startswith("[1] Saved: ") for report in reports)
    assert any(report.startswith("[2] Saved: ") for report in reports)


def test_interactive_chooses_once_on_main_thread_and_reuses_metadata(caps, pipeline, destination, run_session):
    metadata, fetch, _, download = pipeline
    chosen = []

    def choose(info):
        assert current_thread() is main_thread()
        assert download.call_count == 0
        chosen.append(info)
        return REQUEST

    reports = []
    result = playlists.download_playlist(
        {"entries": iter([None, {"id": IDS[0], "availability": "private"},
                          {"id": IDS[1]}, {"id": IDS[2]}])},
        caps, destination, None, choose, reports.append,
     session=run_session)
    assert result == BulkResult(4, 2, 2)
    assert chosen == [metadata[IDS[1]]]
    assert fetch.call_count == 2
    assert sum(call.args[0] is metadata[IDS[1]] for call in download.call_args_list) == 1
    assert sum("Error: " in report for report in reports) == 2


def test_interactive_all_unavailable_never_prompts(caps, pipeline, destination, run_session):
    _, fetch, _, download = pipeline
    choose = Mock(side_effect=AssertionError("No usable metadata exists"))
    reports = []
    result = playlists.download_playlist(
        {"entries": iter([None, {"id": IDS[0], "title": "[Deleted video]"}])},
        caps, destination, None, choose, reports.append,
     session=run_session)
    assert result == BulkResult(2, 0, 2)
    choose.assert_not_called()
    fetch.assert_not_called()
    download.assert_not_called()
    assert len(reports) == 2


@pytest.mark.parametrize("cpu_count,expected", [(8, 2), (2, 2), (1, 1), (None, 1)])
def test_enumeration_and_pending_downloads_are_bounded(monkeypatch, caps, pipeline, destination, cpu_count, expected, run_session):
    _, _, _, download = pipeline
    monkeypatch.setattr(playlists.os, "cpu_count", lambda: cpu_count)
    release = Event()
    started = Event()
    lock = Lock()
    active = peak = yielded = completed = 0
    errors = []
    results = []
    save = download.side_effect
    real_wait = playlists.wait

    def bounded_wait(futures, **kwargs):
        assert len(futures) <= expected
        return real_wait(futures, **kwargs)

    monkeypatch.setattr(playlists, "wait", bounded_wait)

    def entries():
        nonlocal yielded
        for video_id in IDS:
            with lock:
                yielded += 1
                assert yielded - completed <= expected
            yield {"id": video_id}

    def blocked_save(info, *args, **kwargs):
        nonlocal active, peak, completed
        with lock:
            active += 1
            peak = max(peak, active)
            if active == expected:
                started.set()
        assert release.wait(5), "Test coordinator did not release workers"
        try:
            return save(info, *args, **kwargs)
        finally:
            with lock:
                active -= 1
                completed += 1

    download.side_effect = blocked_save

    def run():
        try:
            results.append(playlists.download_playlist(
                {"entries": entries()}, caps, destination, REQUEST, Mock(), lambda text: None,
             session=run_session))
        except BaseException as error:
            errors.append(error)

    coordinator = Thread(target=run)
    coordinator.start()
    try:
        assert started.wait(5), "The expected workers did not start"
        assert yielded == expected
        assert active == expected
    finally:
        release.set()
        coordinator.join(5)
    assert not coordinator.is_alive()
    assert not errors
    assert results == [BulkResult(4, 4, 0)]
    assert peak == expected


@pytest.mark.parametrize("interactive", [False, True])
@pytest.mark.parametrize("error", [AppError("Next playlist page failed"), DownloadError("API page timed out")])
def test_pagination_failure_counts_failure_and_drains_active_downloads(caps, pipeline, destination, interactive, error, run_session):
    _, _, _, download = pipeline

    def entries():
        yield {"id": IDS[0]}
        yield {"id": IDS[1]}
        raise error

    reports = []
    result = playlists.download_playlist(
        {"entries": entries()}, caps, destination, None if interactive else REQUEST,
        lambda info: REQUEST, reports.append,
     session=run_session)
    assert result == BulkResult(3, 2, 1)
    assert download.call_count == 2
    assert sum("Saved: " in report for report in reports) == 2
    assert any("Playlist enumeration failed" in report and str(error) in report for report in reports)


def test_interactive_pagination_failure_before_accessible_entry_is_not_success(caps, pipeline, destination, run_session):
    _, _, _, download = pipeline

    def entries():
        yield None
        raise AppError("Cannot load the next page")

    choose = Mock()
    result = playlists.download_playlist({"entries": entries()}, caps, destination, None, choose, lambda text: None, session=run_session)
    assert result == BulkResult(2, 0, 2)
    choose.assert_not_called()
    download.assert_not_called()


def test_default_video_fallback_is_per_item_and_reported(caps, pipeline, destination, run_session):
    metadata, _, select, download = pipeline
    request = DownloadRequest("video", "mp4", 1080, allow_lower=True)
    metadata[IDS[0]]["height"] = 1080
    metadata[IDS[1]]["height"] = 360
    select.side_effect = lambda info, capabilities, chosen: Selection(
        "video", "mp4", info["height"], None, (),
    )
    reports = []
    result = playlists.download_playlist(
        {"entries": iter({"id": video_id} for video_id in IDS[:2])},
        caps, destination, request, Mock(), reports.append,
     session=run_session)
    assert result == BulkResult(2, 2, 0)
    assert {call.args[1].height for call in download.call_args_list} == {1080, 360}
    assert all(call.args[2] is request for call in select.call_args_list)
    assert "[2] Using 360p (requested 1080p)." in reports
    assert not any(report.startswith("[1] Using ") for report in reports)


def test_keyboard_interrupt_cancels_and_joins_workers(monkeypatch, caps, pipeline, destination, run_session):
    _, _, _, download = pipeline
    started = Event()
    lock = Lock()
    active = 0
    stopped = []
    events = []
    reports = []

    def cancellable_save(info, selection, destination, capabilities, report, *, session, cancel):
        nonlocal active
        with lock:
            events.append(cancel)
            active += 1
            if active == 2:
                started.set()
        try:
            assert cancel.wait(5), "Cancellation was not propagated"
            raise CancelledError()
        finally:
            stopped.append(info["id"])

    def interrupt(futures, **kwargs):
        assert started.wait(5), "Downloads did not start before interruption"
        raise KeyboardInterrupt()

    download.side_effect = cancellable_save
    monkeypatch.setattr(playlists, "wait", interrupt)
    with pytest.raises(KeyboardInterrupt):
        playlists.download_playlist(
            {"entries": iter({"id": video_id} for video_id in IDS)},
            caps, destination, REQUEST, Mock(), reports.append,
         session=run_session)
    assert len(stopped) == 2
    assert len(events) == 2 and events[0] is events[1]
    assert events[0].is_set()
    assert not any("Saved: " in report for report in reports)


@pytest.mark.parametrize("entry", [
    {"id": IDS[0], "availability": "unavailable"},
    {"id": IDS[0], "availability": "deleted"},
    {"id": IDS[0], "_type": "unavailable"},
])
def test_known_unavailable_entries_do_not_fetch_metadata(caps, pipeline, destination, entry, run_session):
    _, fetch, _, download = pipeline
    reports = []
    result = playlists.download_playlist(
        {"entries": iter([entry])}, caps, destination, REQUEST, Mock(), reports.append,
     session=run_session)
    assert result == BulkResult(1, 0, 1)
    fetch.assert_not_called()
    download.assert_not_called()
    assert "unavailable" in reports[0]


def test_listing_does_not_measure_lazy_collection(monkeypatch, caps, run_session):
    class LazyEntries:
        def __iter__(self):
            yield {"id": IDS[0]}
            yield {"id": IDS[1]}

        def __bool__(self):
            raise AssertionError("A lazy playlist must not be measured")

        def __len__(self):
            raise AssertionError("A lazy playlist must not be materialized")

    listing(monkeypatch, {"_type": "playlist", "entries": LazyEntries()})
    with playlists.open_playlist(URL, caps, session=run_session) as info:
        assert next(info["entries"])["id"] == IDS[0]
        assert next(info["entries"])["id"] == IDS[1]


def test_listing_closes_on_cancellation(monkeypatch, caps, run_session):
    state, _ = listing(monkeypatch, {
        "_type": "playlist", "entries": iter([{"id": IDS[0]}]),
    })
    with pytest.raises(KeyboardInterrupt):
        with playlists.open_playlist(URL, caps, session=run_session):
            raise KeyboardInterrupt()
    assert not state["open"]


def test_cancelling_interactive_choice_starts_no_workers(caps, pipeline, destination, run_session):
    _, fetch, _, download = pipeline

    def choose(info):
        raise KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        playlists.download_playlist(
            {"entries": iter([{"id": IDS[0]}])},
            caps, destination, None, choose, lambda text: None,
         session=run_session)
    fetch.assert_called_once()
    download.assert_not_called()


def test_unexpected_worker_error_is_not_swallowed(caps, pipeline, destination, run_session):
    _, _, select, _ = pipeline
    select.side_effect = TypeError("programming mistake")
    with pytest.raises(TypeError, match="programming mistake"):
        playlists.download_playlist(
            {"entries": iter([{"id": IDS[0]}])}, caps, destination, REQUEST, Mock(), lambda text: None,
         session=run_session)
