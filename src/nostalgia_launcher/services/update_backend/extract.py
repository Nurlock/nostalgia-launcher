"""Payload extraction for first-time client acquisition.

The client a server distributes is described by ``server.download.content.type``:
``folder`` means the source already delivers extracted files; ``zip`` / ``rar``
means the acquired payload is an archive the launcher must extract into the game
folder before the client becomes playable. This module is invoked after a
successful client download (BitTorrent recovery or HTTP update) so the
extraction step is uniform regardless of transport.
"""

import errno
import os
import stat
import tempfile
import zipfile

from ...core.log_sink import log
from ...core.process_env import clean_system_env
from ...core.safety import (
    copy_capped,
    safe_destination,
    safe_open_write,
    safe_relative_path,
)

# Absolute ceiling on extracted client output: payloads hold multi-GB
# MPQs, so no per-member cap applies here - only a sanity bound far
# above any legitimate 1.12-3.3 client (~16 GB) to stop zip bombs.
_MAX_TOTAL_BYTES = 64 * 1024 * 1024 * 1024


def _root_archives(out_dir: str, ext: str) -> list[str]:
    """Archive files (matching ``ext``) sitting directly in ``out_dir``."""
    found: list[str] = []
    try:
        names = os.listdir(out_dir)
    except OSError:
        return found
    for name in names:
        if name.lower().endswith(ext) and os.path.isfile(
            os.path.join(out_dir, name)
        ):
            found.append(os.path.join(out_dir, name))
    return found


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0o777777
    if mode != 0 and stat.S_ISLNK(mode):
        return True
    # Some zips store symlink target as regular file content but with
    # symlink mode bits zero; fallback: treat entries whose filename is a
    # symlink-like path is handled via safe_destination, but we also check
    # the is_symlink heuristic via external_attr symlink bit.
    return False


