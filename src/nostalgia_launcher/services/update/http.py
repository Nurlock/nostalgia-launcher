"""HTTP transport: per-file HTTPS download with resume/retry."""

from __future__ import annotations

import hashlib
import os
import shutil
import time

from ...core.constants import DOWNLOAD_RETRY, DOWNLOAD_TIMEOUT, UA
from ...core.helpers import fmt_size, fmt_speed, redact_url
from ...core.security_http import _check_url, make_secure_client

_MAX_NODE_SIZE = 64 * 1024 * 1024 * 1024


def _sleep_cancellable(wait: float, is_cancelled=None) -> None:
    """Sleep ``wait`` seconds in 0.1 s slices so cancel wakes promptly."""
    deadline = time.monotonic() + wait
    while True:
        if is_cancelled and is_cancelled():
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.1, remaining))


def checked_node_size(size: object) -> int:
    """Coerce size to sane non-negative int (0 when unusable)."""
    if isinstance(size, bool) or not isinstance(size, (int, float)):
        return 0
    return max(0, min(int(size), _MAX_NODE_SIZE))


def download_file(
    url,
    dest,
    size,
    name="",
    *,
    dispatcher=None,
    cache=None,
    is_cancelled=None,
    log=None,
    progress=None,
    total_ref=None,
    counted=None,
    urlopen=None,
    client=None,
):
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".tmp"
    name = name or os.path.basename(dest)
    size = checked_node_size(size)
    total_str = fmt_size(size) if size else "?"
    cache = cache if cache is not None else {}
    counted = counted if counted is not None else {}
    total_val = total_ref.get("total", 0) if total_ref else 0
    downloaded_val = total_ref.get("downloaded", 0) if total_ref else 0

    def _log(msg, tag=""):
        if log:
            log(msg, tag)
        elif dispatcher is not None:
            from ...state.events import LogMessage

            dispatcher.post(LogMessage(msg, tag))

    def _progress(value, label="", **kw):
        if progress:
            progress(value, label, **kw)
        elif dispatcher is not None:
            from ...state.events import ProgressChanged

            def _s(k):
                v = kw.get(k, "")
                return v if isinstance(v, str) else ""

            def _n(k):
                v = kw.get(k, 0)
                return (
                    v if isinstance(v, int) and not isinstance(v, bool) else 0
                )

            def _f(k):
                v = kw.get(k, 0.0)
                return (
                    float(v)
                    if isinstance(v, (int, float)) and not isinstance(v, bool)
                    else 0.0
                )

            dispatcher.post(
                ProgressChanged(
                    value,
                    label,
                    phase=_s("phase"),
                    transport=_s("transport"),
                    current_file=_s("current_file"),
                    downloaded=_n("downloaded"),
                    total=_n("total"),
                    speed=_f("speed"),
                    peers=_n("peers"),
                    verified_pieces=_n("verified_pieces"),
                    total_pieces=_n("total_pieces"),
                )
            )

    last_exc: Exception | None = None
    for attempt_no in range(1, DOWNLOAD_RETRY + 1):
        if is_cancelled and is_cancelled():
            raise RuntimeError("Cancelled")
        try:
            got = os.path.getsize(tmp) if os.path.exists(tmp) else 0
            if size and got >= size:
                os.remove(tmp)
                got = 0
            headers = {"User-Agent": UA, "Accept-Encoding": "identity"}
            mode = "wb"
            if got:
                headers["Range"] = f"bytes={got}-"
                mode = "ab"
                _log(f"  Resuming ({fmt_size(got)} / {total_str})…")
            else:
                _log(f"  Downloading ({total_str})…")
            downloaded, hasher = got, hashlib.sha1() if not got else None
            t0, bytes_at_t0, speed_str = time.monotonic(), got, ""
            current_speed = 0.0
            last_progress_t = t0
            sec = urlopen
            client_to_use = client
            own_client = False
            # urlopen is a test seam only (urllib-style request → context
            # manager); production always uses the hardened httpx client
            # (trust_env=False, HTTPS request hook, shared UA).
            if sec is not None:
                import urllib.request

                req = urllib.request.Request(url, headers=headers)
                resp_obj, is_httpx = sec(req, timeout=DOWNLOAD_TIMEOUT), False
            else:
                _check_url(url)
                if client_to_use is None:
                    client_to_use = make_secure_client(
                        timeout=DOWNLOAD_TIMEOUT, follow_redirects=True
                    )
                    own_client = True
                resp_obj, is_httpx = (
                    client_to_use.stream("GET", url, headers=headers),
                    True,
                )
            resp = resp_obj.__enter__()
            close_ctx = resp_obj
            if is_httpx:
                for hist in resp.history:  # type: ignore[attr-defined]
                    _check_url(str(hist.url))  # type: ignore[attr-defined]
                _check_url(str(resp.url))  # type: ignore[attr-defined]
            try:
                status = (
                    resp.status_code  # type: ignore[attr-defined]
                    if is_httpx
                    else (getattr(resp, "status", None) or resp.getcode())  # type: ignore[attr-defined, call-arg]
                )  # type: ignore[attr-defined]
                if status is not None and status >= 400:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                    if is_httpx:
                        import urllib.error
                        from email.message import Message

                        raise urllib.error.HTTPError(
                            url,
                            status,
                            f"HTTP {status}",
                            Message(),
                            None,
                        )
                    raise OSError(f"HTTP {status} error")

                resp_headers = getattr(resp, "headers", None)
                if resp_headers is None and hasattr(resp, "info"):
                    info_fn = getattr(resp, "info", None)
                    resp_headers = info_fn() if callable(info_fn) else None
                header_get = (
                    getattr(resp_headers, "get", None)
                    if resp_headers is not None
                    else None
                )

                if not size and header_get:
                    content_range = header_get("content-range")
                    if content_range and "/" in content_range:
                        total_part = content_range.rsplit("/", 1)[-1].strip()
                        if total_part.isdigit():
                            size = checked_node_size(int(total_part))
                    if not size:
                        content_length = header_get("content-length")
                        if content_length and content_length.isdigit():
                            cl_val = int(content_length)
                            size = checked_node_size(
                                cl_val + (got if status == 206 else 0)
                            )
                    if size:
                        total_str = fmt_size(size)
                        if total_ref is not None and not total_val:
                            total_ref["total"] = size
                            total_val = size

                if got and status != 206:
                    downloaded, mode, hasher, bytes_at_t0 = (
                        0,
                        "wb",
                        hashlib.sha1(),
                        0,
                    )
                encoding = (
                    header_get("content-encoding") if header_get else None
                )
                if is_httpx and not encoding and hasattr(resp, "iter_raw"):
                    chunks = resp.iter_raw(128 * 1024)
                elif is_httpx and hasattr(resp, "iter_bytes"):
                    chunks = resp.iter_bytes(128 * 1024)
                else:
                    chunks = iter(lambda r=resp: r.read(128 * 1024), b"")  # type: ignore
                with open(tmp, mode) as f:
                    for chunk in chunks:
                        if is_cancelled and is_cancelled():
                            raise RuntimeError("Cancelled")
                        if not chunk:
                            break
                        f.write(chunk)
                        if hasher is not None:
                            hasher.update(chunk)
                        downloaded += len(chunk)
                        if downloaded > _MAX_NODE_SIZE:
                            raise OSError(
                                f"download exceeds the {fmt_size(_MAX_NODE_SIZE)}"
                                f" cap: {name}"
                            )
                        now = time.monotonic()
                        dt = now - t0
                        if dt >= 0.5:
                            current_speed = (downloaded - bytes_at_t0) / dt
                            speed_str = "   •   " + fmt_speed(current_speed)
                            t0, bytes_at_t0 = now, downloaded

                        if now - last_progress_t >= 0.25:
                            last_progress_t = now
                            agg = (
                                downloaded_val + downloaded
                                if total_val
                                else downloaded
                            )
                            prog_val = (
                                agg / total_val
                                if total_val
                                else (downloaded / size if size else 0.0)
                            )
                            display_total = (
                                f" / {total_str}" if total_str != "?" else ""
                            )
                            _progress(
                                prog_val,
                                f"{name}   •   {fmt_size(downloaded)}{display_total}{speed_str}",
                                phase="Downloading",
                                transport="HTTP",
                                current_file=name,
                                downloaded=agg if total_val else downloaded,
                                total=total_val if total_val else size,
                                speed=current_speed,
                            )
            finally:
                try:
                    close_ctx.__exit__(None, None, None)
                except Exception:
                    pass
                if own_client and client_to_use is not None:
                    try:
                        client_to_use.close()
                    except Exception:
                        pass
            if size and downloaded != size:
                raise OSError(
                    f"connection lost at {fmt_size(downloaded)} / {total_str}"
                )
            shutil.move(tmp, dest)
            if total_ref is not None and total_val:
                prev = counted.get(dest, 0)
                counted[dest] = size or downloaded
                total_ref["downloaded"] = (
                    downloaded_val + (size or downloaded) - prev
                )
                downloaded_val = total_ref["downloaded"]
                _progress(
                    min(1.0, downloaded_val / total_val),
                    "Downloading…",
                    phase="Downloading",
                    transport="HTTP",
                    downloaded=downloaded_val,
                    total=total_val,
                    speed=current_speed,
                )
            else:
                display_total = f" / {total_str}" if total_str != "?" else ""
                _progress(
                    1.0 if size else 0.0,
                    f"{name}   •   {fmt_size(downloaded)}{display_total}{speed_str}",
                    phase="Downloading",
                    transport="HTTP",
                    current_file=name,
                    downloaded=downloaded,
                    total=size or downloaded,
                    speed=current_speed,
                )
            if hasher is None:
                # Resumed path: hash the finished file once for the cache
                # digest (resume never re-hashes while downloading).
                try:
                    hasher = hashlib.sha1()
                    with open(dest, "rb") as f:
                        for chunk in iter(lambda: f.read(1 << 20), b""):
                            hasher.update(chunk)
                except OSError:
                    cache.pop(dest, None)
                    return None
            digest = hasher.hexdigest().upper()
            try:
                cache[dest] = [digest, os.path.getmtime(dest)]
            except OSError:
                cache.pop(dest, None)
            return digest
        except Exception as e:
            if is_cancelled and is_cancelled():
                raise RuntimeError("Cancelled") from None
            last_exc = e
            _log(f"  Attempt {attempt_no} failed: {e}", "err")
            if attempt_no < DOWNLOAD_RETRY:
                part = os.path.getsize(tmp) if os.path.exists(tmp) else 0
                _progress(
                    (part / size if size else 0.0),
                    f"{name} — retrying ({attempt_no}/{DOWNLOAD_RETRY})…",
                    phase="Retrying",
                    transport="HTTP",
                    current_file=name,
                    downloaded=part,
                    total=size,
                )
                # ponytail: fixed backoff (~2/4/8/10s), was tenacity
                # wait_exponential(multiplier=2, max=10). Good enough.
                wait = min(10.0, 2.0**attempt_no)
                _log(f"  Retrying in {wait:.1f} s…", "dim")
                _sleep_cancellable(wait, is_cancelled)
                continue
            raise
    raise RuntimeError(
        f"Download failed after {DOWNLOAD_RETRY} attempts: {redact_url(url)}"
    ) from last_exc


