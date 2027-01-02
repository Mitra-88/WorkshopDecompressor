import http.client
import json
import logging
import math
import os
import platform
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC
from email.utils import parsedate_to_datetime
from pathlib import Path

from .utils import APP_VERSION, env_flag

logger = logging.getLogger("workshop.update")

RELEASES_URL = (
    "https://api.github.com/repos/Mitra-88/WorkshopDecompressor/releases/latest"
)
RELEASES_PREFIX = "https://github.com/Mitra-88/WorkshopDecompressor/"
OPT_OUT_ENV = "WORKSHOP_DECOMPRESSOR_NO_UPDATE_CHECK"
GITHUB_API_VERSION = "2022-11-28"

_CACHE_TTL = 24 * 60 * 60
_FAILURE_BACKOFF = 15 * 60
_CHECK_TIMEOUT = 3
_MAX_RESPONSE_BYTES = 256 * 1024
_MIN_RETRY_SECONDS = 1.0
_MAX_POLL_SECONDS = 7 * 24 * 60 * 60
_VERSION_PATTERN = re.compile(r"[vV]?[0-9]+(?:\.[0-9]+)*")

_lock = threading.RLock()
_check_lock = threading.Lock()
_pending_notice = None


class _UpdateCheckError(Exception):
    def __init__(self, message, *, retry_after, warning):
        super().__init__(message)
        self.retry_after = retry_after
        self.warning = warning


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urlsplit(newurl)
        origin = urllib.parse.urlsplit(RELEASES_URL)
        if target.scheme == "https" and target.netloc == origin.netloc:
            return super().redirect_request(req, fp, code, msg, headers, newurl)
        return None


_OPENER = urllib.request.build_opener(_SafeRedirectHandler())


def _urlopen(request, timeout):
    return _OPENER.open(request, timeout=timeout)


def _state_path():
    system = platform.system()

    if system == "Windows":
        base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"

    return Path(base) / "WorkshopDecompressor" / "update-check.json"


def _parse_version(tag):
    if not isinstance(tag, str):
        return None

    text = tag.strip()
    if not text or len(text) > 64 or not _VERSION_PATTERN.fullmatch(text):
        return None

    try:
        parts = tuple(int(part) for part in text.lstrip("vV").split("."))
    except ValueError:
        return None

    while len(parts) > 1 and parts[-1] == 0:
        parts = parts[:-1]
    return parts


def _release_url(tag):
    return f"{RELEASES_PREFIX}releases/tag/{tag}"


def _valid_release(tag, url):
    if not isinstance(tag, str) or not isinstance(url, str):
        return False
    if tag != tag.strip() or _parse_version(tag) is None:
        return False
    return url == _release_url(tag)


def _clean_etag(value):
    if not isinstance(value, str):
        return None

    value = value.strip()
    if not value or len(value) > 256:
        return None
    if any(ord(char) < 32 or ord(char) > 126 for char in value):
        return None
    return value


