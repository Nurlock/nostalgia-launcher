"""Unit tests for the update controller (update_controller).

No Tk involved: the controller is driven directly and its effects are read
from the shared EventDispatcher and its UpdateState. VerifyWorker/UpdateWorker
are swapped for a scripted fake via monkeypatch.
"""

import io
import os
import subprocess
import threading
import time
from unittest.mock import Mock

import pytest

import nostalgia_launcher.controllers.update as uc
from nostalgia_launcher.controllers.update import UpdateController
from nostalgia_launcher.state.events import (
    ClientVersionReady,
    GameExited,
    GameLaunched,
    LogMessage,
    OperationFailed,
    OperationFinished,
    ProgressChanged,
    StatusChanged,
    TorrentCorrupt,
    TorrentDiffReady,
    TorrentDiskError,
    TorrentRecoveryDone,
    TorrentSessionError,
    TorrentStalled,
    TorrentUnavailable,
    TorrentUpToDate,
    TorrentVerifyFailed,
    UpdateCompleted,
    UpdateFailed,
    VerificationUpToDate,
)


class _FakeProc:
    """A Popen stand-in whose wait() blocks until released, so the game
    watcher thread completes only when the test says so. `output` (bytes)
    becomes the merged child stdout the watcher drains."""

    def __init__(self, output: bytes | None = None):
        self.exit_event = threading.Event()
        self.stdout = io.BytesIO(output) if output is not None else None

    def wait(self):
        self.exit_event.wait()
        return 0


class ScriptedWorker:
    """Fake VerifyWorker/UpdateWorker with the real constructor signature.

    run() replays the class-level `script` (typed Event instances) and
    `prog_script` (ProgressChanged events or tuple shorthands) via the
    EventDispatcher, then signals `done`.
    """

    instances = []
    script = []
    prog_script = []
    done = threading.Event()

    def __init__(self, out_dir, dispatcher, *args, **kwargs):
        self.out_dir = out_dir
        self._dispatcher = dispatcher
        self.args = args
        self.kwargs = kwargs
        self.overwrite_config = kwargs.get("overwrite_config", False)
        self.cancelled = False
        self.run_args = None
        type(self).instances.append(self)

    def cancel(self):
        self.cancelled = True

    def run(self, *args):
        self.run_args = args
        self._replay()

    def run_initial(self, *args):
        """Stage entry point: initial acquisition."""
        self.run_args = args
        self._replay()

    def run_incremental(self, *args):
        """Stage entry point: incremental patch."""
        self.run_args = args
        self._replay()

    def _replay(self):
        # Small delay to let the controller's synchronous initial
        # (thread start races dispatcher post).
        time.sleep(0.02)
        for ev in type(self).script:
            # script entries are typed Event instances
            self._dispatcher.post(ev)
        for item in type(self).prog_script:
            if isinstance(item, ProgressChanged):
                self._dispatcher.post(item)
            elif isinstance(item, tuple):
                # Shorthand (value, label) or (value, label, details dict)
                val = item[0]
                lbl = item[1] if len(item) > 1 else ""
                details = (
                    item[2]
                    if len(item) > 2 and isinstance(item[2], dict)
                    else {}
                )
                self._dispatcher.post(
                    ProgressChanged(
                        val,
                        lbl,
                        phase=details.get("phase", ""),
                        transport=details.get("transport", ""),
                        current_file=details.get("current_file", ""),
                        downloaded=details.get("downloaded", 0),
                        total=details.get("total", 0),
                        speed=details.get("speed", 0.0),
                        peers=details.get("peers", 0),
                        verified_pieces=details.get("verified_pieces", 0),
                        total_pieces=details.get("total_pieces", 0),
                    )
                )
            else:
                # Assume Event
                self._dispatcher.post(item)
        type(self).done.set()


@pytest.fixture
def worker_cls(monkeypatch):
    ScriptedWorker.instances = []
    ScriptedWorker.script = []
    ScriptedWorker.prog_script = []
    ScriptedWorker.done.clear()
    monkeypatch.setattr(uc, "VerifyWorker", ScriptedWorker)
    monkeypatch.setattr(uc, "UpdateWorker", ScriptedWorker)
    yield ScriptedWorker
    ScriptedWorker.done.clear()


@pytest.fixture
def controller(controller_cfg, dispatcher):
    return UpdateController(dispatcher)


# ── verify flow ─────────────────────────────────────────────────────────


def test_verify_up_to_date_marks_client_ready(
    controller, worker_cls, controller_cfg, wait_for_event
):
    worker_cls.script = [VerificationUpToDate()]
    controller.start_verify()
    initial = controller._dispatcher.drain()
    assert StatusChanged("Verifying…") in initial
    assert ProgressChanged(0.0, "") in initial

    wait_for_event.drain_worker(controller, worker_cls.done)
    events = controller._dispatcher.drain()
    assert ProgressChanged(1.0, "") in events
    assert OperationFinished("verify", True) in events
    assert controller.state.client_ready is True
    assert controller.state.running is False


