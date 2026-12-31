import hashlib
import io
import json
import os
import platform
import shutil
import sys
import tarfile
import tempfile
import threading
import unittest
import urllib.error
import zipfile
from pathlib import Path
from subprocess import SubprocessError
from unittest import mock

from workshop_decompressor import extract_archives, get_executable

FAKE_EXE = b"MZ fake executable bytes"
FASTMAD_NAME = get_executable._executables_for(platform.system())["fastgmad"]


class ToolRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wd-recovery-test-"))
        self._old_cwd = os.getcwd()
        os.chdir(self.tmp)
        delay = mock.patch.object(get_executable, "_RETRY_DELAY", 0)
        delay.start()
        self.addCleanup(delay.stop)

    def tearDown(self):
        os.chdir(self._old_cwd)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_zip(self, members):
        path = self.tmp / "bundle.zip"

        with zipfile.ZipFile(path, "w") as bundle:
            for name, data in members.items():
                bundle.writestr(name, data)

        return path

    def _make_tar_gz(self, members):
        path = self.tmp / "bundle.tar.gz"

        with tarfile.open(path, "w:gz") as bundle:
            for name, data in members.items():
                if data is None:
                    info = tarfile.TarInfo(name)
                    info.type = tarfile.DIRTYPE
                    bundle.addfile(info)
                else:
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    bundle.addfile(info, io.BytesIO(data))

        return path

    def test_extracts_exe_from_zip_root(self):
        archive = self._make_zip({"fastgmad.exe": FAKE_EXE, "LICENSE": b"mit"})
        dest = self.tmp / "fastgmad.exe"

        self.assertTrue(get_executable._extract_tool(archive, "fastgmad.exe", dest))
        self.assertEqual(dest.read_bytes(), FAKE_EXE)

    def test_extracts_exe_nested_in_subfolder(self):
        archive = self._make_zip({"docs/old/fastgmad.exe": FAKE_EXE})
        dest = self.tmp / "fastgmad.exe"

        self.assertTrue(get_executable._extract_tool(archive, "fastgmad.exe", dest))
        self.assertEqual(dest.read_bytes(), FAKE_EXE)

    def test_missing_member_fails(self):
        archive = self._make_zip({"other.exe": FAKE_EXE})

        self.assertFalse(
            get_executable._extract_tool(archive, "fastgmad.exe", self.tmp / "out")
        )
        self.assertFalse((self.tmp / "out").exists())

    def test_tar_directory_member_with_target_name_is_skipped(self):
        archive = self._make_tar_gz(
            {"fastgmad": None, "bin/fastgmad": FAKE_EXE, "notes.txt": b"n"}
        )
        dest = self.tmp / "fastgmad"

        self.assertTrue(get_executable._extract_tool(archive, "fastgmad", dest))
        self.assertEqual(dest.read_bytes(), FAKE_EXE)
        self.assertFalse(dest.with_name(dest.name + ".part").exists())

    def test_tar_with_only_directory_member_fails(self):
        archive = self._make_tar_gz({"fastgmad": None})

        self.assertFalse(
            get_executable._extract_tool(archive, "fastgmad", self.tmp / "out")
        )

    def test_fetch_release_asset_selects_os_asset(self):
        class FakeResponse(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        release = {
            "assets": [
                {
                    "name": "Tool-linux-x64-abc.tar.gz",
                    "size": 1,
                    "digest": "sha256:aa",
                    "browser_download_url": "https://example/linux.tar.gz",
                },
                {
                    "name": "Tool-Windows-x64-v3-abc.zip",
                    "size": 1234,
                    "digest": "sha256:bb",
                    "browser_download_url": "https://example/win.zip",
                },
                {
                    "name": "Tool-macos-arm64-abc.tar.gz",
                    "size": 3,
                    "digest": "sha256:cc",
                    "browser_download_url": "https://example/mac.tar.gz",
                },
            ]
        }

        original = get_executable._open_url
        get_executable._open_url = lambda url, timeout: FakeResponse(
            b'{"assets": ' + __import__("json").dumps(release["assets"]).encode() + b"}"
        )
        try:
            asset = get_executable._fetch_release_asset("owner/repo", "windows")
        finally:
            get_executable._open_url = original

        self.assertEqual(asset, ("https://example/win.zip", "sha256", "bb", 1234))

    def test_fetch_release_asset_accepts_sha512(self):
        class FakeResponse(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        body = b'{"assets": [{"name": "Tool-windows-x64.zip", "size": 10, "digest": "sha512:dd", "browser_download_url": "https://example/w.zip"}]}'
        original = get_executable._open_url
        get_executable._open_url = lambda url, timeout: FakeResponse(body)
        try:
            asset = get_executable._fetch_release_asset("owner/repo", "windows")
        finally:
            get_executable._open_url = original

        self.assertEqual(asset, ("https://example/w.zip", "sha512", "dd", 10))

    def test_download_verifies_sha512(self):
        payload = b"bundle-bytes-here"
        temp_path = self.tmp / "download.bin"
        good_hash = hashlib.sha512(payload).hexdigest()

        original = get_executable._open_url
        get_executable._open_url = lambda url, timeout: io.BytesIO(payload)
        try:
            ok = get_executable._download_verified(
                "https://example/bundle.zip",
                "sha512",
                good_hash,
                len(payload),
                temp_path,
            )
        finally:
            get_executable._open_url = original

        self.assertTrue(ok)
        self.assertEqual(temp_path.read_bytes(), payload)

        get_executable._open_url = lambda url, timeout: io.BytesIO(payload)
        try:
            bad = get_executable._download_verified(
                "https://example/bundle.zip",
                "sha512",
                "f" * 128,
                len(payload),
                temp_path,
            )
        finally:
            get_executable._open_url = original

        self.assertFalse(bad)
        self.assertFalse(temp_path.exists())

        class FakeResponse(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        body = b'{"assets": [{"name": "Tool-windows-x64.zip", "size": 10, "browser_download_url": "https://example/w.zip"}]}'
        original = get_executable._open_url
        get_executable._open_url = lambda url, timeout: FakeResponse(body)
        try:
            asset = get_executable._fetch_release_asset("owner/repo", "windows")
        finally:
            get_executable._open_url = original

        self.assertIsNone(asset)

    def test_fetch_release_asset_403_is_not_retried(self):
        calls = []

        def failing_open(url, timeout):
            calls.append(url)
            raise urllib.error.HTTPError(url, 403, "Forbidden", None, None)

        original = get_executable._open_url
        get_executable._open_url = failing_open
        try:
            asset = get_executable._fetch_release_asset("owner/repo", "windows")
        finally:
            get_executable._open_url = original

        self.assertIsNone(asset)
        self.assertEqual(len(calls), 1)

    def test_recover_missing_tools_installs_and_reports(self):
        archive = self._make_zip({FASTMAD_NAME: FAKE_EXE})

        original_fetch = get_executable._fetch_release_asset
        original_download = get_executable._download_verified
        original_smoke = get_executable._startup_failure

        get_executable._fetch_release_asset = lambda repo, keyword, asset_prefix=None: (
            "https://example/bundle.zip",
            "sha256",
            "0" * 64,
            100,
        )

        def fake_download(
            url, algo, expected_hash, expected_size, temp_path, progress_factory=None
        ):
            shutil.copyfile(archive, temp_path)
            return True

        get_executable._download_verified = fake_download
        get_executable._startup_failure = lambda exe, tool=None: None
        try:
            recovered = get_executable._recover_missing_tools(["fastgmad"], self.tmp)
        finally:
            get_executable._fetch_release_asset = original_fetch
            get_executable._download_verified = original_download
            get_executable._startup_failure = original_smoke

        self.assertEqual(recovered, {"fastgmad": str(self.tmp / FASTMAD_NAME)})
        self.assertTrue((self.tmp / FASTMAD_NAME).exists())
        self.assertFalse((self.tmp / ".fastgmad-download").exists())

    def test_recover_from_linux_layout_tar_gz(self):
        archive = self._make_tar_gz(
            {
                FASTMAD_NAME: FAKE_EXE,
                "LICENSE-MIT": b"mit",
                "LICENSE-APACHE": b"apache",
            }
        )

        original_fetch = get_executable._fetch_release_asset
        original_download = get_executable._download_verified
        original_smoke = get_executable._startup_failure

        get_executable._fetch_release_asset = lambda repo, keyword, asset_prefix=None: (
            "https://example/FastGmad-Linux-x86-64-v3.tar.gz",
            "sha256",
            "0" * 64,
            100,
        )

        def fake_download(
            url, algo, expected_hash, expected_size, temp_path, progress_factory=None
        ):
            shutil.copyfile(archive, temp_path)
            return True

        get_executable._download_verified = fake_download
        get_executable._startup_failure = lambda exe, tool=None: None
        try:
            recovered = get_executable._recover_missing_tools(["fastgmad"], self.tmp)
        finally:
            get_executable._fetch_release_asset = original_fetch
            get_executable._download_verified = original_download
            get_executable._startup_failure = original_smoke

        self.assertEqual(recovered, {"fastgmad": str(self.tmp / FASTMAD_NAME)})
        self.assertEqual((self.tmp / FASTMAD_NAME).read_bytes(), FAKE_EXE)

    def test_recover_rolls_back_when_smoke_test_fails(self):
        archive = self._make_zip({FASTMAD_NAME: FAKE_EXE})

        original_fetch = get_executable._fetch_release_asset
        original_download = get_executable._download_verified
        original_smoke = get_executable._startup_failure

        get_executable._fetch_release_asset = lambda repo, keyword, asset_prefix=None: (
            "https://example/bundle.zip",
            "sha256",
            "0" * 64,
            100,
        )
        get_executable._download_verified = (
            lambda url, algo, expected_hash, expected_size, temp_path, progress_factory=None: (
                shutil.copyfile(archive, temp_path) or True
            )
        )
        get_executable._startup_failure = lambda exe, tool=None: "it stopped right away"
        try:
            recovered = get_executable._recover_missing_tools(["fastgmad"], self.tmp)
        finally:
            get_executable._fetch_release_asset = original_fetch
            get_executable._download_verified = original_download
            get_executable._startup_failure = original_smoke

        self.assertEqual(recovered, {})
        self.assertFalse((self.tmp / FASTMAD_NAME).exists())

    def test_recover_removes_tool_that_cannot_be_started(self):
        archive = self._make_zip({FASTMAD_NAME: FAKE_EXE})

        original_fetch = get_executable._fetch_release_asset
        original_download = get_executable._download_verified
        original_smoke = get_executable._startup_failure

        get_executable._fetch_release_asset = lambda repo, keyword, asset_prefix=None: (
            "https://example/bundle.zip",
            "sha256",
            "0" * 64,
            100,
        )
        get_executable._download_verified = (
            lambda url, algo, expected_hash, expected_size, temp_path, progress_factory=None: (
                shutil.copyfile(archive, temp_path) or True
            )
        )
        get_executable._startup_failure = lambda exe, tool=None: (
            "it could not be started"
        )
        try:
            recovered = get_executable._recover_missing_tools(["fastgmad"], self.tmp)
        finally:
            get_executable._fetch_release_asset = original_fetch
            get_executable._download_verified = original_download
            get_executable._startup_failure = original_smoke

        self.assertEqual(recovered, {})
        self.assertFalse((self.tmp / FASTMAD_NAME).exists())

    def test_recover_keeps_tool_after_startup_timeout(self):
        archive = self._make_zip({FASTMAD_NAME: FAKE_EXE})

        original_fetch = get_executable._fetch_release_asset
        original_download = get_executable._download_verified
        original_smoke = get_executable._startup_failure

        get_executable._fetch_release_asset = lambda repo, keyword, asset_prefix=None: (
            "https://example/bundle.zip",
            "sha256",
            "0" * 64,
            100,
        )
        get_executable._download_verified = (
            lambda url, algo, expected_hash, expected_size, temp_path, progress_factory=None: (
                shutil.copyfile(archive, temp_path) or True
            )
        )
        get_executable._startup_failure = lambda exe, tool=None: (
            "it did not finish starting up"
        )
        try:
            recovered = get_executable._recover_missing_tools(["fastgmad"], self.tmp)
        finally:
            get_executable._fetch_release_asset = original_fetch
            get_executable._download_verified = original_download
            get_executable._startup_failure = original_smoke

        self.assertEqual(recovered, {})
        self.assertTrue((self.tmp / FASTMAD_NAME).exists())

    def test_recover_falls_back_when_download_fails(self):
        original_fetch = get_executable._fetch_release_asset
        original_download = get_executable._download_verified

        get_executable._fetch_release_asset = lambda repo, keyword, asset_prefix=None: (
            "https://example/bundle.zip",
            "sha256",
            "0" * 64,
            100,
        )
        get_executable._download_verified = (
            lambda url, algo, expected_hash, expected_size, temp_path, progress_factory=None: (
                False
            )
        )
        try:
            recovered = get_executable._recover_missing_tools(["fastgmad"], self.tmp)
        finally:
            get_executable._fetch_release_asset = original_fetch
            get_executable._download_verified = original_download

        self.assertEqual(recovered, {})

    def test_recover_creates_missing_bin_dir(self):
        archive = self._make_zip({FASTMAD_NAME: FAKE_EXE})
        bin_dir = self.tmp / "deep" / "resources" / "bin" / platform.system()

        original_fetch = get_executable._fetch_release_asset
        original_download = get_executable._download_verified
        original_smoke = get_executable._startup_failure

        get_executable._fetch_release_asset = lambda repo, keyword, asset_prefix=None: (
            "https://example/bundle.zip",
            "sha256",
            "0" * 64,
            100,
        )

        def fake_download(
            url, algo, expected_hash, expected_size, temp_path, progress_factory=None
        ):
            shutil.copyfile(archive, temp_path)
            return True

        get_executable._download_verified = fake_download
        get_executable._startup_failure = lambda exe, tool=None: None
        try:
            recovered = get_executable._recover_missing_tools(["fastgmad"], bin_dir)
        finally:
            get_executable._fetch_release_asset = original_fetch
            get_executable._download_verified = original_download
            get_executable._startup_failure = original_smoke

        self.assertEqual(recovered, {"fastgmad": str(bin_dir / FASTMAD_NAME)})

    def test_recover_sevenzip_extracts_bridge_and_library(self):
        system = platform.system()
        bridge_name = get_executable._executables_for(system)["7z"]
        library_name = get_executable._sevenzip_library_name(system)
        archive = self._make_zip(
            {bridge_name: FAKE_EXE, library_name: b"shared library"}
        )
        seen_prefix = []

        def fake_fetch(repo, keyword, asset_prefix=None):
            seen_prefix.append(asset_prefix)
            return (
                "https://example/7zbridge.zip",
                "sha256",
                "0" * 64,
                100,
            )

        def fake_download(
            url, algo, expected_hash, expected_size, temp_path, progress_factory=None
        ):
            shutil.copyfile(archive, temp_path)
            return True

        original_fetch = get_executable._fetch_release_asset
        original_download = get_executable._download_verified
        original_smoke = get_executable._startup_failure
        get_executable._fetch_release_asset = fake_fetch
        get_executable._download_verified = fake_download
        get_executable._startup_failure = lambda exe, tool=None: None
        try:
            recovered = get_executable._recover_missing_tools(["7z"], self.tmp)
        finally:
            get_executable._fetch_release_asset = original_fetch
            get_executable._download_verified = original_download
            get_executable._startup_failure = original_smoke

        self.assertEqual(seen_prefix, ["7zbridge-"])
        self.assertEqual(recovered, {"7z": str(self.tmp / bridge_name)})
        self.assertEqual((self.tmp / bridge_name).read_bytes(), FAKE_EXE)
        self.assertEqual((self.tmp / library_name).read_bytes(), b"shared library")

    def test_recover_sevenzip_removes_partial_bundle_when_library_missing(self):
        system = platform.system()
        bridge_name = get_executable._executables_for(system)["7z"]
        archive = self._make_zip({bridge_name: FAKE_EXE})

        original_fetch = get_executable._fetch_release_asset
        original_download = get_executable._download_verified
        original_smoke = get_executable._startup_failure
        get_executable._fetch_release_asset = lambda repo, keyword, asset_prefix=None: (
            "https://example/7zbridge.zip",
            "sha256",
            "0" * 64,
            100,
        )
        get_executable._download_verified = (
            lambda url, algo, expected_hash, expected_size, temp_path, progress_factory=None: (
                shutil.copyfile(archive, temp_path) or True
            )
        )
        get_executable._startup_failure = lambda exe, tool=None: None
        try:
            recovered = get_executable._recover_missing_tools(["7z"], self.tmp)
        finally:
            get_executable._fetch_release_asset = original_fetch
            get_executable._download_verified = original_download
            get_executable._startup_failure = original_smoke

        self.assertEqual(recovered, {})
        self.assertFalse((self.tmp / bridge_name).exists())

    def test_fetch_release_asset_prefers_bridge_asset_with_prefix(self):
        class FakeResponse(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        asset_list = [
            {
                "name": "7zz-x86_64-pc-windows-msvc-26.07-abc.zip",
                "size": 10,
                "digest": "sha256:" + "a" * 64,
                "browser_download_url": "https://example/7zz.zip",
            },
            {
                "name": "7zbridge-x86_64-pc-windows-msvc-26.07-abc.zip",
                "size": 10,
                "digest": "sha256:" + "b" * 64,
                "browser_download_url": "https://example/7zbridge.zip",
            },
        ]
        original = get_executable._open_url
        get_executable._open_url = lambda url, timeout: FakeResponse(
            json.dumps({"assets": asset_list}).encode()
        )
        try:
            asset = get_executable._fetch_release_asset(
                "Mitra-88/7zip", "windows", "7zbridge-"
            )
        finally:
            get_executable._open_url = original
        self.assertEqual(asset[0], "https://example/7zbridge.zip")

    def test_fetch_release_asset_rejects_non_json_response(self):
        original_open = get_executable._open_url
        get_executable._open_url = lambda url, timeout: io.BytesIO(
            b"<html>portal</html>"
        )
        try:
            asset = get_executable._fetch_release_asset("owner/repo", "windows")
        finally:
            get_executable._open_url = original_open

        self.assertIsNone(asset)

    def test_os_keyword_covers_this_platform(self):
        system = platform.system()

        self.assertIn(system, get_executable._OS_KEYWORDS)

    def test_fetch_release_asset_matches_darwin_fastgmad_and_7zip(self):
        class FakeResponse(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        cases = (
            (
                "Mitra-88/fastgmad",
                "fastgmad-aarch64-apple-darwin-0.8.0-abc.zip",
            ),
            ("Mitra-88/7zip", "7z-macos-arm64.tar.gz"),
        )
        for repo, asset_name in cases:
            with self.subTest(asset=asset_name):
                body = (
                    __import__("json")
                    .dumps(
                        {
                            "assets": [
                                {
                                    "name": asset_name,
                                    "size": 10,
                                    "digest": "sha256:" + "a" * 64,
                                    "browser_download_url": "https://example/"
                                    + asset_name,
                                }
                            ]
                        }
                    )
                    .encode()
                )
                original = get_executable._open_url
                get_executable._open_url = lambda url, timeout, body=body: FakeResponse(
                    body
                )
                try:
                    asset = get_executable._fetch_release_asset(
                        repo, get_executable._OS_KEYWORDS["Darwin"]
                    )
                finally:
                    get_executable._open_url = original
                self.assertIsNotNone(asset)
                self.assertEqual(asset[0], "https://example/" + asset_name)

    def test_fetch_release_asset_rejects_bad_shapes(self):
        original = get_executable._open_url
        try:
            for body in (
                b"[]",
                b"null",
                b'{"assets": {}}',
                b'{"assets": [{"name": "Tool-windows.zip"}]}',
                (
                    b'{"assets": [{"name": "Tool-windows.zip", "size": true, '
                    b'"digest": "sha256:aa", "browser_download_url": "https://x"}]}'
                ),
            ):
                with self.subTest(body=body):
                    get_executable._open_url = lambda url, timeout, body=body: (
                        io.BytesIO(body)
                    )
                    self.assertIsNone(
                        get_executable._fetch_release_asset("owner/repo", "windows")
                    )
        finally:
            get_executable._open_url = original

    def test_download_retries_checksum_mismatch(self):
        payload = b"good-bundle"
        calls = []

        def fake_open(url, timeout):
            calls.append(url)
            if len(calls) == 1:
                return io.BytesIO(b"bad-bundle")
            return io.BytesIO(payload)

        temp_path = self.tmp / "download.bin"
        with mock.patch.object(get_executable, "_open_url", side_effect=fake_open):
            ok = get_executable._download_verified(
                "https://example/bundle.zip",
                "sha256",
                hashlib.sha256(payload).hexdigest(),
                len(payload),
                temp_path,
            )

        self.assertTrue(ok)
        self.assertEqual(len(calls), 2)
        self.assertEqual(temp_path.read_bytes(), payload)

    def test_download_local_open_error_does_not_contact_network(self):
        target_dir = self.tmp / "directory-instead-of-file"
        target_dir.mkdir()
        calls = []
        with mock.patch.object(
            get_executable,
            "_open_url",
            side_effect=lambda url, timeout: calls.append(url),
        ):
            ok = get_executable._download_verified(
                "https://example/bundle.zip",
                "sha256",
                "a" * 64,
                10,
                target_dir,
            )
        self.assertFalse(ok)
        self.assertEqual(calls, [])

    def test_extract_tool_handles_archive_runtime_error(self):
        archive = self._make_zip({FASTMAD_NAME: FAKE_EXE})
        with mock.patch.object(
            get_executable.zipfile.ZipFile,
            "open",
            side_effect=RuntimeError("encrypted"),
        ):
            ok = get_executable._extract_tool(archive, FASTMAD_NAME, self.tmp / "out")
        self.assertIsNone(ok)
        self.assertEqual(
            [path for path in self.tmp.iterdir() if path.name.endswith(".part")],
            [],
        )

    def test_recover_reports_extraction_error_not_missing_member(self):
        archive = self._make_zip({FASTMAD_NAME: FAKE_EXE})
        original_fetch = get_executable._fetch_release_asset
        original_download = get_executable._download_verified
        original_smoke = get_executable._startup_failure
        get_executable._fetch_release_asset = lambda repo, keyword, asset_prefix=None: (
            "https://example/bundle.zip",
            "sha256",
            "0" * 64,
            100,
        )
        get_executable._download_verified = (
            lambda url, algo, expected_hash, expected_size, temp_path, progress_factory=None: (
                shutil.copyfile(archive, temp_path) or True
            )
        )
        get_executable._startup_failure = lambda exe, tool=None: None
        try:
            with (
                mock.patch.object(
                    get_executable.zipfile.ZipFile,
                    "open",
                    side_effect=RuntimeError("encrypted"),
                ),
                self.assertLogs("workshop.executables", level="WARNING") as logs,
            ):
                recovered = get_executable._recover_missing_tools(
                    ["fastgmad"], self.tmp
                )
        finally:
            get_executable._fetch_release_asset = original_fetch
            get_executable._download_verified = original_download
            get_executable._startup_failure = original_smoke

        self.assertEqual(recovered, {})
        output = "\n".join(logs.output)
        self.assertIn("Could not extract", output)
        self.assertNotIn("did not contain", output)

    def test_extract_tool_uses_unique_temp_files(self):
        archive = self._make_zip({FASTMAD_NAME: FAKE_EXE})
        dest = self.tmp / "out"
        barrier = threading.Barrier(2)
        original_copy = get_executable.shutil.copyfileobj

        def synced_copy(source, target, *args, **kwargs):
            barrier.wait(timeout=5)
            return original_copy(source, target, *args, **kwargs)

        results = []
        errors = []

        def run():
            try:
                results.append(
                    get_executable._extract_tool(archive, FASTMAD_NAME, dest)
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        with mock.patch.object(
            get_executable.shutil, "copyfileobj", side_effect=synced_copy
        ):
            threads = [threading.Thread(target=run) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(results, [True, True])
        self.assertEqual(dest.read_bytes(), FAKE_EXE)

    def test_extract_tool_temp_creation_error_is_extraction_error(self):
        archive = self._make_zip({FASTMAD_NAME: FAKE_EXE})
        with mock.patch.object(
            get_executable.tempfile, "mkstemp", side_effect=OSError("disk full")
        ):
            result = get_executable._extract_tool(
                archive, FASTMAD_NAME, self.tmp / "out"
            )
        self.assertIsNone(result)

    def test_download_http_error_removes_temp_file(self):
        temp_path = self.tmp / "download.part"
        error = urllib.error.HTTPError(
            "https://example.invalid", 403, "Forbidden", hdrs=None, fp=None
        )
        with mock.patch.object(get_executable, "_open_url", side_effect=error):
            ok = get_executable._download_verified(
                "https://example.invalid/bundle.zip",
                "sha256",
                "0" * 64,
                10,
                temp_path,
            )
        self.assertFalse(ok)
        self.assertFalse(temp_path.exists())

    def test_recover_warns_when_failed_tool_cannot_be_removed(self):
        archive = self._make_zip({FASTMAD_NAME: FAKE_EXE})
        original_fetch = get_executable._fetch_release_asset
        original_download = get_executable._download_verified
        original_smoke = get_executable._startup_failure
        get_executable._fetch_release_asset = lambda repo, keyword, asset_prefix=None: (
            "https://example/bundle.zip",
            "sha256",
            "0" * 64,
            100,
        )
        get_executable._download_verified = (
            lambda url, algo, expected_hash, expected_size, temp_path, progress_factory=None: (
                shutil.copyfile(archive, temp_path) or True
            )
        )
        get_executable._startup_failure = lambda exe, tool=None: "boom"
        try:
            with (
                mock.patch.object(
                    Path, "unlink", side_effect=PermissionError("locked")
                ),
                self.assertLogs("workshop.executables", level="WARNING") as logs,
            ):
                recovered = get_executable._recover_missing_tools(
                    ["fastgmad"], self.tmp
                )
        finally:
            get_executable._fetch_release_asset = original_fetch
            get_executable._download_verified = original_download
            get_executable._startup_failure = original_smoke

        self.assertEqual(recovered, {})
        self.assertTrue((self.tmp / FASTMAD_NAME).exists())
        output = "\n".join(logs.output)
        self.assertIn("could not be removed", output)
        self.assertNotIn("and was removed", output)


class ToolResolutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wd-resolution-test-"))
        self._old_cwd = os.getcwd()
        os.chdir(self.tmp)

    def tearDown(self):
        os.chdir(self._old_cwd)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _locate_with(self, base_dir, meipass, names=None):
        original_base = get_executable._get_base_dir
        get_executable._get_base_dir = lambda: base_dir
        try:
            with mock.patch.object(sys, "_MEIPASS", str(meipass), create=True):
                if names is None:
                    return get_executable.locate_executables()
                return get_executable.locate_executables(names=names)
        finally:
            get_executable._get_base_dir = original_base

    def test_locate_executables_can_require_only_sevenzip(self):
        system = platform.system()
        exe_names = get_executable._executables_for(system)
        base_dir = self.tmp / "app"
        bundled = base_dir / "resources" / "bin" / system
        bundled.mkdir(parents=True)
        (bundled / exe_names["7z"]).write_bytes(b"7z")
        (bundled / get_executable._sevenzip_library_name(system)).write_bytes(b"lib")
        meipass = self.tmp / "meipass"

        found, missing, rows, _bin_dir = self._locate_with(
            base_dir, meipass, names=("7z",)
        )

        self.assertEqual(set(found), {"7z"})
        self.assertEqual(missing, [])
        self.assertEqual([row["name"] for row in rows], ["7z"])

    def test_archive_main_requests_only_sevenzip(self):
        calls = []

        def fake_ensure(names=None):
            calls.append(names)
            return {"7z": "unused"}

        with (
            mock.patch.object(extract_archives, "_warning_confirmed", True),
            mock.patch.object(
                extract_archives, "ensure_executable_paths", side_effect=fake_ensure
            ),
            mock.patch.object(
                extract_archives,
                "run_archive_extraction",
                return_value={"found": 0},
            ),
            mock.patch.object(extract_archives.ui, "render_archive_summary"),
        ):
            extract_archives.main()

        self.assertEqual(calls, [("7z",)])

    def test_bundled_meipass_fallback_when_missing_beside_exe(self):
        system = platform.system()
        exe_name = get_executable._executables_for(system)["fastgmad"]
        base_dir = self.tmp / "app"
        meipass = self.tmp / "meipass"
        (meipass / "resources" / "bin" / system).mkdir(parents=True)
        (meipass / "resources" / "bin" / system / exe_name).write_bytes(FAKE_EXE)

        found, missing, rows, _bin_dir = self._locate_with(base_dir, meipass)

        self.assertNotIn("fastgmad", missing)
        self.assertIn("7z", missing)
        self.assertEqual(
            found["fastgmad"], str(meipass / "resources" / "bin" / system / exe_name)
        )

        row = next(r for r in rows if r["name"] == "fastgmad")
        self.assertTrue(row["found"])
        self.assertEqual(
            row["path"],
            (base_dir / "resources" / "bin" / system / exe_name)
            .relative_to(base_dir)
            .as_posix(),
        )

    def test_beside_exe_wins_over_bundled(self):
        system = platform.system()
        exe_name = get_executable._executables_for(system)["fastgmad"]
        base_dir = self.tmp / "app"
        persistent = base_dir / "resources" / "bin" / system
        persistent.mkdir(parents=True)
        (persistent / exe_name).write_bytes(b"persistent")
        meipass = self.tmp / "meipass"
        (meipass / "resources" / "bin" / system).mkdir(parents=True)
        (meipass / "resources" / "bin" / system / exe_name).write_bytes(b"bundled")

        found, _missing, _rows, _bin_dir = self._locate_with(base_dir, meipass)

        self.assertEqual(found["fastgmad"], str(persistent / exe_name))

    def test_stale_side_copy_falls_back_to_bundled_copy(self):
        system = platform.system()
        names = get_executable._executables_for(system)
        base_dir = self.tmp / "app"
        persistent = base_dir / "resources" / "bin" / system
        persistent.mkdir(parents=True)
        meipass = self.tmp / "meipass"
        bundled = meipass / "resources" / "bin" / system
        bundled.mkdir(parents=True)
        for filename in names.values():
            (persistent / filename).write_bytes(b"stale")
            (bundled / filename).write_bytes(b"good")
        for root in (persistent, bundled):
            (root / get_executable._sevenzip_library_name(system)).write_bytes(b"lib")

        original_base = get_executable._get_base_dir
        get_executable._get_base_dir = lambda: base_dir

        def startup_failure(path, tool=None):
            if Path(path).is_relative_to(persistent):
                return "it stopped right away with exit code -4"
            return None

        try:
            with (
                mock.patch.object(sys, "_MEIPASS", str(meipass), create=True),
                mock.patch.object(
                    get_executable, "_startup_failure", side_effect=startup_failure
                ),
                mock.patch.object(get_executable, "prepare_executables"),
                mock.patch.object(get_executable.ui, "render_rule"),
                mock.patch.object(get_executable.ui, "render_tool_status"),
                mock.patch.object(get_executable.ui, "render_spacer"),
                mock.patch.object(get_executable.ui, "render_message"),
                mock.patch.object(
                    get_executable.ui, "render_cpu_requirement_panel"
                ) as panel,
                mock.patch.object(
                    get_executable.ui, "render_tool_failure_panel", create=True
                ),
                mock.patch.object(get_executable.ui, "prompt_absolute_paths") as prompt,
            ):
                found = get_executable.ensure_executable_paths()
        finally:
            get_executable._get_base_dir = original_base

        self.assertEqual(
            found,
            {name: str(bundled / filename) for name, filename in names.items()},
        )
        panel.assert_not_called()
        prompt.assert_not_called()

    def test_stale_side_copy_prepares_bundled_copy_before_smoke_test(self):
        system = platform.system()
        names = get_executable._executables_for(system)
        base_dir = self.tmp / "app"
        persistent = base_dir / "resources" / "bin" / system
        persistent.mkdir(parents=True)
        meipass = self.tmp / "meipass"
        bundled = meipass / "resources" / "bin" / system
        bundled.mkdir(parents=True)
        for filename in names.values():
            (persistent / filename).write_bytes(b"stale")
            (bundled / filename).write_bytes(b"good")
        for root in (persistent, bundled):
            (root / get_executable._sevenzip_library_name(system)).write_bytes(b"lib")

        prepared = set()

        def prepare(paths):
            prepared.update(str(path) for path in paths.values())

        def startup_failure(path, tool=None):
            if Path(path).is_relative_to(persistent):
                return "it stopped right away with exit code -4"
            if str(Path(path)) in prepared:
                return None
            return "it could not be started"

        original_base = get_executable._get_base_dir
        get_executable._get_base_dir = lambda: base_dir
        try:
            with (
                mock.patch.object(sys, "_MEIPASS", str(meipass), create=True),
                mock.patch.object(
                    get_executable, "_startup_failure", side_effect=startup_failure
                ),
                mock.patch.object(
                    get_executable, "prepare_executables", side_effect=prepare
                ),
                mock.patch.object(get_executable.ui, "render_rule"),
                mock.patch.object(get_executable.ui, "render_tool_status"),
                mock.patch.object(get_executable.ui, "render_spacer"),
                mock.patch.object(get_executable.ui, "render_message"),
                mock.patch.object(
                    get_executable.ui, "render_cpu_requirement_panel"
                ) as panel,
                mock.patch.object(
                    get_executable.ui, "render_tool_failure_panel", create=True
                ),
                mock.patch.object(get_executable.ui, "prompt_absolute_paths") as prompt,
            ):
                found = get_executable.ensure_executable_paths()
        finally:
            get_executable._get_base_dir = original_base

        self.assertEqual(
            found,
            {name: str(bundled / filename) for name, filename in names.items()},
        )
        panel.assert_not_called()
        prompt.assert_not_called()

    def test_bundled_dir_is_none_without_meipass(self):
        if hasattr(sys, "_MEIPASS"):
            self.skipTest("running inside a PyInstaller bundle")

        self.assertIsNone(get_executable._bundled_bin_dir(platform.system()))


class StartupCheckTests(unittest.TestCase):
    def _completed(self, returncode, stdout="", stderr=""):
        return mock.Mock(returncode=returncode, stdout=stdout, stderr=stderr)

    @staticmethod
    def _protocol(**overrides):
        return json.dumps({"v": 1, "report_v": 2, "version": "0.9.0", **overrides})

    @staticmethod
    def _bridge_protocol(**overrides):
        return json.dumps(
            {
                "v": 1,
                "tool": "7zbridge",
                "report_v": 1,
                "library_version": "26.07",
                **overrides,
            }
        )

    def test_bridge_protocol_passes(self):
        with mock.patch.object(
            get_executable,
            "run",
            return_value=self._completed(0, stdout=self._bridge_protocol()),
        ) as mocked:
            self.assertIsNone(get_executable._startup_failure("7zbridge"))
        self.assertEqual(mocked.call_args.args[0][1:], ["--protocol"])

    def test_fastgmad_protocol_passes(self):
        with mock.patch.object(
            get_executable,
            "run",
            return_value=self._completed(0, stdout=self._protocol()),
        ) as mocked:
            self.assertIsNone(get_executable._startup_failure("fastgmad"))
        self.assertEqual(mocked.call_args.args[0][1:], ["--protocol"])

    def test_fastgmad_protocol_rejects_old_or_malformed_output(self):
        cases = (
            self._completed(0, stdout="Fastgmad usage"),
            self._completed(0, stdout="[]"),
            self._completed(0, stdout=self._protocol(report_v=1)),
            self._completed(0, stdout=self._protocol(v=True)),
            self._completed(0, stdout=self._protocol(version=1)),
        )
        for result in cases:
            with self.subTest(stdout=result.stdout):
                with mock.patch.object(get_executable, "run", return_value=result):
                    reason = get_executable._startup_failure("fastgmad")
                self.assertIsNotNone(reason)

    def test_fastgmad_protocol_crash_reports_exit_code(self):
        with mock.patch.object(
            get_executable,
            "run",
            return_value=self._completed(-1073741795, stderr="crashed"),
        ):
            self.assertEqual(
                get_executable._startup_failure("fastgmad"),
                "it stopped right away with exit code -1073741795",
            )

    def test_wrong_bridge_output_does_not_pass(self):
        cases = (
            self._completed(0, stdout="not the right program"),
            self._completed(0, stdout="[]"),
            self._completed(0, stdout=self._bridge_protocol(report_v=2)),
            self._completed(0, stdout=self._bridge_protocol(v=True)),
            self._completed(0, stdout=self._bridge_protocol(library_version=None)),
        )
        for result in cases:
            with self.subTest(stdout=result.stdout):
                with mock.patch.object(get_executable, "run", return_value=result):
                    reason = get_executable._startup_failure("7zbridge")
                self.assertIsNotNone(reason)

    def test_silent_crash_reports_the_exit_code(self):
        with mock.patch.object(
            get_executable, "run", return_value=self._completed(-1073741795)
        ):
            self.assertEqual(
                get_executable._startup_failure("7zbridge"),
                "it stopped right away with exit code -1073741795",
            )

    def test_unstartable_binary_reports_its_own_reason(self):
        with mock.patch.object(get_executable, "run", side_effect=PermissionError):
            self.assertEqual(
                get_executable._startup_failure("7zbridge"),
                "it could not be started",
            )

    def test_timeout_reports_its_own_reason(self):
        seen = {}

        def fail(command, **kwargs):
            seen.update(kwargs)
            raise SubprocessError

        with mock.patch.object(get_executable, "run", side_effect=fail):
            self.assertEqual(
                get_executable._startup_failure("7zbridge"),
                "it did not finish starting up",
            )

        self.assertGreaterEqual(seen["timeout"], 15)


class ToolSetupTests(unittest.TestCase):
    located = (
        {"7z": "found/7zz"},
        [],
        [{"name": "7z", "path": "resources/bin/7zz", "found": True}],
        Path("resources") / "bin",
    )

    def _run_setup(self, startup_failure):
        with (
            mock.patch.object(
                get_executable, "locate_executables", return_value=self.located
            ),
            mock.patch.object(get_executable, "prepare_executables"),
            mock.patch.object(
                get_executable, "_startup_failure", return_value=startup_failure
            ),
            mock.patch.object(get_executable.ui, "render_rule"),
            mock.patch.object(get_executable.ui, "render_tool_status"),
            mock.patch.object(get_executable.ui, "render_spacer"),
            mock.patch.object(get_executable.ui, "render_message"),
            mock.patch.object(
                get_executable.ui, "render_cpu_requirement_panel"
            ) as self.panel,
            mock.patch.object(
                get_executable.ui, "render_tool_failure_panel", create=True
            ) as self.failure_panel,
            mock.patch.object(
                get_executable.ui,
                "prompt_absolute_paths",
                return_value={"7z": "mine/7zz"},
            ) as self.prompt,
        ):
            return get_executable.ensure_executable_paths()

    def test_runnable_tool_skips_the_prompt(self):
        found = self._run_setup(None)

        self.assertEqual(found, {"7z": "found/7zz"})
        self.panel.assert_not_called()
        self.prompt.assert_not_called()

    def test_unusable_tool_is_asked_for_again_by_path(self):
        reason = "it stopped right away with exit code -4"
        found = self._run_setup(reason)

        self.panel.assert_called_once_with({"7z": reason})
        self.prompt.assert_called_once_with(["7z"], validator=mock.ANY)
        self.assertEqual(found, {"7z": "mine/7zz"})

    def test_timeout_failure_uses_tool_failure_panel_not_cpu_panel(self):
        reason = "it did not finish starting up"
        found = self._run_setup(reason)

        self.panel.assert_not_called()
        self.failure_panel.assert_called_once_with({"7z": reason})
        self.prompt.assert_called_once_with(["7z"], validator=mock.ANY)
        self.assertEqual(found, {"7z": "mine/7zz"})


if __name__ == "__main__":
    unittest.main()
