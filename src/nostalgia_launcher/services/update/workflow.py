"""Update workflow: staged client update (initial → incremental).

Orchestrator facade: ``VerifyWorker``/``UpdateWorker`` keep their public
API (constructor, ``run()``, ``cancel()``) and delegate each phase to
the stage modules:

- :mod:`stages_manifest` — manifest-overlay path split/tag helpers;
- :mod:`stages_torrent` — incremental torrent policy;
- :mod:`ownership` — server-base vs community-overlay file ownership
  (server wins collisions, user paths never touched by server syncs).
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ...state.events import EventDispatcher

from ...core.config_store import load_cache, save_cache
from ...core.filesystem import get_client_version, remove_wdb
from ...state.events import (
    ClientVersionReady,
    Event,
    TorrentCorrupt,
    TorrentDiffReady,
    TorrentDiskError,
    TorrentReachable,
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
from ..tweaks import write_config_wtf, write_realmlist_wtf
from ..update_backend.torrent_update import available as _torrent_lib_available
from ..update_backend.worker_base import WorkerBase
from . import stages_manifest as _manifest_stage
from . import stages_torrent as _torrent_stage
from .http import download_delta_chunks, download_file
from .ownership import (
    check_server_write as _check_server_write,
)
from .ownership import (
    collisions as _collisions,
)
from .ownership import (
    snapshot_manifest_paths as _snapshot_manifest_paths,
)
from .ownership import (
    snapshot_user_records as _snapshot_user_records,
)
from .ownership import (
    user_paths_from_records as _user_paths_from_records,
)
from .scenarios import (
    DirectDownloadScenario,
    DownloadSource,  # noqa: F401 (re-export for tests)
    InitialDownloadScenario,
    ManifestUpdateScenario,
    NoUpdateScenario,
    ServerDownloadScenarios,
    TorrentFileUpdateScenario,
    TorrentInitialScenario,
    TorrentKind,
    UpdateProcessScenario,
)


def _download_source() -> ServerDownloadScenarios | None:
    from ...core import launcher as _launcher

    return _launcher.scenarios()


TORRENT_VALIDATION_CACHE_KEY = "__torrent_validation__"


def _torrent_available() -> bool:
    """Whether the BitTorrent backend can run (libtorrent installed)."""
    try:
        return _torrent_lib_available()
    except Exception:
        return False


def torrent_recovery_available() -> bool:  # noqa: F401 (re-export)
    """Whether a manifest-less full re-download via BitTorrent is possible."""
    from ...core import launcher

    cfg = launcher.config()
    return bool(cfg and cfg.has_torrent() and _torrent_available())


def _safe_identity(snapshot) -> dict | None:
    try:
        return {
            "content_hash": snapshot.content_hash,
            "info_hash": snapshot.info_hash or "",
        }
    except Exception:
        return None


def _folder_fingerprint(out_dir: str) -> dict:
    """Cheap on-disk fingerprint of the game folder for cache invalidation.

    Keys: exe mtime/size plus a capped top-level file count. Returns ``{}``
    when the folder is unreadable or the game exe is absent so a missing key
    never crashes the reuse comparison (old caches simply re-scan).
    """
    try:
        from ...core import launcher as _launcher
        from ...core.filesystem import (
            game_executable_exists as _gee,
        )
        from ...core.filesystem import (
            pick_game_executable as _pge,
        )

        exe_name = _launcher.client_executable() or "WoW.exe"
        if not _gee(out_dir, exe_name):
            return {}
        exe_path, _ = _pge(out_dir, None, exe_name=exe_name)
        st = os.stat(exe_path)
        file_count = 0
        total_size = 0
        try:
            for _root, _dirs, files in os.walk(out_dir):
                file_count += len(files)
                for _fn in files:
                    try:
                        total_size += os.stat(os.path.join(_root, _fn)).st_size
                    except OSError:
                        pass
        except OSError:
            pass
        return {
            "exe_mtime": st.st_mtime,
            "exe_size": st.st_size,
            "file_count": file_count,
            "total_size": total_size,
        }
    except Exception:
        return {}


class VerifyWorker(WorkerBase):
    """Verify local files against the BitTorrent snapshot only."""

    def __init__(
        self,
        out_dir: str,
        dispatcher: EventDispatcher,
        overwrite_config: bool = False,
        scenarios: ServerDownloadScenarios | None = None,
        source: object = None,
    ) -> None:
        super().__init__(out_dir, dispatcher)
        self._cache: dict[str, object] = load_cache()
        self.overwrite_config: bool = overwrite_config
        self._scenarios = scenarios or (
            source if isinstance(source, ServerDownloadScenarios) else None
        )
        # Stamped by the controller per start_verify; stale generations
        # are dropped by _on_event so overlapping verifies can't flip
        # the footer back.
        self.verify_gen: int = 0

    @property
    def _active_scenarios(self) -> ServerDownloadScenarios:
        if self._scenarios is None:
            self._scenarios = _download_source()
        if self._scenarios is None:
            raise RuntimeError("No download source configured.")
        return self._scenarios

    def _verify_torrent_locator(
        self, locator: str | None, fallback_reason: str
    ) -> None:
        if not locator:
            self._handle_no_torrent(fallback_reason)
            return
        if not _torrent_available():
            self._handle_no_torrent("libtorrent not available.")
            return
        if not self._torrent_verify(locator):
            self._handle_no_torrent("Torrent verification unavailable.")

    def run(self) -> None:
        try:
            scenarios = self._active_scenarios
            # Manifest scenario owns its verdict — name the check for
            # what it is instead of the generic torrent wording.
            manifest = isinstance(scenarios.update, ManifestUpdateScenario)
            self.progress(
                0.0,
                "Verifying manifest files…" if manifest else "Verifying…",
                phase="Verifying manifest…" if manifest else "Verifying",
            )
            self.log("Verifying files...", "acct")
            cfg_wtf = os.path.join(self.out_dir, "WTF", "Config.wtf")
            if self.overwrite_config or not os.path.exists(cfg_wtf):
                write_config_wtf(self.out_dir)
                write_realmlist_wtf(self.out_dir)
            if self._cancel:
                self._cancel_torrent_verify()
                return
            if self._manifest_verify():
                return
            initial_loc = (
                scenarios.initial.locator
                if isinstance(scenarios.initial, TorrentInitialScenario)
                else None
            )
            match scenarios.update:
                case ManifestUpdateScenario():
                    self._verify_torrent_locator(
                        initial_loc, "No BitTorrent source configured."
                    )
                case TorrentFileUpdateScenario(torrent_url=loc):
                    self._verify_torrent_locator(
                        loc, "No BitTorrent source configured."
                    )
                case NoUpdateScenario(reason=reason):
                    self._verify_torrent_locator(initial_loc, reason)
        except Exception as e:
            if self._cancel:
                self._cancel_torrent_verify()
                return
            self.log(f"Verification failed: {e}", "err")
            self._dispatcher.post(UpdateFailed(message=str(e), op="verify"))

    def _handle_no_torrent(self, message: str) -> None:
        """No torrent incremental path — signal fallback-only.

        For an existing install (game exe present) treat as up-to-date
        w.r.t. incremental updates (HTTP diff is forbidden). For a fresh
        folder (no game exe) signal TorrentUnavailable so the controller
        can offer the single-zip HTTP fallback via UpdateWorker.
        """
        if self._cancel:
            self._cancel_torrent_verify()
            return
        from ...core import launcher as _launcher0
        from ...core.filesystem import game_executable_exists as _gee0

        has_exe = _gee0(
            self.out_dir, _launcher0.client_executable() or "WoW.exe"
        )
        self.log(f"{message} — torrent unavailable.", "err")
        self._dispatcher.post(TorrentUnavailable(message=message))
        if has_exe:
            self.log(
                "No incremental BitTorrent source — "
                "client updates via torrent unavailable.",
                "dim",
            )
            self.progress(0.0, "", phase="Verified")
            try:
                save_cache(self._cache)
            except Exception:
                pass
            self._dispatcher.post(VerificationUpToDate())
        else:
            # First-install folder: fallback zip will handle it.
            fallback = self._scenarios.fallback_url if self._scenarios else ""
            if fallback:
                self.log(
                    "First install — HTTP fallback zip available via UPDATE.",
                    "dim",
                )
            else:
                self.log(
                    "No download source for first install.",
                    "err",
                )
            self.progress(0.0, "", phase="Verified")

    def _torrent_verify(self, locator: str | object) -> bool:
        loc = (
            locator
            if isinstance(locator, str)
            else getattr(locator, "torrent_locator", "")
        )
        if not loc:
            return False
        if not _torrent_available():
            return False
        from ..update_backend.torrent_update import (
            TorrentCorruptError,
            TorrentFetchError,
            TorrentStalledError,
            TorrentVerifier,
            _fetch_torrent,
            remove_resume_data,
        )
        from ..update_backend.torrent_update import (
            TorrentDiskError as TorrentDiskErrorExc,
        )
        from ..update_backend.torrent_update import (
            TorrentSessionError as TorrentSessionErrorExc,
        )

        cached = self._cache.get(TORRENT_VALIDATION_CACHE_KEY)
        cache_matches = isinstance(cached, dict) and cached.get(
            "out_dir"
        ) == os.path.abspath(self.out_dir)
        identity: dict | None = None
        if cache_matches:
            try:
                snapshot = _fetch_torrent(
                    loc,
                    self.log,
                    cancel=lambda: self._cancel,
                )
            except TorrentCorruptError as e:
                return self._post_torrent_error(
                    TorrentCorrupt(message=str(e)),
                    e,
                    f"Torrent file corrupt: {e}",
                    "No usable torrent snapshot — update unavailable.",
                )
            except TorrentFetchError as e:
                return self._post_torrent_error(
                    TorrentUnavailable(message=str(e)),
                    e,
                    f"BitTorrent snapshot unreachable: {e}",
                    "No reachable torrent — "
                    "update unavailable via BitTorrent.",
                )
            identity = _safe_identity(snapshot)
            if identity is None:
                return self._torrent_recheck_failed(
                    RuntimeError("snapshot metadata could not be parsed")
                )
            assert isinstance(cached, dict)
            # Empty content hashes collide across unrelated snapshots —
            # never reuse a verdict when either side has none.
            same_content = (
                bool(cached.get("content_hash"))
                and bool(identity["content_hash"])
                and cached.get("content_hash") == identity["content_hash"]
            )
            old_hash = cached.get("info_hash")
            new_hash = identity["info_hash"]
            same_identity = (
                bool(old_hash) and bool(new_hash) and (old_hash == new_hash)
            )
            if same_content or same_identity:
                if not same_content:
                    self.log(
                        "[torrent] Snapshot metadata bytes "
                        "changed but its identity is unchanged.",
                        "dim",
                    )
                self.log(
                    "[torrent] Snapshot unchanged since last "
                    "verify — skipping re-scan and reusing "
                    "cached verdict.",
                    "dim",
                )
                # Fingerprint guard: a good cached verdict is stale if
                # local files changed underneath it (e.g. AV quarantine)
                # after a good verify — fall through to a full re-scan.
                current_fp = _folder_fingerprint(self.out_dir)
                cached_fp = cached.get("fingerprint")
                if isinstance(cached_fp, dict) and cached_fp == current_fp:
                    assert isinstance(cached, dict)
                    _stale_raw = cached.get("stale", [])
                    if isinstance(_stale_raw, list):
                        stale = sorted(
                            s for s in _stale_raw if isinstance(s, str)
                        )
                    else:
                        stale = []
                    self._cache[TORRENT_VALIDATION_CACHE_KEY] = {
                        **identity,
                        "url": loc,
                        "out_dir": os.path.abspath(self.out_dir),
                        "fingerprint": current_fp,
                        "stale": stale,
                    }
                    self._persist_torrent_validation()
                    self.log(
                        "[torrent] Validation verdict reused from cache.",
                        "dim",
                    )
                    self._post_torrent_verdict(stale)
                    return True
                if cached_fp is not None:
                    self.log(
                        "[torrent] local files changed — full re-scan",
                        "dim",
                    )
                # fall through to the full re-scan below
            if old_hash and new_hash and old_hash != new_hash:
                try:
                    remove_resume_data(old_hash)
                except Exception as e:
                    self.log(
                        f"[torrent] Could not discard old resume data: {e}",
                        "dim",
                    )
                self.log(
                    "[torrent] Snapshot changed at URL — "
                    "discarding old validation state and "
                    "resume data "
                    f"({old_hash[:12]}… → {new_hash[:12]}…).",
                    "dim",
                )
            elif old_hash and not new_hash:
                self.log(
                    "[torrent] Snapshot identity unavailable — "
                    "validation state cleared.",
                    "dim",
                )
            else:
                self.log(
                    "[torrent] Cached verdict has no usable "
                    "identity — full re-scan required.",
                    "dim",
                )
        else:
            snapshot = None
            self.log(
                "[torrent] No cached verdict — full re-scan required.",
                "dim",
            )
        try:
            verifier = TorrentVerifier(
                self.out_dir, dispatcher=self._dispatcher
            )
            self.log(
                "Verifying client against the BitTorrent snapshot…",
                "acct",
            )
            if snapshot is None:
                stale = verifier.verify(loc)
            else:
                stale = verifier.verify(loc, snapshot)
        except TorrentCorruptError as e:
            return self._post_torrent_error(
                TorrentCorrupt(message=str(e)),
                e,
                f"Torrent file corrupt: {e}",
                "No usable torrent snapshot — update unavailable.",
            )
        except TorrentFetchError as e:
            return self._post_torrent_error(
                TorrentUnavailable(message=str(e)),
                e,
                f"BitTorrent snapshot unreachable: {e}",
                "No reachable torrent — update unavailable via BitTorrent.",
            )
        except TorrentStalledError as e:
            return self._torrent_verify_failed(
                e,
                TorrentStalled(message=str(e)),
                f"BitTorrent verification stalled: {e}",
                "Torrent verification stalled — update unavailable.",
            )
        except TorrentSessionErrorExc as e:
            return self._torrent_verify_failed(
                e,
                TorrentSessionError(message=str(e)),
                f"BitTorrent session error: {e}",
                "Torrent session error — update unavailable.",
            )
        except TorrentDiskErrorExc as e:
            return self._torrent_verify_failed(
                e,
                TorrentDiskError(message=str(e)),
                f"Disk I/O error: {e}",
                "Disk error — update unavailable.",
            )
        except Exception as e:
            return self._torrent_verify_failed(
                e,
                TorrentVerifyFailed(message=str(e)),
                f"BitTorrent verification failed: {e}",
                "Torrent snapshot fetched but verification "
                "failed — update unavailable via BitTorrent.",
            )
        if identity is None:
            snapshot = getattr(verifier, "snapshot", None)
            if snapshot is not None:
                identity = _safe_identity(snapshot) or {}
                if not identity.get("info_hash"):
                    self.log(
                        "[torrent] Snapshot identity unavailable — "
                        "verdict cached without it.",
                        "dim",
                    )
        identity = identity or {}
        self._cache[TORRENT_VALIDATION_CACHE_KEY] = {
            **identity,
            "url": loc,
            "out_dir": os.path.abspath(self.out_dir),
            "fingerprint": _folder_fingerprint(self.out_dir),
            "stale": sorted(stale),
        }
        self._persist_torrent_validation()
        self.log("[torrent] Validation verdict cached.", "dim")
        self._post_torrent_verdict(stale)
        return True

    def _torrent_recheck_failed(self, err) -> bool:
        if self._cancel:
            return self._cancel_torrent_verify()
        msg = str(err)
        self.log(f"BitTorrent verification failed: {err}", "err")
        self.log(
            "Torrent snapshot fetched but verification failed — "
            "update unavailable via BitTorrent.",
            "err",
        )
        self._dispatcher.post(TorrentVerifyFailed(message=msg))
        return True

    def _persist_torrent_validation(self):
        try:
            save_cache(self._cache)
        except Exception as e:
            self.log(
                f"[torrent] Could not persist validation cache: {e}",
                "err",
            )

    def _post_torrent_error(
        self, event, err, err_log: str, notice: str
    ) -> bool:
        if self._cancel:
            return self._cancel_torrent_verify()
        self.log(err_log, "err")
        self.log(notice, "err")
        self._dispatcher.post(event)
        return True

    def _torrent_verify_failed(
        self, err, event, err_log: str, notice: str
    ) -> bool:
        if self._cancel:
            return self._cancel_torrent_verify()
        self.log(err_log, "err")
        self.log(notice, "err")
        self._dispatcher.post(event)
        return True

    def _post_torrent_verdict(self, stale: list[str]):
        self._dispatcher.post(TorrentReachable())
        gen = getattr(self, "verify_gen", 0)
        if not stale:
            self.log(
                "Everything is up to date (BitTorrent snapshot).",
                "ok",
            )
            self._dispatcher.post(TorrentUpToDate(verify_gen=gen))
        else:
            self.log(
                f"Update available — {len(stale)} stale file(s) "
                f"vs the BitTorrent snapshot.",
                "acct",
            )
            self._dispatcher.post(
                TorrentDiffReady(
                    stale=sorted(stale),
                    verify_gen=getattr(self, "verify_gen", 0),
                )
            )

    def _cancel_torrent_verify(self) -> bool:
        self.log("\nVerify cancelled.", "dim")
        self._dispatcher.post(
            UpdateFailed(message="", op="verify", cancelled=True)
        )
        return True

    def _report_overlay_collisions(self) -> None:
        """Warn when server-owned paths overlap user-installed files.

        Server wins (authoritative base) but the overwrite is never
        silent — each collision is logged before any download lands.
        Network-free: manifest paths come from the cached snapshot,
        user paths from the mod/asset state records.
        """
        try:
            server_owned = _snapshot_manifest_paths()
            user_owned = _user_paths_from_records(_snapshot_user_records())
            for path in _collisions(server_owned, user_owned):
                self.log(
                    "[ownership] Server-owned file overlaps a "
                    f"user install and will win: {path}",
                    "err",
                )
        except Exception:
            pass

    def _manifest_verify(self) -> bool:
        """Verify the manifest overlay; True when it owned the verdict.

        Returns False when no manifest is configured so the torrent path
        runs as before. A reachable manifest posts TorrentReachable +
        TorrentDiffReady(manifest:...) / TorrentUpToDate and owns the
        verdict — the torrent base is a third-party client the server
        does not version, so manifest staleness is authoritative.
        Staleness is size + sha256 per entry; the version cursor is
        informational only. Unreachable manifest → False (fall through
        to torrent logic).
        """
        from .. import manifest as _manifest

        if _manifest._manifest_block() is None:
            return False
        self._report_overlay_collisions()
        # Always refetch: a cached snapshot would pin stale hashes and
        # hide an updated upstream manifest (new DLL build) forever.
        snapshot = _manifest.fetch_snapshot(force=True)
        if snapshot is None or self._cancel:
            return False
        entries = snapshot.get("entries", [])
        if not isinstance(entries, list):
            return False
        self.log(
            f"[manifest] Snapshot v{snapshot.get('version', '?')} — "
            f"{len(entries)} file(s).",
            "dim",
        )
        self._dispatcher.post(TorrentReachable())
        stale = _manifest.stale_overlay_entries(
            self.out_dir, entries, self.log
        )
        update_avail, version = _manifest.manifest_update_available(snapshot)
        if update_avail and version:
            self.log(
                f"[manifest] Version cursor moved ({version}) — "
                "staleness decided by content hash.",
                "dim",
            )
        # Reconcile on every owned verdict, not just the up-to-date
        # one: a DLL can be present and hash-current while its dlls.txt
        # line is missing (deleted, never written), and staleness alone
        # would never repair it. Idempotent — only touches on-disk DLLs.
        reconciled = _manifest.reconcile_dlls(self.out_dir)
        if reconciled:
            self.log(
                f"[manifest] Registered {reconciled} bundled "
                "DLL(s) in dlls.txt.",
                "dim",
            )
        if not stale:
            self.log("Everything is up to date (manifest).", "ok")
            self._dispatcher.post(TorrentUpToDate())
        else:
            self.log(
                f"Update available — {len(stale)} stale file(s) "
                "vs the manifest.",
                "acct",
            )
            self._dispatcher.post(
                TorrentDiffReady(
                    stale=_manifest_stage.tag_manifest_paths(stale)
                )
            )
        return True


class UpdateWorker(WorkerBase):
    """Torrent-primary updater with manifest overlay + HTTP fallback.

    Manifest-owned files (``manifest:`` paths) download over HTTPS from
    the manifest's own URLs. Torrent still covers the base client;
    HTTP fallback (single zip/rar) stays first-install only.
    """

    def __init__(
        self,
        out_dir: str,
        dispatcher: EventDispatcher,
        scenarios: ServerDownloadScenarios | None = None,
        source: object = None,
    ) -> None:
        super().__init__(out_dir, dispatcher)
        self._cache: dict[str, object] = load_cache()
        self._scenarios = scenarios or (
            source if isinstance(source, ServerDownloadScenarios) else None
        )
        self._total: int = 0
        self._downloaded: int = 0
        self._counted: dict[str, int] = {}

    @property
    def _active_scenarios(self) -> ServerDownloadScenarios:
        if self._scenarios is None:
            self._scenarios = _download_source()
        if self._scenarios is None:
            raise RuntimeError("No download source configured.")
        return self._scenarios

    def download(
        self,
        url: str,
        dest: str,
        size: object,
        name: str = "",
        *,
        client: object = None,
    ) -> str | None:
        total_ref = {"total": self._total, "downloaded": self._downloaded}
        result = download_file(
            url,
            dest,
            size,
            name,
            dispatcher=self._dispatcher,
            cache=self._cache,
            is_cancelled=lambda: self._cancel,
            log=self.log,
            progress=self.progress,
            total_ref=total_ref,
            counted=self._counted,
            client=client,
        )
        self._total = total_ref["total"]
        self._downloaded = total_ref["downloaded"]
        return result

    def _cancelled_abort(self) -> bool:
        self.log("\nUpdate cancelled.", "dim")
        self.progress(0.0, "Cancelled")
        self._dispatcher.post(
            UpdateFailed(message="", op="update", cancelled=True)
        )
        return True

    def _recovery_failed(
        self, err: BaseException, event: Event, err_log: str
    ) -> None:
        if self._cancel:
            raise err
        self.log(err_log, "err")
        self._dispatcher.post(event)

    def _report_client_version(self):
        try:
            from ...core import launcher as _launcher

            declared = _launcher.client_version()
        except Exception:
            declared = ""
        client_ver = declared or get_client_version(self.out_dir)
        if client_ver:
            self.log(f"Client version: {client_ver}", "dim")
            self._dispatcher.post(ClientVersionReady(version=client_ver))
        else:
            self.log("Could not read client version from WoW.exe", "dim")

    def _recovery_download(
        self, wanted: set[str] | None = None, locator: str = ""
    ) -> bool:
        from ..update_backend.torrent_update import (
            TorrentCorruptError,
            TorrentDownloader,
            TorrentFetchError,
            TorrentStalledError,
        )
        from ..update_backend.torrent_update import (
            TorrentDiskError as TorrentDiskErrorExc,
        )
        from ..update_backend.torrent_update import (
            TorrentSessionError as TorrentSessionErrorExc,
        )

        loc = locator
        if not loc:
            if self._scenarios and isinstance(
                self._scenarios.initial, TorrentInitialScenario
            ):
                loc = self._scenarios.initial.locator
            elif self._scenarios and isinstance(
                self._scenarios.update, TorrentFileUpdateScenario
            ):
                loc = self._scenarios.update.torrent_url
        assert bool(loc), "No torrent locator available for recovery download"
        dl = TorrentDownloader(self.out_dir, dispatcher=self._dispatcher)
        scope = "full client" if wanted is None else f"{len(wanted)} file(s)"
        self.log(f"[torrent] Starting recovery download ({scope}).", "acct")
        try:
            dl.download(loc, wanted)
        except TorrentCorruptError as e:
            self._recovery_failed(
                e,
                TorrentCorrupt(message=str(e)),
                f"Torrent file corrupt: {e}",
            )
            return False
        except TorrentStalledError as e:
            self._recovery_failed(
                e,
                TorrentStalled(message=str(e)),
                f"BitTorrent download stalled: {e}",
            )
            return False
        except TorrentSessionErrorExc as e:
            self._recovery_failed(
                e,
                TorrentSessionError(message=str(e)),
                f"BitTorrent session error: {e}",
            )
            return False
        except TorrentDiskErrorExc as e:
            self._recovery_failed(
                e,
                TorrentDiskError(message=str(e)),
                f"Disk I/O error: {e}",
            )
            return False
        except TorrentFetchError as e:
            self._recovery_failed(
                e,
                TorrentUnavailable(message=str(e)),
                f"Torrent unreachable during download: {e}",
            )
            return False
        except Exception as e:
            self._recovery_failed(
                e,
                TorrentVerifyFailed(message=str(e)),
                f"BitTorrent download failed: {e}",
            )
            return False
        if self._cancel:
            self._cancelled_abort()
            return False
        if wanted is not None:
            missing = sorted(
                rel
                for rel in wanted
                if not os.path.isfile(
                    os.path.join(self.out_dir, rel.replace("/", os.sep))
                )
            )
            if missing:
                self.log(
                    "[torrent] Recovery incomplete — re-downloading "
                    "the full client ("
                    f"{len(missing)} file(s) missing).",
                    "err",
                )
                try:
                    dl.download(loc, None)
                except (RuntimeError, OSError) as e:
                    self._recovery_failed(
                        e,
                        TorrentVerifyFailed(message=str(e)),
                        f"BitTorrent recovery failed: {e}",
                    )
                    return False
                if self._cancel:
                    self._cancelled_abort()
                    return False
        from ...core import launcher as _launcher1
        from ...core.filesystem import game_executable_exists as _gee

        _exe1 = _launcher1.client_executable() or "WoW.exe"
        if not _gee(self.out_dir, _exe1):
            self.log(
                f"Recovered client has no {_exe1} — update failed.", "err"
            )
            self._dispatcher.post(
                UpdateFailed(message=f"no {_exe1}", op="update")
            )
            return False
        self.log("  BitTorrent recovery download complete.", "ok")
        remove_wdb(self.out_dir)
        # Realm injection moved to Play-time with consent; keep only
        # fresh-install seeding, never silently overwrite an existing realm.
        try:
            cfg_wtf = os.path.join(self.out_dir, "WTF", "Config.wtf")
            if not os.path.exists(cfg_wtf):
                write_config_wtf(self.out_dir)
                write_realmlist_wtf(self.out_dir)
        except Exception as e:
            self.log(f"Could not seed config: {e}", "err")
        self.progress(1.0, "")
        snapshot = getattr(dl, "snapshot", None)
        identity = (
            _safe_identity(snapshot) if snapshot is not None else None
        ) or {}
        self._cache[TORRENT_VALIDATION_CACHE_KEY] = {
            **identity,
            "url": loc,
            "out_dir": os.path.abspath(self.out_dir),
            "fingerprint": _folder_fingerprint(self.out_dir),
            "stale": [],
        }
        save_cache(self._cache)
        self.log("[torrent] Recovery validation cached.", "dim")
        self.log(
            "\n✓  Client installed via BitTorrent (no manifest — "
            "files verified against the torrent's piece hashes).",
            "ok",
        )
        self._extract_payload()
        self._report_client_version()
        self._dispatcher.post(TorrentRecoveryDone())
        return True

    def _extract_payload(self):
        from ...core import launcher
        from ..update_backend.extract import extract_client_payload

        try:
            extract_client_payload(
                self.out_dir, launcher.download_content_type()
            )
        except Exception as e:  # pragma: no cover
            self.log(f"[extract] payload extraction failed: {e}", "err")

    def _manifest_overlay_download(self, paths: set[str]) -> bool:
        """Download manifest-owned files over HTTPS into the client.

        Returns True when every path landed (caller continues with any
        remaining torrent work); posts UpdateFailed + False on error.
        Each downloaded file is sha256-gated against its manifest
        entry — the version is recorded on success so the next verify
        is quiet.
        """
        from .. import manifest as _manifest

        # Same refetch rule as verify: never compare against a stale
        # cached snapshot when downloading.
        snapshot = _manifest.fetch_snapshot(force=True)
        if snapshot is None:
            self.log("[manifest] Snapshot unavailable.", "err")
            self._dispatcher.post(
                UpdateFailed(message="manifest unavailable", op="update")
            )
            return False
        by_path = {
            e["path"]: e
            for e in snapshot.get("entries", [])
            if isinstance(e, dict) and isinstance(e.get("path"), str)
        }
        total = len(paths)
        total_bytes = sum(
            by_path.get(p, {}).get("size", 0) for p in paths if p in by_path
        )
        if total_bytes > 0:
            self._total = total_bytes
            self._downloaded = 0
        try:
            server_owned = _snapshot_manifest_paths()
            user_owned = _user_paths_from_records(_snapshot_user_records())
        except Exception:
            server_owned, user_owned = set(), set()

        http_client = None
        try:
            from ...core.constants import DOWNLOAD_TIMEOUT
            from ...core.security_http import make_secure_client

            http_client = make_secure_client(
                timeout=DOWNLOAD_TIMEOUT, follow_redirects=True
            )
        except Exception:
            http_client = None

        has_client_kw = True
        try:
            import inspect

            sig = inspect.signature(self.download)
            has_client_kw = "client" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in sig.parameters.values()
            )
        except Exception:
            has_client_kw = False

        try:
            for i, path in enumerate(sorted(paths)):
                if self._cancel:
                    self._cancelled_abort()
                    return False
                if not _check_server_write(
                    path, server_owned, user_owned, self.log
                ):
                    self.log(
                        f"[manifest] Skipping user-managed path: {path}.",
                        "err",
                    )
                    self._dispatcher.post(
                        UpdateFailed(
                            message=f"refused user path: {path}", op="update"
                        )
                    )
                    return False
                entry = by_path.get(path)
                if entry is None:
                    self.log(f"[manifest] No entry for {path}.", "err")
                    self._dispatcher.post(
                        UpdateFailed(
                            message=f"manifest entry missing: {path}",
                            op="update",
                        )
                    )
                    return False
                url = entry.get("download_url", "")
                size = entry.get("size", 0)
                dest = os.path.join(self.out_dir, path.replace("/", os.sep))
                want = entry.get("sha256", "")
                want = want.strip().lower() if isinstance(want, str) else ""
                chunks = entry.get("chunks")

                delta_done = False
                if (
                    isinstance(chunks, list)
                    and chunks
                    and os.path.isfile(dest)
                    and want
                    and isinstance(size, int)
                ):
                    try:
                        self.log(
                            f"[manifest] Checking delta chunks for {path}…",
                            "acct",
                        )
                        delta_sha = download_delta_chunks(
                            url=url,
                            dest=dest,
                            size=size,
                            expected_sha256=want,
                            chunks=chunks,
                            name=path,
                            client=http_client,
                            dispatcher=self._dispatcher,
                            progress=self.progress,
                            log=self.log,
                            is_cancelled=lambda: self._cancel,
                        )
                        if delta_sha and delta_sha.lower() == want.lower():
                            delta_done = True
                            self._downloaded += size
                            self.log(
                                f"[manifest] Landed {path} (delta).", "ok"
                            )
                    except Exception as e:
                        if self._cancel:
                            self._cancelled_abort()
                            return False
                        self.log(
                            f"[manifest] Delta update fell back ({path}): {e}",
                            "dim",
                        )

                if not delta_done:
                    self.progress(
                        i / max(total, 1),
                        f"Downloading {path}…",
                        phase="Downloading",
                        transport="HTTPS",
                        current_file=path,
                        downloaded=self._downloaded,
                        total=self._total,
                    )
                    self.log(f"[manifest] Downloading {path}…", "acct")
                    try:
                        # Atomic landing: download to .tmp and replace only after
                        # the sha gate passes, so a corrupt payload can never
                        # delete a good original.
                        dl_kw = (
                            {"client": http_client}
                            if (has_client_kw and http_client is not None)
                            else {}
                        )
                        self.download(url, dest + ".tmp", size, path, **dl_kw)
                    except Exception as e:
                        try:
                            os.remove(dest + ".tmp")
                        except OSError:
                            pass
                        if self._cancel:
                            self._cancelled_abort()
                            return False
                        self.log(
                            f"[manifest] Download failed ({path}): {e}", "err"
                        )
                        self._dispatcher.post(
                            UpdateFailed(message=str(e), op="update")
                        )
                        return False
                    landing = dest + ".tmp"
                    if want:
                        from ...core.filesystem import sha256_file as _sha256

                        try:
                            got = _sha256(landing)
                        except OSError as e:
                            try:
                                os.remove(landing)
                            except OSError:
                                pass
                            self.log(
                                f"[manifest] Could not hash {path}: {e}", "err"
                            )
                            self._dispatcher.post(
                                UpdateFailed(
                                    message=f"manifest sha256 mismatch: {path}",
                                    op="update",
                                )
                            )
                            return False
                        if got != want:
                            try:
                                os.remove(landing)
                            except OSError:
                                pass
                            self.log(
                                f"[manifest] sha256 mismatch: {path}", "err"
                            )
                            self._dispatcher.post(
                                UpdateFailed(
                                    message=f"manifest sha256 mismatch: {path}",
                                    op="update",
                                )
                            )
                            return False
                    try:
                        os.replace(landing, dest)
                    except OSError as e:
                        self.log(
                            f"[manifest] Could not install {path}: {e}", "err"
                        )
                        self._dispatcher.post(
                            UpdateFailed(message=str(e), op="update")
                        )
                        return False
                for dll in _manifest.dlls_for_path(path):
                    from .. import mods as _mods

                    try:
                        _mods.add_dll(self.out_dir, dll)
                    except Exception as e:
                        self.log(
                            f"[manifest] Could not register {dll}: {e}", "err"
                        )
        finally:
            if http_client is not None and hasattr(http_client, "close"):
                try:
                    http_client.close()
                except Exception:
                    pass
        _manifest.remember_installed_version(
            snapshot.get("version", ""), snapshot.get("url", "")
        )
        remove_wdb(self.out_dir)
        self.log("[manifest] Overlay download complete.", "ok")
        return True

    def _http_fallback_download(self, fallback_url: str) -> bool:
        """Single-zip HTTP fallback for first-install only.
        Downloads the archive at ``fallback_url`` into the game folder
        and extracts it. Returns True on success (UpdateCompleted
        posted), False otherwise (UpdateFailed posted).
        """
        if self._cancel:
            return self._cancelled_abort() is True

        # HTTPS is enforced inside download_file.
        from ...core import launcher as _launcher
        from ...core.helpers import redact_url

        content_type = _launcher.download_content_type()
        # Fallback archive extension: honour content_type, default .zip.
        if content_type == "rar":
            ext = ".rar"
        else:
            ext = ".zip"
        # Download to a temp name at the game-folder root so
        # extract_client_payload can find it.
        dest = os.path.join(self.out_dir, f"_fallback{ext}")
        os.makedirs(self.out_dir, exist_ok=True)
        self.log(
            f"[http] Downloading client archive via fallback: "
            f"{redact_url(fallback_url)}",
            "acct",
        )
        self.progress(
            0.02,
            "Downloading via HTTP…",
            phase="Downloading",
            transport="HTTP",
        )
        try:
            # size 0 → unknown; download_file streams + retries.
            self.download(
                fallback_url,
                dest,
                0,
                os.path.basename(fallback_url) or f"client{ext}",
            )
        except Exception as e:
            if self._cancel:
                self._cancelled_abort()
                return False
            self.log(f"[http] Fallback download failed: {e}", "err")
            self._dispatcher.post(UpdateFailed(message=str(e), op="update"))
            return False
        if self._cancel:
            return self._cancelled_abort() is True
        if not os.path.isfile(dest):
            self.log("[http] Fallback archive missing after download.", "err")
            self._dispatcher.post(
                UpdateFailed(message="fallback missing", op="update")
            )
            return False
        # If content.type is folder but we fetched a zip, force zip
        # extraction so the payload still lands.
        effective_type = content_type
        if content_type == "folder" and dest.lower().endswith(
            (".zip", ".rar")
        ):
            effective_type = "zip" if dest.lower().endswith(".zip") else "rar"
            self.log(
                f"[extract] content.type is 'folder' but fallback "
                f"is {ext} — extracting as {effective_type}.",
                "dim",
            )
        try:
            from ..update_backend.extract import extract_client_payload

            ok = extract_client_payload(self.out_dir, effective_type, dest)
            if not ok:
                self.log(
                    "[extract] No archive found for extraction "
                    f"(type={effective_type}).",
                    "err",
                )
                self._dispatcher.post(
                    UpdateFailed(message="extract failed", op="update")
                )
                return False
        except Exception as e:
            self.log(f"[extract] Fallback extraction failed: {e}", "err")
            self._dispatcher.post(UpdateFailed(message=str(e), op="update"))
            return False
        # Remove the archive after successful extraction (extract does
        # this, but be defensive if effective_type was folder).
        try:
            if os.path.isfile(dest):
                os.remove(dest)
        except OSError:
            pass
        from ...core import launcher as _launcher2
        from ...core.filesystem import game_executable_exists as _gee2

        _exe2 = _launcher2.client_executable() or "WoW.exe"
        # Also accept external-launcher executables as playable.
        has_playable = _gee2(self.out_dir, _exe2)
        if not has_playable:
            try:
                from ...core.filesystem import pick_game_executable
                from ...services import mods as _mods

                exe2, _ = pick_game_executable(
                    self.out_dir,
                    _mods.external_launcher_executables(self.out_dir),
                    exe_name=_exe2,
                )
                has_playable = os.path.isfile(exe2)
            except Exception:
                pass
        if not has_playable:
            self.log(
                f"Fallback extracted but no {_exe2} found — update failed.",
                "err",
            )
            self._dispatcher.post(
                UpdateFailed(message=f"no {_exe2}", op="update")
            )
            return False
        remove_wdb(self.out_dir)
        # Realm injection moved to Play-time with consent.
        try:
            cfg_wtf = os.path.join(self.out_dir, "WTF", "Config.wtf")
            if not os.path.exists(cfg_wtf):
                write_config_wtf(self.out_dir)
                write_realmlist_wtf(self.out_dir)
        except Exception as e:
            self.log(f"Could not seed config: {e}", "err")
        self.progress(1.0, "")
        save_cache(self._cache)
        self._extract_payload()
        self.log("\n✓  Client installed via HTTP fallback.", "ok")
        self._report_client_version()
        self._dispatcher.post(
            UpdateCompleted(version=get_client_version(self.out_dir) or None)
        )
        return True

    def run(
        self,
        torrent_wanted: set[str] | None = None,
        recovery_full: bool = False,
    ) -> None:
        """Dispatch to the initial or incremental path.

        Kept for API stability (controller + tests call ``run``):
        ``recovery_full=True`` (or ``torrent_wanted=None``) means
        initial acquisition; otherwise the stale set drives the
        incremental path. New callers should use ``run_initial`` /
        ``run_incremental`` directly.
        """
        if recovery_full or torrent_wanted is None:
            self.run_initial()
        else:
            self.run_incremental(set(torrent_wanted))

    def run_initial(self) -> None:
        """Initial acquisition: full base-client download, once.

        Precondition: no playable client yet (the caller decides).
        Dispatches via the initial download scenario switch function.
        """
        try:
            dispatch_initial_download(self, self._active_scenarios.initial)
        except Exception as e:
            if self._cancel:
                self._cancelled_abort()
                return
            self.log(f"\n✗  {e}", "err")
            self.progress(0.0, "")
            self._dispatcher.post(UpdateFailed(message=str(e), op="update"))

    def run_incremental(self, wanted: set[str]) -> None:
        """Incremental update: patch a playable client toward current.

        Precondition: a playable client exists (missing files are an
        update decision, not an acquisition). Dispatches via the
        update process scenario switch function.
        """
        try:
            dispatch_update_process(
                self, self._active_scenarios.update, wanted
            )
        except Exception as e:
            if self._cancel:
                self._cancelled_abort()
                return
            self.log(f"\n✗  {e}", "err")
            self.progress(0.0, "")
            self._dispatcher.post(UpdateFailed(message=str(e), op="update"))


def dispatch_initial_download(
    worker: UpdateWorker, scenario: InitialDownloadScenario
) -> bool:
    """Switch function defining initial download scenarios.

    Scenarios:
    - Direct Download (HTTP fallback archive/folder)
    - Torrent:
      - Torrent File (HTTPS .torrent file -> full acquisition)
      - Magnet (BitTorrent swarm metadata -> full acquisition)
    """
    match scenario:
        case DirectDownloadScenario(url=url):
            worker.log(
                "[initial] No BitTorrent source — using HTTP "
                "fallback for first install.",
                "dim",
            )
            return worker._http_fallback_download(url)

        case TorrentInitialScenario(
            kind=TorrentKind.TORRENT_FILE, locator=loc, fallback_url=fb
        ):
            return _run_torrent_initial(worker, loc, fb)

        case TorrentInitialScenario(
            kind=TorrentKind.MAGNET, locator=loc, fallback_url=fb
        ):
            return _run_torrent_initial(worker, loc, fb)

        case _:
            return _initial_download_failed(worker)


def _run_torrent_initial(
    worker: UpdateWorker, locator: str, fallback_url: str | None
) -> bool:
    if _torrent_available():
        worker.progress(
            0.02,
            "Downloading via BitTorrent…",
            phase="BitTorrent",
            transport="BitTorrent",
        )
        worker.log("\nStarting BitTorrent client download…\n", "acct")
        if worker._recovery_download(None):
            return True
        if fallback_url:
            worker.log(
                "[torrent] Torrent failed — trying HTTP fallback.",
                "err",
            )
            return worker._http_fallback_download(fallback_url)
        worker._dispatcher.post(
            UpdateFailed(
                message="BitTorrent download failed",
                op="update",
            )
        )
        return False

    if fallback_url:
        worker.log(
            "[initial] No BitTorrent source — using HTTP "
            "fallback for first install.",
            "dim",
        )
        return worker._http_fallback_download(fallback_url)

    return _initial_download_failed(worker)


def _initial_download_failed(worker: UpdateWorker) -> bool:
    from ...core import launcher as _launcher

    _exe = _launcher.client_executable() or "WoW.exe"
    worker.log(f"No download source for first install (no {_exe}).", "err")
    worker._dispatcher.post(
        UpdateFailed(
            message="No download source configured.",
            op="update",
        )
    )
    return False


def _apply_manifest_overlay(
    worker: UpdateWorker, wanted: set[str]
) -> tuple[bool, set[str]]:
    if not wanted:
        return True, set()
    manifest_paths, torrent_paths = _manifest_stage.split_manifest_paths(
        set(wanted)
    )
    if manifest_paths and not worker._manifest_overlay_download(
        manifest_paths
    ):
        return False, set()
    return True, torrent_paths


def _finish_update_paths(
    worker: UpdateWorker, wanted: set[str], torrent_paths: set[str]
) -> bool:
    if not torrent_paths and not wanted:
        worker.log(
            "[torrent] No stale files; torrent update skipped.",
            "ok",
        )
        worker.progress(1.0, "")
        worker._dispatcher.post(TorrentUpToDate())
        return True
    if not torrent_paths:
        worker._report_client_version()
        worker._dispatcher.post(
            UpdateCompleted(version=get_client_version(worker.out_dir) or None)
        )
        return True
    return _run_torrent_incremental(worker, torrent_paths)


def _run_torrent_incremental(
    worker: UpdateWorker, torrent_paths: set[str]
) -> bool:
    from ...core import launcher as _launcher

    cfg = _launcher.config()
    torrent_allowed = _torrent_stage.torrent_allowed(cfg)
    can_torrent = bool(_torrent_available() and torrent_allowed)
    if can_torrent:
        worker.progress(
            0.02,
            "Downloading via BitTorrent…",
            phase="BitTorrent",
            transport="BitTorrent",
        )
        worker.log("\nStarting BitTorrent update…\n", "acct")
        if worker._recovery_download(torrent_paths):
            return True
        worker._dispatcher.post(
            UpdateFailed(
                message="BitTorrent update failed",
                op="update",
            )
        )
        return False
    if torrent_allowed:
        worker.log(
            "Incremental update unavailable — BitTorrent "
            "source not configured or libtorrent missing "
            "(HTTP fallback is first-install only).",
            "err",
        )
    else:
        worker.log(
            "Incremental torrent update disabled for this "
            "source (magnet-only carries no updates) and no "
            "manifest covers these files.",
            "err",
        )
    worker._dispatcher.post(
        UpdateFailed(
            message="BitTorrent unavailable for incremental update",
            op="update",
        )
    )
    return False


def dispatch_update_process(
    worker: UpdateWorker,
    scenario: UpdateProcessScenario,
    wanted: set[str],
) -> bool:
    """Switch function defining update process scenarios.

    Scenarios:
    - Manifest based (HTTP manifest overlay per-file sync)
    - Torrent file based (incremental BitTorrent update via .torrent file)
    - No update (magnet-only or incremental disabled)
    """
    match scenario:
        case ManifestUpdateScenario():
            ok, torrent_paths = _apply_manifest_overlay(worker, wanted)
            return (
                _finish_update_paths(worker, wanted, torrent_paths)
                if ok
                else False
            )

        case TorrentFileUpdateScenario():
            ok, torrent_paths = _apply_manifest_overlay(worker, wanted)
            return (
                _finish_update_paths(worker, wanted, torrent_paths)
                if ok
                else False
            )

        case NoUpdateScenario(reason=reason):
            worker.log(
                f"Incremental update unavailable: {reason} "
                "(HTTP fallback is first-install only).",
                "err",
            )
            worker._dispatcher.post(
                UpdateFailed(
                    message=f"Incremental update unavailable: {reason}",
                    op="update",
                )
            )
            return False