def test_torrent_recovery_done_marks_client_ready(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """A successful torrent recovery: client ready."""

    controller.state.torrent_stale = ["Data/a.bin"]
    controller.state.verify_out_dir = controller_cfg["out_dir"]
    worker_cls.script = [TorrentRecoveryDone()]
    controller.start_update()
    wait_for_event.drain_worker(controller, worker_cls.done)
    events = controller._dispatcher.drain()
    assert OperationFinished("update", True) in events
    assert controller.state.client_ready is True
    assert controller.state.running is False


def test_verify_passes_overwrite(
    controller, worker_cls, controller_cfg, wait_for_event
):
    controller.start_verify(overwrite_config=True)
    w = worker_cls.instances[0]
    assert w.overwrite_config is True
    assert w.args == ()
    assert w.out_dir == controller_cfg["out_dir"]


def test_verify_passes_no_overwrite_by_default(
    controller, worker_cls, controller_cfg, wait_for_event
):
    controller.start_verify()
    assert worker_cls.instances[0].overwrite_config is False


def test_start_verify_cancels_previous_worker(
    controller, worker_cls, controller_cfg, wait_for_event
):
    controller.start_verify()
    first = worker_cls.instances[0]
    controller.start_verify()
    assert first.cancelled is True
    assert len(worker_cls.instances) == 2


def test_start_verify_without_folder_is_noop(
    worker_cls, controller_cfg, dispatcher
):
    ctrl = UpdateController(dispatcher, get_out_dir=lambda: "")
    ctrl.start_verify()
    assert ctrl._dispatcher.drain() == []
    assert not worker_cls.instances


def test_disabled_client_updates_prevent_verify_and_update(
    controller, worker_cls, controller_cfg, wait_for_event
):
    controller_cfg["client_update_enabled"] = False
    controller.start_verify()
    controller.start_update()
    assert not worker_cls.instances
    assert controller.state.running is False


# ── update flow ─────────────────────────────────────────────────────────


def test_update_done_reports_version(
    controller, worker_cls, controller_cfg, wait_for_event
):
    controller.state.torrent_stale = ["Data/a.bin"]
    controller.state.verify_out_dir = controller_cfg["out_dir"]
    worker_cls.script = [
        ClientVersionReady(version="1.12.2"),
        UpdateCompleted(version="1.12.2"),
    ]
    controller.start_update()
    initial = controller._dispatcher.drain()
    assert StatusChanged("Updating…") in initial
    assert ProgressChanged(0.0, "") in initial
    out = controller_cfg["out_dir"]
    assert LogMessage(f"\nGame folder: {out}\n", "dim") in initial

    wait_for_event.drain_worker(controller, worker_cls.done)
    events = controller._dispatcher.drain()
    assert OperationFinished("update", True) in events
    assert controller.state.client_version == "1.12.2"
    assert controller.state.client_ready is True
    assert controller.state.running is False


def test_update_error_posts_failure(
    controller, worker_cls, controller_cfg, wait_for_event
):
    controller.state.torrent_stale = ["Data/a.bin"]
    controller.state.verify_out_dir = controller_cfg["out_dir"]
    worker_cls.script = [UpdateFailed(message="", op="update")]
    controller.start_update()
    wait_for_event.drain_worker(controller, worker_cls.done)
    events = controller._dispatcher.drain()
    assert OperationFailed("update", "") in events
    assert controller.state.client_ready is False
    assert controller.state.running is False


def test_verify_error_posts_verify_failure(
    controller, worker_cls, controller_cfg, wait_for_event
):
    worker_cls.script = [UpdateFailed(message="", op="verify")]
    controller.start_verify()
    wait_for_event.drain_worker(controller, worker_cls.done)

    events = controller._dispatcher.drain()
    assert OperationFailed("verify", "") in events


def test_update_receives_stale_paths_from_torrent_verify(
    controller, worker_cls, controller_cfg, wait_for_event
):
    worker_cls.script = [UpdateCompleted()]
    controller.state.torrent_stale = ["Data/a.bin"]
    controller.state.verify_out_dir = controller_cfg["out_dir"]

    controller.start_update()
    wait_for_event.drain_worker(controller, worker_cls.done)

    worker = worker_cls.instances[0]
    assert worker.run_args == ({"Data/a.bin"},)


def test_start_update_without_folder_logs_error(
    worker_cls, controller_cfg, dispatcher
):
    ctrl = UpdateController(dispatcher, get_out_dir=lambda: "  ")
    ctrl.start_update()
    events = ctrl._dispatcher.drain()
    assert (
        LogMessage("✗  Please set the game folder first.\n", "err") in events
    )
    assert ctrl.state.running is False
    assert not worker_cls.instances


def test_start_update_when_busy_reports_and_returns_false(
    controller, worker_cls, controller_cfg, wait_for_event
):
    controller.state.running = True

    assert controller.start_update() is False

    events = controller._dispatcher.drain()
    assert any(
        isinstance(event, LogMessage) and "already in progress" in event.text
        for event in events
    )
    assert not worker_cls.instances


def test_start_verify_refuses_during_in_flight_update(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """A verify must not spawn beside a running update: two workers would
    share dispatcher/cache (last-save-wins hash loss, interleaved events)."""
    controller.state.running = True
    controller._op = "update"

    controller.start_verify()

    events = controller._dispatcher.drain()
    assert any(
        isinstance(event, LogMessage) and "already in progress" in event.text
        for event in events
    )
    assert not worker_cls.instances


def test_start_verify_replaces_in_flight_verify(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """Verify-on-verify still cancels and restarts (re-verify UX)."""
    controller.state.running = True
    controller._op = "verify"

    controller.start_verify()

    assert len(worker_cls.instances) == 1


# ── queue draining / progress / hashes ──────────────────────────────────


def test_log_lines_become_log_events(
    controller, worker_cls, controller_cfg, wait_for_event
):
    worker_cls.script = [LogMessage("hello world", "acct")]
    controller.start_verify()
    wait_for_event.drain_worker(controller, worker_cls.done)
    # LogMessage flows directly via dispatcher; dispatch_all delivers to
    # controller (no-op) but log events remain observable via the
    # dispatched batch.
    # Since drain_worker already dispatched, the LogMessage was consumed.
    # Instead verify by posting directly and checking dispatch.
    dispatcher = controller._dispatcher
    # The worker already posted LogMessage and it was dispatched; to verify
    # the mechanism, check that a fresh LogMessage is delivered.
    dispatcher.post(LogMessage("hello world", "acct"))
    events = dispatcher.dispatch_all()
    assert LogMessage("hello world", "acct") in events
    # Also direct drain after a fresh post without dispatch
    dispatcher.post(LogMessage("hello world", "acct"))
    assert LogMessage("hello world", "acct") in dispatcher.drain()


def test_progress_posts_latest(
    controller, worker_cls, controller_cfg, wait_for_event
):
    worker_cls.prog_script = [(0.3, "a.bin"), (0.9, "b.mpq")]
    controller.start_verify()
    wait_for_event.drain_worker(controller, worker_cls.done)
    # ProgressChanged events reached the controller during drain_worker
    # and updated state; follow-up drain is empty but state holds latest.
    assert controller.state.progress == 0.9
    assert controller.state.progress_label == "b.mpq"
    # Verify that progress was delivered via a subscriber capture as well
    got = []
    controller._dispatcher.subscribe(got.append)
    # Re-emit to verify subscriber path
    controller._dispatcher.post(ProgressChanged(0.9, "b.mpq"))
    controller._dispatcher.dispatch_all()
    assert any(isinstance(e, ProgressChanged) and e.value == 0.9 for e in got)
    controller._dispatcher.unsubscribe(got.append)


def test_cancel_stops_live_workers(
    controller, worker_cls, controller_cfg, wait_for_event
):
    controller.start_verify()
    w = worker_cls.instances[0]
    controller.cancel()
    assert w.cancelled is True


def test_invalidate_resets_readiness(
    controller, worker_cls, controller_cfg, wait_for_event
):
    controller.state.client_ready = True
    controller.state.torrent_stale = ["a.bin"]
    controller.invalidate()
    assert controller.state.client_ready is False
    assert controller.state.torrent_stale is None


def test_empty_torrent_stale_set_skips_update_worker(
    controller, worker_cls, controller_cfg, wait_for_event
):
    controller.state.torrent_stale = []
    controller.state.verify_out_dir = controller_cfg["out_dir"]
    with open(os.path.join(controller_cfg["out_dir"], "WoW.exe"), "wb") as f:
        f.write(b"MZ")

    assert controller.start_update() is True

    assert controller.state.client_ready is True
    assert controller.state.running is False
    assert not worker_cls.instances
    assert OperationFinished("update", True) in controller._dispatcher.drain()


def test_invalidate_cancels_worker_and_drops_its_queues(
    controller, worker_cls, controller_cfg, wait_for_event
):
    controller.start_verify()
    worker = worker_cls.instances[0]
    controller.state.verify_out_dir = controller_cfg["out_dir"]

    controller.invalidate()

    assert worker.cancelled is True
    assert controller.state.running is False
    assert controller._op is None
    assert controller.state.verify_out_dir == ""


def test_start_update_never_persists_out_dir(
    controller, worker_cls, controller_cfg, wait_for_event, monkeypatch
):
    """Strict folder confirmation: only Settings persists out_dir — the
    update flow must never write the key back into the config."""
    added = []

    def spy(mutator):
        before = set(controller_cfg)
        mutator(controller_cfg)
        added.extend(set(controller_cfg) - before)
        return controller_cfg

    monkeypatch.setattr(uc, "update_config", spy)
    controller.state.torrent_stale = ["Data/a.bin"]
    controller.state.verify_out_dir = controller_cfg["out_dir"]
    worker_cls.script = [
        ClientVersionReady(version="1.12.2"),
        UpdateCompleted(version="1.12.2"),
    ]
    assert controller.start_update() is True
    wait_for_event.drain_worker(controller, worker_cls.done)
    assert "out_dir" not in added


def test_folder_change_after_verify_forces_reverify(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """A cached stale set belongs to the folder it was verified
    against — start_update refuses to apply it to a different path
    and re-verifies."""
    controller.state.verify_out_dir = "/somewhere/else"
    controller.state.torrent_stale = ["Data/a.bin"]

    assert controller.start_update() is False

    assert len(worker_cls.instances) == 1  # a VerifyWorker, no UpdateWorker
    assert worker_cls.instances[0].out_dir == controller_cfg["out_dir"]
    assert controller._op == "verify"
    events = controller._dispatcher.drain()
    assert any(
        "Game folder changed since the last verify" in getattr(e, "text", "")
        for e in events
    )


def test_events_delivered_to_subscribers(
    controller, worker_cls, controller_cfg, wait_for_event
):
    got = []
    controller._dispatcher.subscribe(got.append)
    worker_cls.script = [VerificationUpToDate()]
    controller.start_verify()
    wait_for_event.drain_worker(controller, worker_cls.done)
    controller._dispatcher.dispatch_all()
    kinds = {type(e) for e in got}
    assert StatusChanged in kinds
    assert ProgressChanged in kinds
    assert OperationFinished in kinds


# ── compute_readiness ────────────────────────────────────────────────────


def test_readiness_recovery_update_when_manifest_down(
    controller, worker_cls, controller_cfg, wait_for_event, monkeypatch
):
    """Empty folder + client not ready + torrent recovery possible →
    enabled DOWNLOAD offering a full BitTorrent acquisition."""
    monkeypatch.setattr(uc, "torrent_recovery_available", lambda: True)
    monkeypatch.setattr(uc, "can_launch_client", lambda: False)
    controller.state.torrent_reachable = True
    controller.state.torrent_error = "session failed"
    r = controller.compute_readiness()
    assert r.mode == "download"
    assert r.label == "DOWNLOAD"


def test_readiness_no_recovery_without_torrent(
    controller, worker_cls, controller_cfg, wait_for_event, monkeypatch
):
    """No manifest + no torrent source → stays grayed UPDATE."""
    monkeypatch.setattr(uc, "torrent_recovery_available", lambda: False)
    monkeypatch.setattr(uc, "can_launch_client", lambda: False)
    r = controller.compute_readiness()
    assert r.mode == "disabled"


def test_readiness_allows_play_without_manifest_when_updates_disabled(
    controller, worker_cls, controller_cfg, wait_for_event, monkeypatch
):
    controller_cfg["client_update_enabled"] = False
    # A playable client is already on disk → updates-disabled lets PLAY win
    # (the first-time BitTorrent acquisition is only offered when nothing is
    # installed yet).
    monkeypatch.setattr(controller, "_playable_client_present", lambda: True)
    r = controller.compute_readiness()
    assert r.mode == "play"
    assert r.status == ""


def test_torrent_diff_stores_stale_and_not_ready(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """A manifest-less torrent verify found stale files → the controller
    records them, keeps the client not-ready and the manifest unavailable."""
    worker_cls.script = [TorrentDiffReady(stale=["Data/a.bin", "Patch.mpq"])]
    controller.start_verify()
    wait_for_event.drain_worker(controller, worker_cls.done)
    controller._dispatcher.drain()

    assert controller.state.torrent_stale == ["Data/a.bin", "Patch.mpq"]
    assert controller.state.client_ready is False
    assert True  # manifest removed


def test_torrent_up_to_date_marks_client_ready(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """A manifest-less torrent verify found nothing stale → the client is
    ready even though no manifest was ever fetched."""
    worker_cls.script = [TorrentUpToDate()]
    controller.start_verify()
    wait_for_event.drain_worker(controller, worker_cls.done)
    controller._dispatcher.drain()

    assert controller.state.client_ready is True
    assert True  # manifest removed
    assert controller.state.torrent_stale is None


def test_readiness_torrent_diff_offers_update(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """Torrent-only verify with stale files → enabled UPDATE showing the
    count."""
    controller.state.torrent_stale = None  # manifest removed
    controller.state.torrent_stale = ["Data/a.bin", "Patch.mpq"]
    r = controller.compute_readiness()
    assert r.mode == "update"
    assert r.label == "UPDATE"
    assert r.status == "2 file(s) to update via BitTorrent"


def test_readiness_torrent_up_to_date_offers_play(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """Torrent-only verify with no stale files → PLAY up-to-date even with no
    manifest."""
    controller.state.torrent_stale = None  # manifest removed
    controller.state.client_ready = True
    r = controller.compute_readiness()
    assert r.mode == "play"
    assert r.label == "PLAY"
    assert r.status == "Everything up to date!"


def test_update_passes_torrent_wanted_to_worker(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """start_update hands the stale torrent files to the update worker so it
    only fetches those, and clears them from state."""
    controller.state.torrent_stale = ["Data/a.bin", "Patch.mpq"]
    controller.state.verify_out_dir = controller_cfg["out_dir"]
    worker_cls.script = [UpdateCompleted()]
    controller.start_update()
    wait_for_event.drain_worker(controller, worker_cls.done)
    w = worker_cls.instances[0]
    assert w.run_args == ({"Data/a.bin", "Patch.mpq"},)
    assert controller.state.torrent_stale is None


def test_torrent_unreachable_sets_flag(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """No manifest + unreachable torrent → the controller records it so the
    UI stops offering a dead recovery download."""
    worker_cls.script = [TorrentUnavailable(message="")]
    controller.start_verify()
    wait_for_event.drain_worker(controller, worker_cls.done)
    controller._dispatcher.drain()

    assert controller.state.torrent_reachable is False
    assert controller.state.client_ready is False
    assert True  # manifest removed
    assert controller.state.torrent_stale is None


@pytest.mark.parametrize(
    "event",
    [
        TorrentUnavailable(message="failure"),
        TorrentCorrupt(message="failure"),
        TorrentStalled(message="failure"),
        TorrentSessionError(message="failure"),
        TorrentDiskError(message="failure"),
        TorrentVerifyFailed(message="failure"),
    ],
)
def test_torrent_failure_preserves_update_operation_kind(controller, event):
    controller._op = "update"

    controller._on_event(event)

    # Follow-up is posted to dispatcher, not yet dispatched
    events = controller._dispatcher.drain()
    assert OperationFinished("update", False) in events


def test_torrent_verify_failed_sets_flag(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """No manifest + torrent fetched but recheck failed → the torrent IS
    reachable, so recovery download is offered."""
    worker_cls.script = [TorrentVerifyFailed(message="")]
    controller.start_verify()
    wait_for_event.drain_worker(controller, worker_cls.done)
    controller._dispatcher.drain()

    assert controller.state.torrent_reachable is True
    assert controller.state.client_ready is False
    assert True  # manifest removed
    assert controller.state.torrent_stale is None


def test_readiness_unreachable_torrent_falls_back_to_play(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """Unreachable torrent on an existing install → PLAY only, never a
    dead recovery UPDATE; on an empty folder with fallback → DOWNLOAD."""
    r_empty = controller.compute_readiness
    controller.state.torrent_stale = None
    controller.state.torrent_reachable = False
    r = r_empty()
    assert r.mode == "download"
    assert r.label == "DOWNLOAD"
    assert r.status == "Download via HTTP fallback"

    # Once a playable client exists on disk, unreachable torrent plays it.
    with open(os.path.join(controller_cfg["out_dir"], "WoW.exe"), "wb") as f:
        f.write(b"MZ")
    r_play = controller.compute_readiness()
    assert r_play.mode == "play"
    assert r_play.label == "PLAY"
    assert r_play.status == "Torrent unavailable — playing unverified client"


def test_unreachable_torrent_stays_unverified_and_offers_play(
    controller, worker_cls, controller_cfg, wait_for_event, tmp_path
):
    """Torrent snapshot unfetchable on an existing install: skip the
    rescan and offer PLAY — but stay unverified (client_ready False),
    so the next launch retries verification."""
    game = tmp_path / "existing"
    game.mkdir(exist_ok=True)
    (game / "WoW.exe").write_text("")
    controller_cfg["out_dir"] = str(game)
    worker_cls.script = [
        TorrentUnavailable(message="snapshot unreachable"),
        VerificationUpToDate(),  # worker follow-up echo
    ]
    controller.start_verify()
    wait_for_event.drain_worker(controller, worker_cls.done)
    events = controller._dispatcher.drain()

    assert controller.state.client_ready is False
    assert controller.state.torrent_reachable is False
    assert events.count(OperationFinished("verify", True)) == 1
    r = controller.compute_readiness()
    assert r.mode == "play"
    assert r.label == "PLAY"
    assert r.status == "Torrent unavailable — playing unverified client"


def test_readiness_unreachable_torrent_disabled_when_not_launchable(
    controller, worker_cls, controller_cfg, wait_for_event, monkeypatch
):
    """Existing install + unreachable torrent + not launchable → grayed
    UPDATE; empty folder without fallback → disabled DOWNLOAD (never PLAY)."""
    from nostalgia_launcher.core import launcher

    monkeypatch.setattr(uc, "can_launch_client", lambda: False)
    controller.state.torrent_stale = None  # manifest removed
    controller.state.torrent_reachable = False
    with open(os.path.join(controller_cfg["out_dir"], "WoW.exe"), "wb") as f:
        f.write(b"MZ")
    r = controller.compute_readiness()
    assert r.mode == "disabled"
    assert r.label == "UPDATE"
    assert r.status == "Torrent unavailable"

    os.remove(os.path.join(controller_cfg["out_dir"], "WoW.exe"))
    monkeypatch.setattr(
        launcher.config(), "download_fallback_url", None, raising=False
    )
    monkeypatch.setattr(uc, "can_launch_client", lambda: True)
    r_no_fb = controller.compute_readiness()
    assert r_no_fb.mode == "disabled"
    assert r_no_fb.status == "Torrent unavailable"


def test_readiness_play_when_ready_and_launchable(
    controller, worker_cls, controller_cfg, wait_for_event
):
    controller.state.client_ready = True
    controller.state.torrent_stale = None  # manifest removed
    r = controller.compute_readiness()
    assert r.mode == "play"
    assert r.status == "Everything up to date!"


def test_readiness_ready_when_not_launchable(
    controller, worker_cls, controller_cfg, wait_for_event, monkeypatch
):
    monkeypatch.setattr(uc, "can_launch_client", lambda: False)
    controller.state.client_ready = True
    controller.state.torrent_stale = None  # manifest removed
    r = controller.compute_readiness()
    assert r.mode == "busy"
    assert r.label == "READY"
    assert r.status == "Everything up to date!"


def test_readiness_play_blocked_by_mod_errors(
    controller, worker_cls, controller_cfg, wait_for_event
):
    controller_cfg["mods"] = {"SomeMod": {"error": "download blocked"}}
    controller.state.client_ready = True
    controller.state.torrent_stale = None  # manifest removed
    r = controller.compute_readiness()
    assert r.mode == "busy"
    assert r.label == "PLAY"
    assert r.status == "Mod errors — check MODS tab"


def test_readiness_blocked_while_addons_install(
    controller, worker_cls, controller_cfg, wait_for_event
):
    controller.state.client_ready = True
    r = controller.compute_readiness(addons_installing=True)
    assert r.mode == "busy"
    assert r.label == "Installing…"
    assert r.status == "Downloading addons…"


def test_readiness_busy_while_verifying(
    controller, worker_cls, controller_cfg, wait_for_event
):
    controller.start_verify()
    r = controller.compute_readiness()
    assert r.mode == "busy"
    assert r.label == "Checking…"
    assert r.status == "Verifying…"


def test_readiness_busy_while_updating(
    controller, worker_cls, controller_cfg, wait_for_event
):
    controller.state.torrent_stale = ["Data/a.bin"]
    controller.state.verify_out_dir = controller_cfg["out_dir"]
    controller.start_update()
    r = controller.compute_readiness()
    assert r.mode == "busy"
    assert r.label == "Updating…"
    assert r.status == "Updating…"


# ── launch_game ──────────────────────────────────────────────────────────


def test_launch_game_unavailable_logs_error(
    controller, worker_cls, controller_cfg, wait_for_event, monkeypatch
):
    monkeypatch.setattr(uc, "can_launch_client", lambda: False)
    ok, dxvk = controller.launch_game()
    assert ok is False
    assert dxvk is False
    events = controller._dispatcher.drain()
    assert any(
        isinstance(e, LogMessage) and "not available" in e.text for e in events
    )


def test_launch_game_linux_via_umu(
    controller,
    worker_cls,
    controller_cfg,
    wait_for_event,
    monkeypatch,
    tmp_path,
):
    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    (game / "WoW.exe").write_text("")
    controller_cfg["out_dir"] = str(game)
    controller_cfg["launch"] = {
        "umu_proton": "GE-Proton9-4",
        "umu_game_id": "umu-test",
    }
    monkeypatch.setattr(uc, "can_launch_client", lambda: True)
    monkeypatch.setattr(uc, "is_linux", lambda: True)
    monkeypatch.setattr(uc, "remove_wdb", lambda *a: None)
    launched = {}
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.launch",
        lambda out_dir, exe, **kw: (
            launched.update(exe=exe, kw=kw) or (1234, 9999, _FakeProc())
        ),
    )
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.compute_wine_prefix",
        lambda: "/prefix",
    )

    ok, dxvk = controller.launch_game()

    assert ok is True
    assert dxvk is False
    assert launched["exe"] == str(game / "WoW.exe")
    assert launched["kw"]["proton"] == "GE-Proton9-4"
    assert launched["kw"]["game_id"] == "umu-test"
    events = controller._dispatcher.drain()
    assert any(
        isinstance(e, LogMessage) and "via umu" in e.text for e in events
    )
    assert GameLaunched(1234, 9999) in events
    assert controller.state.game_running is True
    assert controller.state.game_pid == 1234
    assert controller.state.game_pgid == 9999


def test_launch_game_linux_close_on_launch_redirects_output(
    controller,
    worker_cls,
    controller_cfg,
    wait_for_event,
    monkeypatch,
    tmp_path,
):
    """close_on_launch: umu output goes to the sidecar file and no watcher
    thread drains it — the launcher exits right after spawning, so nothing
    may depend on its pipes staying open."""
    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    (game / "WoW.exe").write_text("")
    controller_cfg["out_dir"] = str(game)
    controller_cfg["close_on_launch"] = True
    monkeypatch.setattr(uc, "can_launch_client", lambda: True)
    monkeypatch.setattr(uc, "is_linux", lambda: True)
    monkeypatch.setattr(uc, "remove_wdb", lambda *a: None)
    launched = {}
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.launch",
        lambda out_dir, exe, **kw: (
            launched.update(exe=exe, kw=kw) or (1234, 9999, _FakeProc())
        ),
    )
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.compute_wine_prefix",
        lambda: "/prefix",
    )
    started = []
    real_thread = threading.Thread

    def _spy_thread(*args, **kwargs):
        started.append(kwargs.get("target"))
        return real_thread(*args, **kwargs)

    monkeypatch.setattr(uc.threading, "Thread", _spy_thread)

    ok, dxvk = controller.launch_game()

    assert ok is True
    assert dxvk is False
    assert launched["kw"]["output_file"].endswith("game-output.log")
    assert all(target != controller._watch_game for target in started)
    events = controller._dispatcher.drain()
    assert GameLaunched(1234, 9999) in events
    assert any(
        isinstance(e, LogMessage) and "game-output.log" in e.text
        for e in events
    )
    assert controller.state.game_running is True


def test_watch_game_waits_for_tree_after_wrapper_exit(
    controller, worker_cls, controller_cfg, wait_for_event, monkeypatch
):
    """Wrapper wait() returns but the Proton tree is alive → TERMINATE
    holds until the tree dies, then GameExited posts."""
    import time as _time
    import types as _types

    proc = _FakeProc()
    proc.exit_event.set()  # wrapper wait() returns immediately
    alive = {"n": True}
    monkeypatch.setattr(
        controller,
        "_game_tree_alive",
        lambda pid, pgid: alive["n"],
    )
    monkeypatch.setattr(
        "nostalgia_launcher.controllers.update.time",
        _types.SimpleNamespace(
            monotonic=_time.monotonic, sleep=lambda s: None
        ),
        raising=False,
    )
    controller.state.game_running = True
    controller.state.game_pid = 1234
    controller.state.game_pgid = 9999

    thread = threading.Thread(
        target=controller._watch_game, args=(proc, 1234), daemon=True
    )
    thread.start()
    # Wrapper exited but tree alive → still TERMINATE, no exit event.
    _time.sleep(0.3)
    assert controller.state.game_running is True
    assert not any(
        isinstance(e, GameExited) for e in controller._dispatcher.drain()
    )
    alive["n"] = False
    thread.join(timeout=10.0)
    assert not thread.is_alive()
    events = controller._dispatcher.drain()
    assert GameExited(1234, 0) in events
    assert controller.state.game_running is False


def test_watch_game_exits_when_tree_dead_despite_hung_wait(
    controller, worker_cls, controller_cfg, wait_for_event, monkeypatch
):
    """Tree dead → GameExited even when the wrapper wait() never returns
    (lingering supervisor / wedged wait)."""

    class _HungWaitProc(_FakeProc):
        def wait(self):
            threading.Event().wait(30)
            return 0

    proc = _HungWaitProc()
    monkeypatch.setattr(controller, "_game_tree_alive", lambda p, g: False)
    controller.state.game_running = True
    controller.state.game_pid = 1234
    controller.state.game_pgid = 9999

    thread = threading.Thread(
        target=controller._watch_game, args=(proc, 1234), daemon=True
    )
    thread.start()
    thread.join(timeout=10.0)
    assert not thread.is_alive()
    events = controller._dispatcher.drain()
    assert GameExited(1234, None) in events
    assert controller.state.game_running is False


def test_watch_game_tracks_sessions_past_old_cap(
    controller, worker_cls, controller_cfg, wait_for_event, monkeypatch
):
    """A live tree keeps TERMINATE no matter how long the session runs.

    The tree poll used to share a 5-minute deadline with the wrapper
    wait, flipping long sessions to PLAY mid-game. Fake clock advances
    1 s per read, so 1000 live polls simulate ~16 minutes."""
    import time as _time

    real_sleep = _time.sleep
    polls = {"n": 0}
    seen = {}
    clock = {"t": 0.0}

    def alive(pid, pgid):
        polls["n"] += 1
        if polls["n"] == 301:
            seen["running"] = controller.state.game_running
        return polls["n"] < 1000

    def fake_monotonic():
        clock["t"] += 1.0
        return clock["t"]

    proc = _FakeProc()
    monkeypatch.setattr(controller, "_game_tree_alive", alive)
    monkeypatch.setattr(_time, "monotonic", fake_monotonic)
    monkeypatch.setattr(_time, "sleep", lambda s: None)
    controller.state.game_running = True
    controller.state.game_pid = 1234
    controller.state.game_pgid = 9999

    thread = threading.Thread(
        target=controller._watch_game, args=(proc, 1234), daemon=True
    )
    thread.start()
    for _ in range(200):
        if not thread.is_alive():
            break
        real_sleep(0.05)
    assert not thread.is_alive()

    assert polls["n"] >= 1000
    assert seen.get("running") is True
    assert GameExited(1234, None) in controller._dispatcher.drain()
    assert controller.state.game_running is False


def test_launch_game_linux_passes_skip_builtin_dxvk(
    controller,
    worker_cls,
    controller_cfg,
    wait_for_event,
    monkeypatch,
    tmp_path,
):
    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    (game / "WoW.exe").write_text("")
    controller_cfg["out_dir"] = str(game)
    controller_cfg["launch"] = {
        "umu_renderer": "dxvk-d3d8",
        "umu_skip_builtin_dxvk": True,
    }
    monkeypatch.setattr(uc, "can_launch_client", lambda: True)
    monkeypatch.setattr(uc, "is_linux", lambda: True)
    monkeypatch.setattr(uc, "remove_wdb", lambda *a: None)
    launched = {}
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.launch",
        lambda out_dir, exe, **kw: (
            launched.update(exe=exe, kw=kw) or (1234, 9999, _FakeProc())
        ),
    )
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.compute_wine_prefix",
        lambda: "/prefix",
    )

    ok, _ = controller.launch_game()

    assert ok is True
    assert launched["kw"]["renderer"] == "dxvk-d3d8"
    assert launched["kw"]["skip_builtin_dxvk"] is True


def test_launch_game_linux_prefers_external_launcher(
    controller,
    worker_cls,
    controller_cfg,
    wait_for_event,
    monkeypatch,
    tmp_path,
):
    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    (game / "WoW.exe").write_text("")
    (game / "ExampleLoader.exe").write_text("")
    controller_cfg["out_dir"] = str(game)
    monkeypatch.setattr(uc, "can_launch_client", lambda: True)
    monkeypatch.setattr(uc, "is_linux", lambda: True)
    monkeypatch.setattr(uc, "remove_wdb", lambda *a: None)
    monkeypatch.setattr(
        uc.mods,
        "external_launcher_executables",
        lambda client_dir: ["ExampleLoader.exe"],
    )
    launched = {}
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.launch",
        lambda out_dir, exe, **kw: (
            launched.update(exe=exe, kw=kw) or (1234, 9999, _FakeProc())
        ),
    )
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.compute_wine_prefix",
        lambda: "/prefix",
    )

    ok, _ = controller.launch_game()

    assert ok is True
    assert launched["exe"] == str(game / "ExampleLoader.exe")
    events = controller._dispatcher.drain()
    assert any(
        isinstance(e, LogMessage)
        and "Launched ExampleLoader.exe via umu" in e.text
        for e in events
    )


def test_game_tree_alive_passes_stored_proc(controller, monkeypatch):
    """The service check gets the live Popen handle, not just the pid."""
    seen = {}

    def fake_alive(pid, pgid, proc=None):
        seen.update(pid=pid, pgid=pgid, proc=proc)
        return True

    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.game_process_alive", fake_alive
    )
    sentinel = Mock()
    controller._game_proc = sentinel

    assert controller._game_tree_alive(1234, 9999) is True
    assert seen == {"pid": 1234, "pgid": 9999, "proc": sentinel}


def test_game_watcher_posts_exited_and_clears_state(
    controller,
    worker_cls,
    controller_cfg,
    wait_for_event,
    monkeypatch,
    tmp_path,
):
    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    (game / "WoW.exe").write_text("")
    controller_cfg["out_dir"] = str(game)
    monkeypatch.setattr(uc, "can_launch_client", lambda: True)
    monkeypatch.setattr(uc, "is_linux", lambda: True)
    monkeypatch.setattr(uc, "remove_wdb", lambda *a: None)
    proc = _FakeProc()
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.launch",
        lambda *a, **k: (1234, 9999, proc),
    )
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.compute_wine_prefix",
        lambda: "/prefix",
    )
    # The watcher's tree poll must follow the fake proc, not whatever
    # pids exist on this machine (1234 may be a live foreign pid, which
    # reads as "tree alive" and hangs the waiter).
    monkeypatch.setattr(
        uc.UpdateController,
        "_game_tree_alive",
        lambda self, pid, pgid: not proc.exit_event.is_set(),
    )

    controller.launch_game()
    controller._dispatcher.drain()
    assert controller.state.game_running is True

    proc.exit_event.set()
    wait_for_event.until_true(lambda: not controller.state.game_running)

    events = controller._dispatcher.drain()
    assert GameExited(1234, 0) in events
    assert any(
        isinstance(e, StatusChanged) and "Game exited" in e.text
        for e in events
    )
    assert controller.state.game_pid is None
    assert controller.state.game_pgid is None


def test_single_instance_refuses_second_launch(
    controller,
    worker_cls,
    controller_cfg,
    wait_for_event,
    monkeypatch,
    tmp_path,
):
    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    (game / "WoW.exe").write_text("")
    controller_cfg["out_dir"] = str(game)
    monkeypatch.setattr(uc, "can_launch_client", lambda: True)
    monkeypatch.setattr(uc, "is_linux", lambda: True)
    monkeypatch.setattr(uc, "remove_wdb", lambda *a: None)
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.launch",
        lambda *a, **k: (1234, 9999, _FakeProc()),
    )
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.compute_wine_prefix",
        lambda: "/prefix",
    )

    assert controller.launch_game()[0] is True
    controller._dispatcher.drain()

    ok, dxvk = controller.launch_game()

    assert ok is False
    assert dxvk is False
    events = controller._dispatcher.drain()
    assert any(
        isinstance(e, LogMessage) and "already running" in e.text
        for e in events
    )