def _is_zip_unsafe_type(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0o777777
    if mode == 0:
        return False
    # Zip entries created without explicit unix mode have no file-type
    # bits (e.g. 0o600) — treat them as regular files, not special.
    if (mode & 0o170000) == 0:
        return False
    # Only regular files and directories are allowed.
    if stat.S_ISREG(mode) or stat.S_ISDIR(mode):
        return False
    # symlinks already handled, everything else (fifo, socket, char/block)
    return True


def _is_entry_unsafe(kind: str, info, member: str) -> None:
    """Raise RuntimeError if an archive entry is a symlink, hardlink, or special file."""
    if kind == "zip":
        if _is_zip_symlink(info):
            raise RuntimeError(f"unsafe {kind} entry (symlink): {member}")
        if _is_zip_unsafe_type(info):
            raise RuntimeError(f"unsafe {kind} entry (special file): {member}")
        return
    try:
        if info.is_symlink():
            raise RuntimeError(f"unsafe {kind} entry (symlink): {member}")
    except RuntimeError:
        raise
    except Exception:
        pass
    try:
        is_hardlink = False
        if hasattr(info, "is_hardlink"):
            is_hardlink = info.is_hardlink()
        elif hasattr(info, "is_hard_link"):
            is_hardlink = info.is_hard_link()
        if is_hardlink:
            raise RuntimeError(f"unsafe {kind} entry (hardlink): {member}")
    except RuntimeError:
        raise
    except Exception:
        pass


def _extract_archive_entries(kind: str, af, dest: str) -> None:
    """Safely extract entries from an open ZipFile or RarFile into ``dest``."""
    slip = "zip-slip" if kind == "zip" else "rar-slip"
    total_written = 0
    dest_real = os.path.realpath(dest)
    for info in af.infolist():
        member = info.filename
        if "\x00" in member:
            raise RuntimeError(f"unsafe {kind} entry ({slip}): {member}")
        _is_entry_unsafe(kind, info, member)
        norm = member.replace("\\", "/")
        stripped = norm.rstrip("/")
        if stripped == "" and norm != "":
            raise RuntimeError(f"unsafe {kind} entry ({slip}): {member}")
        if stripped and not safe_relative_path(stripped):
            raise RuntimeError(f"unsafe {kind} entry ({slip}): {member}")
        target = os.path.join(dest, norm)
        if not safe_destination(target, dest):
            raise RuntimeError(f"unsafe {kind} entry ({slip}): {member}")
        is_dir = info.is_dir() or (
            kind == "zip" and (norm.endswith("/") or not norm.strip())
        )
        if is_dir:
            os.makedirs(target, exist_ok=True)
            if not safe_destination(os.path.realpath(target), dest):
                try:
                    os.rmdir(target)
                except Exception:
                    pass
                raise RuntimeError(
                    f"unsafe {kind} entry (post-check): {member}"
                )
            continue

        remaining = _MAX_TOTAL_BYTES - total_written
        declared = getattr(info, "file_size", 0) or 0
        if declared > remaining:
            raise RuntimeError(
                f"archive exceeds the {_MAX_TOTAL_BYTES} byte budget: {member}"
            )
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
            parent_real = os.path.realpath(parent)
            if parent_real != dest_real and not safe_destination(
                parent_real, dest
            ):
                raise RuntimeError(
                    f"unsafe {kind} entry (post-check parent): {member}"
                )
        try:
            with safe_open_write(target) as dst, af.open(info) as src:
                total_written += copy_capped(
                    src,
                    dst,
                    remaining,
                    f"archive exceeds the {_MAX_TOTAL_BYTES} byte budget:"
                    f" {member}",
                )
        except OSError as e:
            if e.errno == errno.ELOOP or os.path.islink(target):
                raise RuntimeError(
                    f"unsafe {kind} entry (symlink): {member}"
                ) from None
            raise
        except Exception:
            if not os.path.islink(target) and os.path.exists(target):
                try:
                    os.remove(target)
                except Exception:
                    pass
            raise
        if not safe_destination(os.path.realpath(target), dest):
            try:
                os.remove(target)
            except Exception:
                pass
            raise RuntimeError(
                f"unsafe {kind} entry (post-check file): {member}"
            )


def _extract_zip(archive: str, dest: str) -> None:
    with zipfile.ZipFile(archive) as zf:
        _extract_archive_entries("zip", zf, dest)


def _extract_rar_via_7z(archive: str, dest: str) -> None:
    """Extract a ``.rar`` using system ``7z`` in an isolated staging dir."""
    import subprocess

    from ..sources.deploy import SEVEN_Z_MISSING_MSG, find_seven_z

    seven_z = find_seven_z()
    if not seven_z:
        raise RuntimeError(
            f"Cannot extract .rar without rarfile or 7z: {SEVEN_Z_MISSING_MSG}"
        )
    dest_real = os.path.realpath(dest)
    with tempfile.TemporaryDirectory(prefix="nlrar-") as tmp:
        outdir = os.path.join(tmp, "out")
        os.makedirs(outdir, exist_ok=True)
        proc = subprocess.run(
            [seven_z, "x", archive, f"-o{outdir}", "-y", "-bd"],
            capture_output=True,
            text=True,
            timeout=1800,
            env=clean_system_env(),
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[-500:]
            raise RuntimeError(
                f"7z rar extraction failed{f': {detail}' if detail else ''}"
            )
        total_written = 0
        for root, dirs, files in os.walk(outdir):
            for d in dirs:
                if os.path.islink(os.path.join(root, d)):
                    raise RuntimeError(f"unsafe rar entry (symlink): {d}")
            for name in files:
                full = os.path.join(root, name)
                if os.path.islink(full):
                    raise RuntimeError(f"unsafe rar entry (symlink): {name}")
                if not safe_destination(os.path.realpath(full), outdir):
                    raise RuntimeError(f"unsafe rar entry (rar-slip): {name}")
                rel = os.path.relpath(full, outdir).replace("\\", "/")
                if not safe_relative_path(rel):
                    raise RuntimeError(f"unsafe rar entry (rar-slip): {rel}")
                target = os.path.join(dest, rel)
                if not safe_destination(target, dest):
                    raise RuntimeError(f"unsafe rar entry (rar-slip): {rel}")
                parent = os.path.dirname(target)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                    parent_real = os.path.realpath(parent)
                    if parent_real != dest_real and not safe_destination(
                        parent_real, dest
                    ):
                        raise RuntimeError(
                            f"unsafe rar entry (post-check parent): {rel}"
                        )
                remaining = _MAX_TOTAL_BYTES - total_written
                try:
                    with (
                        safe_open_write(target) as dst,
                        open(full, "rb") as src,
                    ):
                        total_written += copy_capped(
                            src,
                            dst,
                            remaining,
                            f"archive exceeds the {_MAX_TOTAL_BYTES} byte"
                            f" budget: {rel}",
                        )
                except OSError as e:
                    if e.errno == errno.ELOOP or os.path.islink(target):
                        raise RuntimeError(
                            f"unsafe rar entry (symlink): {rel}"
                        ) from None
                    raise
                if not safe_destination(os.path.realpath(target), dest):
                    try:
                        os.remove(target)
                    except Exception:
                        pass
                    raise RuntimeError(
                        f"unsafe rar entry (post-check file): {rel}"
                    )


def _extract_rar(archive: str, dest: str) -> None:
    try:
        import rarfile  # type: ignore[import-not-found]
    except ImportError:
        _extract_rar_via_7z(archive, dest)
        return
    with rarfile.RarFile(archive) as rf:  # type: ignore[attr-defined]
        _extract_archive_entries("rar", rf, dest)


def extract_client_payload(
    out_dir: str, content_type: str, archive: str | None = None
) -> bool:
    """Extract the client payload in ``out_dir`` per ``content_type``.

    ``folder`` → nothing to do (returns True). ``zip`` / ``rar`` →
    extract exactly ``archive`` into ``out_dir`` and remove it. The
    archive must sit directly in ``out_dir`` (never delete anything
    else — a globbed ``*.zip`` once ate user backups). When ``archive``
    is None (legacy torrent-recovery path) the single archive at the
    root is used only if exactly one exists; otherwise fail loudly."""

    if content_type == "folder":
        return True
    if content_type not in ("zip", "rar"):
        return True
    ext = ".zip" if content_type == "zip" else ".rar"
    if archive is None:
        found = _root_archives(out_dir, ext)
        if len(found) != 1:
            log(
                f"[extract] content.type is '{content_type}' but "
                f"expected exactly one {ext} archive in the game "
                f"folder (found {len(found)}).",
                "err",
            )
            return False
        archive = found[0]
    else:
        want = os.path.abspath(archive)
        if os.path.dirname(want) != os.path.abspath(out_dir):
            log(
                f"[extract] archive outside game folder: {archive}",
                "err",
            )
            return False
        if not os.path.isfile(want):
            log(
                f"[extract] archive not found: {archive}",
                "err",
            )
            return False
        archive = want
    log(
        f"[extract] Extracting {os.path.basename(archive)} into {out_dir}…",
        "acct",
    )
    try:
        if content_type == "zip":
            _extract_zip(archive, out_dir)
        else:
            _extract_rar(archive, out_dir)
    except Exception as e:
        log(f"[extract] Failed to extract {archive}: {e}", "err")
        return False
    try:
        os.remove(archive)
    except OSError:
        pass
    log(f"[extract] Extracted {os.path.basename(archive)}.", "ok")
    return True
