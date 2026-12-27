from pathlib import Path

import pytest


@pytest.fixture
def isolated_storage(tmp_path, monkeypatch):
    from ytdl import storage

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    downloads = home / "Downloads"
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir(exist_ok=True)
    shared_dir.chmod(0o2770)
    shared = shared_dir / "ytdl.sqlite3"
    shared.touch()
    shared.chmod(0o660)
    private = tmp_path / "private" / "resume.sqlite3"
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    monkeypatch.setattr(storage, "shared_log_path", lambda: shared)
    monkeypatch.setattr(storage, "private_state_path", lambda: private)
    return {"shared": shared, "private": private, "home": home, "downloads": downloads}


@pytest.fixture(autouse=True)
def isolate_existing_cli_tests(request):
    if request.node.path.name in {
        "test_backend.py", "test_cli.py", "test_playlists.py", "test_resume.py", "test_media_integration.py",
    }:
        request.getfixturevalue("isolated_storage")


@pytest.fixture
def run_session(isolated_storage):
    from ytdl.models import DownloadRequest
    from ytdl.session import RunSession
    from ytdl.storage import JobJournal, SharedLog

    shared = SharedLog(isolated_storage["shared"])
    journal = JobJournal(isolated_storage["private"])
    job = journal.create_job("https://www.youtube.com/watch?v=gFZhuyXWHR0", DownloadRequest("audio", "mp3", 192))
    session = RunSession(shared, journal, job, report=lambda message: None)
    session.set_destination(isolated_storage["downloads"])
    return session