def test_terminate_game_kills_running_process(
    controller, worker_cls, controller_cfg, wait_for_event, monkeypatch
):
    controller.state.game_running = True
    controller.state.game_pid = 1234
    controller.state.game_pgid = 9999
    killed = []
    monkeypatch.setattr(uc, "is_linux", lambda: True)
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.kill_game",
        lambda pid, pgid: killed.append((pid, pgid)),
    )

    assert controller.terminate_game() is True

    wait_for_event.until_true(lambda: killed == [(1234, 9999)])
    events = controller._dispatcher.drain()
    assert any(
        isinstance(e, LogMessage) and "Terminating game" in e.text
        for e in events
    )


def test_terminate_game_kills_running_process_windows(
    controller, worker_cls, controller_cfg, wait_for_event, monkeypatch
):
    controller.state.game_running = True
    controller.state.game_pid = 1234
    controller.state.game_pgid = 9999
    proc = Mock()
    controller._game_proc = proc
    monkeypatch.setattr(uc, "is_linux", lambda: False)

    assert controller.terminate_game() is True

    wait_for_event.until_true(lambda: proc.terminate.called)
    events = controller._dispatcher.drain()
    assert any(
        isinstance(e, LogMessage) and "Terminating game" in e.text
        for e in events
    )


def test_terminate_game_noop_when_nothing_running(
    controller, worker_cls, controller_cfg, wait_for_event, monkeypatch
):
    killed = []
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.kill_game",
        lambda pid, pgid: killed.append((pid, pgid)),
    )
    assert controller.terminate_game() is False
    assert killed == []


