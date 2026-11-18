import json
import os
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

CORE_DIR = Path(__file__).resolve().parent.parent / "core"
sys.path.insert(0, str(CORE_DIR))

import extract_addons
import extract_archives
import utils
from utils import (
    app_version,
    build_date,
    extraction_workers,
    get_system_info,
    join_parts,
    run_sevenzip_extraction,
)

TEST_DIR = Path(__file__).resolve().parent
SYSTEM = platform.system()
SEVEN_ZIP = (
    TEST_DIR.parent / "Bin" / SYSTEM / ("7zz.exe" if SYSTEM == "Windows" else "7zz")
)


class SevenZipDetectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wd-7z-test-"))
        self._old_cwd = os.getcwd()
        os.chdir(self.tmp)

    def tearDown(self):
        os.chdir(self._old_cwd)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_sevenzip_warning_code_one_reports_warning(self):
        bin_copy = self.tmp / "Partial.bin"
        bin_copy.write_bytes(b"anything")
        (self.tmp / "Extracted-Bin").mkdir()

        original = extract_addons.run_sevenzip_extraction

        def fake_run(path, archive, output):
            (output / "file.txt").write_text("x")
            return True, "warning", 1, "some items had errors"

        extract_addons.run_sevenzip_extraction = fake_run
        try:
            outcome = extract_addons.extract_bin_file(bin_copy, "unused")
        finally:
            extract_addons.run_sevenzip_extraction = original

        self.assertTrue(outcome["success"])
        self.assertEqual(outcome["returncode"], 1)
        self.assertIn("7-Zip reported", outcome["warning"])
        self.assertIn("incomplete", outcome["warning"])

    def test_archive_warning_code_one_reports_warning(self):
        archive_copy = self.tmp / "Partial.zip"
        archive_copy.write_bytes(b"anything")
        (self.tmp / "Leftover").mkdir()

        original = extract_archives.run_sevenzip_extraction

        def fake_run(path, archive, output):
            (output / "file.txt").write_text("x")
            return True, "warning", 1, "some items had errors"

        extract_archives.run_sevenzip_extraction = fake_run
        try:
            outcome = extract_archives.extract_archive(
                archive_copy, self.tmp / "Leftover", "unused"
            )
        finally:
            extract_archives.run_sevenzip_extraction = original

        self.assertTrue(outcome["success"])
        self.assertIn("7-Zip reported", outcome["warning"])
        self.assertTrue((self.tmp / "Leftover" / "Partial.zip").exists())

    def test_legacy_bin_with_trailing_data_reports_success(self):
        bin_copy = self.tmp / "Legacy-Addon.bin"
        bin_copy.write_bytes((TEST_DIR / "Legacy-Addon.bin").read_bytes())

        outcome = extract_addons.extract_bin_file(bin_copy, str(SEVEN_ZIP))

        self.assertTrue(outcome["success"], outcome["error"])
        self.assertEqual(outcome["returncode"], 2)
        self.assertIn("7-Zip reported", outcome["warning"])
        extracted_dir = next(self.tmp.glob("Extracted-Bin*"))
        extracted_files = [p for p in extracted_dir.iterdir() if p.is_file()]
        self.assertTrue(extracted_files)
        self.assertTrue(all(p.stat().st_size > 0 for p in extracted_files))

    def test_garbage_bin_reports_failure(self):
        bin_copy = self.tmp / "Garbage.bin"
        bin_copy.write_bytes(b"definitely not an archive")

        outcome = extract_addons.extract_bin_file(bin_copy, str(SEVEN_ZIP))

        self.assertFalse(outcome["success"])
        self.assertTrue(outcome["error"])
        extracted_dir = next(self.tmp.glob("Extracted-Bin*"))
        self.assertFalse(any(extracted_dir.iterdir()))

    def test_regular_sevenzip_archive_succeeds(self):
        archive_copy = self.tmp / "Sample.7z"
        archive_copy.write_bytes((TEST_DIR / "Sample.7z").read_bytes())
        out_dir = self.tmp / "out"
        out_dir.mkdir()

        extracted, warning, returncode, _ = run_sevenzip_extraction(
            str(SEVEN_ZIP), archive_copy, out_dir
        )

        self.assertTrue(extracted)
        self.assertIsNone(warning)
        self.assertEqual(returncode, 0)

    def test_gma_extraction_still_works(self):
        fastgmad = (
            TEST_DIR.parent
            / "Bin"
            / SYSTEM
            / ("fastgmad.exe" if SYSTEM == "Windows" else "fastgmad")
        )
        gma_copy = self.tmp / "Modern-Addon.gma"
        gma_copy.write_bytes((TEST_DIR / "Modern-Addon.gma").read_bytes())

        outcome = extract_addons.extract_gma_file(gma_copy, str(fastgmad))

        self.assertTrue(outcome["success"], outcome["error"])
        self.assertEqual(outcome["returncode"], 0)

    def test_rar_routes_through_sevenzip(self):
        archive_copy = self.tmp / "Sample.rar"
        archive_copy.write_bytes((TEST_DIR / "Sample.rar").read_bytes())
        leftover = self.tmp / "Leftover"
        leftover.mkdir()

        outcome = extract_archives.extract_archive(
            archive_copy, leftover, str(SEVEN_ZIP)
        )

        self.assertTrue(outcome["success"], outcome["error"])
        extracted = [p for p in self.tmp.glob("Sample*/**/*") if p.is_file()]
        self.assertTrue(extracted)
        self.assertTrue((leftover / "Sample.rar").exists())

    def test_dotted_archive_name_gets_output_dir(self):
        archive_copy = self.tmp / "My.Addon.zip"
        archive_copy.write_bytes((TEST_DIR / "Sample.zip").read_bytes())
        leftover = self.tmp / "Leftover"
        leftover.mkdir()

        outcome = extract_archives.extract_archive(
            archive_copy, leftover, str(SEVEN_ZIP)
        )

        self.assertTrue(outcome["success"], outcome["error"])
        self.assertTrue(any(self.tmp.glob("My.Addon*/**")))

    def test_broken_archive_reports_failure(self):
        archive_copy = self.tmp / "Broken.7z"
        archive_copy.write_bytes(b"not an archive at all")
        leftover = self.tmp / "Leftover"
        leftover.mkdir()

        outcome = extract_archives.extract_archive(
            archive_copy, leftover, str(SEVEN_ZIP)
        )

        self.assertFalse(outcome["success"])
        self.assertTrue(outcome["error"])
        self.assertFalse((leftover / "Broken.7z").exists())

    def test_zip_and_tar_route_through_sevenzip(self):
        for name in ("Sample.zip", "Sample.tar"):
            archive_copy = self.tmp / name
            archive_copy.write_bytes((TEST_DIR / name).read_bytes())
            leftover = self.tmp / "Leftover"
            leftover.mkdir(exist_ok=True)

            outcome = extract_archives.extract_archive(
                archive_copy, leftover, str(SEVEN_ZIP)
            )

            self.assertTrue(outcome["success"], outcome["error"])
            self.assertTrue((leftover / name).exists())
            extracted = list(self.tmp.glob(f"{Path(name).stem}*/**/Sample.txt"))
            self.assertTrue(extracted, f"Sample.txt not extracted from {name}")

    def test_compound_tar_extracts_final_contents(self):
        for name in ("Sample.tar.gz", "Sample.tar.xz", "Sample.tar.bz2"):
            archive_copy = self.tmp / name
            archive_copy.write_bytes((TEST_DIR / name).read_bytes())
            leftover = self.tmp / "Leftover"
            leftover.mkdir(exist_ok=True)

            outcome = extract_archives.extract_archive(
                archive_copy, leftover, str(SEVEN_ZIP)
            )

            self.assertTrue(outcome["success"], outcome["error"])
            extracted = list(
                self.tmp.glob(f"{Path(name).stem.removesuffix('.tar')}*/**/Sample.txt")
            )
            self.assertTrue(extracted, f"Sample.txt not extracted from {name}")
            leftovers = list(leftover.glob("*.tar"))
            self.assertFalse(leftovers, f"intermediate tar left behind for {name}")

    def test_unwritable_output_folder_fails_fast(self):
        blocker = self.tmp / "Extracted-Addons"
        blocker.write_bytes(b"")
        (self.tmp / "Modern-Addon.gma").write_bytes(
            (TEST_DIR / "Modern-Addon.gma").read_bytes()
        )

        exec_paths = {
            "7z": str(SEVEN_ZIP),
            "fastgmad": str(
                TEST_DIR.parent
                / "Bin"
                / SYSTEM
                / ("fastgmad.exe" if SYSTEM == "Windows" else "fastgmad")
            ),
        }

        with self.assertRaises(RuntimeError) as ctx:
            extract_addons.run_addon_extraction(exec_paths)

        self.assertIn("Cannot write to the current folder", str(ctx.exception))

    def test_worker_count_stays_conservative(self):
        self.assertEqual(extraction_workers(16, cores=1), 1)
        self.assertEqual(extraction_workers(16, cores=2), 1)
        self.assertEqual(extraction_workers(16, cores=3), 1)
        self.assertEqual(extraction_workers(16, cores=4), 2)
        self.assertEqual(extraction_workers(16, cores=8), 6)
        self.assertEqual(extraction_workers(10, cores=128), 10)
        self.assertEqual(extraction_workers(16, cores=128), 16)

        prev = 0
        for cores in range(1, 129):
            threads = extraction_workers(16, cores=cores)
            self.assertGreaterEqual(threads, 1)
            self.assertLessEqual(threads, 16)
            self.assertLessEqual(threads, max(1, cores - 2))
            self.assertGreaterEqual(threads, prev)
            prev = threads


class SafeExtractionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wd-safe-test-"))
        self._old_cwd = os.getcwd()
        os.chdir(self.tmp)

    def tearDown(self):
        utils.strict_mode = False
        os.chdir(self._old_cwd)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _cut_tar_gz(self, percent):
        data = (TEST_DIR / "Sample.tar.gz").read_bytes()
        archive = self.tmp / f"Sample-{percent}.tar.gz"
        archive.write_bytes(data[: int(len(data) * percent / 100)])
        return archive

    def _make_zip(self, name, payloads, method=zipfile.ZIP_STORED):
        path = self.tmp / name
        with zipfile.ZipFile(path, "w", method) as bundle:
            for index, payload in enumerate(payloads):
                bundle.writestr(f"f{index}.bin", payload)
        return path

    def test_zip_central_directory_cut_is_a_warning(self):
        payloads = [b"x" * 100_000, b"y" * 100_000, b"z" * 100_000]
        archive = self._make_zip("cut-cd.zip", payloads, method=zipfile.ZIP_DEFLATED)
        raw = archive.read_bytes()
        archive.write_bytes(raw[: raw.index(b"PK\x01\x02")])
        leftover = self.tmp / "Leftover"
        leftover.mkdir()

        outcome = extract_archives.extract_archive(archive, leftover, str(SEVEN_ZIP))

        self.assertTrue(outcome["success"], outcome["error"])
        self.assertIn("cut off at the end", outcome["warning"])
        self.assertTrue((leftover / "cut-cd.zip").exists())

        out = self.tmp / "cut-cd"
        for index, payload in enumerate(payloads):
            self.assertEqual((out / f"f{index}.bin").read_bytes(), payload)

    def test_zip_cut_inside_second_file_fails_and_keeps_the_first(self):
        payloads = [b"x" * 100_000, b"y" * 100_000, b"z" * 100_000]
        archive = self._make_zip("cut-data.zip", payloads)
        raw = archive.read_bytes()
        archive.write_bytes(raw[: int(len(raw) * 0.6)])

        summary = extract_archives.run_archive_extraction(seven_zip_path=str(SEVEN_ZIP))

        self.assertEqual(summary["failed"], 1)
        reason = summary["failures"][0]["error"]
        self.assertIn('"f1.bin"', reason)
        self.assertIn("cut off", reason)

        failed = self.tmp / "Failed-Extracts"
        self.assertTrue((failed / "cut-data.zip").exists())
        self.assertEqual((failed / "cut-data" / "f0.bin").read_bytes(), payloads[0])

    def test_zip_flipped_data_fails_and_names_the_file(self):
        payloads = [b"x" * 100_000, b"y" * 100_000, b"z" * 100_000]
        archive = self._make_zip("flip.zip", payloads)
        raw = bytearray(archive.read_bytes())
        name_length, extra_length = struct.unpack_from("<HH", raw, 26)
        raw[30 + name_length + extra_length + 10] ^= 0xFF
        archive.write_bytes(raw)

        summary = extract_archives.run_archive_extraction(seven_zip_path=str(SEVEN_ZIP))

        self.assertEqual(summary["failed"], 1)
        reason = summary["failures"][0]["error"]
        self.assertIn('"f0.bin"', reason)
        self.assertIn("checksum", reason)

        out = self.tmp / "Failed-Extracts" / "flip"
        self.assertEqual((out / "f1.bin").read_bytes(), payloads[1])
        self.assertEqual((out / "f2.bin").read_bytes(), payloads[2])

    def test_tar_gz_cut_at_the_end_warns_and_cut_inside_data_fails(self):
        for percent in (85, 97):
            with self.subTest(percent=percent):
                archive = self._cut_tar_gz(percent)
                out = self.tmp / f"out-{percent}"
                out.mkdir()

                ok, kind, _, _ = run_sevenzip_extraction(str(SEVEN_ZIP), archive, out)

                self.assertTrue(ok)
                self.assertEqual(kind, "truncated")
                self.assertEqual((out / "Sample.txt").read_bytes(), b"Text")

        for percent in (55, 70):
            with self.subTest(percent=percent):
                archive = self._cut_tar_gz(percent)
                out = self.tmp / f"out-{percent}"
                out.mkdir()

                ok, kind, _, message = run_sevenzip_extraction(
                    str(SEVEN_ZIP), archive, out
                )

                self.assertFalse(ok)
                self.assertIsNone(kind)
                self.assertIn("damaged or incomplete", message)
                self.assertFalse((out / "Sample.txt").exists())

    def test_archive_warning_is_plain_words(self):
        archive = self._cut_tar_gz(85)
        leftover = self.tmp / "Leftover"
        leftover.mkdir()

        outcome = extract_archives.extract_archive(archive, leftover, str(SEVEN_ZIP))

        self.assertTrue(outcome["success"])
        self.assertIn("cut off at the end", outcome["warning"])

    def test_strict_mode_turns_a_warning_into_a_failure(self):
        archive = self._cut_tar_gz(85)
        leftover = self.tmp / "Leftover"
        leftover.mkdir()
        utils.strict_mode = True

        outcome = extract_archives.extract_archive(archive, leftover, str(SEVEN_ZIP))

        self.assertFalse(outcome["success"])
        self.assertIn("Strict mode", outcome["error"])

    def test_empty_stderr_is_a_failure(self):
        self.assertFalse(utils._is_fatal(0, ""))
        self.assertTrue(utils._is_fatal(1, ""))
        self.assertTrue(utils._is_fatal(2, ""))

    def test_legacy_bin_is_a_warning_not_a_failure(self):
        bin_copy = self.tmp / "Legacy-Addon.bin"
        bin_copy.write_bytes((TEST_DIR / "Legacy-Addon.bin").read_bytes())

        outcome = extract_addons.extract_bin_file(bin_copy, str(SEVEN_ZIP))

        self.assertTrue(outcome["success"], outcome["error"])
        self.assertIn("This is normal for legacy .bin addons", outcome["warning"])

    def test_failed_source_moves_to_failed_extracts_and_is_not_rescanned(self):
        for name in ("good.gma", "warned.gma", "bad.gma"):
            (self.tmp / name).write_bytes(b"GMAD")

        def fake_extract(gma_file, tool_path):
            name = Path(gma_file).name

            if name == "bad.gma":
                partial = Path("Extracted-Addons") / "Addon-Bad"
                partial.mkdir(parents=True, exist_ok=True)
                (partial / "partial.lua").write_text("x")
                return {
                    "file": Path(gma_file),
                    "success": False,
                    "returncode": 1,
                    "error": "the addon is broken",
                    "warning": None,
                    "partial": partial,
                }

            warning = "a checksum did not match" if name == "warned.gma" else None
            return {
                "file": Path(gma_file),
                "success": True,
                "returncode": 0,
                "error": None,
                "warning": warning,
                "partial": None,
            }

        original = extract_addons.extract_gma_file
        extract_addons.extract_gma_file = fake_extract
        try:
            summary = extract_addons.run_addon_extraction(
                {"7z": "unused", "fastgmad": "unused"}
            )
            second = extract_addons.run_addon_extraction(
                {"7z": "unused", "fastgmad": "unused"}
            )
        finally:
            extract_addons.extract_gma_file = original

        self.assertEqual(summary["succeeded"], 1)
        self.assertEqual(summary["warned"], 1)
        self.assertEqual(summary["failed"], 1)

        failed = self.tmp / "Failed-Extracts"
        self.assertTrue((failed / "bad.gma").exists())
        self.assertTrue((failed / "Addon-Bad" / "partial.lua").exists())

        log = (failed / "extraction-errors.log").read_text(encoding="utf-8")
        self.assertIn("bad.gma", log)
        self.assertIn("the addon is broken", log)

        self.assertFalse((self.tmp / "Leftover" / "bad.gma").exists())
        self.assertTrue((self.tmp / "Leftover" / "good.gma").exists())
        self.assertTrue((self.tmp / "Leftover" / "warned.gma").exists())

        self.assertEqual(second["gma_found"], 0)
        self.assertEqual(second["failed"], 0)

    def test_failed_gma_inside_extracted_bin_is_not_rescanned(self):
        bin_dir = self.tmp / "Extracted-Bin"
        bin_dir.mkdir()
        (bin_dir / "bad.gma").write_bytes(b"GMAD")

        def fake_extract(gma_file, tool_path):
            return {
                "file": Path(gma_file),
                "success": False,
                "returncode": 1,
                "error": "broken derived addon",
                "warning": None,
                "partial": None,
            }

        original = extract_addons.extract_gma_file
        extract_addons.extract_gma_file = fake_extract
        try:
            extract_addons.run_addon_extraction({"7z": "unused", "fastgmad": "unused"})
            second = extract_addons.run_addon_extraction(
                {"7z": "unused", "fastgmad": "unused"}
            )
        finally:
            extract_addons.extract_gma_file = original

        self.assertTrue((bin_dir / "Failed-Extracts" / "bad.gma").exists())
        self.assertEqual(second["gma_found"], 0)

    def test_failed_archive_moves_with_its_log_and_is_not_rescanned(self):
        (self.tmp / "Broken.zip").write_bytes(b"not an archive")

        summary = extract_archives.run_archive_extraction(seven_zip_path=str(SEVEN_ZIP))
        second = extract_archives.run_archive_extraction(seven_zip_path=str(SEVEN_ZIP))

        failed = self.tmp / "Failed-Extracts"
        self.assertTrue((failed / "Broken.zip").exists())
        self.assertFalse((self.tmp / "Leftover" / "Broken.zip").exists())
        self.assertIn(
            "Broken.zip",
            (failed / "extraction-errors.log").read_text(encoding="utf-8"),
        )
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(second["found"], 0)

    @staticmethod
    def _status(**fields):
        base = {
            "v": 1,
            "entries": 2,
            "bad_names": 0,
            "crc_checked": 2,
            "crc_mismatch": 0,
        }
        return json.dumps({**base, **fields})

    def _gma_outcome(self, returncode=0, stdout="", stderr=""):
        gma = self.tmp / "a.gma"
        gma.write_bytes(b"GMAD")

        def fake_run(command, **kwargs):
            return subprocess.CompletedProcess(command, returncode, stdout, stderr)

        original = extract_addons.run
        extract_addons.run = fake_run
        try:
            return extract_addons.extract_gma_file(gma, "unused")
        finally:
            extract_addons.run = original

    def test_fastgmad_status_line_outcomes(self):
        clean = self._gma_outcome(stdout=self._status())
        self.assertTrue(clean["success"])
        self.assertIsNone(clean["warning"])

        mismatch = self._gma_outcome(stdout=self._status(crc_mismatch=1))
        self.assertTrue(mismatch["success"])
        self.assertIn("did not match", mismatch["warning"])

        bad_names = self._gma_outcome(stdout=self._status(bad_names=1))
        self.assertTrue(bad_names["success"])
        self.assertIsNone(bad_names["warning"])

        empty = self._gma_outcome(stdout=self._status(entries=0, crc_checked=0))
        self.assertTrue(empty["success"])
        self.assertIsNone(empty["warning"])

        failed = self._gma_outcome(returncode=1, stderr="Einvalid GMA file")
        self.assertFalse(failed["success"])
        self.assertIn("invalid GMA file", failed["error"])

    def test_old_fastgmad_without_status_line_warns(self):
        cases = (
            "",
            "not json",
            "[]",
            self._status(v=2),
            json.dumps({"v": 1, "entries": 2}),
        )

        for stdout in cases:
            with self.subTest(stdout=stdout):
                outcome = self._gma_outcome(stdout=stdout)
                self.assertTrue(outcome["success"])
                self.assertIn("Checksums were not verified", outcome["warning"])

    def test_strict_mode_passes_strict_and_fails_a_crc_warning(self):
        utils.strict_mode = True
        seen = {}

        def fake_run(command, **kwargs):
            seen["command"] = command
            return subprocess.CompletedProcess(
                command, 0, self._status(crc_mismatch=1), ""
            )

        original = extract_addons.run
        extract_addons.run = fake_run
        try:
            with mock.patch.object(
                extract_addons, "_strict_supported", return_value=True
            ):
                gma = self.tmp / "a.gma"
                gma.write_bytes(b"GMAD")
                outcome = extract_addons.extract_gma_file(gma, "fastgmad")
        finally:
            extract_addons.run = original

        self.assertFalse(outcome["success"])
        self.assertIn("Strict mode", outcome["error"])
        self.assertIn("--strict", seen["command"])


class SystemInfoTests(unittest.TestCase):
    def test_join_parts_drops_empty_parts(self):
        self.assertEqual(join_parts("a", None, "", "b"), "a b")

    def test_system_info_is_clean_single_line(self):
        info = get_system_info()
        self.assertTrue(info)
        self.assertNotIn("  ", info)
        self.assertNotIn(chr(10), info)


class VersionIdentityTests(unittest.TestCase):
    def test_app_version_names_a_real_build(self):
        self.assertRegex(app_version, r"^v2\.9\.0 \((?:[0-9a-f]{7}|dev|release)\)$")

    def test_build_date_starts_with_a_date(self):
        self.assertRegex(build_date, r"^\d{4}-\d{2}-\d{2} \(")


if __name__ == "__main__":
    unittest.main()