def _clean_timestamp(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0

    try:
        stamp = float(value)
    except OverflowError:
        return 0.0
    return stamp if math.isfinite(stamp) and stamp > 0 else 0.0


def _empty_state():
    return {
        "last_notified": None,
        "tag": None,
        "url": None,
        "etag": None,
        "checked_at": 0.0,
        "retry_at": 0.0,
    }


def _load_state():
    state = _empty_state()
    try:
        raw = json.loads(_state_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return state
    except OSError as exc:
        logger.debug(
            "Ignoring unreadable update-check cache: %s",
            exc.strerror or type(exc).__name__,
        )
        return state
    except ValueError:
        logger.debug("Ignoring corrupt update-check cache.")
        return state

    if not isinstance(raw, dict):
        return state

    last_notified = raw.get("last_notified")
    if (
        isinstance(last_notified, str)
        and len(last_notified) <= 64
        and _parse_version(last_notified) is not None
    ):
        state["last_notified"] = last_notified

    tag = raw.get("tag")
    url = raw.get("url")
    if _valid_release(tag, url):
        state["tag"] = tag
        state["url"] = url
        state["etag"] = _clean_etag(raw.get("etag"))

    state["checked_at"] = _clean_timestamp(raw.get("checked_at"))
    state["retry_at"] = _clean_timestamp(raw.get("retry_at"))
    return state


def _save_state(state):
    data = {
        "last_notified": state["last_notified"],
        "tag": state["tag"],
        "url": state["url"],
        "etag": state["etag"],
        "checked_at": round(state["checked_at"], 3),
        "retry_at": round(state["retry_at"], 3),
    }
    path = _state_path()
    tmp_name = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_name = handle.name
            json.dump(data, handle, ensure_ascii=True, separators=(",", ":"))
        os.replace(tmp_name, path)
        tmp_name = None
    except OSError as exc:
        logger.warning(
            "Could not save update-check cache: %s",
            exc.strerror or type(exc).__name__,
        )
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _read_last_notified():
    with _lock:
        return _load_state()["last_notified"]


def _write_last_notified(tag):
    with _lock:
        state = _load_state()
        state["last_notified"] = tag
        _save_state(state)


def _header(headers, name):
    if headers is None:
        return None

    value = headers.get(name)
    if value is not None:
        return value

    lowered = name.lower()
    try:
        items = headers.items()
    except AttributeError:
        return None
    for key, candidate in items:
        if isinstance(key, str) and key.lower() == lowered:
            return candidate
    return None


def _retry_at(headers, now):
    retry_after = _header(headers, "Retry-After")
    if isinstance(retry_after, str) and retry_after.strip():
        text = retry_after.strip()
        try:
            seconds = float(text)
        except ValueError:
            try:
                moment = parsedate_to_datetime(text)
            except TypeError, ValueError, OverflowError:
                moment = None
            if moment is not None:
                if moment.tzinfo is None:
                    moment = moment.replace(tzinfo=UTC)
                return max(moment.timestamp(), now + _MIN_RETRY_SECONDS)
        else:
            if math.isfinite(seconds) and seconds >= 0:
                return now + max(seconds, _MIN_RETRY_SECONDS)

    remaining = _header(headers, "X-RateLimit-Remaining")
    reset = _header(headers, "X-RateLimit-Reset")
    if isinstance(remaining, str) and isinstance(reset, str):
        try:
            remaining_count = float(remaining.strip())
            reset_at = float(reset.strip())
        except ValueError:
            pass
        else:
            if remaining_count <= 0 and math.isfinite(reset_at):
                return max(reset_at, now + _MIN_RETRY_SECONDS)
    return None


def _poll_interval(headers):
    value = _header(headers, "X-Poll-Interval")
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return min(max(seconds, _MIN_RETRY_SECONDS), _MAX_POLL_SECONDS)


def _format_time(timestamp):
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(timestamp))


def _request_headers(etag):
    headers = {
        "User-Agent": f"WorkshopDecompressor/{APP_VERSION}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
    }
    if etag:
        headers["If-None-Match"] = etag
    return headers


def _fetch_release(etag=None):
    now = time.time()
    request = urllib.request.Request(RELEASES_URL, headers=_request_headers(etag))
    try:
        response = _urlopen(request, _CHECK_TIMEOUT)
    except urllib.error.HTTPError as exc:
        headers = getattr(exc, "headers", None) or getattr(exc, "hdrs", None)
        try:
            code = exc.code
            if code == 304:
                return {
                    "status": "not_modified",
                    "etag": _clean_etag(_header(headers, "ETag")),
                    "poll_interval": _poll_interval(headers),
                }
            if code == 404:
                return {
                    "status": "missing",
                    "etag": None,
                    "poll_interval": _poll_interval(headers),
                }
            if code in (403, 429):
                retry_at = _retry_at(headers, now) or now + _FAILURE_BACKOFF
                raise _UpdateCheckError(
                    f"GitHub API rate limit reached (HTTP {code}); next update "
                    f"check after {_format_time(retry_at)}.",
                    retry_after=retry_at,
                    warning=True,
                ) from exc
            if code >= 500:
                retry_at = _retry_at(headers, now) or now + _FAILURE_BACKOFF
                raise _UpdateCheckError(
                    f"GitHub API is temporarily unavailable (HTTP {code}).",
                    retry_after=retry_at,
                    warning=False,
                ) from exc
            if 300 <= code < 400:
                retry_at = now + _FAILURE_BACKOFF
                raise _UpdateCheckError(
                    f"GitHub API returned an unexpected redirect (HTTP {code}).",
                    retry_after=retry_at,
                    warning=True,
                ) from exc
            retry_at = _retry_at(headers, now) or now + _FAILURE_BACKOFF
            raise _UpdateCheckError(
                f"GitHub API returned HTTP {code} for the update check.",
                retry_after=retry_at,
                warning=True,
            ) from exc
        finally:
            exc.close()
    except (OSError, http.client.HTTPException) as exc:
        reason = (
            getattr(exc, "reason", None)
            or getattr(exc, "strerror", None)
            or type(exc).__name__
        )
        raise _UpdateCheckError(
            f"Could not reach GitHub for the update check: {reason}.",
            retry_after=now + _FAILURE_BACKOFF,
            warning=False,
        ) from exc

    try:
        with response as handle:
            status = getattr(handle, "status", None)
            if status is None:
                status = handle.getcode()
            headers = getattr(handle, "headers", None)
            if status == 304:
                return {
                    "status": "not_modified",
                    "etag": _clean_etag(_header(headers, "ETag")),
                    "poll_interval": _poll_interval(headers),
                }
            data = handle.read(_MAX_RESPONSE_BYTES + 1)
    except (OSError, http.client.HTTPException) as exc:
        reason = getattr(exc, "strerror", None) or type(exc).__name__
        raise _UpdateCheckError(
            f"Could not read GitHub's update response: {reason}.",
            retry_after=now + _FAILURE_BACKOFF,
            warning=False,
        ) from exc

    if status != 200:
        raise _UpdateCheckError(
            f"GitHub API returned HTTP {status} for the update check.",
            retry_after=now + _FAILURE_BACKOFF,
            warning=True,
        )
    if len(data) > _MAX_RESPONSE_BYTES:
        raise _UpdateCheckError(
            f"GitHub's update response exceeded {_MAX_RESPONSE_BYTES} bytes.",
            retry_after=now + _FAILURE_BACKOFF,
            warning=True,
        )

    try:
        release = json.loads(data.decode("utf-8"))
    except UnicodeDecodeError, ValueError:
        raise _UpdateCheckError(
            "GitHub's update response was not valid JSON.",
            retry_after=now + _FAILURE_BACKOFF,
            warning=True,
        ) from None

    if not isinstance(release, dict):
        raise _UpdateCheckError(
            "GitHub's update response was not a JSON object.",
            retry_after=now + _FAILURE_BACKOFF,
            warning=True,
        )

    tag = release.get("tag_name")
    url = release.get("html_url")
    if not _valid_release(tag, url):
        raise _UpdateCheckError(
            "GitHub's update response contained invalid release metadata.",
            retry_after=now + _FAILURE_BACKOFF,
            warning=True,
        )

    return {
        "status": "ok",
        "release": (tag, url),
        "etag": _clean_etag(_header(headers, "ETag")),
        "poll_interval": _poll_interval(headers),
    }


def _latest_release(etag=None):
    try:
        result = _fetch_release(etag)
    except _UpdateCheckError as exc:
        logger.debug("%s", exc)
        return None
    if result["status"] == "ok":
        return result["release"]
    return None


def _cache_fresh(state, now):
    return state["checked_at"] > 0 and now - state["checked_at"] < _CACHE_TTL


def _refresh(state, now):
    etag = state["etag"] if state["tag"] else None
    try:
        result = _fetch_release(etag)
    except _UpdateCheckError as exc:
        retry_at = max(exc.retry_after, now + _MIN_RETRY_SECONDS)
        with _lock:
            latest = _load_state()
            latest["retry_at"] = retry_at
            _save_state(latest)
        log = logger.warning if exc.warning else logger.debug
        log("%s", exc)
        return

    status = result["status"]
    with _lock:
        latest = _load_state()
        latest["retry_at"] = 0.0
        poll_interval = result["poll_interval"]
        if poll_interval is not None:
            latest["retry_at"] = now + poll_interval
        if status == "ok":
            tag, url = result["release"]
            latest["tag"] = tag
            latest["url"] = url
            latest["etag"] = result["etag"]
            latest["checked_at"] = now
        elif status == "not_modified":
            if latest["tag"] is None:
                logger.debug(
                    "GitHub returned 304 without a cached release; ignoring it."
                )
            latest["checked_at"] = now
            if result["etag"]:
                latest["etag"] = result["etag"]
        else:
            latest["tag"] = None
            latest["url"] = None
            latest["etag"] = None
            latest["checked_at"] = now
            logger.debug("No published GitHub release found for the update check.")
        _save_state(latest)


def _queue_notice(state=None):
    global _pending_notice
    running = _parse_version(APP_VERSION)
    if running is None:
        return

    with _lock:
        if state is None:
            state = _load_state()
        tag = state["tag"]
        url = state["url"]
        if not _valid_release(tag, url):
            return
        remote = _parse_version(tag)
        if remote is None or remote <= running:
            return
        if state["last_notified"] == tag:
            return
        _pending_notice = (tag, url)


def _check():
    if not _check_lock.acquire(blocking=False):
        logger.debug("Update check skipped: another check is already running.")
        return

    try:
        with _lock:
            state = _load_state()
        now = time.time()
        if not _cache_fresh(state, now) and state["retry_at"] <= now:
            _refresh(state, now)
        _queue_notice()
    finally:
        _check_lock.release()


def _safe_check():
    try:
        _check()
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Update check failed unexpectedly: %s: %s",
            type(exc).__name__,
            exc,
        )


def start():
    if env_flag(OPT_OUT_ENV):
        return

    if not (sys.stdout is not None and sys.stdout.isatty()):
        return

    with _lock:
        state = _load_state()
    _queue_notice(state)

    now = time.time()
    if _cache_fresh(state, now) or state["retry_at"] > now:
        return

    threading.Thread(
        target=_safe_check,
        daemon=True,
        name="workshop-update-check",
    ).start()


def take_notice():
    with _lock:
        global _pending_notice
        notice, _pending_notice = _pending_notice, None
        if notice:
            state = _load_state()
            state["last_notified"] = notice[0]
            _save_state(state)
    return notice