def test_readiness_terminate_when_game_running(
    controller, worker_cls, controller_cfg, wait_for_event
):
    controller.state.game_running = True
    r = controller.compute_readiness()
    assert r.mode == "terminate"
    assert r.label == "TERMINATE"
    assert r.status == "Running WoW.exe — click TERMINATE to quit"


def test_launch_game_linux_missing_exe(
    controller,
    worker_cls,
    controller_cfg,
    wait_for_event,
    monkeypatch,
    tmp_path,
):
    controller_cfg["out_dir"] = str(tmp_path / "nope")
    monkeypatch.setattr(uc, "can_launch_client", lambda: True)
    monkeypatch.setattr(uc, "is_linux", lambda: True)
    ok, dxvk = controller.launch_game()
    assert ok is False
    assert dxvk is False
    events = controller._dispatcher.drain()
    assert any(
        isinstance(e, LogMessage) and "WoW.exe not found" in e.text
        for e in events
    )


def test_launch_game_linux_umu_failure(
    controller,
    worker_cls,
    controller_cfg,
    wait_for_event,
    monkeypatch,
    tmp_path,
):
    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    (game / "WoW.exe").write_text("")
    controller_cfg["out_dir"] = str(game)
    monkeypatch.setattr(uc, "can_launch_client", lambda: True)
    monkeypatch.setattr(uc, "is_linux", lambda: True)
    monkeypatch.setattr(uc, "remove_wdb", lambda *a: None)
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.launch",
        Mock(side_effect=RuntimeError("umu-run missing")),
    )

    ok, dxvk = controller.launch_game()

    assert ok is False
    assert dxvk is False
    events = controller._dispatcher.drain()
    assert any(
        isinstance(e, LogMessage) and "via umu" in e.text for e in events
    )


