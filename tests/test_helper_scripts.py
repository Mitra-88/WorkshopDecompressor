import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import freeze_tool_versions, run_fast_tests

SEVEN_ZIP_OUTPUT = '{"v":1,"tool":"7zbridge","report_v":1,"library_version":"26.07"}\n'
FASTMGMAD_OUTPUT = "Fastgmad 0.8.0\nProfile release\nBuilt 2026-12-29 04:51:20 UTC\n"


class FreezeToolVersionsTests(unittest.TestCase):
    def _run_main(self, fastgmad_result, seven_zip_result=None):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self._last_tmp = tmp

        def fake_run(command, **kwargs):
            binary = Path(command[0]).name.lower()
            if "7z" in binary:
                if seven_zip_result is not None:
                    return seven_zip_result(command, kwargs)
                return subprocess.CompletedProcess(command, 0, SEVEN_ZIP_OUTPUT, "")
            return fastgmad_result(command)

        versions = {"pyinstaller": "6.0.0", "rich": "15.0.0"}
        with (
            mock.patch.object(freeze_tool_versions, "ROOT", tmp),
            mock.patch.object(
                freeze_tool_versions.platform, "system", return_value="Windows"
            ),
            mock.patch.object(
                freeze_tool_versions.subprocess, "run", side_effect=fake_run
            ) as run,
            mock.patch.object(
                freeze_tool_versions.importlib.metadata,
                "version",
                side_effect=versions.__getitem__,
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            freeze_tool_versions.main()
        return (tmp / "build_tools.txt").read_text(encoding="utf-8"), run

    def test_main_records_normalized_7zip_and_fastgmad_version(self):
        def fastgmad_result(command):
            self.assertEqual(Path(command[0]).name, "fastgmad.exe")
            self.assertEqual(command[1], "--version")
            return subprocess.CompletedProcess(command, 0, FASTMGMAD_OUTPUT, "")

        content, _run = self._run_main(fastgmad_result)

        self.assertEqual(
            content,
            "PyInstaller 6.0.0\nRich 15.0.0\n7-Zip 26.07\nFastgmad 0.8.0\n",
        )

    def test_main_reports_unavailable_for_old_fastgmad_binary(self):
        def old_binary(command):
            return subprocess.CompletedProcess(
                command, 2, "", "EUnknown argument '--version'\n"
            )

        content, _run = self._run_main(old_binary)

        self.assertIn("Fastgmad N/A\n", content)

    def test_main_reports_unavailable_when_fastgmad_cannot_start(self):
        def missing(command):
            raise OSError("missing")

        content, _run = self._run_main(missing)

        self.assertIn("Fastgmad N/A\n", content)

    def test_main_reports_unavailable_when_sevenzip_times_out(self):
        seen = {}

        def timeout(command, kwargs):
            seen.update(kwargs)
            raise subprocess.TimeoutExpired(command, kwargs.get("timeout"))

        def fastgmad(command):
            return subprocess.CompletedProcess(command, 0, FASTMGMAD_OUTPUT, "")

        content, _run = self._run_main(fastgmad, seven_zip_result=timeout)

        self.assertIn("7-Zip N/A\n", content)
        self.assertEqual(seen.get("timeout"), 10)

    def test_main_reports_unavailable_when_sevenzip_cannot_start(self):
        def missing(_command, _kwargs):
            raise OSError("missing")

        def fastgmad(command):
            return subprocess.CompletedProcess(command, 0, FASTMGMAD_OUTPUT, "")

        content, _run = self._run_main(fastgmad, seven_zip_result=missing)

        self.assertIn("7-Zip N/A\n", content)

    def test_main_writes_build_date_metadata(self):
        def fastgmad(command):
            return subprocess.CompletedProcess(command, 0, FASTMGMAD_OUTPUT, "")

        self._run_main(fastgmad)

        text = (self._last_tmp / "build_date.txt").read_text(encoding="utf-8")
        self.assertRegex(
            text,
            r"^\d{4}-\d{2}-\d{2} \([A-Za-z]+, [A-Za-z]+ \d{2}\) UTC\n?$",
        )


class FastRunnerTests(unittest.TestCase):
    def test_main_moves_repo_paths_to_front_even_if_already_present(self):
        fake_loader = mock.Mock()
        fake_loader.loadTestsFromName.return_value = unittest.TestSuite(
            [unittest.FunctionTestCase(lambda: None)]
        )
        fake_runner = mock.Mock()
        fake_runner.return_value.run.return_value.wasSuccessful.return_value = True
        original_path = list(sys.path)

        try:
            sys.path[:] = ["/other", str(run_fast_tests.TEST_DIR)]
            with (
                mock.patch.object(
                    run_fast_tests, "fast_test_files", return_value=["test_shadow.py"]
                ),
                mock.patch.object(
                    run_fast_tests.unittest, "TestLoader", return_value=fake_loader
                ),
                mock.patch.object(
                    run_fast_tests.unittest, "TextTestRunner", fake_runner
                ),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                code = run_fast_tests.main()
            path_snapshot = list(sys.path)
        finally:
            sys.path[:] = original_path

        self.assertEqual(code, 0)
        self.assertEqual(
            path_snapshot[:2],
            [str(run_fast_tests.TEST_DIR), str(run_fast_tests.ROOT)],
        )
        self.assertEqual(path_snapshot.count(str(run_fast_tests.TEST_DIR)), 1)
        fake_loader.loadTestsFromName.assert_called_once_with("test_shadow")


if __name__ == "__main__":
    unittest.main()
