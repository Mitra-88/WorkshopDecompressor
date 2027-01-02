import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from workshop_decompressor import update_check
from workshop_decompressor.utils import APP_VERSION


def _url_for(tag):
    return f"{update_check.RELEASES_PREFIX}releases/tag/{tag}"


def _release_body(tag="v9.9.9", url=None):
    if url is None:
        url = _url_for(tag)
    return json.dumps({"tag_name": tag, "html_url": url}).encode("utf-8")


class _FakeResponse:
    def __init__(self, body=b"", status=200, headers=None):
        self._body = io.BytesIO(body)
        self.status = status
        self.headers = headers if headers is not None else {}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self._body.close()
        return False

    def getcode(self):
        return self.status

    def read(self, size=-1):
        return self._body.read(size)


class _FakeNetwork:
    def __init__(self, *results):
        self.results = list(results)
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append((request, timeout))
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


class _FakeTime:
    def __init__(self, value=1700000000.0):
        self.value = value

    def time(self):
        return self.value

    def gmtime(self, stamp=None):
        return time.gmtime(stamp)

    def strftime(self, fmt, moment=None):
        return time.strftime(fmt, moment)


def _http_error(code, headers=None):
    return urllib.error.HTTPError(
        update_check.RELEASES_URL,
        code,
        "error",
        headers or {},
        io.BytesIO(b""),
    )


class UpdateCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wd-update-test-"))
        self._old_cwd = os.getcwd()
        os.chdir(self.tmp)
        self.state_path = self.tmp / "state" / "update-check.json"
        self.clock = _FakeTime()
        update_check._pending_notice = None
        self._time_patch = mock.patch.object(update_check, "time", self.clock)
        self._time_patch.start()
        self._path_patch = mock.patch.object(
            update_check, "_state_path", return_value=self.state_path
        )
        self._path_patch.start()

    def tearDown(self):
        self._path_patch.stop()
        self._time_patch.stop()
        update_check._pending_notice = None
        os.chdir(self._old_cwd)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _patch_network(self, *results):
        network = _FakeNetwork(*results)
        patcher = mock.patch.object(update_check, "_urlopen", network)
        patcher.start()
        self.addCleanup(patcher.stop)
        return network

    def _seed_state(self, **values):
        state = update_check._empty_state()
        state.update(values)
        update_check._save_state(state)

    def _seed_cached_release(self, tag, *, etag='"etag"', checked_at=None):
        self._seed_state(
            tag=tag,
            url=_url_for(tag),
            etag=etag,
            checked_at=self.clock.value if checked_at is None else checked_at,
        )

    def test_version_compare_is_numeric(self):
        self.assertEqual(update_check._parse_version("v2.10.0"), (2, 10))
        self.assertGreater(
            update_check._parse_version("v2.10.0"),
            update_check._parse_version("v2.9.0"),
        )
        self.assertEqual(
            update_check._parse_version("v2.9.0.0"),
            update_check._parse_version("2.9.0"),
        )
        self.assertEqual(
            update_check._parse_version("V2.9.0"),
            update_check._parse_version("v2.9.0"),
        )
        self.assertIsNone(update_check._parse_version("v2.9.0-beta"))
        self.assertIsNone(update_check._parse_version("release"))
        self.assertIsNone(update_check._parse_version(None))
        self.assertIsNone(update_check._parse_version(123))
        self.assertIsNone(update_check._parse_version("v1..2"))
        self.assertIsNone(update_check._parse_version("-1.0"))
        self.assertIsNone(update_check._parse_version("v" + "9" * 65))

    def test_check_notifies_on_newer_version(self):
        network = self._patch_network(
            _FakeResponse(
                _release_body("v99.0.0"),
                headers={"ETag": '"v99"'},
            )
        )

        update_check._check()
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertIsNone(state["last_notified"])
        self.assertEqual(state["tag"], "v99.0.0")
        self.assertEqual(state["etag"], '"v99"')
        self.assertEqual(state["checked_at"], self.clock.value)

        notice = update_check.take_notice()
        self.assertEqual(notice, ("v99.0.0", _url_for("v99.0.0")))
        self.assertIsNone(update_check.take_notice())
        self.assertEqual(
            json.loads(self.state_path.read_text(encoding="utf-8"))["last_notified"],
            "v99.0.0",
        )

        update_check._check()
        self.assertIsNone(update_check.take_notice())
        self.assertEqual(len(network.requests), 1)

    def test_check_stays_silent_for_same_version(self):
        tag = "v" + APP_VERSION
        self._patch_network(_FakeResponse(_release_body(tag)))

        update_check._check()

        self.assertIsNone(update_check.take_notice())
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["tag"], tag)
        self.assertIsNone(state["last_notified"])

    def test_notified_version_is_mentioned_only_once(self):
        network = self._patch_network(_FakeResponse(_release_body("v99.0.0")))

        update_check._check()
        self.assertIsNotNone(update_check.take_notice())
        update_check._check()
        self.assertIsNone(update_check.take_notice())
        self.assertEqual(len(network.requests), 1)

    def test_cache_fresh_skips_network_and_uses_cached_release(self):
        self._seed_cached_release("v99.0.0", checked_at=self.clock.value)
        network = self._patch_network()

        update_check._check()

        self.assertEqual(network.requests, [])
        self.assertEqual(
            update_check.take_notice(),
            ("v99.0.0", _url_for("v99.0.0")),
        )

    def test_latest_release_accepts_project_url_and_sends_safe_headers(self):
        network = self._patch_network(_FakeResponse(_release_body("v9.0.0")))

        release = update_check._latest_release()

        self.assertEqual(release, ("v9.0.0", _url_for("v9.0.0")))
        request, timeout = network.requests[0]
        self.assertEqual(timeout, update_check._CHECK_TIMEOUT)
        self.assertEqual(request.full_url, update_check.RELEASES_URL)
        self.assertEqual(
            request.get_header("User-agent"),
            f"WorkshopDecompressor/{APP_VERSION}",
        )
        self.assertEqual(request.get_header("Accept"), "application/vnd.github+json")
        self.assertEqual(
            request.get_header("X-github-api-version"),
            update_check.GITHUB_API_VERSION,
        )
        self.assertIsNone(request.get_header("Authorization"))
        self.assertIsNone(request.get_header("If-none-match"))

    def test_latest_release_rejects_foreign_urls(self):
        bad_urls = (
            "https://evil.example.com/repo/releases/tag/v9.0.0",
            "https://github.com/Mitra-88/WorkshopDecompressor/releases/tag/v9.0.1",
            "https://github.com/Mitra-88/WorkshopDecompressor/releases/latest",
            "http://github.com/Mitra-88/WorkshopDecompressor/releases/tag/v9.0.0",
            "https://github.com/Mitra-88/WorkshopDecompressor.evil/releases/tag/v9.0.0",
        )
        for url in bad_urls:
            with self.subTest(url=url):
                body = _release_body("v9.0.0", url)
                with mock.patch.object(
                    update_check,
                    "_urlopen",
                    _FakeNetwork(_FakeResponse(body)),
                ):
                    self.assertIsNone(update_check._latest_release())

    def test_latest_release_rejects_malformed_payloads(self):
        bodies = (
            b"[]",
            b"null",
            b'"text"',
            b"42",
            b"{",
            b"\xff",
            json.dumps({"tag_name": "v9.0.0"}).encode(),
            json.dumps({"tag_name": "v9.0.0", "html_url": 3}).encode(),
            _release_body("v9.0.0-beta"),
            _release_body(" v9.0.0 "),
            b"x" * (update_check._MAX_RESPONSE_BYTES + 1),
        )
        for body in bodies:
            with (
                self.subTest(body=body[:40]),
                mock.patch.object(
                    update_check,
                    "_urlopen",
                    _FakeNetwork(_FakeResponse(body)),
                ),
            ):
                self.assertIsNone(update_check._latest_release())

    def test_fetch_release_not_modified_and_etag_request(self):
        network = self._patch_network(
            _http_error(304, {"ETag": '"abc"'}),
            _FakeResponse(status=304, headers={"ETag": '"abc"'}),
        )

        result = update_check._fetch_release(etag='"abc"')

        self.assertEqual(result["status"], "not_modified")
        self.assertEqual(result["etag"], '"abc"')
        self.assertIsNone(result["poll_interval"])
        request, _ = network.requests[0]
        self.assertEqual(request.get_header("If-none-match"), '"abc"')

        result = update_check._fetch_release(etag='"abc"')
        self.assertEqual(result["status"], "not_modified")

    def test_redirect_handler_blocks_untrusted_targets(self):
        handler = update_check._SafeRedirectHandler()
        request = urllib.request.Request(update_check.RELEASES_URL)
        for url in (
            "http://api.github.com/repos/x",
            "https://evil.example.com/repos/x",
            "https://api.github.com.evil.example/repos/x",
            "https://user:pass@api.github.com/repos/x",
        ):
            with self.subTest(url=url):
                self.assertIsNone(
                    handler.redirect_request(request, None, 302, "Found", {}, url)
                )

        allowed = handler.redirect_request(
            request,
            None,
            302,
            "Found",
            {},
            "https://api.github.com/repos/other",
        )
        self.assertIsNotNone(allowed)
        self.assertEqual(allowed.full_url, "https://api.github.com/repos/other")

    def test_retry_at_parsing(self):
        now = self.clock.value
        cases = (
            ({"Retry-After": "120"}, now + 120),
            ({"Retry-After": "0"}, now + update_check._MIN_RETRY_SECONDS),
            ({"retry-after": "15"}, now + 15),
            (
                {
                    "Retry-After": "not a date",
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(now + 500),
                },
                now + 500,
            ),
            (
                {
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(now - 10),
                },
                now + update_check._MIN_RETRY_SECONDS,
            ),
            (
                {
                    "X-RateLimit-Remaining": "5",
                    "X-RateLimit-Reset": str(now + 500),
                },
                None,
            ),
        )
        for headers, expected in cases:
            with self.subTest(headers=headers):
                self.assertEqual(update_check._retry_at(headers, now), expected)

        future = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(now + 300))
        parsed = update_check._retry_at({"Retry-After": future}, now)
        self.assertAlmostEqual(parsed, now + 300, delta=1)

    def test_stale_cache_conditionally_requests_and_handles_304(self):
        network = self._patch_network(
            _FakeResponse(_release_body("v99.0.0"), headers={"ETag": '"v1"'})
        )
        update_check._check()
        self.assertIsNotNone(update_check.take_notice())

        self.clock.value += update_check._CACHE_TTL + 1
        network.results.append(_http_error(304, {"ETag": '"v1"'}))
        update_check._check()

        self.assertEqual(len(network.requests), 2)
        request, _ = network.requests[1]
        self.assertEqual(request.get_header("If-none-match"), '"v1"')
        state = update_check._load_state()
        self.assertEqual(state["tag"], "v99.0.0")
        self.assertEqual(state["etag"], '"v1"')
        self.assertEqual(state["checked_at"], self.clock.value)
        self.assertEqual(state["retry_at"], 0.0)
        self.assertIsNone(update_check.take_notice())

    def test_rate_limit_respects_retry_after_and_keeps_cached_release(self):
        self._seed_cached_release(
            "v99.0.0",
            checked_at=self.clock.value - update_check._CACHE_TTL - 1,
        )
        network = self._patch_network(_http_error(403, {"Retry-After": "120"}))

        with self.assertLogs("workshop.update", level="WARNING") as logs:
            update_check._check()

        self.assertTrue(any("rate limit" in line for line in logs.output))
        state = update_check._load_state()
        self.assertEqual(state["tag"], "v99.0.0")
        self.assertEqual(state["retry_at"], self.clock.value + 120)
        self.assertEqual(
            update_check.take_notice(),
            ("v99.0.0", _url_for("v99.0.0")),
        )

        self.clock.value += 60
        update_check._check()
        self.assertEqual(len(network.requests), 1)

        self.clock.value += 61
        network.results.append(_FakeResponse(_release_body("v99.0.0")))
        update_check._check()
        self.assertEqual(len(network.requests), 2)

    def test_rate_limit_429_uses_reset_header(self):
        reset_at = self.clock.value + 300
        self._patch_network(
            _http_error(
                429,
                {
                    "x-ratelimit-remaining": "0",
                    "x-ratelimit-reset": str(reset_at),
                },
            )
        )

        with self.assertLogs("workshop.update", level="WARNING") as logs:
            update_check._check()

        self.assertTrue(any("rate limit" in line for line in logs.output))
        self.assertEqual(update_check._load_state()["retry_at"], reset_at)
        self.assertIsNone(update_check.take_notice())

    def test_rate_limit_without_headers_uses_failure_backoff(self):
        self._patch_network(_http_error(403))

        with self.assertLogs("workshop.update", level="WARNING"):
            update_check._check()

        state = update_check._load_state()
        self.assertEqual(
            state["retry_at"], self.clock.value + update_check._FAILURE_BACKOFF
        )
        self.assertGreaterEqual(update_check._FAILURE_BACKOFF, 60)

    def test_offline_failure_logs_debug_and_preserves_cached_notice(self):
        self._seed_cached_release(
            "v99.0.0",
            checked_at=self.clock.value - update_check._CACHE_TTL - 1,
        )
        network = self._patch_network(urllib.error.URLError("offline"))

        with self.assertLogs("workshop.update", level="DEBUG") as logs:
            update_check._check()

        self.assertTrue(any("Could not reach GitHub" in line for line in logs.output))
        self.assertTrue(all("WARNING" not in line for line in logs.output))
        state = update_check._load_state()
        self.assertEqual(state["tag"], "v99.0.0")
        self.assertEqual(
            state["retry_at"], self.clock.value + update_check._FAILURE_BACKOFF
        )
        self.assertEqual(
            update_check.take_notice(),
            ("v99.0.0", _url_for("v99.0.0")),
        )

        update_check._check()
        self.assertEqual(len(network.requests), 1)

    def test_server_error_logs_debug_not_warning(self):
        self._patch_network(_http_error(503))

        with self.assertLogs("workshop.update", level="DEBUG") as logs:
            update_check._check()

        self.assertTrue(any("temporarily unavailable" in line for line in logs.output))
        self.assertTrue(all("WARNING" not in line for line in logs.output))
        self.assertEqual(
            update_check._load_state()["retry_at"],
            self.clock.value + update_check._FAILURE_BACKOFF,
        )

    def test_invalid_payload_logs_warning_and_backs_off(self):
        self._patch_network(
            _FakeResponse(
                _release_body(
                    "v9.0.0",
                    "https://evil.example.com/releases/tag/v9.0.0",
                )
            )
        )

        with self.assertLogs("workshop.update", level="WARNING") as logs:
            update_check._check()

        self.assertTrue(any("invalid release metadata" in line for line in logs.output))
        state = update_check._load_state()
        self.assertEqual(state["checked_at"], 0.0)
        self.assertEqual(
            state["retry_at"], self.clock.value + update_check._FAILURE_BACKOFF
        )
        self.assertIsNone(update_check.take_notice())

    def test_missing_release_404_is_cached_without_notice(self):
        network = self._patch_network(_http_error(404))

        with self.assertLogs("workshop.update", level="DEBUG") as logs:
            update_check._check()

        self.assertTrue(
            any("No published GitHub release" in line for line in logs.output)
        )
        state = update_check._load_state()
        self.assertEqual(state["checked_at"], self.clock.value)
        self.assertIsNone(state["tag"])
        self.assertEqual(state["retry_at"], 0.0)
        self.assertIsNone(update_check.take_notice())

        self.clock.value += 3600
        update_check._check()
        self.assertEqual(len(network.requests), 1)

    def test_poll_interval_defers_network_until_interval(self):
        interval = 2 * update_check._CACHE_TTL
        network = self._patch_network(
            _FakeResponse(
                _release_body("v99.0.0"),
                headers={"X-Poll-Interval": str(interval)},
            )
        )

        update_check._check()

        state = update_check._load_state()
        self.assertEqual(state["retry_at"], self.clock.value + interval)

        self.clock.value += update_check._CACHE_TTL + 1
        update_check._check()
        self.assertEqual(len(network.requests), 1)

        self.clock.value += interval
        network.results.append(_FakeResponse(_release_body("v99.0.0")))
        update_check._check()
        self.assertEqual(len(network.requests), 2)

    def test_start_preloads_fresh_cache_without_thread(self):
        self._seed_cached_release("v99.0.0", checked_at=self.clock.value)
        fake_stdout = mock.Mock()
        fake_stdout.isatty.return_value = True
        with (
            mock.patch.object(sys, "stdout", fake_stdout),
            mock.patch.object(update_check.threading, "Thread") as thread,
        ):
            update_check.start()

        thread.assert_not_called()
        self.assertEqual(
            update_check.take_notice(),
            ("v99.0.0", _url_for("v99.0.0")),
        )

    def test_start_skips_thread_during_retry_backoff(self):
        self._seed_cached_release(
            "v99.0.0",
            checked_at=self.clock.value - update_check._CACHE_TTL - 1,
        )
        state = update_check._load_state()
        state["retry_at"] = self.clock.value + 100
        update_check._save_state(state)
        fake_stdout = mock.Mock()
        fake_stdout.isatty.return_value = True
        with (
            mock.patch.object(sys, "stdout", fake_stdout),
            mock.patch.object(update_check.threading, "Thread") as thread,
        ):
            update_check.start()

        thread.assert_not_called()
        self.assertEqual(
            update_check.take_notice(),
            ("v99.0.0", _url_for("v99.0.0")),
        )

    def test_start_skips_thread_when_fresh_cache_has_no_update(self):
        self._seed_cached_release("v" + APP_VERSION, checked_at=self.clock.value)
        fake_stdout = mock.Mock()
        fake_stdout.isatty.return_value = True
        with (
            mock.patch.object(sys, "stdout", fake_stdout),
            mock.patch.object(update_check.threading, "Thread") as thread,
        ):
            update_check.start()

        thread.assert_not_called()
        self.assertIsNone(update_check.take_notice())

    def test_start_runs_thread_for_stale_cache(self):
        self._seed_cached_release(
            "v99.0.0",
            checked_at=self.clock.value - update_check._CACHE_TTL - 1,
        )
        fake_stdout = mock.Mock()
        fake_stdout.isatty.return_value = True
        with (
            mock.patch.object(sys, "stdout", fake_stdout),
            mock.patch.object(update_check.threading, "Thread") as thread,
        ):
            update_check.start()

        thread.assert_called_once()
        thread.return_value.start.assert_called_once()

    def test_start_skipped_without_tty(self):
        with (
            mock.patch.object(sys, "stdout", io.StringIO()),
            mock.patch.object(update_check.threading, "Thread") as thread,
        ):
            update_check.start()

        thread.assert_not_called()

    def test_start_skipped_when_opt_out_set(self):
        fake_stdout = mock.Mock()
        fake_stdout.isatty.return_value = True
        with (
            mock.patch.dict(os.environ, {update_check.OPT_OUT_ENV: "1"}),
            mock.patch.object(update_check.threading, "Thread") as thread,
            mock.patch.object(sys, "stdout", fake_stdout),
        ):
            update_check.start()

        thread.assert_not_called()

    def test_start_runs_when_opt_out_is_zero(self):
        fake_stdout = mock.Mock()
        fake_stdout.isatty.return_value = True
        with (
            mock.patch.dict(os.environ, {update_check.OPT_OUT_ENV: "0"}),
            mock.patch.object(update_check.threading, "Thread") as thread,
            mock.patch.object(sys, "stdout", fake_stdout),
        ):
            update_check.start()

        thread.assert_called_once()
        thread.return_value.start.assert_called_once()

    def test_start_runs_thread_in_tty(self):
        fake_stdout = mock.Mock()
        fake_stdout.isatty.return_value = True

        with (
            mock.patch.object(update_check.threading, "Thread") as thread,
            mock.patch.object(sys, "stdout", fake_stdout),
        ):
            update_check.start()

        thread.assert_called_once()
        thread.return_value.start.assert_called_once()

    def test_malformed_state_file_is_ignored(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        for body in ("[]", "null", '"text"', "123", "{broken"):
            with self.subTest(body=body):
                self.state_path.write_text(body, encoding="utf-8")
                self.assertIsNone(update_check._read_last_notified())
                self.assertEqual(
                    update_check._load_state(), update_check._empty_state()
                )

    def test_old_state_last_notified_still_loads(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(
            json.dumps({"last_notified": "v99.0.0"}),
            encoding="utf-8",
        )

        self.assertEqual(update_check._read_last_notified(), "v99.0.0")
        state = update_check._load_state()
        self.assertEqual(state["last_notified"], "v99.0.0")
        self.assertIsNone(state["tag"])
        self.assertEqual(state["checked_at"], 0.0)

    def test_invalid_cached_fields_are_ignored(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(
            json.dumps(
                {
                    "last_notified": "not a version",
                    "tag": "v99.0.0",
                    "url": "https://evil.example.com/releases/tag/v99.0.0",
                    "etag": "bad\nheader",
                    "checked_at": float("nan"),
                    "retry_at": "soon",
                }
            ),
            encoding="utf-8",
        )

        state = update_check._load_state()
        self.assertIsNone(state["last_notified"])
        self.assertIsNone(state["tag"])
        self.assertIsNone(state["url"])
        self.assertIsNone(state["etag"])
        self.assertEqual(state["checked_at"], 0.0)
        self.assertEqual(state["retry_at"], 0.0)

        state = update_check._empty_state()
        state.update(
            {
                "tag": "v99.0.0",
                "url": _url_for("v99.0.0"),
                "etag": "bad\nheader",
                "checked_at": self.clock.value,
            }
        )
        update_check._save_state(state)
        loaded = update_check._load_state()
        self.assertEqual(loaded["tag"], "v99.0.0")
        self.assertIsNone(loaded["etag"])
        self.assertEqual(loaded["checked_at"], self.clock.value)

    def test_take_notice_preserves_cache_fields(self):
        self._patch_network(
            _FakeResponse(_release_body("v99.0.0"), headers={"ETag": '"v1"'})
        )
        update_check._check()

        notice = update_check.take_notice()

        self.assertEqual(notice, ("v99.0.0", _url_for("v99.0.0")))
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["last_notified"], "v99.0.0")
        self.assertEqual(state["tag"], "v99.0.0")
        self.assertEqual(state["etag"], '"v1"')
        self.assertEqual(state["checked_at"], self.clock.value)

    def test_state_write_leaves_no_temp_files(self):
        self._patch_network(_FakeResponse(_release_body("v99.0.0")))
        update_check._check()
        update_check.take_notice()

        self.assertEqual(
            [path.name for path in self.state_path.parent.iterdir()],
            ["update-check.json"],
        )

    def test_save_failure_logs_warning_without_path_details(self):
        with (
            mock.patch.object(
                update_check.tempfile,
                "NamedTemporaryFile",
                side_effect=PermissionError(13, "Permission denied"),
            ),
            self.assertLogs("workshop.update", level="WARNING") as logs,
        ):
            update_check._write_last_notified("v99.0.0")

        self.assertTrue(
            any(
                "Could not save update-check cache: Permission denied" in line
                for line in logs.output
            )
        )

    def test_single_flight_check_skips_when_lock_held(self):
        update_check._check_lock.acquire()
        try:
            network = self._patch_network()
            with self.assertLogs("workshop.update", level="DEBUG") as logs:
                update_check._check()
        finally:
            update_check._check_lock.release()

        self.assertEqual(network.requests, [])
        self.assertTrue(any("already running" in line for line in logs.output))

    def test_safe_check_logs_unexpected_failure(self):
        with (
            mock.patch.object(
                update_check,
                "_check",
                side_effect=RuntimeError("boom"),
            ),
            self.assertLogs("workshop.update", level="WARNING") as logs,
        ):
            update_check._safe_check()

        self.assertTrue(
            any(
                "Update check failed unexpectedly: RuntimeError: boom" in line
                for line in logs.output
            )
        )


if __name__ == "__main__":
    unittest.main()