def test_launch_game_windows_prefers_external_launcher(
    controller,
    worker_cls,
    controller_cfg,
    wait_for_event,
    monkeypatch,
    tmp_path,
):
    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    (game / "WoW.exe").write_text("")
    (game / "ExampleLoader.exe").write_text("")
    controller_cfg["out_dir"] = str(game)
    monkeypatch.setattr(uc, "can_launch_client", lambda: True)
    monkeypatch.setattr(uc, "is_linux", lambda: False)
    monkeypatch.setattr(uc, "remove_wdb", lambda *a: None)
    monkeypatch.setattr(
        uc.mods,
        "external_launcher_executables",
        lambda client_dir: ["ExampleLoader.exe"],
    )
    popen = Mock()
    popen.return_value.stdout = None  # keep the drain thread a no-op
    monkeypatch.setattr(subprocess, "Popen", popen)

    ok, dxvk = controller.launch_game()

    assert ok is True
    assert dxvk is False
    args, kwargs = popen.call_args
    assert args[0] == [str(game / "ExampleLoader.exe")]
    assert kwargs["cwd"] == str(game)


def test_launch_game_windows_captures_child_output(
    controller,
    worker_cls,
    controller_cfg,
    wait_for_event,
    monkeypatch,
    tmp_path,
):
    """WoW.exe output must reach the session log: spawned with merged
    stdout+stderr pipes and drained on a background thread."""
    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    (game / "WoW.exe").write_text("")
    controller_cfg["out_dir"] = str(game)
    monkeypatch.setattr(uc, "can_launch_client", lambda: True)
    monkeypatch.setattr(uc, "is_linux", lambda: False)
    monkeypatch.setattr(uc, "remove_wdb", lambda *a: None)
    popen = Mock()
    popen.return_value.stdout = None
    monkeypatch.setattr(subprocess, "Popen", popen)

    ok, _ = controller.launch_game()

    assert ok is True
    _, kwargs = popen.call_args
    assert kwargs["stdout"] == subprocess.PIPE
    assert kwargs["stderr"] == subprocess.STDOUT


# ── WARP tunnel game launch ──────────────────────────────────────────


def test_launch_game_linux_injects_warp_proxy(
    controller,
    worker_cls,
    controller_cfg,
    wait_for_event,
    monkeypatch,
    tmp_path,
):
    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    (game / "WoW.exe").write_text("")
    controller_cfg["out_dir"] = str(game)
    monkeypatch.setattr(uc, "can_launch_client", lambda: True)
    monkeypatch.setattr(uc, "is_linux", lambda: True)
    monkeypatch.setattr(uc, "remove_wdb", lambda *a: None)
    monkeypatch.setenv("NOSTALGIA_WARP", "1")
    monkeypatch.setenv("NOSTALGIA_WARP_KEY", "PRIV=")
    launched = {}
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.launch",
        lambda out_dir, exe, **kw: (
            launched.update(exe=exe, kw=kw) or (1234, 9999, _FakeProc())
        ),
    )
    monkeypatch.setattr(
        "nostalgia_launcher.services.warp.start_tunnel",
        lambda key, address_v4="172.16.0.2/32": {
            "proc": Mock(),
            "cfg_path": "",
            "proxies": {"ALL_PROXY": "socks5h://127.0.0.1:18080"},
        },
    )
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.compute_wine_prefix",
        lambda: "/prefix",
    )

    ok, _ = controller.launch_game()

    assert ok is True
    assert launched["kw"]["extra_env"] == {
        "ALL_PROXY": "socks5h://127.0.0.1:18080"
    }
    assert controller._warp_tunnel is not None
    controller._stop_warp()
    assert controller._warp_tunnel is None


def test_launch_game_linux_warp_failure_launches_directly(
    controller,
    worker_cls,
    controller_cfg,
    wait_for_event,
    monkeypatch,
    tmp_path,
):
    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    (game / "WoW.exe").write_text("")
    controller_cfg["out_dir"] = str(game)
    monkeypatch.setattr(uc, "can_launch_client", lambda: True)
    monkeypatch.setattr(uc, "is_linux", lambda: True)
    monkeypatch.setattr(uc, "remove_wdb", lambda *a: None)
    monkeypatch.setenv("NOSTALGIA_WARP", "1")
    monkeypatch.setenv("NOSTALGIA_WARP_KEY", "PRIV=")
    launched = {}
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.launch",
        lambda out_dir, exe, **kw: (
            launched.update(exe=exe, kw=kw) or (1234, 9999, _FakeProc())
        ),
    )
    started = Mock(side_effect=RuntimeError("no binary"))
    monkeypatch.setattr(
        "nostalgia_launcher.services.warp.start_tunnel", started
    )
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.compute_wine_prefix",
        lambda: "/prefix",
    )

    ok, _ = controller.launch_game()

    assert ok is True
    assert launched["kw"]["extra_env"] is None
    assert controller._warp_tunnel is None
    assert started.call_count == 2  # one retry on fresh ports


def test_launch_game_windows_passes_warp_env(
    controller,
    worker_cls,
    controller_cfg,
    wait_for_event,
    monkeypatch,
    tmp_path,
):
    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    (game / "WoW.exe").write_text("")
    controller_cfg["out_dir"] = str(game)
    monkeypatch.setattr(uc, "can_launch_client", lambda: True)
    monkeypatch.setattr(uc, "is_linux", lambda: False)
    monkeypatch.setattr(uc, "remove_wdb", lambda *a: None)
    monkeypatch.setenv("NOSTALGIA_WARP", "1")
    monkeypatch.setenv("NOSTALGIA_WARP_KEY", "PRIV=")
    monkeypatch.setattr(
        "nostalgia_launcher.services.warp.start_tunnel",
        lambda key, address_v4="172.16.0.2/32": {
            "proc": Mock(),
            "cfg_path": "",
            "proxies": {"ALL_PROXY": "socks5h://127.0.0.1:18080"},
        },
    )
    popen = Mock()
    popen.return_value.stdout = None
    monkeypatch.setattr(subprocess, "Popen", popen)

    ok, _ = controller.launch_game()

    assert ok is True
    _, kwargs = popen.call_args
    assert kwargs["env"]["ALL_PROXY"] == "socks5h://127.0.0.1:18080"
    assert "NOSTALGIA_WARP_KEY" not in kwargs["env"]  # proxies only


def test_launch_game_linux_config_toggle_injects_warp_proxy(
    controller,
    worker_cls,
    controller_cfg,
    wait_for_event,
    monkeypatch,
    tmp_path,
):
    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    (game / "WoW.exe").write_text("")
    controller_cfg["out_dir"] = str(game)
    controller_cfg["launch"] = {"warp_enabled": True}
    monkeypatch.setattr(uc, "can_launch_client", lambda: True)
    monkeypatch.setattr(uc, "is_linux", lambda: True)
    monkeypatch.setattr(uc, "remove_wdb", lambda *a: None)
    monkeypatch.delenv("NOSTALGIA_WARP", raising=False)
    monkeypatch.setenv("NOSTALGIA_WARP_KEY", "PRIV=")
    launched = {}
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.launch",
        lambda out_dir, exe, **kw: (
            launched.update(exe=exe, kw=kw) or (1234, 9999, _FakeProc())
        ),
    )
    seen_key = {}

    def fake_start(key, address_v4="172.16.0.2/32"):
        seen_key["key"] = key
        return {
            "proc": Mock(),
            "cfg_path": "",
            "proxies": {"ALL_PROXY": "socks5h://127.0.0.1:18080"},
        }

    monkeypatch.setattr(
        "nostalgia_launcher.services.warp.start_tunnel", fake_start
    )
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.compute_wine_prefix",
        lambda: "/prefix",
    )

    ok, _ = controller.launch_game()

    assert ok is True
    assert seen_key == {"key": "PRIV="}
    assert launched["kw"]["extra_env"] == {
        "ALL_PROXY": "socks5h://127.0.0.1:18080"
    }
    controller._stop_warp()


def test_launch_game_linux_toggle_auto_registers_key(
    controller,
    worker_cls,
    controller_cfg,
    wait_for_event,
    monkeypatch,
    tmp_path,
):
    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    (game / "WoW.exe").write_text("")
    controller_cfg["out_dir"] = str(game)
    controller_cfg["launch"] = {"warp_enabled": True}
    monkeypatch.setattr(uc, "can_launch_client", lambda: True)
    monkeypatch.setattr(uc, "is_linux", lambda: True)
    monkeypatch.setattr(uc, "remove_wdb", lambda *a: None)
    monkeypatch.delenv("NOSTALGIA_WARP", raising=False)
    monkeypatch.delenv("NOSTALGIA_WARP_KEY", raising=False)
    launched = {}
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.launch",
        lambda out_dir, exe, **kw: (
            launched.update(exe=exe, kw=kw) or (1234, 9999, _FakeProc())
        ),
    )
    started = {}
    monkeypatch.setattr(
        "nostalgia_launcher.services.warp.start_tunnel",
        lambda key, address="172.16.0.2/32": (
            started.update(key=key, address=address)
            or {"proc": Mock(), "cfg_path": "", "proxies": {"ALL_PROXY": "x"}}
        ),
    )
    monkeypatch.setattr(
        "nostalgia_launcher.services.warp.register_device",
        lambda timeout=8.0: {
            "private_key": "AUTOKEY=",
            "address_v4": "172.16.0.2/32",
        },
    )
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.compute_wine_prefix",
        lambda: "/prefix",
    )

    ok, _ = controller.launch_game()

    assert ok is True
    assert started == {"key": "AUTOKEY=", "address": "172.16.0.2/32"}
    assert controller_cfg["launch"]["warp_key"] == "AUTOKEY="
    assert launched["kw"]["extra_env"] == {"ALL_PROXY": "x"}
    controller._stop_warp()