def download_delta_chunks(
    url: str,
    dest: str,
    size: int,
    expected_sha256: str,
    chunks: list[dict],
    name: str = "",
    *,
    client=None,
    dispatcher=None,
    progress=None,
    log=None,
    is_cancelled=None,
) -> str | None:
    """Download only modified chunks using HTTP Range requests and assemble.

    Compares local chunks from `dest` against `chunks` (offset, size, sha256).
    If a significant portion (>= 10%) of the local file can be reused and
    some chunks differ, only missing chunks are fetched over HTTP Range,
    assembled into a temporary file, verified against `expected_sha256`,
    and atomically moved to `dest`.

    Returns the verified uppercase SHA-256 on success, or None to signal
    fallback to a standard full download.
    """
    from ...core.filesystem import sha256_file

    name = name or os.path.basename(dest)

    def _log(msg: str, tag: str = "") -> None:
        if log:
            log(msg, tag)
        elif dispatcher is not None:
            from ...state.events import LogMessage

            dispatcher.post(LogMessage(msg, tag))

    def _progress(value: float, label: str = "", **kw: object) -> None:
        if progress:
            progress(value, label, **kw)
        elif dispatcher is not None:
            from ...state.events import ProgressChanged

            dispatcher.post(
                ProgressChanged(
                    value,
                    label,
                    phase=str(kw.get("phase", "")),
                    transport=str(kw.get("transport", "")),
                    current_file=str(kw.get("current_file", "")),
                    downloaded=int(kw.get("downloaded", 0)),  # type: ignore[arg-type]
                    total=int(kw.get("total", 0)),  # type: ignore[arg-type]
                    speed=float(kw.get("speed", 0.0)),  # type: ignore[arg-type]
                )
            )

    if not os.path.isfile(dest):
        return None
    try:
        local_size = os.path.getsize(dest)
    except OSError:
        return None

    reusable: list[dict] = []
    missing: list[dict] = []
    try:
        with open(dest, "rb") as f_local:
            for c in chunks:
                if is_cancelled and is_cancelled():
                    raise RuntimeError("Cancelled")
                off = int(c.get("offset", 0))  # type: ignore[call-overload]
                csz = int(c.get("size", 0))  # type: ignore[call-overload]
                want_sha = str(c.get("sha256", "")).strip().lower()
                if off + csz <= local_size:
                    f_local.seek(off)
                    chunk_bytes = f_local.read(csz)
                    if (
                        len(chunk_bytes) == csz
                        and hashlib.sha256(chunk_bytes).hexdigest() == want_sha
                    ):
                        reusable.append(c)
                        continue
                missing.append(c)
    except Exception as e:
        _log(f"  Delta local chunk check failed: {e}", "dim")
        return None

    if not missing:
        try:
            got = sha256_file(dest)
            if got.lower() == expected_sha256.lower():
                return got.upper()
        except OSError:
            pass
        return None

    reusable_bytes = sum(int(c.get("size", 0)) for c in reusable)  # type: ignore[call-overload]
    missing_bytes = sum(int(c.get("size", 0)) for c in missing)  # type: ignore[call-overload]

    if not reusable or reusable_bytes < 0.1 * size:
        return None

    _log(
        f"  Delta update: {len(reusable)}/{len(chunks)} chunks match "
        f"({fmt_size(reusable_bytes)} reused, "
        f"{fmt_size(missing_bytes)} to download)…",
        "acct",
    )

    missing_sorted = sorted(missing, key=lambda c: int(c.get("offset", 0)))  # type: ignore[call-overload]
    ranges: list[tuple[int, int, list[dict]]] = []
    first_off = int(missing_sorted[0].get("offset", 0))  # type: ignore[call-overload]
    first_sz = int(missing_sorted[0].get("size", 0))  # type: ignore[call-overload]
    cur_start = first_off
    cur_end = first_off + first_sz
    cur_chunks = [missing_sorted[0]]
    for c in missing_sorted[1:]:
        c_off = int(c.get("offset", 0))  # type: ignore[call-overload]
        c_sz = int(c.get("size", 0))  # type: ignore[call-overload]
        if c_off == cur_end:
            cur_end += c_sz
            cur_chunks.append(c)
        else:
            ranges.append((cur_start, cur_end, cur_chunks))
            cur_start = c_off
            cur_end = c_off + c_sz
            cur_chunks = [c]
    ranges.append((cur_start, cur_end, cur_chunks))

    tmp = dest + ".tmp"
    try:
        shutil.copyfile(dest, tmp)
        try:
            os.chmod(tmp, 0o644)
        except OSError:
            pass
        with open(tmp, "r+b") as f_dst:
            f_dst.truncate(size)
    except Exception as e:
        _log(f"  Delta prepare tmp failed: {e}", "dim")
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return None

    client_to_use = client
    own_client = False
    if client_to_use is None:
        _check_url(url)
        client_to_use = make_secure_client(
            timeout=DOWNLOAD_TIMEOUT, follow_redirects=True
        )
        own_client = True

    downloaded_bytes = 0
    t0 = time.monotonic()
    bytes_at_t0 = 0
    current_speed = 0.0
    last_prog_t = t0

    try:
        with open(tmp, "r+b") as f_dst:
            for r_start, r_end, r_chunks in ranges:
                if is_cancelled and is_cancelled():
                    raise RuntimeError("Cancelled")
                r_len = r_end - r_start
                headers = {
                    "User-Agent": UA,
                    "Accept-Encoding": "identity",
                    "Range": f"bytes={r_start}-{r_end - 1}",
                }
                resp_obj = client_to_use.stream("GET", url, headers=headers)
                with resp_obj as resp:
                    status_code = getattr(resp, "status_code", 0)
                    if status_code != 206:
                        _log(
                            f"  Server returned HTTP {status_code} "
                            "for Range request, falling back",
                            "dim",
                        )
                        return None
                    f_dst.seek(r_start)
                    chunk_stream = (
                        resp.iter_raw(128 * 1024)
                        if hasattr(resp, "iter_raw")
                        else resp.iter_bytes(128 * 1024)
                    )
                    range_received = 0
                    for chunk in chunk_stream:
                        if is_cancelled and is_cancelled():
                            raise RuntimeError("Cancelled")
                        if not chunk:
                            break
                        f_dst.write(chunk)
                        chunk_len = len(chunk)
                        range_received += chunk_len
                        downloaded_bytes += chunk_len
                        now = time.monotonic()
                        dt = now - t0
                        if dt >= 0.5:
                            current_speed = (
                                downloaded_bytes - bytes_at_t0
                            ) / dt
                            t0, bytes_at_t0 = now, downloaded_bytes
                        if now - last_prog_t >= 0.25:
                            last_prog_t = now
                            _progress(
                                downloaded_bytes / missing_bytes,
                                f"{name}   •   "
                                f"{fmt_size(downloaded_bytes)} / "
                                f"{fmt_size(missing_bytes)} (delta)   •   "
                                f"{fmt_speed(current_speed)}",
                                phase="Downloading",
                                transport="HTTP (delta)",
                                current_file=name,
                                downloaded=downloaded_bytes,
                                total=missing_bytes,
                                speed=current_speed,
                            )
                    if range_received != r_len:
                        _log(
                            f"  Range truncated ({range_received}/{r_len} bytes), "
                            "falling back",
                            "dim",
                        )
                        return None

                for c in r_chunks:
                    c_off = int(c.get("offset", 0))  # type: ignore[call-overload]
                    c_sz = int(c.get("size", 0))  # type: ignore[call-overload]
                    c_sha = str(c.get("sha256", "")).strip().lower()
                    f_dst.seek(c_off)
                    v_data = f_dst.read(c_sz)
                    if hashlib.sha256(v_data).hexdigest() != c_sha:
                        _log(
                            f"  Downloaded chunk at offset {c_off} "
                            "hash mismatch, falling back",
                            "dim",
                        )
                        return None
    except Exception as e:
        if is_cancelled and is_cancelled():
            raise RuntimeError("Cancelled") from None
        _log(f"  Delta download failed: {e}", "dim")
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return None
    finally:
        if own_client and client_to_use is not None:
            try:
                client_to_use.close()
            except Exception:
                pass

    try:
        got_sha = sha256_file(tmp)
        if got_sha.lower() != expected_sha256.lower():
            _log(
                f"  Delta assembled SHA-256 mismatch "
                f"(got {got_sha}, want {expected_sha256})",
                "dim",
            )
            try:
                os.remove(tmp)
            except OSError:
                pass
            return None
        os.replace(tmp, dest)
        _log(
            f"  ✓ Delta update complete: {name} "
            f"({fmt_size(missing_bytes)} downloaded, "
            f"{fmt_size(reusable_bytes)} saved)",
            "ok",
        )
        _progress(
            1.0,
            f"{name}   •   {fmt_size(missing_bytes)} / "
            f"{fmt_size(missing_bytes)} (delta)",
            phase="Downloading",
            transport="HTTP (delta)",
            current_file=name,
            downloaded=missing_bytes,
            total=missing_bytes,
            speed=current_speed,
        )
        return got_sha.upper()
    except Exception as e:
        _log(f"  Delta finalize failed: {e}", "dim")
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return None
