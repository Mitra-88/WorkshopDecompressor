import bz2
import gzip
import io
import json
import lzma
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import tomllib
import unittest
import warnings
import zipfile
import zlib
from pathlib import Path
from unittest import mock

from workshop_decompressor import cli, extract_addons, extract_archives, ui, utils
from workshop_decompressor.utils import (
    app_version,
    build_date,
    get_system_info,
    join_parts,
    run_sevenzip_extraction,
)

TEST_DIR = Path(__file__).resolve().parent
FIXTURE_DIR = TEST_DIR / "fixtures"
PROJECT_ROOT = TEST_DIR.parent
SYSTEM = platform.system()
SEVEN_ZIP = (
    PROJECT_ROOT
    / "resources"
    / "bin"
    / SYSTEM
    / ("7zbridge.exe" if SYSTEM == "Windows" else "7zbridge")
)
SEVEN_ZIP_CLI = (
    PROJECT_ROOT
    / "resources"
    / "bin"
    / SYSTEM
    / ("7zz.exe" if SYSTEM == "Windows" else "7zz")
)


def write_test_gma(path, files):
    """Write a GMA v3 file for (name, data, crc) tuples."""
    header = bytearray(
        b"GMAD"
        + bytes([3])
        + (0).to_bytes(8, "little")
        + (0).to_bytes(8, "little")
        + b"\x00"
    )
    header += b"Title\x00{}\x00Author\x00"
    header += (1).to_bytes(4, "little")
    for number, (name, data, crc) in enumerate(files, 1):
        header += number.to_bytes(4, "little")
        header += name.encode("utf-8") + b"\x00"
        header += len(data).to_bytes(8, "little")
        header += (crc & 0xFFFFFFFF).to_bytes(4, "little")
    header += (0).to_bytes(4, "little")
    Path(path).write_bytes(bytes(header) + b"".join(data for _, data, _ in files))


def gma_report(entries, **summary_overrides):
    """Build a fastgmad report dict from (name, data, crc) tuples plus overrides."""
    report_entries = []
    for index, item in enumerate(entries):
        name = item["name"]
        data = item["data"]
        crc = item.get("crc")
        report_entries.append(
            {
                "index": index,
                "path": item.get("path", name),
                "output": item.get("output", name),
                "declared_size": item.get("declared_size", len(data)),
                "written": item.get("written", len(data)),
                "crc_expected": item.get("crc_expected", crc or None),
                "crc_actual": item.get("crc_actual", crc or None),
                "crc_status": item.get("crc_status", "match" if crc else "unrecorded"),
                "status": item.get("status", "ok"),
            }
        )
    summary = {
        "entries": len(report_entries),
        "bad_names": sum(1 for item in report_entries if item["status"] == "bad_name"),
        "crc_checked": sum(
            1 for item in report_entries if item["crc_expected"] is not None
        ),
        "crc_mismatch": sum(
            1 for item in report_entries if item["crc_status"] == "mismatch"
        ),
    }
    summary.update(summary_overrides)
    return {"v": 2, "tool": "fastgmad", "entries": report_entries, "summary": summary}


class SevenZipDetectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wd-7z-test-"))
        self._old_cwd = os.getcwd()
        os.chdir(self.tmp)

    def tearDown(self):
        os.chdir(self._old_cwd)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_archive_warning_code_one_reports_warning(self):
        archive_copy = self.tmp / "Partial.zip"
        archive_copy.write_bytes(b"anything")
        (self.tmp / "Leftover").mkdir()

        original = extract_archives.run_sevenzip_extraction

        def fake_run(path, archive, output, threads=1):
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
        bin_copy.write_bytes((FIXTURE_DIR / "Legacy-Addon.bin").read_bytes())

        outcome = extract_addons.extract_bin_file(bin_copy)

        self.assertTrue(outcome["success"], outcome["error"])
        self.assertIsNone(outcome["returncode"])
        self.assertIsNone(outcome["warning"])
        extracted_dir = next(self.tmp.glob("Extracted-Bin*"))
        extracted_files = [p for p in extracted_dir.iterdir() if p.is_file()]
        self.assertEqual(len(extracted_files), 1)
        self.assertEqual(extracted_files[0].name, "Legacy-Addon")
        self.assertEqual(extracted_files[0].read_bytes()[:4], b"GMAD")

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
        archive_copy.write_bytes((FIXTURE_DIR / "Sample.7z").read_bytes())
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
            PROJECT_ROOT
            / "resources"
            / "bin"
            / SYSTEM
            / ("fastgmad.exe" if SYSTEM == "Windows" else "fastgmad")
        )
        gma_copy = self.tmp / "Modern-Addon.gma"
        gma_copy.write_bytes((FIXTURE_DIR / "Modern-Addon.gma").read_bytes())

        outcome = extract_addons.extract_gma_file(gma_copy, str(fastgmad))

        self.assertTrue(outcome["success"], outcome["error"])
        self.assertEqual(outcome["returncode"], 0)

    def test_rar_routes_through_sevenzip(self):
        archive_copy = self.tmp / "Sample.rar"
        archive_copy.write_bytes((FIXTURE_DIR / "Sample.rar").read_bytes())
        leftover = self.tmp / "Leftover"
        leftover.mkdir()

        outcome = extract_archives.extract_archive(
            archive_copy, leftover, str(SEVEN_ZIP)
        )

        self.assertTrue(outcome["success"], outcome["error"])
        extracted = [p for p in self.tmp.glob("Sample*/**/*") if p.is_file()]
        self.assertTrue(extracted)
        self.assertTrue((leftover / "Sample.rar").exists())

    def test_standalone_xz_and_bz2_are_extracted(self):
        payload = b"standalone archive payload\n" * 200
        xz = self.tmp / "note.xz"
        bz2_file = self.tmp / "other.bz2"
        xz.write_bytes(lzma.compress(payload))
        bz2_file.write_bytes(bz2.compress(payload))

        found = {path.name for path in extract_archives.find_archives()}
        self.assertIn("note.xz", found)
        self.assertIn("other.bz2", found)

        leftover = self.tmp / "Leftover"
        leftover.mkdir()
        for archive, output_name in ((xz, "note"), (bz2_file, "other")):
            outcome = extract_archives.extract_archive(
                archive, leftover, str(SEVEN_ZIP)
            )
            self.assertTrue(outcome["success"], outcome["error"])
            self.assertEqual(
                (self.tmp / output_name / output_name).read_bytes(), payload
            )
            self.assertTrue((leftover / archive.name).exists())

    def test_dotted_archive_name_gets_output_dir(self):
        archive_copy = self.tmp / "My.Addon.zip"
        archive_copy.write_bytes((FIXTURE_DIR / "Sample.zip").read_bytes())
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
            archive_copy.write_bytes((FIXTURE_DIR / name).read_bytes())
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
            archive_copy.write_bytes((FIXTURE_DIR / name).read_bytes())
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
            (FIXTURE_DIR / "Modern-Addon.gma").read_bytes()
        )

        exec_paths = {
            "7z": str(SEVEN_ZIP),
            "fastgmad": str(
                PROJECT_ROOT
                / "resources"
                / "bin"
                / SYSTEM
                / ("fastgmad.exe" if SYSTEM == "Windows" else "fastgmad")
            ),
        }

        with self.assertRaises(RuntimeError) as ctx:
            extract_addons.run_addon_extraction(exec_paths)

        self.assertIn("Cannot write to the current folder", str(ctx.exception))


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
        data = (FIXTURE_DIR / "Sample.tar.gz").read_bytes()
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
        archive = self._cut_tar_gz(97)
        out = self.tmp / "out-97"
        out.mkdir()
        ok, kind, _, _ = run_sevenzip_extraction(str(SEVEN_ZIP), archive, out)
        self.assertTrue(ok)
        self.assertEqual(kind, "truncated")
        self.assertEqual((out / "Sample.txt").read_bytes(), b"Text")

        for percent in (55, 70, 85):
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
                if percent != 85:
                    self.assertFalse((out / "Sample.txt").exists())

    def test_archive_warning_is_plain_words(self):
        archive = self._cut_tar_gz(97)
        leftover = self.tmp / "Leftover"
        leftover.mkdir()

        outcome = extract_archives.extract_archive(archive, leftover, str(SEVEN_ZIP))

        self.assertTrue(outcome["success"])
        self.assertIn("cut off at the end", outcome["warning"])

    def test_strict_mode_turns_a_warning_into_a_failure(self):
        archive = self._cut_tar_gz(97)
        leftover = self.tmp / "Leftover"
        leftover.mkdir()
        utils.strict_mode = True

        outcome = extract_archives.extract_archive(archive, leftover, str(SEVEN_ZIP))

        self.assertFalse(outcome["success"])
        self.assertIn("Strict mode", outcome["error"])

    def test_legacy_bin_trailing_data_is_a_quiet_success(self):
        bin_copy = self.tmp / "Legacy-Addon.bin"
        bin_copy.write_bytes((FIXTURE_DIR / "Legacy-Addon.bin").read_bytes())

        outcome = extract_addons.extract_bin_file(bin_copy)
        self.assertTrue(outcome["success"], outcome["error"])
        self.assertIsNone(outcome["warning"])

        utils.strict_mode = True
        strict_outcome = extract_addons.extract_bin_file(bin_copy)
        self.assertTrue(strict_outcome["success"], strict_outcome["error"])
        self.assertIsNone(strict_outcome["warning"])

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

    def _run_gma_report(
        self,
        report,
        files,
        *,
        returncode=0,
        stderr="",
        write_report=True,
        disk_data=None,
        seen=None,
    ):
        gma = self.tmp / "a.gma"
        write_test_gma(gma, files)
        disk_data = disk_data or {}

        def fake_run(command, **kwargs):
            if seen is not None:
                seen["command"] = command
            out = Path(command[command.index("-out") + 1])
            if write_report and isinstance(report, dict):
                for index, entry in enumerate(report.get("entries", [])):
                    if (
                        index >= len(files)
                        or not isinstance(entry, dict)
                        or "output" not in entry
                    ):
                        continue
                    data = disk_data.get(index, files[index][1])
                    target = out / entry["output"]
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
                (out / "addon.json").write_text("{}", encoding="utf-8")
            if write_report:
                report_path = Path(command[command.index("--report") + 1])
                if isinstance(report, str):
                    report_path.write_text(report, encoding="utf-8")
                else:
                    report_path.write_text(json.dumps(report), encoding="utf-8")
            return subprocess.CompletedProcess(command, returncode, "", stderr)

        original = extract_addons.run
        extract_addons.run = fake_run
        try:
            return extract_addons.extract_gma_file(gma, "fastgmad")
        finally:
            extract_addons.run = original

    def test_fastgmad_report_outcomes(self):
        data = b"hello"
        crc = zlib.crc32(data) & 0xFFFFFFFF
        files = [("a.txt", data, crc)]

        clean = self._run_gma_report(
            gma_report([{"name": "a.txt", "data": data, "crc": crc}]), files
        )
        self.assertTrue(clean["success"], clean["error"])
        self.assertIsNone(clean["warning"])

        bad = b"HELLO"
        bad_crc = zlib.crc32(bad) & 0xFFFFFFFF
        mismatch = self._run_gma_report(
            gma_report(
                [
                    {
                        "name": "a.txt",
                        "data": data,
                        "crc": crc,
                        "crc_actual": bad_crc,
                        "crc_status": "mismatch",
                    }
                ]
            ),
            files,
            disk_data={0: bad},
        )
        self.assertTrue(mismatch["success"], mismatch["error"])
        self.assertIn("did not match", mismatch["warning"])

        bad_names = self._run_gma_report(
            gma_report(
                [
                    {
                        "name": "../bad",
                        "path": "../bad",
                        "output": "badnames/0.unk",
                        "data": data,
                        "crc": 0,
                        "status": "bad_name",
                    }
                ]
            ),
            [("../bad", data, 0)],
        )
        self.assertTrue(bad_names["success"], bad_names["error"])
        self.assertIn("badnames/", bad_names["warning"])

        empty = self._run_gma_report(gma_report([]), [])
        self.assertTrue(empty["success"], empty["error"])
        self.assertIsNone(empty["warning"])

        failed = self._run_gma_report(
            gma_report([{"name": "a.txt", "data": data, "crc": crc}]),
            files,
            returncode=1,
            stderr="Einvalid GMA file",
        )
        self.assertFalse(failed["success"])
        self.assertIn("invalid GMA file", failed["error"])

    def test_missing_or_invalid_fastgmad_report_fails(self):
        data = b"hello"
        crc = zlib.crc32(data) & 0xFFFFFFFF
        files = [("a.txt", data, crc)]
        report = gma_report([{"name": "a.txt", "data": data, "crc": crc}])
        cases = [
            (False, report),
            (True, ""),
            (True, "not json"),
            (True, "[]"),
            (True, {**report, "v": 1}),
            (True, {**report, "entries": [{"index": 0}]}),
        ]
        for write_report, payload in cases:
            with self.subTest(write_report=write_report, payload=payload):
                outcome = self._run_gma_report(
                    payload, files, write_report=write_report
                )
                self.assertFalse(outcome["success"])
                self.assertIn("valid extraction report", outcome["error"])

    def test_verification_failure_is_reported(self):
        data = b"hello"
        crc = zlib.crc32(data) & 0xFFFFFFFF
        outcome = self._run_gma_report(
            gma_report([{"name": "a.txt", "data": data, "crc": crc}]),
            [("a.txt", data, crc)],
            disk_data={0: b"HELLO"},
        )

        self.assertFalse(outcome["success"])
        self.assertIn("could not be verified", outcome["error"])
        self.assertIn("verification_mismatch", outcome["error"])

    def test_strict_mode_passes_strict_and_fails_a_crc_warning(self):
        utils.strict_mode = True
        seen = {}
        data = b"hello"
        crc = zlib.crc32(data) & 0xFFFFFFFF
        bad = b"HELLO"
        bad_crc = zlib.crc32(bad) & 0xFFFFFFFF
        report = gma_report(
            [
                {
                    "name": "a.txt",
                    "data": data,
                    "crc": crc,
                    "crc_actual": bad_crc,
                    "crc_status": "mismatch",
                }
            ]
        )

        with mock.patch.object(extract_addons, "_strict_supported", return_value=True):
            outcome = self._run_gma_report(
                report,
                [("a.txt", data, crc)],
                disk_data={0: bad},
                seen=seen,
            )

        self.assertFalse(outcome["success"])
        self.assertIn("Strict mode", outcome["error"])
        self.assertIn("--strict", seen["command"])
        self.assertIn("--report", seen["command"])

    def test_addon_extraction_requires_only_fastgmad(self):
        summary = extract_addons.run_addon_extraction({"fastgmad": "unused"})

        self.assertEqual(summary["failed"], 0)
        with self.assertRaises(RuntimeError):
            extract_addons.run_addon_extraction({"7z": "unused"})


class RegressionFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wd-regression-test-"))
        self._old_cwd = os.getcwd()
        os.chdir(self.tmp)

    def tearDown(self):
        utils.strict_mode = False
        os.chdir(self._old_cwd)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_tar(self, name, members, format=tarfile.USTAR_FORMAT):
        path = self.tmp / name
        with tarfile.open(path, "w", format=format) as archive:
            for member in members:
                if isinstance(member, tuple):
                    arcname, data = member
                    info = tarfile.TarInfo(arcname)
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
                else:
                    archive.addfile(member)
        return path

    def test_truncated_tar_without_end_marker_fails(self):
        archive = self._make_tar(
            "two.tar", [("first.txt", b"A" * 100), ("second.txt", b"B" * 100)]
        )
        archive.write_bytes(archive.read_bytes()[:1024])
        out = self.tmp / "out"
        out.mkdir()

        ok, kind, _, message = run_sevenzip_extraction(str(SEVEN_ZIP), archive, out)

        self.assertFalse(ok)
        self.assertIsNone(kind)
        self.assertIn("damaged or incomplete", message)
        self.assertFalse(utils._tar_is_complete(archive, out))
        self.assertFalse((out / "second.txt").exists())

    def test_inner_tar_in_plain_tar_stays_a_member(self):
        inner = self._make_tar("inner.tar", [("inside.txt", b"inside")])
        outer = self.tmp / "outer.tar"
        with tarfile.open(outer, "w", format=tarfile.USTAR_FORMAT) as archive:
            archive.add(inner, arcname="payload.tar")
        out = self.tmp / "out"
        out.mkdir()

        ok, _, _, _ = run_sevenzip_extraction(str(SEVEN_ZIP), outer, out)

        self.assertTrue(ok)
        self.assertTrue((out / "payload.tar").is_file())
        self.assertFalse((out / "inside.txt").exists())

    def test_truncated_outer_tar_with_inner_tar_fails(self):
        inner = self._make_tar("inner.tar", [("inside.txt", b"inside")])
        outer = self.tmp / "outer.tar"
        with tarfile.open(outer, "w", format=tarfile.USTAR_FORMAT) as archive:
            archive.add(inner, arcname="payload.tar")
            info = tarfile.TarInfo("tail.txt")
            info.size = 5
            archive.addfile(info, io.BytesIO(b"tail!"))
        inner_padded = ((inner.stat().st_size + 511) // 512) * 512
        outer.write_bytes(outer.read_bytes()[: 512 + inner_padded])
        out = self.tmp / "out"
        out.mkdir()

        ok, kind, _, _ = run_sevenzip_extraction(str(SEVEN_ZIP), outer, out)

        self.assertFalse(ok)
        self.assertIsNone(kind)

    def test_gnu_longname_tar_is_accepted(self):
        long_name = "d" * 90 + "/" + "f" * 40 + ".txt"
        archive = self._make_tar(
            "long.tar", [(long_name, b"hello")], format=tarfile.GNU_FORMAT
        )
        out = self.tmp / "out"
        out.mkdir()

        ok, _, _, message = run_sevenzip_extraction(str(SEVEN_ZIP), archive, out)

        self.assertTrue(ok, message)
        self.assertEqual((out / long_name).read_bytes(), b"hello")

    def test_tar_dangerous_symlink_is_rejected(self):
        link = tarfile.TarInfo("evil_link")
        link.type = tarfile.SYMTYPE
        link.linkname = "../outside_target"
        archive = self._make_tar("link.tar", [("file.txt", b"ok"), link])
        out = self.tmp / "out"
        out.mkdir()

        ok, kind, _, _ = run_sevenzip_extraction(str(SEVEN_ZIP), archive, out)

        self.assertFalse(ok)
        self.assertIsNone(kind)

    def test_tar_symlink_entry_must_be_created_as_symlink(self):
        link = tarfile.TarInfo("link")
        link.type = tarfile.SYMTYPE
        link.linkname = "target.txt"
        archive = self._make_tar("safe-link.tar", [("target.txt", b"hello"), link])
        out = self.tmp / "out-safe-link"
        out.mkdir()

        ok, _kind, code, message = run_sevenzip_extraction(str(SEVEN_ZIP), archive, out)

        extracted = out / "link"
        if extracted.is_symlink():
            self.assertTrue(ok, (code, message))
        else:
            self.assertFalse(ok, (code, message, extracted.exists()))

    def test_tar_symlink_uses_link_directory_and_does_not_alias_target(self):
        link = tarfile.TarInfo("sub/link")
        link.type = tarfile.SYMTYPE
        link.linkname = "../top.txt"
        archive = self._make_tar(
            "safe-relative-link.tar", [("top.txt", b"hello"), link]
        )
        out = self.tmp / "out-safe-relative-link"
        (out / "sub").mkdir(parents=True)
        (out / "top.txt").write_bytes(b"hello")
        link_path = out / "sub" / "link"
        original_resolve = Path.resolve
        original_is_symlink = Path.is_symlink
        original_readlink = os.readlink

        def fake_resolve(path, *args, **kwargs):
            if path == link_path:
                return (out / "top.txt").resolve()
            return original_resolve(path, *args, **kwargs)

        def fake_is_symlink(path):
            if path == link_path:
                return True
            return original_is_symlink(path)

        def fake_readlink(path):
            if Path(path) == link_path:
                return "../top.txt"
            return original_readlink(path)

        with (
            mock.patch.object(Path, "resolve", fake_resolve),
            mock.patch.object(Path, "is_symlink", fake_is_symlink),
            mock.patch.object(utils.os, "readlink", fake_readlink),
        ):
            self.assertTrue(utils._tar_is_complete(archive, out))

    def test_bridge_process_failure_fails(self):
        archive = self._make_tar("fatal.tar", [("f.txt", b"hello")])
        out = self.tmp / "out-fatal-tar"
        out.mkdir()
        with mock.patch.object(
            utils,
            "_run_bridge_once",
            return_value=(
                None,
                None,
                2,
                "7zbridge exited with code 2 without a valid report.",
            ),
        ):
            ok, kind, code, message = run_sevenzip_extraction(
                str(SEVEN_ZIP), archive, out
            )
        self.assertFalse(ok)
        self.assertIsNone(kind)
        self.assertEqual(code, 2)
        self.assertIn("without a valid report", message)

    def test_missing_bridge_report_fails(self):
        archive = self.tmp / "fatal.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as bundle:
            bundle.writestr("f.txt", b"hello")
        out = self.tmp / "out-fatal-zip"
        out.mkdir()
        with mock.patch.object(
            utils,
            "_run_bridge_once",
            return_value=(
                None,
                None,
                0,
                "7zbridge did not write a valid extraction report. missing",
            ),
        ):
            ok, kind, code, message = run_sevenzip_extraction(
                str(SEVEN_ZIP), archive, out
            )
        self.assertFalse(ok)
        self.assertIsNone(kind)
        self.assertEqual(code, 0)
        self.assertIn("valid extraction report", message)

    def test_streamed_zip_entry_checks_extracted_output(self):
        class Unseekable(io.RawIOBase):
            def __init__(self):
                self.buf = bytearray()

            def writable(self):
                return True

            def write(self, data):
                self.buf.extend(data)
                return len(data)

            def tell(self):
                return len(self.buf)

            def seekable(self):
                return False

        raw = Unseekable()
        archive = self.tmp / "stream.zip"
        with zipfile.ZipFile(raw, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr("f0.bin", b"X" * 1000)
        archive.write_bytes(bytes(raw.buf))
        out = self.tmp / "out"
        out.mkdir()

        ok, _, code, _ = run_sevenzip_extraction(str(SEVEN_ZIP), archive, out)
        self.assertTrue(ok, code)
        self.assertEqual(utils._zip_verdict(archive, out), ("ok", None))

        (out / "f0.bin").unlink()
        state, _reason = utils._zip_verdict(archive, out)
        self.assertEqual(state, "damaged")

    def test_archive_name_starting_with_dash_is_extracted(self):
        archive = self.tmp / "-x.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("a.txt", "hello")
        leftover = self.tmp / "Leftover"
        leftover.mkdir()

        outcome = extract_archives.extract_archive(
            Path("-x.zip"), leftover, str(SEVEN_ZIP)
        )

        self.assertTrue(outcome["success"], outcome["error"])
        self.assertEqual((self.tmp / "-x" / "a.txt").read_text(), "hello")

    def test_remove_empty_directories_preserves_unrelated_and_links(self):
        backup = self.tmp / "backup"
        backup.mkdir()
        preserved = utils.existing_empty_directories(self.tmp)
        created = self.tmp / "created"
        created.mkdir()
        external = Path(tempfile.mkdtemp(prefix="wd-external-target-"))
        self.addCleanup(shutil.rmtree, external, True)
        (external / "empty_sub").mkdir()
        link = self.tmp / "link"
        try:
            if platform.system() == "Windows":
                subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(link), str(external)],
                    check=True,
                    capture_output=True,
                )
            else:
                os.symlink(external, link, target_is_directory=True)
            has_link = True
        except OSError, subprocess.SubprocessError:
            has_link = False

        deleted = utils.remove_empty_directories(self.tmp, preserve=preserved)

        self.assertEqual(deleted, 1)
        self.assertTrue(backup.exists())
        self.assertFalse(created.exists())
        self.assertTrue(self.tmp.exists())
        if has_link:
            self.assertTrue((external / "empty_sub").exists())
            self.assertTrue(link.exists())

    def test_excluded_directory_matching_is_case_insensitive(self):
        (self.tmp / "leftover").mkdir()
        (self.tmp / "leftover" / "a.gma").write_bytes(b"GMAD")
        (self.tmp / "leftover" / "archive.zip").write_bytes(b"x")
        with mock.patch.object(utils.platform, "system", return_value="Windows"):
            self.assertTrue(utils.is_excluded_directory("leftover"))
            self.assertEqual(
                extract_addons.find_files_with_extension(".gma", self.tmp), []
            )
            self.assertEqual(extract_archives.find_archives(self.tmp), [])

    def test_extension_fixer_checks_target_and_gma_magic(self):
        (self.tmp / "Addon.gma").write_bytes(b"original")
        (self.tmp / "Addon").write_bytes(b"GMADnew")
        failures = []

        renamed = extract_addons.add_extension_to_files_without_format(
            failures=failures
        )

        self.assertEqual(renamed, 0)
        self.assertEqual((self.tmp / "Addon.gma").read_bytes(), b"original")
        self.assertEqual((self.tmp / "Addon").read_bytes(), b"GMADnew")
        self.assertEqual(len(failures), 1)

        (self.tmp / "Addon.gma").unlink()
        self.assertEqual(extract_addons.add_extension_to_files_without_format(), 1)
        self.assertTrue((self.tmp / "Addon.gma").exists())

        (self.tmp / "Data").write_bytes(b"not a gma")
        (self.tmp / "LICENSE").write_bytes(b"MIT")
        (self.tmp / ".git").mkdir()
        (self.tmp / ".git" / "HEAD").write_bytes(b"ref: refs/heads/main")
        self.assertEqual(extract_addons.add_extension_to_files_without_format(), 0)
        self.assertFalse((self.tmp / "Data.gma").exists())
        self.assertFalse((self.tmp / "LICENSE.gma").exists())
        self.assertTrue((self.tmp / ".git" / "HEAD").exists())

    def test_fastgmad_reason_prefers_error_line(self):
        self.assertEqual(
            extract_addons._fastgmad_reason(
                "WEntry name is bad\nEGMA is truncated\n", 1
            ),
            "GMA is truncated",
        )
        self.assertEqual(
            extract_addons._fastgmad_reason("Wonly warning\n", 1),
            "only warning",
        )
        self.assertEqual(
            extract_addons._fastgmad_reason("", 3), "it exited with code 3"
        )

    def test_fastgmad_reason_ignores_indented_injected_error_line(self):
        self.assertEqual(
            extract_addons._fastgmad_reason(
                "WEntry name 'x\n Eforged'\nEGMA is truncated\n", 1
            ),
            "GMA is truncated",
        )

    def test_fastgmad_reason_ignores_unprefixed_injected_error_line(self):
        self.assertEqual(
            extract_addons._fastgmad_reason(
                "WEntry name 'x\nEforged'\nEGMA is truncated\n", 1
            ),
            "GMA is truncated",
        )

    def test_dotted_stem_gma_file_keeps_its_dotted_name(self):
        (self.tmp / "My.Addon").write_bytes(b"GMADrest")
        (self.tmp / "Already.gma").write_bytes(b"GMADrest")

        renamed = extract_addons.add_extension_to_files_without_format()

        self.assertEqual(renamed, 1)
        self.assertTrue((self.tmp / "My.Addon.gma").is_file())
        self.assertFalse((self.tmp / "My.Addon").exists())
        self.assertTrue((self.tmp / "Already.gma").is_file())

    def test_existing_leftover_file_fails_before_extraction(self):
        (self.tmp / "Leftover").write_text("not a directory", encoding="utf-8")

        with self.assertRaises(RuntimeError) as caught:
            extract_addons.run_addon_extraction({"7z": "unused", "fastgmad": "unused"})

        self.assertIn("Cannot write to the current folder", str(caught.exception))
        self.assertFalse((self.tmp / "Extracted-Addons").exists())

    def test_unwritable_extracted_addons_fails_during_preparation(self):
        (self.tmp / "Extracted-Addons").mkdir()

        with (
            mock.patch.object(Path, "touch", side_effect=PermissionError("denied")),
            self.assertRaises(RuntimeError) as caught,
        ):
            extract_addons.run_addon_extraction({"7z": "unused", "fastgmad": "unused"})

        self.assertIn("Cannot write to the current folder", str(caught.exception))

    def test_gma_output_directory_error_is_not_reported_as_tool_failure(self):
        gma = self.tmp / "a.gma"
        gma.write_bytes(b"GMAD")
        with mock.patch.object(Path, "mkdir", side_effect=PermissionError("denied")):
            outcome = extract_addons.extract_gma_file(gma, "fastgmad")

        self.assertFalse(outcome["success"])
        self.assertIn("Could not create output folder", outcome["error"])
        self.assertNotIn("Could not run fastgmad", outcome["error"])

    def test_failed_early_gma_removes_empty_partial_directory(self):
        empty = self.tmp / "Extracted-Addons" / "Addon"
        empty.mkdir(parents=True)
        source = self.tmp / "bad.gma"
        source.write_bytes(b"GMAD")

        utils.record_failure(source, empty, "bad header")

        self.assertFalse(empty.exists())
        self.assertTrue((self.tmp / "Failed-Extracts" / "bad.gma").is_file())

    def test_strict_probe_is_bounded_and_does_not_cache_timeout(self):
        path = "probe-fastgmad-timeout-case"
        extract_addons._strict_probe_cache.pop(path, None)
        calls = []

        def fake_run(command, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return subprocess.CompletedProcess(command, 2, "", "usage --strict")

        with mock.patch.object(extract_addons, "run", side_effect=fake_run):
            self.assertFalse(extract_addons._strict_supported(path))
            self.assertTrue(extract_addons._strict_supported(path))
            self.assertTrue(extract_addons._strict_supported(path))

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["stdin"], subprocess.DEVNULL)
        self.assertEqual(calls[0]["timeout"], 20)

    def test_extract_gma_unexpected_exception_keeps_partial_path(self):
        gma = self.tmp / "a.gma"
        gma.write_bytes(b"GMAD")
        with mock.patch.object(extract_addons, "run", side_effect=RuntimeError("boom")):
            outcome = extract_addons.extract_gma_file(gma, "fastgmad")

        self.assertFalse(outcome["success"])
        self.assertIn("boom", outcome["error"])
        self.assertIsNotNone(outcome["partial"])
        self.assertTrue(Path(outcome["partial"]).is_dir())

    def test_move_failure_is_reported_in_summary(self):
        (self.tmp / "a.gma").write_bytes(b"GMAD")

        def success(file, tool):
            return {
                "file": Path(file),
                "success": True,
                "returncode": 0,
                "error": None,
                "warning": None,
                "partial": None,
            }

        with (
            mock.patch.object(extract_addons, "extract_gma_file", side_effect=success),
            mock.patch.object(
                extract_addons, "move", side_effect=OSError("file is locked")
            ),
        ):
            summary = extract_addons.run_addon_extraction(
                {"7z": "unused", "fastgmad": "unused"}
            )

        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["succeeded"], 0)
        self.assertEqual(summary["warned"], 0)
        self.assertEqual(len(summary["failures"]), 1)
        self.assertEqual(summary["failures"][0]["file"], Path("a.gma"))
        self.assertIn("Could not move", summary["failures"][0]["error"])

    def test_move_failure_supersedes_extraction_warning_in_counts(self):
        (self.tmp / "a.gma").write_bytes(b"GMAD")

        def warned(file, tool):
            return {
                "file": Path(file),
                "success": True,
                "returncode": 0,
                "error": None,
                "warning": "checksum mismatch",
                "partial": None,
            }

        with (
            mock.patch.object(extract_addons, "extract_gma_file", side_effect=warned),
            mock.patch.object(
                extract_addons, "move", side_effect=OSError("file is locked")
            ),
        ):
            summary = extract_addons.run_addon_extraction(
                {"7z": "unused", "fastgmad": "unused"}
            )

        self.assertEqual(summary["succeeded"], 0)
        self.assertEqual(summary["warned"], 0)
        self.assertEqual(summary["failed"], 1)

    def test_concurrent_same_name_archives_keep_both_leftovers(self):
        for subdir in ("a", "b"):
            (self.tmp / subdir).mkdir()
            (self.tmp / subdir / "same.zip").write_bytes(b"x")
        leftover = self.tmp / "Leftover"
        leftover.mkdir()
        barrier = threading.Barrier(2)

        def fake_run(path, archive, output, threads=1):
            (output / "file.txt").write_text("x")
            barrier.wait(timeout=5)
            return True, None, 0, ""

        results = []

        def worker(path):
            results.append(extract_archives.extract_archive(path, leftover, "unused"))

        with mock.patch.object(
            extract_archives, "run_sevenzip_extraction", side_effect=fake_run
        ):
            threads = [
                threading.Thread(target=worker, args=(self.tmp / sub / "same.zip",))
                for sub in ("a", "b")
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)

        self.assertEqual([item["success"] for item in results], [True, True])
        self.assertEqual(
            sorted(path.name for path in leftover.iterdir()),
            ["same-1.zip", "same.zip"],
        )

    def test_invalid_or_truncated_zip_signatures_fail(self):
        cases = (
            ("empty.zip", b""),
            ("eocd-stub.zip", b"PK\x05\x06"),
            ("central-stub.zip", b"PK\x01\x02"),
        )
        for name, payload in cases:
            with self.subTest(name=name):
                archive = self.tmp / name
                archive.write_bytes(payload)
                out = self.tmp / f"out-{name}"
                out.mkdir()
                ok, _kind, _code, _message = run_sevenzip_extraction(
                    str(SEVEN_ZIP), archive, out
                )
                self.assertFalse(ok)

    def test_padded_zip_stub_headers_fail(self):
        with zipfile.ZipFile(self.tmp / "real.zip", "w", zipfile.ZIP_STORED) as bundle:
            bundle.writestr("a.txt", b"hello")
        real = (self.tmp / "real.zip").read_bytes()
        central = real.index(b"PK\x01\x02")
        cases = (
            ("central46.zip", b"PK\x01\x02" + b"\x00" * 42),
            (
                "bogus-eocd.zip",
                b"PK\x05\x06" + struct.pack("<HHHHIIH", 0, 0, 5, 5, 999, 123, 0),
            ),
            ("local-central-stub.zip", real[:central] + b"PK\x01\x02" + b"\x00" * 42),
        )
        for name, payload in cases:
            with self.subTest(name=name):
                archive = self.tmp / name
                archive.write_bytes(payload)
                out = self.tmp / f"out-{name}"
                out.mkdir()
                ok, kind, code, message = run_sevenzip_extraction(
                    str(SEVEN_ZIP), archive, out
                )
                self.assertFalse(ok, (kind, code, message))

    def test_record_failure_reports_quarantine_failure(self):
        source = self.tmp / "bad.gma"
        source.write_bytes(b"GMAD")
        (self.tmp / "Failed-Extracts").write_text("blocker", encoding="utf-8")

        result = utils.record_failure(source, None, "bad header")

        self.assertFalse(result["quarantined"])
        self.assertTrue(result["errors"])
        self.assertTrue(source.exists())

    def test_record_failure_avoids_log_name_collision(self):
        source = self.tmp / "extraction-errors.log.zip"
        source.write_bytes(b"GMAD")
        partial = self.tmp / "extraction-errors.log"
        partial.mkdir()
        (partial / "x.txt").write_text("x", encoding="utf-8")

        result = utils.record_failure(source, partial, "bad archive")

        failed = self.tmp / "Failed-Extracts"
        self.assertTrue(result["quarantined"])
        self.assertEqual(result["errors"], [])
        self.assertTrue((failed / "extraction-errors.log").is_file())
        self.assertTrue((failed / "extraction-errors.log.files" / "x.txt").is_file())

    def test_failed_bin_partial_output_is_not_rescanned(self):
        (self.tmp / "broken.bin").write_bytes(b"bad")
        (self.tmp / "Failed-Extracts").write_text("blocker", encoding="utf-8")

        def fail_bin(bin_file, tool):
            partial = Path("Extracted-Bin")
            partial.mkdir()
            (partial / "nested.gma").write_bytes(b"GMAD")
            return {
                "file": Path(bin_file),
                "success": False,
                "returncode": 2,
                "error": "bad bin",
                "partial": partial,
            }

        with mock.patch.object(
            extract_addons, "extract_bin_file", side_effect=fail_bin
        ):
            summary = extract_addons.run_addon_extraction(
                {"7z": "unused", "fastgmad": "unused"}
            )

        self.assertEqual(summary["gma_found"], 0, summary)
        self.assertEqual(summary["failed"], 1)
        self.assertIn("Could not", summary["failures"][0]["error"])

    def test_hidden_addon_paths_are_skipped_consistently(self):
        hidden = self.tmp / ".hidden"
        hidden.mkdir()
        (hidden / "a.gma").write_bytes(b"GMAD")
        (hidden / "b").write_bytes(b"GMAD")

        self.assertEqual(extract_addons.find_files_with_extension(".gma", self.tmp), [])
        self.assertEqual(extract_addons.add_extension_to_files_without_format(), 0)
        self.assertTrue((hidden / "b").is_file())
        self.assertFalse((hidden / "b.gma").exists())

    def test_hidden_archive_paths_are_skipped(self):
        (self.tmp / "keep.zip").write_bytes(b"x")
        (self.tmp / ".hidden.zip").write_bytes(b"x")
        hidden = self.tmp / ".hidden"
        hidden.mkdir()
        (hidden / "nested.zip").write_bytes(b"x")

        self.assertEqual(
            extract_archives.find_archives(self.tmp),
            [self.tmp / "keep.zip"],
        )

    def test_symlinked_addon_directory_is_not_discovered(self):
        target = self.tmp / "real"
        target.mkdir()
        link = self.tmp / "thing.gma"
        try:
            if platform.system() == "Windows":
                subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                    check=True,
                    capture_output=True,
                )
            else:
                os.symlink(target, link, target_is_directory=True)
        except (OSError, subprocess.SubprocessError) as exc:
            self.skipTest(f"cannot create directory link: {exc}")

        self.assertEqual(extract_addons.find_files_with_extension(".gma", self.tmp), [])

    def test_symlinked_archive_directory_is_not_discovered(self):
        target = self.tmp / "real"
        target.mkdir()
        link = self.tmp / "thing.zip"
        try:
            if platform.system() == "Windows":
                subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                    check=True,
                    capture_output=True,
                )
            else:
                os.symlink(target, link, target_is_directory=True)
        except (OSError, subprocess.SubprocessError) as exc:
            self.skipTest(f"cannot create directory link: {exc}")

        self.assertEqual(extract_archives.find_archives(self.tmp), [])

    def test_archive_output_skips_dangling_symlink(self):
        link = self.tmp / "dangling"
        try:
            if platform.system() == "Windows":
                target = self.tmp / "gone"
                target.mkdir()
                subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                    check=True,
                    capture_output=True,
                )
                target.rmdir()
            else:
                os.symlink(self.tmp / "gone", link)
        except (OSError, subprocess.SubprocessError) as exc:
            self.skipTest(f"cannot create dangling link: {exc}")
        archive = self.tmp / "dangling.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as bundle:
            bundle.writestr("a.txt", b"hello")
        leftover = self.tmp / "Leftover"
        leftover.mkdir()

        outcome = extract_archives.extract_archive(archive, leftover, str(SEVEN_ZIP))

        self.assertTrue(outcome["success"], outcome["error"])
        self.assertTrue((self.tmp / "dangling-1" / "a.txt").is_file())

    def test_archive_cancellation_prevents_leftover_move(self):
        self.addCleanup(utils.reset_cancel)
        archive = self.tmp / "cancel.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as bundle:
            bundle.writestr("a.txt", b"hello")
        leftover = self.tmp / "Leftover"
        leftover.mkdir()

        def fake_extract(_tool, _archive, output_dir, threads=1):
            (Path(output_dir) / "a.txt").write_text("hello", encoding="utf-8")
            utils.cancel_running_processes()
            return True, None, 0, ""

        with mock.patch.object(
            extract_archives, "run_sevenzip_extraction", side_effect=fake_extract
        ):
            outcome = extract_archives.extract_archive(
                archive, leftover, str(SEVEN_ZIP)
            )

        self.assertFalse(outcome["success"])
        self.assertTrue(archive.exists())
        self.assertFalse((leftover / archive.name).exists())

    def test_archive_validation_stops_when_cancelled(self):
        self.addCleanup(utils.reset_cancel)
        archive = self.tmp / "cancelled.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as bundle:
            bundle.writestr("a.txt", b"hello")
        out = self.tmp / "out-cancelled"
        out.mkdir()
        utils.cancel_running_processes()

        with self.assertRaises(utils.OperationCancelled):
            utils._zip_verdict(archive, out)

    def test_reservations_reset_between_archive_runs(self):
        for attempt in range(2):
            archive = self.tmp / "a.zip"
            with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as bundle:
                bundle.writestr("a.txt", b"hello")
            summary = extract_archives.run_archive_extraction(
                seven_zip_path=str(SEVEN_ZIP)
            )
            self.assertEqual(summary["failed"], 0, summary)
            self.assertTrue((self.tmp / "a" / "a.txt").is_file())
            if attempt == 0:
                shutil.rmtree(self.tmp / "a")
                (self.tmp / "Leftover" / "a.zip").unlink()

    def test_empty_zip_with_valid_eocd_is_accepted(self):
        archive = self.tmp / "empty-valid.zip"
        archive.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
        out = self.tmp / "out-empty-valid"
        out.mkdir()

        ok, kind, code, message = run_sevenzip_extraction(str(SEVEN_ZIP), archive, out)
        self.assertTrue(ok, (kind, code, message))

    def test_tar_with_only_dot_directory_is_valid(self):
        archive = self.tmp / "dot-dir.tar"
        with tarfile.open(archive, "w") as bundle:
            info = tarfile.TarInfo("./")
            info.type = tarfile.DIRTYPE
            bundle.addfile(info)
        out = self.tmp / "out-dot-dir"
        out.mkdir()

        ok, kind, code, message = run_sevenzip_extraction(str(SEVEN_ZIP), archive, out)
        self.assertTrue(ok, (kind, code, message))

    def test_truncated_gnu_sparse_header_fails_cleanly(self):
        header = bytearray(512)
        header[:1] = b"x"
        header[100:108] = b"0000644\0"
        header[108:116] = b"0000000\0"
        header[116:124] = b"0000000\0"
        header[124:136] = b"00000000000\0"
        header[136:148] = b"00000000000\0"
        header[148:156] = b"        "
        header[156:157] = b"S"
        header[257:263] = b"ustar\0"
        header[263:265] = b"00"
        header[482] = 1
        header[148:156] = f"{sum(header):06o}\0 ".encode()
        archive = self.tmp / "sparse.tar"
        archive.write_bytes(bytes(header))
        out = self.tmp / "out-sparse"
        out.mkdir()

        self.assertFalse(utils._tar_is_complete(archive, out))
        ok, kind, _code, _message = run_sevenzip_extraction(
            str(SEVEN_ZIP), archive, out
        )
        self.assertFalse(ok, kind)

    def test_stored_zip_with_data_descriptor_is_validated_locally(self):
        class Unseekable(io.RawIOBase):
            def __init__(self):
                self.buf = bytearray()

            def writable(self):
                return True

            def write(self, data):
                self.buf.extend(data)
                return len(data)

            def tell(self):
                return len(self.buf)

            def seekable(self):
                return False

        raw = Unseekable()
        with zipfile.ZipFile(raw, "w", compression=zipfile.ZIP_STORED) as bundle:
            bundle.writestr("f0.txt", b"hello")
        archive = self.tmp / "stored-dd.zip"
        archive.write_bytes(bytes(raw.buf))
        out = self.tmp / "out-stored-dd"
        out.mkdir()

        ok, _kind, code, message = run_sevenzip_extraction(str(SEVEN_ZIP), archive, out)
        self.assertTrue(ok, (code, message))
        self.assertEqual(utils._zip_verdict(archive, out), ("ok", None))

        payload = bytearray(bytes(raw.buf))
        index = payload.index(b"hello")
        payload[index] = ord("H")
        corrupt = self.tmp / "stored-dd-bad.zip"
        corrupt.write_bytes(bytes(payload))
        out_bad = self.tmp / "out-stored-bad"
        out_bad.mkdir()
        state, _reason = utils._zip_verdict(corrupt, out_bad)
        self.assertEqual(state, "damaged")
        self.assertFalse(run_sevenzip_extraction(str(SEVEN_ZIP), corrupt, out_bad)[0])

    def test_zip_unicode_path_extra_field_is_used_by_validator(self):
        archive = self.tmp / "unicode-extra.zip"
        original = b"placeholder.txt"
        unicode_name = "\u00e9.txt".encode("utf-8")
        extra = (
            struct.pack(
                "<HHBI",
                0x7075,
                1 + 4 + len(unicode_name),
                1,
                zlib.crc32(original) & 0xFFFFFFFF,
            )
            + unicode_name
        )
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as bundle:
            info = zipfile.ZipInfo(original.decode("ascii"))
            info.extra = extra
            bundle.writestr(info, b"hello")
        out = self.tmp / "out-unicode-extra"
        out.mkdir()

        ok, kind, code, message = run_sevenzip_extraction(str(SEVEN_ZIP), archive, out)
        self.assertTrue(ok, (kind, code, message))
        self.assertEqual((out / "\u00e9.txt").read_text(), "hello")

    def test_path_key_normalizes_macos_case_and_unicode(self):
        with mock.patch.object(utils.platform, "system", return_value="Darwin"):
            self.assertEqual(
                utils._path_key("caf\u00e9.txt"),
                utils._path_key("CAFE\u0301.TXT"),
            )

    def test_zip_zero_length_entry_is_checked_after_extraction(self):
        archive = self.tmp / "empty-entry.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as bundle:
            bundle.writestr("empty.txt", b"")
        out = self.tmp / "out-empty-entry"
        out.mkdir()

        ok, _kind, _code, message = run_sevenzip_extraction(
            str(SEVEN_ZIP), archive, out
        )
        self.assertTrue(ok, message)
        (out / "empty.txt").unlink()

        state, _reason = utils._zip_verdict(archive, out)
        self.assertEqual(state, "damaged")

    def test_duplicate_tar_members_use_last_occurrence(self):
        archive = self._make_tar(
            "duplicate.tar", [("f.txt", b"abc"), ("f.txt", b"abcdefg")]
        )
        out = self.tmp / "out-duplicate-tar"
        out.mkdir()

        ok, _kind, _code, message = run_sevenzip_extraction(
            str(SEVEN_ZIP), archive, out
        )

        self.assertTrue(ok, message)
        self.assertEqual((out / "f.txt").read_bytes(), b"abcdefg")

    def test_duplicate_zip_members_use_last_occurrence(self):
        archive = self.tmp / "duplicate.zip"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as bundle:
                bundle.writestr("f.txt", b"abc")
                bundle.writestr("f.txt", b"abcdefg")
        out = self.tmp / "out-duplicate-zip"
        out.mkdir()

        ok, _kind, _code, message = run_sevenzip_extraction(
            str(SEVEN_ZIP), archive, out
        )

        self.assertTrue(ok, message)
        self.assertEqual((out / "f.txt").read_bytes(), b"abcdefg")

    def test_tar_hard_link_to_missing_target_fails(self):
        link = tarfile.TarInfo("b.txt")
        link.type = tarfile.LNKTYPE
        link.linkname = "missing.txt"
        archive = self._make_tar("missing-link.tar", [("a.txt", b"ok"), link])
        out = self.tmp / "out-missing-link"
        out.mkdir()

        ok, _kind, _code, _message = run_sevenzip_extraction(
            str(SEVEN_ZIP), archive, out
        )

        self.assertFalse(ok)

    def test_empty_tar_and_tar_gz_are_valid(self):
        empty_tar = self.tmp / "empty.tar"
        with tarfile.open(empty_tar, "w"):
            pass
        empty_tar_gz = self.tmp / "empty.tar.gz"
        with tarfile.open(empty_tar_gz, "w:gz"):
            pass
        for archive in (empty_tar, empty_tar_gz):
            with self.subTest(archive=archive.name):
                out = self.tmp / f"out-{archive.name}"
                out.mkdir()
                ok, _kind, _code, message = run_sevenzip_extraction(
                    str(SEVEN_ZIP), archive, out
                )
                self.assertTrue(ok, message)

    def test_unique_name_preserves_known_suffixes_and_appends_for_dotted_dirs(self):
        (self.tmp / "My.Addon").mkdir()
        (self.tmp / "foo.tar.gz").write_bytes(b"x")

        dotted = utils.unique_name(Path("My.Addon"))
        compound = utils.unique_name(Path("foo.tar.gz"))

        self.assertEqual(dotted.name, "My.Addon-1")
        self.assertEqual(compound.name, "foo-1.tar.gz")

    def test_archive_in_subdirectory_extracts_beside_source(self):
        source_dir = self.tmp / "pack"
        source_dir.mkdir()
        archive = source_dir / "Addon.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as bundle:
            bundle.writestr("a.txt", b"hello")
        leftover = self.tmp / "Leftover"
        leftover.mkdir()

        outcome = extract_archives.extract_archive(archive, leftover, str(SEVEN_ZIP))

        self.assertTrue(outcome["success"], outcome["error"])
        self.assertEqual((source_dir / "Addon" / "a.txt").read_bytes(), b"hello")
        self.assertFalse((self.tmp / "Addon").exists())
        self.assertTrue((leftover / "Addon.zip").is_file())

    def test_archive_named_failed_extracts_avoids_quarantine_folder(self):
        archive = self.tmp / "Failed-Extracts.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as bundle:
            bundle.writestr("a.txt", b"hello")
        leftover = self.tmp / "Leftover"
        leftover.mkdir()

        outcome = extract_archives.extract_archive(archive, leftover, str(SEVEN_ZIP))

        self.assertTrue(outcome["success"], outcome["error"])
        self.assertTrue((self.tmp / "Failed-Extracts-1" / "a.txt").is_file())
        self.assertFalse((self.tmp / "Failed-Extracts").exists())

    def test_empty_directories_created_by_successful_archive_are_preserved(self):
        archive = self.tmp / "empty-dirs.tar"
        info = tarfile.TarInfo("empty")
        info.type = tarfile.DIRTYPE
        with tarfile.open(archive, "w") as bundle:
            bundle.addfile(info)

        summary = extract_archives.run_archive_extraction(seven_zip_path=str(SEVEN_ZIP))

        self.assertEqual(summary["failed"], 0, summary)
        self.assertTrue((self.tmp / "empty-dirs" / "empty").is_dir())

    def test_relative_existing_path_is_rejected_by_path_prompt_validation(self):
        (self.tmp / "local-tool.exe").write_bytes(b"MZ")

        error = ui._invalid_path_message("local-tool.exe")

        self.assertIsNotNone(error)
        self.assertIn("absolute", error.lower())

    def test_unknown_bytes_before_zip_central_directory_fall_back(self):
        archive = self.tmp / "gap.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as bundle:
            bundle.writestr("a.txt", b"hello")
        raw = bytearray(archive.read_bytes())
        eocd = raw.rfind(b"PK\x05\x06")
        _cd_size, cd_off = struct.unpack_from("<II", raw, eocd + 12)
        record = b"PK\x06\x08" + struct.pack("<I", 4) + b"TEST"
        updated = raw[:cd_off] + record + raw[cd_off:]
        new_eocd = eocd + len(record)
        struct.pack_into("<I", updated, new_eocd + 16, cd_off + len(record))
        archive.write_bytes(updated)
        out = self.tmp / "out-gap"
        out.mkdir()

        ok, _kind, _code, message = run_sevenzip_extraction(
            str(SEVEN_ZIP), archive, out
        )
        self.assertTrue(ok, message)
        self.assertEqual((out / "a.txt").read_bytes(), b"hello")
        self.assertIsNone(utils._zip_verdict(archive, out))

    def test_valid_zip64_archive_extracts(self):
        data = b"hello"
        crc = zlib.crc32(data) & 0xFFFFFFFF
        name = b"a.txt"
        local = (
            struct.pack(
                "<4sHHHHHIIIHH",
                b"PK\x03\x04",
                20,
                0,
                0,
                0,
                0,
                crc,
                len(data),
                len(data),
                len(name),
                0,
            )
            + name
        )
        cd_offset = len(local) + len(data)
        central = (
            struct.pack(
                "<4s6H3I5H2I",
                b"PK\x01\x02",
                20,
                20,
                0,
                0,
                0,
                0,
                crc,
                len(data),
                len(data),
                len(name),
                0,
                0,
                0,
                0,
                0,
                0,
            )
            + name
        )
        z64_offset = cd_offset + len(central)
        z64 = struct.pack(
            "<4sQHHIIQQQQ",
            b"PK\x06\x06",
            44,
            45,
            45,
            0,
            0,
            1,
            1,
            len(central),
            cd_offset,
        )
        locator = struct.pack("<4sIQI", b"PK\x06\x07", 0, z64_offset, 1)
        eocd = struct.pack(
            "<4sHHHHIIH", b"PK\x05\x06", 0, 0, 1, 1, len(central), cd_offset, 0
        )
        archive = self.tmp / "z64.zip"
        archive.write_bytes(local + data + central + z64 + locator + eocd)
        out = self.tmp / "out-z64"
        out.mkdir()

        ok, _kind, _code, message = run_sevenzip_extraction(
            str(SEVEN_ZIP), archive, out
        )
        self.assertTrue(ok, message)
        self.assertEqual((out / "a.txt").read_bytes(), data)
        self.assertIsNone(utils._zip_verdict(archive, out))

    def test_empty_7z_archive_is_valid(self):
        (self.tmp / "dummy.txt").write_text("x", encoding="utf-8")
        result = subprocess.run(
            [str(SEVEN_ZIP_CLI), "a", "empty.7z", "-x!dummy.txt"],
            cwd=self.tmp,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        (self.tmp / "dummy.txt").unlink()
        archive = self.tmp / "empty.7z"
        out = self.tmp / "out-empty-7z"
        out.mkdir()

        ok, _kind, _code, message = run_sevenzip_extraction(
            str(SEVEN_ZIP), archive, out
        )
        self.assertTrue(ok, message)

    def test_unsigned_stored_data_descriptor_is_accepted(self):
        data = b"hello"
        crc = zlib.crc32(data) & 0xFFFFFFFF
        name = b"a.txt"
        local = (
            struct.pack(
                "<4sHHHHHIIIHH",
                b"PK\x03\x04",
                20,
                0x0008,
                0,
                0,
                0,
                0,
                0,
                0,
                len(name),
                0,
            )
            + name
        )
        descriptor = struct.pack("<III", crc, len(data), len(data))
        cd_offset = len(local) + len(data) + len(descriptor)
        central = (
            struct.pack(
                "<4s6H3I5H2I",
                b"PK\x01\x02",
                20,
                20,
                0x0008,
                0,
                0,
                0,
                crc,
                len(data),
                len(data),
                len(name),
                0,
                0,
                0,
                0,
                0,
                0,
            )
            + name
        )
        eocd = struct.pack(
            "<4sHHHHIIH", b"PK\x05\x06", 0, 0, 1, 1, len(central), cd_offset, 0
        )
        archive = self.tmp / "unsigned-descriptor.zip"
        archive.write_bytes(local + data + descriptor + central + eocd)
        out = self.tmp / "out-unsigned"
        out.mkdir()

        ok, _kind, _code, message = run_sevenzip_extraction(
            str(SEVEN_ZIP), archive, out
        )
        self.assertTrue(ok, message)
        self.assertEqual((out / "a.txt").read_bytes(), data)
        self.assertIsNone(utils._zip_verdict(archive, out))

    @unittest.skipUnless(
        platform.system() == "Windows", "7-Zip sanitization is Windows-specific"
    )
    def test_windows_sanitized_entry_names_are_accepted(self):
        archive_zip = self.tmp / "sanitize.zip"
        with zipfile.ZipFile(archive_zip, "w", zipfile.ZIP_STORED) as bundle:
            bundle.writestr("a?b.txt", b"hello")
        archive_tar = self.tmp / "sanitize.tar"
        with tarfile.open(archive_tar, "w") as bundle:
            info = tarfile.TarInfo("a?b.txt")
            info.size = 5
            bundle.addfile(info, io.BytesIO(b"hello"))
        for archive in (archive_zip, archive_tar):
            with self.subTest(archive=archive.name):
                out = self.tmp / f"out-{archive.name}"
                out.mkdir()
                ok, _kind, _code, message = run_sevenzip_extraction(
                    str(SEVEN_ZIP), archive, out
                )
                self.assertTrue(ok, message)
                self.assertEqual((out / "a_b.txt").read_bytes(), b"hello")

    def test_zip_symlink_entry_is_validated_or_reports_7zip_error(self):
        archive = self.tmp / "symlink.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as bundle:
            link = zipfile.ZipInfo("link")
            link.create_system = 3
            link.external_attr = 0o120777 << 16
            bundle.writestr(link, "target.txt")
            bundle.writestr("target.txt", b"hello")
        out = self.tmp / "out-symlink"
        out.mkdir()

        ok, kind, code, message = run_sevenzip_extraction(str(SEVEN_ZIP), archive, out)
        if platform.system() == "Windows":
            self.assertFalse(ok)
            self.assertIn("link", message.lower())
        else:
            self.assertTrue(ok, (kind, code, message))
            self.assertTrue((out / "link").is_symlink())

    def test_zip_central_validation_checks_cancellation(self):
        self.addCleanup(utils.reset_cancel)
        archive = self.tmp / "cancel-central.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as bundle:
            bundle.writestr("a.txt", b"hello")
        raw = archive.read_bytes()
        central = raw.index(b"PK\x01\x02")

        class TriggerArchive:
            def __init__(self, data):
                self.data = data
                self.pos = 0
                self.triggered = False

            def seek(self, offset):
                self.pos = offset

            def read(self, size):
                if size == 46 and not self.triggered:
                    self.triggered = True
                    utils.cancel_running_processes()
                chunk = self.data[self.pos : self.pos + size]
                self.pos += len(chunk)
                return chunk

        with self.assertRaises(utils.OperationCancelled):
            utils._zip_central_result(TriggerArchive(raw), len(raw), central, 1)

    def test_zip_finish_validation_checks_cancellation(self):
        self.addCleanup(utils.reset_cancel)
        archive = self.tmp / "cancel-finish.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as bundle:
            bundle.writestr("a.txt", b"hello")
        raw = archive.read_bytes()
        out = self.tmp / "out-cancel-finish"
        out.mkdir()

        def fake_central(*_args, **_kwargs):
            utils.cancel_running_processes()
            return True

        with (
            mock.patch.object(utils, "_zip_central_result", side_effect=fake_central),
            open(archive, "rb") as handle,
            self.assertRaises(utils.OperationCancelled),
        ):
            utils._zip_scan(handle, len(raw), out.resolve())

    def test_tar_symlink_shadowed_by_directory_duplicate_is_rejected(self):
        link = tarfile.TarInfo("d")
        link.type = tarfile.SYMTYPE
        link.linkname = ".."
        directory = tarfile.TarInfo("d/")
        directory.type = tarfile.DIRTYPE
        archive = self._make_tar("shadow.tar", [link, directory])
        out = self.tmp / "out-shadow"
        (out / "d").mkdir(parents=True)

        self.assertFalse(utils._tar_is_complete(archive, out))

    def test_compound_tar_member_named_like_inner_tar(self):
        payload = b"member-payload"
        inner = self.tmp / "foo.tar"
        with tarfile.open(inner, "w") as bundle:
            info = tarfile.TarInfo("foo.tar")
            info.size = len(payload)
            bundle.addfile(info, io.BytesIO(payload))
        archive = self.tmp / "foo.tar.gz"
        with open(inner, "rb") as source, gzip.open(archive, "wb") as target:
            shutil.copyfileobj(source, target)
        inner.unlink()
        out = self.tmp / "out-compound"
        out.mkdir()

        ok, _kind, _code, message = run_sevenzip_extraction(
            str(SEVEN_ZIP), archive, out
        )
        self.assertTrue(ok, message)
        self.assertEqual((out / "foo.tar").read_bytes(), payload)

    def test_record_failure_handles_surrogate_filename(self):
        source = self.tmp / "bad\udcff.gma"
        try:
            source.write_bytes(b"GMAD")
        except OSError as exc:
            self.skipTest(f"cannot create surrogate filename: {exc}")
        result = utils.record_failure(source, None, "boom")

        self.assertNotIn("Could not write the failure log", " ".join(result["errors"]))
        log = self.tmp / "Failed-Extracts" / "extraction-errors.log"
        self.assertTrue(log.is_file())
        self.assertIn("bad\\udcff.gma", log.read_text(encoding="utf-8"))

    def test_record_failure_avoids_case_insensitive_log_collision(self):
        source = self.tmp / "Extraction-Errors.LOG.zip"
        source.write_bytes(b"x")
        partial = self.tmp / "Extraction-Errors.LOG"
        partial.mkdir()
        (partial / "x.txt").write_text("x", encoding="utf-8")

        with mock.patch.object(utils.platform, "system", return_value="Windows"):
            result = utils.record_failure(source, partial, "bad archive")

        failed = self.tmp / "Failed-Extracts"
        self.assertEqual(result["errors"], [])
        self.assertTrue((failed / "extraction-errors.log").is_file())
        self.assertTrue((failed / "extraction-errors.log.files" / "x.txt").is_file())

    def test_record_failure_reports_empty_partial_rmdir_failure(self):
        source = self.tmp / "bad.gma"
        source.write_bytes(b"GMAD")
        partial = self.tmp / "Extracted-Addons" / "Addon"
        partial.mkdir(parents=True)

        with mock.patch.object(Path, "rmdir", side_effect=PermissionError("locked")):
            result = utils.record_failure(source, partial, "bad header")

        self.assertTrue(result["errors"])
        self.assertTrue(partial.exists())

    def test_bin_output_directory_error_is_not_reported_as_7zip_failure(self):
        bin_file = self.tmp / "a.bin"
        bin_file.write_bytes(b"x")

        with mock.patch.object(Path, "mkdir", side_effect=PermissionError("denied")):
            outcome = extract_addons.extract_bin_file(bin_file, "unused")

        self.assertFalse(outcome["success"])
        self.assertIn("Could not create output folder", outcome["error"])
        self.assertNotIn("Could not run 7-Zip", outcome["error"])

    @unittest.skipUnless(
        platform.system() == "Windows", "trailing-dot names collapse on Windows"
    )
    def test_windows_archive_stem_with_trailing_dot_avoids_excluded_folder(self):
        archive = self.tmp / "Failed-Extracts..zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as bundle:
            bundle.writestr("a.txt", b"hello")
        leftover = self.tmp / "Leftover"
        leftover.mkdir()

        outcome = extract_archives.extract_archive(archive, leftover, str(SEVEN_ZIP))

        self.assertTrue(outcome["success"], outcome["error"])
        self.assertTrue((self.tmp / "Failed-Extracts-1" / "a.txt").is_file())
        self.assertFalse((self.tmp / "Failed-Extracts").exists())

    def test_failed_archive_partial_keeps_empty_directories_when_quarantine_fails(self):
        archive = self.tmp / "bad.tar"
        with tarfile.open(archive, "w") as bundle:
            directory = tarfile.TarInfo("empty")
            directory.type = tarfile.DIRTYPE
            bundle.addfile(directory)
            file_info = tarfile.TarInfo("a.txt")
            file_info.size = 5
            bundle.addfile(file_info, io.BytesIO(b"hello"))
        archive.write_bytes(archive.read_bytes()[:2048])
        (self.tmp / "Failed-Extracts").write_text("blocker", encoding="utf-8")

        summary = extract_archives.run_archive_extraction(seven_zip_path=str(SEVEN_ZIP))

        self.assertEqual(summary["failed"], 1)
        self.assertTrue((self.tmp / "bad" / "empty").is_dir())

    def test_archive_run_checks_writability_before_extracting(self):
        (self.tmp / "Leftover").mkdir()
        archive = self.tmp / "a.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as bundle:
            bundle.writestr("a.txt", b"hello")

        with (
            mock.patch.object(Path, "touch", side_effect=PermissionError("denied")),
            self.assertRaises(RuntimeError) as caught,
        ):
            extract_archives.run_archive_extraction(seven_zip_path=str(SEVEN_ZIP))

        self.assertIn("Cannot write to the current folder", str(caught.exception))
        self.assertFalse((self.tmp / "a").exists())

    def test_strict_probe_is_single_flight(self):
        path = "probe-fastgmad-concurrent-case"
        extract_addons._strict_probe_cache.pop(path, None)
        calls = []
        barrier = threading.Barrier(8)
        results = []

        def fake_run(command, **kwargs):
            calls.append(kwargs)
            threading.Event().wait(0.1)
            return subprocess.CompletedProcess(command, 2, "", "usage --strict")

        def worker():
            barrier.wait()
            results.append(extract_addons._strict_supported(path))

        with mock.patch.object(extract_addons, "run", side_effect=fake_run):
            threads = [threading.Thread(target=worker) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertEqual(len(calls), 1)
        self.assertEqual(results, [True] * 8)

    def test_writability_probe_unlink_failure_is_not_fatal(self):
        with mock.patch.object(Path, "unlink", side_effect=PermissionError("busy")):
            extract_addons._prepare_writable_folder(self.tmp)

    def test_extension_fixer_keeps_dangling_symlink_target(self):
        (self.tmp / "Addon").write_bytes(b"GMADdata")
        target = self.tmp / "Addon.gma"
        try:
            os.symlink("missing", target)
        except OSError as exc:
            self.skipTest(f"cannot create symlink: {exc}")
        failures = []

        renamed = extract_addons.add_extension_to_files_without_format(
            failures=failures
        )

        self.assertEqual(renamed, 0)
        self.assertTrue(target.is_symlink())
        self.assertEqual(len(failures), 1)

    def test_move_leftover_keeps_dangling_symlink_source(self):
        real = self.tmp / "real.gma"
        real.write_bytes(b"GMAD")
        link = self.tmp / "link.gma"
        try:
            os.symlink(real, link)
        except OSError as exc:
            self.skipTest(f"cannot create symlink: {exc}")
        failures = []

        moved = extract_addons.move_files_to_leftover(
            [real, link], self.tmp / "Leftover", failures=failures
        )

        self.assertEqual(moved, 2)
        self.assertEqual(failures, [])
        self.assertTrue(os.path.lexists(self.tmp / "Leftover" / "link.gma"))


class UiAndCliTests(unittest.TestCase):
    def test_prompt_validates_paths_and_accepts_uppercase_answer(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bad = root / "bad.bin"
            good = root / "good.bin"
            bad.write_bytes(b"x")
            good.write_bytes(b"x")
            seen = []

            def validator(name, path):
                seen.append((name, path))
                if path == str(bad):
                    return "not the expected tool"
                return None

            answers = iter(["missing", str(bad), str(good), "Y"])
            calls = []

            def fake_ask(*args, **kwargs):
                calls.append(kwargs)
                return next(answers)

            with (
                mock.patch.object(ui.Prompt, "ask", side_effect=fake_ask),
                mock.patch.object(ui, "console"),
            ):
                result = ui.prompt_absolute_paths(["7z"], validator=validator)

        self.assertEqual(result, {"7z": str(good)})
        self.assertEqual(seen, [("7z", str(bad)), ("7z", str(good))])
        self.assertFalse(calls[-1]["case_sensitive"])

    def test_prompt_unescapes_shell_drag_and_drop_path(self):
        validator = mock.Mock(return_value=None)
        with (
            mock.patch.object(ui.platform, "system", return_value="Linux"),
            mock.patch.object(ui, "_invalid_path_message", return_value=None),
            mock.patch.object(
                ui.Prompt,
                "ask",
                side_effect=[r"/home/user/My\ Addons/7zz", "y"],
            ),
            mock.patch.object(ui, "console"),
        ):
            result = ui.prompt_absolute_paths(["7z"], validator=validator)

        self.assertEqual(result, {"7z": "/home/user/My Addons/7zz"})
        validator.assert_called_once_with("7z", "/home/user/My Addons/7zz")

    def test_tool_failure_panel_shows_startup_reason(self):
        with ui.console.capture() as capture:
            ui.render_tool_failure_panel({"7z": "it could not be started"})
        output = capture.get()

        self.assertIn("TOOL STARTUP FAILED", output)
        self.assertIn("it could not be started", output)

    def test_addon_summary_shows_rename_failures_even_without_found_files(self):
        summary = {
            "elapsed": "0.0s",
            "bin_found": 0,
            "gma_found": 0,
            "bin_processed": 0,
            "gma_processed": 0,
            "succeeded": 0,
            "renamed": 0,
            "directories_cleaned": 0,
            "moved": 0,
            "warnings": [],
            "failures": [
                {
                    "file": Path("Addon"),
                    "success": False,
                    "error": "Could not rename Addon: Addon.gma already exists.",
                }
            ],
        }
        with ui.console.capture() as capture:
            ui.render_addon_summary(summary)
        output = capture.get()

        self.assertIn("COMPLETED WITH FAILURES", output)
        self.assertIn("Could not rename Addon", output)
        self.assertNotIn("Failed-Extracts", output)
        self.assertNotIn("No .bin or .gma files found.", output)

    def test_summary_shows_failed_extracts_only_when_quarantined(self):
        summary = {
            "elapsed": "0.1s",
            "bin_found": 1,
            "gma_found": 0,
            "bin_processed": 1,
            "gma_processed": 0,
            "succeeded": 0,
            "renamed": 0,
            "directories_cleaned": 0,
            "moved": 0,
            "warnings": [],
            "failures": [
                {
                    "file": Path("bad.gma"),
                    "success": False,
                    "error": "bad header",
                    "quarantined": True,
                }
            ],
        }
        with ui.console.capture() as capture:
            ui.render_addon_summary(summary)
        self.assertIn("Failed-Extracts", capture.get())

    def test_cli_eof_during_pause_exits_with_failure(self):
        with (
            mock.patch.object(cli.ui, "configure_logging"),
            mock.patch.object(cli.ui, "set_cli_title"),
            mock.patch.object(cli, "start_update_check"),
            mock.patch.object(cli.ui, "render_banner"),
            mock.patch.object(cli.ui, "render_spacer"),
            mock.patch.object(cli.ui, "render_menu"),
            mock.patch.object(cli.ui, "render_help"),
            mock.patch.object(cli.ui, "render_message"),
            mock.patch.object(cli.ui, "prompt_choice", return_value="3"),
            mock.patch.object(cli.ui, "pause", side_effect=EOFError),
            mock.patch.object(cli, "take_notice", return_value=None),
            self.assertRaises(SystemExit) as ctx,
        ):
            cli.main()
        self.assertEqual(ctx.exception.code, 1)

    def test_cli_keyboard_interrupt_exits_130(self):
        with (
            mock.patch.object(cli.ui, "configure_logging"),
            mock.patch.object(cli.ui, "set_cli_title"),
            mock.patch.object(cli, "start_update_check"),
            mock.patch.object(cli.ui, "render_banner"),
            mock.patch.object(cli.ui, "render_spacer"),
            mock.patch.object(cli.ui, "render_menu"),
            mock.patch.object(cli.ui, "render_message"),
            mock.patch.object(cli.ui, "prompt_choice", return_value="1"),
            mock.patch.object(cli, "extract_addons", side_effect=KeyboardInterrupt),
            mock.patch.object(cli, "take_notice", return_value=None),
            self.assertRaises(SystemExit) as ctx,
        ):
            cli.main()
        self.assertEqual(ctx.exception.code, 130)

    def test_frozen_git_commit_falls_back_on_utf16_file(self):
        with tempfile.TemporaryDirectory() as td:
            build_commit = Path(td) / "build_commit.txt"
            build_commit.write_bytes(b"\xff\xfe" + "abc123".encode("utf-16-le"))
            with (
                mock.patch.object(sys, "frozen", True, create=True),
                mock.patch.object(sys, "_MEIPASS", td, create=True),
            ):
                self.assertEqual(utils._git_commit(), "release")

    def test_env_flag_parses_explicit_values(self):
        for value in ("1", "true", "YES", "on"):
            with mock.patch.dict(os.environ, {"WD_FLAG_TEST": value}):
                self.assertTrue(utils.env_flag("WD_FLAG_TEST"))
        for value in ("", "0", "false", "off", "  "):
            with mock.patch.dict(os.environ, {"WD_FLAG_TEST": value}):
                self.assertFalse(utils.env_flag("WD_FLAG_TEST"))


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
        self.assertRegex(app_version, r"^v3\.0\.0 \((?:[0-9a-f]{7}|dev|release)\)$")

    def test_version_matches_pyproject_and_version_txt(self):
        root = TEST_DIR.parent
        pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
        version_txt = (root / "version.txt").read_text(encoding="utf-8")
        match = re.search(r"filevers=\((\d+),\s*(\d+),\s*(\d+),\s*(\d+)\)", version_txt)
        self.assertIsNotNone(match)
        file_version = ".".join(match.groups()[:3])
        self.assertEqual(pyproject["project"]["version"], utils.APP_VERSION)
        self.assertEqual(file_version, utils.APP_VERSION)

    def test_build_date_starts_with_a_date(self):
        self.assertRegex(build_date, r"^\d{4}-\d{2}-\d{2} \(")

    def test_frozen_build_date_reads_bundled_timestamp_and_reports_unknown(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        bundled = tmp / "build_date.txt"
        bundled.write_text("2026-12-30 (Wednesday, December 30) UTC", encoding="utf-8")
        with (
            mock.patch.object(utils.sys, "frozen", True, create=True),
            mock.patch.object(utils.sys, "_MEIPASS", str(tmp), create=True),
        ):
            self.assertEqual(
                utils._build_date(),
                "2026-12-30 (Wednesday, December 30) UTC",
            )
            bundled.unlink()
            self.assertEqual(utils._build_date(), "unknown")

    def test_version_resource_translation_matches_string_table(self):
        from PyInstaller.utils.win32.versioninfo import (
            StringFileInfo,
            VarFileInfo,
            load_version_info_from_text_file,
        )

        root = TEST_DIR.parent
        info = load_version_info_from_text_file(root / "version.txt")
        table = next(
            kid
            for outer in info.kids
            if isinstance(outer, StringFileInfo)
            for kid in outer.kids
        )
        translations = next(
            kid.kids[0] for kid in info.kids if isinstance(kid, VarFileInfo)
        )
        self.assertEqual(table.name, "040904B0")
        self.assertEqual(translations.kids, [1033, 1200])


if __name__ == "__main__":
    unittest.main()