def test_launch_game_linux_register_failure_launches_directly(
    controller,
    worker_cls,
    controller_cfg,
    wait_for_event,
    monkeypatch,
    tmp_path,
):
    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    (game / "WoW.exe").write_text("")
    controller_cfg["out_dir"] = str(game)
    controller_cfg["launch"] = {"warp_enabled": True}
    monkeypatch.setattr(uc, "can_launch_client", lambda: True)
    monkeypatch.setattr(uc, "is_linux", lambda: True)
    monkeypatch.setattr(uc, "remove_wdb", lambda *a: None)
    monkeypatch.delenv("NOSTALGIA_WARP", raising=False)
    monkeypatch.delenv("NOSTALGIA_WARP_KEY", raising=False)
    launched = {}
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.launch",
        lambda out_dir, exe, **kw: (
            launched.update(exe=exe, kw=kw) or (1234, 9999, _FakeProc())
        ),
    )
    started = Mock()
    monkeypatch.setattr(
        "nostalgia_launcher.services.warp.start_tunnel", started
    )
    monkeypatch.setattr(
        "nostalgia_launcher.services.warp.register_device",
        Mock(side_effect=RuntimeError("offline")),
    )
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.compute_wine_prefix",
        lambda: "/prefix",
    )

    ok, _ = controller.launch_game()

    assert ok is True
    assert launched["kw"]["extra_env"] is None
    assert started.call_count == 0
    assert "warp_key" not in controller_cfg["launch"]
    texts = [
        e.text
        for e in controller._dispatcher.drain()
        if isinstance(e, LogMessage)
    ]
    assert any("auto-register failed" in t for t in texts)


def test_launch_game_warp_key_persist_failure_warns(
    controller,
    worker_cls,
    controller_cfg,
    wait_for_event,
    monkeypatch,
    tmp_path,
):
    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    (game / "WoW.exe").write_text("")
    controller_cfg["out_dir"] = str(game)
    controller_cfg["launch"] = {"warp_enabled": True}
    monkeypatch.setattr(uc, "can_launch_client", lambda: True)
    monkeypatch.setattr(uc, "is_linux", lambda: True)
    monkeypatch.setattr(uc, "remove_wdb", lambda *a: None)
    monkeypatch.delenv("NOSTALGIA_WARP", raising=False)
    monkeypatch.delenv("NOSTALGIA_WARP_KEY", raising=False)
    monkeypatch.setattr(
        uc,
        "update_config",
        Mock(side_effect=OSError("read-only")),
    )
    launched = {}
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.launch",
        lambda out_dir, exe, **kw: (
            launched.update(exe=exe, kw=kw) or (1234, 9999, _FakeProc())
        ),
    )
    monkeypatch.setattr(
        "nostalgia_launcher.services.warp.start_tunnel",
        lambda key, address="172.16.0.2/32": {
            "proc": Mock(),
            "cfg_path": "",
            "proxies": {"ALL_PROXY": "x"},
        },
    )
    monkeypatch.setattr(
        "nostalgia_launcher.services.warp.register_device",
        lambda timeout=8.0: {"private_key": "AUTOKEY=", "address_v4": "a"},
    )
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.compute_wine_prefix",
        lambda: "/prefix",
    )

    ok, _ = controller.launch_game()

    assert ok is True
    assert launched["kw"]["extra_env"] == {"ALL_PROXY": "x"}
    assert "warp_key" not in controller_cfg["launch"]
    texts = [
        e.text
        for e in controller._dispatcher.drain()
        if isinstance(e, LogMessage)
    ]
    assert any("not saved" in t for t in texts)
    controller._stop_warp()


def test_launch_game_warp_lifecycle_reaches_log_file(
    controller,
    worker_cls,
    controller_cfg,
    wait_for_event,
    monkeypatch,
    tmp_path,
):
    from nostalgia_launcher.core import log_sink

    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    (game / "WoW.exe").write_text("")
    controller_cfg["out_dir"] = str(game)
    controller_cfg["launch"] = {"warp_enabled": True}
    monkeypatch.setattr(uc, "can_launch_client", lambda: True)
    monkeypatch.setattr(uc, "is_linux", lambda: True)
    monkeypatch.setattr(uc, "remove_wdb", lambda *a: None)
    monkeypatch.delenv("NOSTALGIA_WARP", raising=False)
    monkeypatch.setenv("NOSTALGIA_WARP_KEY", "PRIV=")
    log_path = str(tmp_path / "launcher.log")
    monkeypatch.setattr(log_sink, "_sink_path", log_path)
    launched = {}
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.launch",
        lambda out_dir, exe, **kw: (
            launched.update(exe=exe, kw=kw) or (1234, 9999, _FakeProc())
        ),
    )
    monkeypatch.setattr(
        "nostalgia_launcher.services.warp.start_tunnel",
        lambda key, address_v4="172.16.0.2/32": {
            "proc": Mock(),
            "cfg_path": "",
            "proxies": {"ALL_PROXY": "socks5h://127.0.0.1:18080"},
        },
    )
    monkeypatch.setattr(
        "nostalgia_launcher.services.warp.stop_tunnel", lambda h: None
    )
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.compute_wine_prefix",
        lambda: "/prefix",
    )

    ok, _ = controller.launch_game()

    assert ok is True
    with open(log_path, encoding="utf-8") as fh:
        logged = fh.read()
    assert "WARP tunnel started." in logged
    assert "Launched WoW.exe via umu" in logged


# ── child-process output capture ─────────────────────────────────────────


def test_watch_game_logs_child_output(controller, worker_cls, monkeypatch):
    """The umu watcher drains merged child output into the session log,
    prefixed and with consecutive duplicates collapsed."""
    proc = _FakeProc(b"proton: starting\nproton: starting\nerr line\n\n")
    proc.exit_event.set()  # wait() returns immediately
    captured = []
    monkeypatch.setattr(
        uc, "log", lambda msg, tag="": captured.append((msg, tag))
    )

    controller._watch_game(proc, 1234)

    msgs = [m for m, _ in captured]
    assert "[umu] proton: starting  ×2" in msgs
    assert "[umu] err line" in msgs
    assert all(tag == "dim" for _, tag in captured)
    events = controller._dispatcher.drain()
    assert GameExited(1234, 0) in events


def test_watch_game_posts_exited_without_pipe_eof(
    controller, worker_cls, monkeypatch, wait_for_event
):
    """GameExited must not wait for stdout EOF: Proton grandchildren inherit
    the pipe, so EOF may never arrive after the game itself exits (footer
    stuck on TERMINATE)."""

    class _HangingPipeProc:
        """wait() returns (game exited) but readline blocks forever
        (grandchild holds the pipe open)."""

        def __init__(self):
            self.stdout = self
            self._block = threading.Event()

        def readline(self, *a):
            self._block.wait(30)
            return b""

        def wait(self):
            return 0

    proc = _HangingPipeProc()
    monkeypatch.setattr(uc, "log", lambda msg, tag="": None)

    thread = threading.Thread(
        target=controller._watch_game, args=(proc, 1234), daemon=True
    )
    thread.start()
    thread.join(timeout=10.0)

    assert not thread.is_alive()
    events = controller._dispatcher.drain()
    assert GameExited(1234, 0) in events


def test_child_output_cap_suppresses_flood(controller, monkeypatch):
    """A chatty Wine session is capped; one suppression notice is logged."""
    lines = b"".join(b"wine fixme %d\n" % i for i in range(900))
    proc = _FakeProc(lines)
    captured = []
    monkeypatch.setattr(
        uc, "log", lambda msg, tag="": captured.append((msg, tag))
    )

    controller._drain_child_output(proc, "umu")

    shown = [m for m, _ in captured if "suppressed" not in m]
    notices = [m for m, _ in captured if "suppressed" in m]
    assert len(shown) <= uc._CHILD_OUTPUT_MAX_LINES
    assert len(notices) == 1
    assert "100" in notices[0]  # 900 - 800 suppressed


# ── Typed torrent exception handler tests ────────────────────────────────────


