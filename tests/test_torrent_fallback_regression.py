"""Torrent → HTTP fallback and final verification failure."""

from _torrent_fakes import FakeVerifier, failing_urlopen
from _torrent_fakes import make_client_dir as _mk_client

import nostalgia_launcher.services.update.workflow as client_update
import nostalgia_launcher.services.update_backend.torrent_update as td
from nostalgia_launcher.services.update.workflow import (
    DownloadSource,
    UpdateWorker,
    VerifyWorker,
)
from nostalgia_launcher.state.events import (
    EventDispatcher,
    TorrentRecoveryDone,
)


def test_update_recovery_download_torrent_failure_posts_failure(
    tmp_path, monkeypatch
):
    client = _mk_client(tmp_path)
    dispatcher = EventDispatcher()
    worker = UpdateWorker(str(client), dispatcher)
    monkeypatch.setattr(
        client_update,
        "_download_source",
        lambda: DownloadSource("https://srv/client.torrent", ""),
    )
    monkeypatch.setattr(client_update, "_torrent_available", lambda: True)
    monkeypatch.setattr(client_update, "load_cache", lambda: {})
    monkeypatch.setattr(client_update, "save_cache", lambda c: None)

    def boom(self, url, wanted):
        raise td.TorrentCorruptError("corrupt")

    monkeypatch.setattr(td.TorrentDownloader, "download", boom)
    worker.run_incremental({"Data/a.bin"})
    events = dispatcher.drain()
    # Should post a torrent error, not recovery done
    from nostalgia_launcher.state.events import TorrentCorrupt

    assert any(isinstance(e, TorrentCorrupt) for e in events)
    assert not any(isinstance(e, TorrentRecoveryDone) for e in events)


def test_verify_fallback_to_torrent_when_manifest_fails(tmp_path, monkeypatch):
    client = _mk_client(tmp_path)
    dispatcher = EventDispatcher()
    worker = VerifyWorker(str(client), dispatcher)
    monkeypatch.setattr(
        client_update,
        "_download_source",
        lambda: DownloadSource("https://srv/client.torrent", ""),
    )
    monkeypatch.setattr(client_update, "_torrent_available", lambda: True)
    monkeypatch.setattr(
        td,
        "secure_urlopen",
        failing_urlopen(ConnectionError("down")),
    )
    monkeypatch.setattr(td, "TorrentVerifier", FakeVerifier)
    worker.run()
    events = dispatcher.drain()
    from nostalgia_launcher.state.events import TorrentUpToDate

    assert any(isinstance(e, TorrentUpToDate) for e in events)


def test_http_fallback_download_does_not_reextract_payload(
    tmp_path, monkeypatch
):
    """_http_fallback_download extracts dest once and never calls
    _extract_payload() again afterwards (which would error on 0 archives or
    re-extract a .zip belonging to the game)."""
    import io
    import zipfile

    from nostalgia_launcher.core import launcher
    from nostalgia_launcher.state.events import UpdateCompleted

    client = tmp_path / "client"
    client.mkdir()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("WoW.exe", b"MZ")
        zf.writestr("bonus.zip", b"not-a-client-installer")

    launcher.reset()
    launcher.configure_from_dict(
        {
            "server": {
                "url": "https://srv.example",
                "download": {
                    "http": {"fallback": "https://cdn.example/client.zip"},
                    "content": {"type": "zip"},
                },
            }
        }
    )
    try:
        dispatcher = EventDispatcher()
        worker = UpdateWorker(str(client), dispatcher)
        monkeypatch.setattr(client_update, "load_cache", lambda: {})
        monkeypatch.setattr(client_update, "save_cache", lambda c: None)

        def fake_download(self, url, dest, size, name):
            with open(dest, "wb") as f:
                f.write(buf.getvalue())

        monkeypatch.setattr(UpdateWorker, "download", fake_download)
        monkeypatch.setattr(
            UpdateWorker,
            "_extract_payload",
            lambda self: (_ for _ in ()).throw(
                AssertionError("_extract_payload must not run after fallback")
            ),
        )
        assert worker._http_fallback_download("https://cdn.example/client.zip")
        assert (client / "WoW.exe").read_bytes() == b"MZ"
        assert (client / "bonus.zip").read_bytes() == b"not-a-client-installer"
        events = dispatcher.drain()
        assert any(isinstance(e, UpdateCompleted) for e in events)
    finally:
        launcher.reset()
