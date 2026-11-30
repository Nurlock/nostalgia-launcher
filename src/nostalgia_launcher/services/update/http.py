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