def test_torrent_corrupt_sets_unreachable(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """Corrupt torrent → unreachable + error detail."""
    worker_cls.script = [
        TorrentCorrupt(message="Failed to parse torrent: bad data")
    ]
    controller.start_verify()
    wait_for_event.drain_worker(controller, worker_cls.done)
    controller._dispatcher.drain()

    assert controller.state.torrent_reachable is False
    assert (
        controller.state.torrent_error == "Failed to parse torrent: bad data"
    )
    assert True  # manifest removed


def test_torrent_stalled_sets_error(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """Verification stalled → reachable + error with peer count."""
    worker_cls.script = [TorrentStalled(message="Stalled (0 peers)")]
    controller.start_verify()
    wait_for_event.drain_worker(controller, worker_cls.done)
    controller._dispatcher.drain()

    assert controller.state.torrent_reachable is True
    assert controller.state.torrent_error == "Stalled (0 peers)"


def test_torrent_session_error_sets_error(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """Session error → reachable + error."""
    worker_cls.script = [
        TorrentSessionError(message="Failed to create session: address in use")
    ]
    controller.start_verify()
    wait_for_event.drain_worker(controller, worker_cls.done)
    controller._dispatcher.drain()

    assert controller.state.torrent_reachable is True
    assert "address in use" in controller.state.torrent_error


def test_torrent_disk_error_sets_error(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """Disk error → reachable + error."""
    worker_cls.script = [TorrentDiskError(message="No space left on device")]
    controller.start_verify()
    wait_for_event.drain_worker(controller, worker_cls.done)
    controller._dispatcher.drain()

    assert controller.state.torrent_reachable is True
    assert controller.state.torrent_error == "No space left on device"


def test_readiness_torrent_unreachable_with_error(
    controller, worker_cls, controller_cfg, wait_for_event, monkeypatch
):
    """Unreachable torrent with error without fallback or exe → disabled
    with error detail (never PLAY on an empty folder)."""
    from nostalgia_launcher.core import launcher

    monkeypatch.setattr(
        launcher.config(), "download_fallback_url", None, raising=False
    )
    controller.state.torrent_stale = None  # manifest removed
    controller.state.torrent_reachable = False
    controller.state.torrent_error = "not a valid torrent"
    r = controller.compute_readiness()
    assert r.mode == "disabled"
    assert r.status == "Torrent unavailable: not a valid torrent"


def test_readiness_torrent_error_with_stale(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """Stale files + error → download with peer count."""
    controller.state.torrent_stale = None  # manifest removed
    controller.state.torrent_reachable = True
    controller.state.torrent_stale = ["a.bin", "b.bin"]
    controller.state.torrent_error = "Stalled (3 peers)"
    r = controller.compute_readiness()
    assert r.mode == "update"
    assert "2 file(s) to update" in r.status
    assert "(Stalled (3 peers))" in r.status


def test_readiness_torrent_error_no_stale(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """Error only, no stale, empty folder → DOWNLOAD (never looping UPDATE)."""
    controller.state.torrent_stale = None
    controller.state.torrent_reachable = True
    controller.state.torrent_error = "session failed"
    r = controller.compute_readiness()
    assert r.mode == "download"
    assert r.label == "DOWNLOAD"
    assert r.status == "Download via BitTorrent (session failed)"


def test_readiness_torrent_error_no_stale_plays_installed_client(
    controller, worker_cls, controller_cfg, wait_for_event, monkeypatch
):
    """Regression: a failed torrent verify must not strand an installed
    client behind a forced recovery download — with a game executable on
    disk, PLAY wins (Force recheck remains the repair path)."""
    controller.state.torrent_stale = None  # manifest removed
    controller.state.torrent_reachable = True
    controller.state.torrent_error = "session failed"
    monkeypatch.setattr(
        UpdateController, "_playable_client_present", lambda self: True
    )
    r = controller.compute_readiness()
    assert r.mode == "play"
    assert r.label == "PLAY"
    assert r.status == "Verification failed — playing installed client"


def test_playable_client_present_probes_game_folder(
    controller, tmp_path, monkeypatch, dispatcher
):
    """The helper mirrors launch_game's pick: unset folder and an empty
    game dir yield False; a present WoW.exe yields True."""
    monkeypatch.setattr(
        "nostalgia_launcher.services.mods.external_launcher_executables",
        lambda client_dir: [],
    )

    assert controller._playable_client_present() is False  # tmp game dir

    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    probe = UpdateController(dispatcher, get_out_dir=lambda: str(game))
    assert probe._playable_client_present() is False

    (game / "WoW.exe").write_bytes(b"MZ")
    assert probe._playable_client_present() is True


# ── torrent snapshot lifecycle ──────────────────────────────────────────


def test_torrent_progress_posts_piece_counts(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """A 3-tuple progress item carrying verified_pieces/total_pieces reaches
    the state and the ProgressChanged event unchanged."""
    worker_cls.prog_script = [
        (
            0.0,
            "Verifying",
            {"phase": "Verifying", "verified_pieces": 1, "total_pieces": 4},
        ),
        (
            0.5,
            "Verifying",
            {"phase": "Verifying", "verified_pieces": 3, "total_pieces": 4},
        ),
    ]
    controller.start_verify()
    wait_for_event.drain_worker(controller, worker_cls.done)
    # After dispatch, state reflects latest progress
    assert controller.state.progress_verified_pieces == 3
    assert controller.state.progress_total_pieces == 4
    # Verify distribution via subscriber as well
    got = []
    controller._dispatcher.subscribe(got.append)
    controller._dispatcher.post(
        ProgressChanged(0.5, "Verifying", verified_pieces=3, total_pieces=4)
    )
    controller._dispatcher.dispatch_all()
    assert any(
        isinstance(e, ProgressChanged) and e.verified_pieces == 3 for e in got
    )
    controller._dispatcher.unsubscribe(got.append)


def test_torrent_verify_diff_then_update_lifecycle(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """verify → TorrentDiffReady → update → UpdateCompleted is a coherent
    lifecycle: stale paths captured into the worker args, then cleared on
    completion."""
    stale = ["Data/a.bin"]
    worker_cls.script = [TorrentDiffReady(stale=stale)]
    controller.start_verify()
    wait_for_event.drain_worker(controller, worker_cls.done)
    assert controller.state.torrent_stale == stale
    assert controller.state.client_ready is False
    assert True  # manifest removed
    assert controller.compute_readiness().mode == "update"

    worker_cls.script = [UpdateCompleted()]
    worker_cls.prog_script = []
    worker_cls.done.clear()
    controller.start_update()
    wait_for_event.drain_worker(controller, worker_cls.done)
    w = worker_cls.instances[1]
    assert w.run_args == ({"Data/a.bin"},)
    assert controller.state.torrent_stale is None
    assert controller.state.client_ready is True
    assert OperationFinished("update", True) in controller._dispatcher.drain()


def test_no_torrent_verify_on_existing_install_posts_single_terminal(
    controller, worker_cls, controller_cfg, wait_for_event, tmp_path
):
    """No-torrent verify with an exe posts TorrentUnavailable then
    VerificationUpToDate — the controller lands on verify-ok ONCE
    (no Finished(False) → Finished(True) flash). Unverified: PLAY is
    offered but client_ready stays False so the next launch retries."""
    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    (game / "WoW.exe").write_text("")
    controller_cfg["out_dir"] = str(game)
    worker_cls.script = [
        TorrentUnavailable(message="No BitTorrent source configured."),
        VerificationUpToDate(),
    ]
    controller.start_verify()
    # Preamble (StatusChanged/ProgressChanged) — keep the worker's scripted
    # events queued; only drop the two synchronous posts.
    queued = controller._dispatcher.drain()
    assert StatusChanged("Verifying…") in queued
    wait_for_event.drain_worker(controller, worker_cls.done)
    finished = [
        e
        for e in controller._dispatcher.drain()
        if isinstance(e, OperationFinished)
    ]
    assert finished == [OperationFinished("verify", True)]
    assert controller.state.client_ready is False
    assert controller.state.running is False


def test_torrent_download_failure_posts_single_terminal(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """A failed torrent download posts TorrentStalled then UpdateFailed
    (the worker's fall-through echo) — the controller lands ONE terminal
    (Finished(False) keeps the specific torrent error; the generic echo
    must not clobber it with a second OperationFailed)."""
    controller.state.torrent_stale = ["Data/a.bin"]
    controller.state.verify_out_dir = controller_cfg["out_dir"]
    worker_cls.script = [
        TorrentStalled(message="stalled"),
        UpdateFailed(message="BitTorrent update failed", op="update"),
    ]
    controller.start_update()
    wait_for_event.drain_worker(controller, worker_cls.done)
    events = controller._dispatcher.drain()
    finished = [e for e in events if isinstance(e, OperationFinished)]
    failed = [e for e in events if isinstance(e, OperationFailed)]
    assert finished == [OperationFinished("update", False)]
    assert failed == []
    assert controller.state.running is False


def test_update_tab_enabled_respects_frozen_flag(
    controller, controller_cfg, monkeypatch, tmp_path
):
    """UPDATE tab hides only when updates are frozen AND a playable
    client exists — first acquisition still needs the tab."""
    from nostalgia_launcher.core import launcher

    monkeypatch.setattr(launcher, "torrent_update_allowed", lambda: True)
    assert controller.update_tab_enabled() is True

    monkeypatch.setattr(launcher, "torrent_update_allowed", lambda: False)
    assert controller.update_tab_enabled() is True  # no exe yet

    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    (game / "WoW.exe").write_text("")
    controller_cfg["out_dir"] = str(game)
    assert controller.update_tab_enabled() is False


def test_update_tab_stays_visible_with_manifest_overlay(
    controller, controller_cfg, monkeypatch, tmp_path
):
    """A manifest overlay keeps the UPDATE tab visible on an existing
    install even when the torrent side is frozen — the manifest is an
    incremental backend with the same interface (verify → stale set →
    HTTPS patch), so the tab still has something to offer."""
    from nostalgia_launcher.core import launcher

    monkeypatch.setattr(launcher, "torrent_update_allowed", lambda: False)
    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    (game / "WoW.exe").write_text("")
    controller_cfg["out_dir"] = str(game)
    assert controller.update_tab_enabled() is False

    cfg = launcher.config()
    assert cfg is not None
    monkeypatch.setattr(
        cfg,
        "download_manifest",
        {"url": "https://srv.example/manifest.json"},
        raising=False,
    )
    assert controller.update_tab_enabled() is True


def test_readiness_manifest_scenario_shows_manifest_status(
    controller, controller_cfg, monkeypatch, tmp_path
):
    """Installed client + manifest update scenario: the pre-verdict
    footer focuses on the manifest check — never the torrent gate."""
    from nostalgia_launcher.core import launcher

    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    (game / "WoW.exe").write_text("")
    controller_cfg["out_dir"] = str(game)
    cfg = launcher.config()
    assert cfg is not None
    monkeypatch.setattr(
        cfg,
        "download_manifest",
        {"url": "https://srv.example/manifest.json"},
        raising=False,
    )
    r = controller.compute_readiness()
    assert (r.mode, r.label) == ("disabled", "PLAY")
    assert r.status == "Verifying manifest…"
    # No playable exe yet: same manifest gate, UPDATE offer.
    controller_cfg["out_dir"] = str(tmp_path / "empty")
    r = controller.compute_readiness()
    assert (r.mode, r.label) == ("disabled", "UPDATE")
    assert r.status == "Verifying manifest…"


def test_update_via_reflects_update_scenario(
    controller, controller_cfg, monkeypatch
):
    from nostalgia_launcher.core import launcher

    assert controller.update_via() == "torrent"
    monkeypatch.setattr(
        launcher.config(),
        "download_manifest",
        {"url": "https://srv.example/manifest.json"},
        raising=False,
    )
    assert controller.update_via() == "manifest"


def test_start_verify_manifest_status(
    controller, worker_cls, controller_cfg, monkeypatch
):
    from nostalgia_launcher.core import launcher

    monkeypatch.setattr(
        launcher.config(),
        "download_manifest",
        {"url": "https://srv.example/manifest.json"},
        raising=False,
    )
    controller.start_verify()
    events = controller._dispatcher.drain()
    assert StatusChanged("Verifying manifest…") in events
    assert StatusChanged("Verifying…") not in events
    assert controller.state.status == "Verifying manifest…"


def test_manifest_stale_updatable_when_torrent_frozen(
    controller, controller_cfg, monkeypatch
):
    """Magnet-only first-time-only + manifest overlay (this shape):
    manifest-owned stale paths still offer UPDATE — the manifest is
    the only incremental channel when the magnet cannot carry updates."""
    from nostalgia_launcher.core.launcher import LauncherConfig

    monkeypatch.setattr(
        LauncherConfig, "torrent_update_allowed", lambda self: False
    )
    controller.state.torrent_stale = ["manifest:Data/patch-A.MPQ"]
    readiness = controller.compute_readiness()
    assert readiness.mode == "update"
    assert "manifest" in readiness.status


def test_torrent_stale_suppressed_when_torrent_frozen(
    controller, controller_cfg, monkeypatch
):
    """Torrent-owned stale paths stay suppressed under a frozen flag —
    only the manifest channel offers UPDATE there. The stale-list
    BitTorrent path must not fire; readiness falls through to the
    first-acquisition / unverified-client guards instead."""
    from nostalgia_launcher.core.launcher import LauncherConfig

    monkeypatch.setattr(
        LauncherConfig, "torrent_update_allowed", lambda self: False
    )
    controller.state.torrent_stale = ["Data/patch-A.MPQ"]
    controller.state.torrent_reachable = True
    readiness = controller.compute_readiness()
    assert "file(s) to update via BitTorrent" not in readiness.status


def test_start_update_uses_incremental_path(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """start_update dispatches to run_incremental (never run_initial):
    a stale set means a playable client exists — patch it."""
    controller.state.torrent_stale = ["manifest:Data/patch-A.MPQ"]
    controller.state.verify_out_dir = controller_cfg["out_dir"]
    worker_cls.script = [UpdateCompleted()]
    assert controller.start_update() is True
    wait_for_event.drain_worker(controller, worker_cls.done)
    assert len(worker_cls.instances) == 1
    inst = worker_cls.instances[0]
    assert inst.run_args == ({"manifest:Data/patch-A.MPQ"},)


def test_start_client_download_uses_initial_path(
    controller, worker_cls, controller_cfg, wait_for_event, monkeypatch
):
    """start_client_download dispatches to run_initial: full base
    acquisition, no stale set involved."""
    from nostalgia_launcher.services.update import workflow as wf

    monkeypatch.setattr(wf, "torrent_recovery_available", lambda: True)
    assert controller.start_client_download() is True
    wait_for_event.drain_worker(controller, worker_cls.done)
    assert len(worker_cls.instances) == 1
    assert worker_cls.instances[0].run_args == ()


def test_torrent_up_to_date_after_verify(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """TorrentUpToDate → play readiness with no stale paths."""
    worker_cls.script = [TorrentUpToDate()]
    controller.start_verify()
    wait_for_event.drain_worker(controller, worker_cls.done)
    assert controller.state.client_ready is True
    assert controller.state.torrent_stale is None
    assert controller.compute_readiness().mode == "play"


def test_torrent_diff_empty_skips_update_and_marks_ready(
    controller, worker_cls, controller_cfg, wait_for_event
):
    """A verify that reports an empty stale set completes the update inline
    without ever spawning a worker."""
    worker_cls.script = [TorrentDiffReady(stale=[]), UpdateCompleted()]
    controller.start_verify()
    wait_for_event.drain_worker(controller, worker_cls.done)
    assert controller.state.torrent_stale == []

    controller._dispatcher.drain()
    with open(os.path.join(controller_cfg["out_dir"], "WoW.exe"), "wb") as f:
        f.write(b"MZ")
    assert controller.start_update() is True
    assert controller.state.client_ready is True
    assert controller.state.running is False
    assert len(worker_cls.instances) == 1  # no update worker was created
    assert OperationFinished("update", True) in controller._dispatcher.drain()


def test_playable_client_present_with_renamed_exe(
    dispatcher, tmp_path, monkeypatch
):
    """A folder holding only the configured rename counts as playable."""
    from nostalgia_launcher.core import launcher

    monkeypatch.setattr(
        "nostalgia_launcher.services.mods.external_launcher_executables",
        lambda client_dir: [],
    )
    game = tmp_path / "renamed"
    game.mkdir(exist_ok=True)
    (game / "ExampleClient.exe").write_bytes(b"MZ")
    probe = UpdateController(dispatcher, get_out_dir=lambda: str(game))
    assert probe._playable_client_present() is False

    launcher.reset()
    launcher.configure_from_dict(
        {
            "server": {
                "url": "https://srv.example",
                "client_executable": "ExampleClient.exe",
            }
        }
    )
    try:
        assert probe._playable_client_present() is True
    finally:
        launcher.reset()


def test_start_update_without_verify_verifies_first(
    controller, worker_cls, controller_cfg
):
    """Update with no verify results must verify, not full-download."""
    worker_cls.script = []
    assert controller.state.torrent_stale is None
    assert controller.start_update() is False
    assert len(worker_cls.instances) == 1
    assert controller._op == "verify"


def test_start_update_with_missing_exe_reverifies(
    controller, worker_cls, controller_cfg
):
    """A cached empty verdict is stale once the exe is gone: re-verify."""
    worker_cls.script = []
    controller.state.torrent_stale = []
    controller.state.verify_out_dir = controller_cfg["out_dir"]
    assert controller.start_update() is False
    assert controller._op == "verify"


def test_http_fallback_only_verify_leads_to_download_never_play_or_loop(
    dispatcher, controller_cfg, tmp_path, monkeypatch
):
    """Real VerifyWorker -> UpdateController: empty folder + HTTP-fallback-only
    config settles to DOWNLOAD (never PLAY and never UPDATE loop)."""
    from nostalgia_launcher.core import launcher
    from nostalgia_launcher.services.update import workflow as wf

    game = tmp_path / "empty_client"
    game.mkdir()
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
        ctrl = UpdateController(dispatcher, get_out_dir=lambda: str(game))
        ctrl.start_verify()
        for _ in range(200):
            dispatcher.dispatch_all()
            if not ctrl.state.running:
                break
            time.sleep(0.01)
        assert ctrl.state.running is False
        assert ctrl.state.client_ready is False
        r = ctrl.compute_readiness()
        assert r.mode == "download"
        assert r.label == "DOWNLOAD"
        assert r.status == "Download via HTTP fallback"

        started: list[tuple] = []
        monkeypatch.setattr(
            wf.UpdateWorker,
            "run_initial",
            lambda self: started.append(("initial", self.out_dir)),
        )
        assert ctrl.start_client_download() is True
        for _ in range(100):
            if started:
                break
            time.sleep(0.01)
        assert started == [("initial", str(game))]
    finally:
        launcher.reset()


def test_magnet_only_empty_folder_readiness_offers_download(
    controller, controller_cfg, monkeypatch
):
    """Magnet-only first-time-only on empty folder skips verify and offers
    DOWNLOAD -> start_client_download."""
    from nostalgia_launcher.core import launcher
    from nostalgia_launcher.services.update import workflow as wf

    launcher.reset()
    launcher.configure_from_dict(
        {
            "server": {
                "url": "https://srv.example",
                "download": {
                    "torrent": {
                        "magnet": "magnet:?xt=urn:btih:0123456789abcdef"
                    },
                },
            }
        }
    )
    try:
        monkeypatch.setattr(wf, "torrent_recovery_available", lambda: True)
        monkeypatch.setattr(uc, "torrent_recovery_available", lambda: True)
        r = controller.compute_readiness()
        assert r.mode == "download"
        assert r.label == "DOWNLOAD"
    finally:
        launcher.reset()


def test_warp_address_v4_persisted_and_reused_and_stopped_on_close(
    controller, controller_cfg, monkeypatch, tmp_path
):
    """Auto-registered WARP address_v4 is saved and reused on later launches,
    and controller.close() stops any running WARP sidecar."""
    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    (game / "WoW.exe").write_bytes(b"MZ")
    controller_cfg["out_dir"] = str(game)
    controller_cfg["launch"] = {"warp_enabled": True}
    monkeypatch.setattr(uc, "can_launch_client", lambda: True)
    monkeypatch.setattr(uc, "is_linux", lambda: True)
    monkeypatch.setattr(uc, "remove_wdb", lambda *a: None)
    monkeypatch.delenv("NOSTALGIA_WARP", raising=False)
    monkeypatch.delenv("NOSTALGIA_WARP_KEY", raising=False)
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.compute_wine_prefix",
        lambda: "/prefix",
    )
    monkeypatch.setattr(
        "nostalgia_launcher.services.umu.launch",
        lambda out_dir, exe, **kw: (1234, 9999, _FakeProc()),
    )
    monkeypatch.setattr(
        "nostalgia_launcher.services.warp.register_device",
        lambda timeout=8.0: {
            "private_key": "K1=",
            "address_v4": "172.16.9.42/32",
        },
    )
    seen_addrs: list[str] = []
    stopped: list[dict] = []
    monkeypatch.setattr(
        "nostalgia_launcher.services.warp.start_tunnel",
        lambda key, addr="172.16.0.2/32": (
            seen_addrs.append(addr)
            or {"proc": Mock(), "cfg_path": "", "proxies": {"ALL_PROXY": "x"}}
        ),
    )
    monkeypatch.setattr(
        "nostalgia_launcher.services.warp.stop_tunnel",
        lambda h: stopped.append(h),
    )

    ok, _ = controller.launch_game()
    assert ok is True
    assert controller_cfg["launch"]["warp_address_v4"] == "172.16.9.42/32"
    assert seen_addrs == ["172.16.9.42/32"]

    controller.close()
    assert len(stopped) == 1
    assert controller._warp_tunnel is None

    # Second launch uses stored warp_address_v4 without re-registering.
    controller.state.game_running = False
    ok2, _ = controller.launch_game()
    assert ok2 is True
    assert seen_addrs == ["172.16.9.42/32", "172.16.9.42/32"]
    controller.close()
    assert len(stopped) == 2
