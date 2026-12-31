import ctypes
import json
import logging
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import zlib
from pathlib import Path
from unittest import mock

from workshop_decompressor import extract_addons, extract_archives, ui, utils


def slots(batch):
    return sum(threads for _file, threads in batch)


class CpuBudgetTests(unittest.TestCase):
    def test_budget_reserves_two_logical_cpus(self):
        self.assertEqual(utils.cpu_budget(6), 4)
        self.assertEqual(utils.cpu_budget(8), 6)
        self.assertEqual(utils.cpu_budget(12), 10)
        self.assertEqual(utils.cpu_budget(16), 14)
        self.assertEqual(utils.cpu_budget(32), 30)
        self.assertEqual(utils.cpu_budget(64), 62)

    def test_low_core_counts_never_produce_zero_workers(self):
        self.assertEqual(utils.cpu_budget(1), 1)
        self.assertEqual(utils.cpu_budget(2), 1)
        self.assertEqual(utils.cpu_budget(3), 1)
        self.assertEqual(utils.cpu_budget(4), 2)
        self.assertEqual(utils.available_cpus(0), 1)

    def test_process_cpu_count_fallback(self):
        with (
            mock.patch.object(utils, "process_cpu_count", return_value=None),
            mock.patch.object(utils, "_windows_affinity_cpus", return_value=None),
        ):
            self.assertEqual(utils.available_cpus(), 2)
            self.assertEqual(utils.cpu_budget(), 1)
        with (
            mock.patch.object(utils, "process_cpu_count", return_value=0),
            mock.patch.object(utils, "_windows_affinity_cpus", return_value=None),
        ):
            self.assertEqual(utils.available_cpus(), 2)

    def test_affinity_restriction_caps_detected_cpus(self):
        with (
            mock.patch.object(utils, "process_cpu_count", return_value=12),
            mock.patch.object(utils, "_windows_affinity_cpus", return_value=4),
        ):
            self.assertEqual(utils.available_cpus(), 4)
            self.assertEqual(utils.cpu_budget(), 2)
        with (
            mock.patch.object(utils, "process_cpu_count", return_value=12),
            mock.patch.object(utils, "_windows_affinity_cpus", return_value=None),
        ):
            self.assertEqual(utils.available_cpus(), 12)

    def test_explicit_cores_skip_detection(self):
        with mock.patch.object(utils, "process_cpu_count") as detected:
            self.assertEqual(utils.available_cpus(8), 8)
            self.assertEqual(utils.cpu_budget(8), 6)
            detected.assert_not_called()


def fake_kernel32(groups, active, mask=None, group_error=0):
    def GetCurrentProcess():
        return 1

    def GetProcessGroupAffinity(process, count_ptr, array_ptr):
        required = len(groups)
        if group_error:
            count_ptr._obj.value = required
            return 0
        if count_ptr._obj.value < required:
            count_ptr._obj.value = required
            return 0
        for index, group in enumerate(groups):
            array_ptr[index] = group
        count_ptr._obj.value = required
        return 1

    def GetProcessAffinityMask(process, process_ptr, system_ptr):
        if mask is None:
            return 0
        process_ptr._obj.value = mask
        system_ptr._obj.value = mask
        return 1

    def GetActiveProcessorCount(group):
        if group == 0xFFFF:
            return sum(active.values())
        return active.get(group, 0)

    return types.SimpleNamespace(
        GetCurrentProcess=GetCurrentProcess,
        GetProcessGroupAffinity=GetProcessGroupAffinity,
        GetProcessAffinityMask=GetProcessAffinityMask,
        GetActiveProcessorCount=GetActiveProcessorCount,
    )


class WindowsAffinityTests(unittest.TestCase):
    def detect(self, fake, last_error=122):
        with (
            mock.patch.object(utils.platform, "system", return_value="Windows"),
            mock.patch.object(ctypes, "WinDLL", return_value=fake, create=True),
            mock.patch.object(
                ctypes, "get_last_error", return_value=last_error, create=True
            ),
        ):
            return utils._windows_affinity_cpus()

    def test_single_group_respects_process_mask(self):
        fake = fake_kernel32([0], {0: 64}, mask=0xF)
        self.assertEqual(self.detect(fake), 4)

    def test_single_group_without_mask_uses_group_active_count(self):
        fake = fake_kernel32([0], {0: 64}, mask=None)
        self.assertEqual(self.detect(fake), 64)

    def test_multi_group_sums_all_process_groups(self):
        fake = fake_kernel32([0, 1], {0: 64, 1: 64}, mask=(1 << 64) - 1)
        self.assertEqual(self.detect(fake), 128)

    def test_multi_group_with_uneven_group_sizes(self):
        fake = fake_kernel32([0, 1, 2], {0: 64, 1: 48, 2: 12}, mask=0)
        self.assertEqual(self.detect(fake), 124)

    def test_multi_group_zero_process_mask_still_sums_groups(self):
        fake = fake_kernel32([0, 1], {0: 64, 1: 60}, mask=None)
        self.assertEqual(self.detect(fake), 124)

    def test_group_query_failure_falls_back_to_mask(self):
        fake = fake_kernel32([0], {0: 64}, mask=0xFF, group_error=5)
        self.assertEqual(self.detect(fake, last_error=5), 8)

    def test_all_queries_failing_returns_none(self):
        fake = fake_kernel32([0], {0: 64}, mask=None, group_error=5)
        self.assertIsNone(self.detect(fake, last_error=5))

    @unittest.skipUnless(platform.system() == "Windows", "Windows only")
    def test_live_windows_detection_is_in_range(self):
        count = utils._windows_affinity_cpus()
        self.assertIsNotNone(count)
        self.assertGreaterEqual(count, 1)
        self.assertLessEqual(count, os.cpu_count())


class ArchiveClassificationTests(unittest.TestCase):
    def test_uncapped_multithreaded_families(self):
        for name in ("a.7z", "A.7Z", "b.tar.xz", "d.xz", "E.XZ"):
            with self.subTest(name=name):
                self.assertIsNone(utils.archive_thread_cap(name))
                self.assertTrue(utils.archive_uses_threads(name))

    def test_bzip2_families_are_capped_at_two_threads(self):
        for name in ("c.tar.bz2", "f.bz2", "G.BZ2"):
            with self.subTest(name=name):
                self.assertEqual(utils.archive_thread_cap(name), 2)
                self.assertTrue(utils.archive_uses_threads(name))

    def test_single_threaded_and_unknown_formats(self):
        for name in (
            "a.zip",
            "b.rar",
            "c.tar",
            "d.tar.gz",
            "e.bin",
            "f.unknown",
            "g.gz",
            "7z",
        ):
            with self.subTest(name=name):
                self.assertEqual(utils.archive_thread_cap(name), 1)
                self.assertFalse(utils.archive_uses_threads(name))


class PlanTests(unittest.TestCase):
    def assert_plan_within_budget(
        self, plan, files, max_workers, budget, thread_cap=None
    ):
        accounted = list(plan.plain)
        for batch in plan.batches:
            accounted.extend(file for file, _threads in batch)
            self.assertGreaterEqual(len(batch), 1)
            self.assertLessEqual(len(batch), max_workers)
            self.assertLessEqual(len(batch), budget)
            self.assertLessEqual(slots(batch), budget)
            for file, threads in batch:
                self.assertGreaterEqual(threads, 1)
                if thread_cap is not None:
                    cap = thread_cap(file)
                    if cap is not None:
                        self.assertLessEqual(threads, cap)
                elif threads != 1:
                    self.fail(f"plain stage assigned {threads} threads to {file}")
        self.assertCountEqual(accounted, files)
        if plan.plain:
            self.assertGreaterEqual(plan.workers, 1)
            self.assertLessEqual(plan.workers, max_workers)
            self.assertLessEqual(plan.workers, budget)
        peak_slots = max(
            [slots(batch) for batch in plan.batches]
            + ([plan.workers] if plan.plain else [0])
        )
        self.assertLessEqual(peak_slots, budget)

    def test_no_files_returns_empty_plan(self):
        plan = utils.plan_extraction([], 16, 10)
        self.assertEqual(plan.batches, [])
        self.assertEqual(plan.plain, [])
        self.assertEqual(plan.workers, 0)

    def test_single_file(self):
        zip_plan = utils.plan_extraction(["a.zip"], 10, 10, utils.archive_thread_cap)
        self.assertEqual(zip_plan.batches, [])
        self.assertEqual(zip_plan.plain, ["a.zip"])
        self.assertEqual(zip_plan.workers, 1)

        seven_zip_plan = utils.plan_extraction(
            ["a.7z"], 10, 1, utils.archive_thread_cap
        )
        self.assertEqual(seven_zip_plan.batches, [[("a.7z", 1)]])
        self.assertEqual(seven_zip_plan.plain, [])
        self.assertEqual(seven_zip_plan.workers, 0)

    def test_fastgmad_stage_uses_one_thread_pool(self):
        files = [f"addon_{index}.gma" for index in range(23)]
        plan = utils.plan_extraction(files, 16, 10)
        self.assertEqual(plan.batches, [])
        self.assertEqual(plan.plain, files)
        self.assertEqual(plan.workers, 10)
        self.assert_plan_within_budget(plan, files, 16, 10)

    def test_one_wide_archive_alone_gets_the_whole_budget(self):
        plan = utils.plan_extraction(["big.7z"], 10, 10, utils.archive_thread_cap)
        self.assertEqual(plan.batches, [[("big.7z", 10)]])
        self.assertEqual(plan.plain, [])
        self.assert_plan_within_budget(
            plan, ["big.7z"], 10, 10, utils.archive_thread_cap
        )

    def test_pure_wide_batch_keeps_even_split_with_remainder(self):
        files = ["a.7z", "b.7z", "c.7z", "d.7z"]
        plan = utils.plan_extraction(files, 10, 10, utils.archive_thread_cap)
        self.assertEqual(len(plan.batches), 1)
        self.assertEqual([threads for _file, threads in plan.batches[0]], [3, 3, 2, 2])
        self.assertEqual(slots(plan.batches[0]), 10)
        self.assert_plan_within_budget(plan, files, 10, 10, utils.archive_thread_cap)

    def test_more_wide_archives_than_budget_form_later_batches(self):
        files = [f"a{index}.7z" for index in range(12)]
        plan = utils.plan_extraction(files, 10, 10, utils.archive_thread_cap)
        self.assertEqual([len(batch) for batch in plan.batches], [10, 2])
        self.assertEqual([threads for _file, threads in plan.batches[0]], [1] * 10)
        self.assertEqual([threads for _file, threads in plan.batches[1]], [5, 5])
        for batch in plan.batches:
            self.assertEqual(slots(batch), 10)
        self.assert_plan_within_budget(plan, files, 10, 10, utils.archive_thread_cap)

    def test_single_threaded_formats_use_one_shared_pool_with_one_slot(self):
        files = ["a.zip", "b.tar", "c.tar.gz", "d.rar", "e.bin", "f.unknown"]
        plan = utils.plan_extraction(files, 10, 10, utils.archive_thread_cap)
        self.assertEqual(plan.batches, [])
        self.assertEqual(plan.plain, files)
        self.assertEqual(plan.workers, 6)
        self.assert_plan_within_budget(plan, files, 10, 10, utils.archive_thread_cap)

    def test_lone_wide_with_plain_files_packs_two_plain_jobs(self):
        zips = [f"z{index}.zip" for index in range(8)]
        files = [*zips, "big.7z"]
        plan = utils.plan_extraction(files, 10, 10, utils.archive_thread_cap)
        self.assertEqual(plan.batches, [[("big.7z", 8), ("z0.zip", 1), ("z1.zip", 1)]])
        self.assertEqual(plan.plain, zips[2:])
        self.assertEqual(plan.workers, 6)
        self.assert_plan_within_budget(plan, files, 10, 10, utils.archive_thread_cap)

    def test_mixed_wide_pairs_pack_two_plain_jobs_each(self):
        zips = [f"z{index}.zip" for index in range(25)]
        sevens = [f"m{index}.7z" for index in range(4)]
        files = [*zips, *sevens]
        plan = utils.plan_extraction(files, 10, 10, utils.archive_thread_cap)
        self.assertEqual(len(plan.batches), 2)
        self.assertEqual(
            [
                (file, threads)
                for file, threads in plan.batches[0]
                if file.endswith(".7z")
            ],
            [("m0.7z", 4), ("m1.7z", 4)],
        )
        self.assertEqual(slots(plan.batches[0]), 10)
        self.assertEqual(slots(plan.batches[1]), 10)
        self.assertEqual(len(plan.plain), 21)
        self.assertEqual(plan.workers, 10)
        self.assert_plan_within_budget(plan, files, 10, 10, utils.archive_thread_cap)

    def test_bzip2_gets_two_threads_and_packs_plain_jobs(self):
        zips = [f"z{index}.zip" for index in range(8)]
        files = ["data.bz2", *zips]
        plan = utils.plan_extraction(files, 10, 10, utils.archive_thread_cap)
        self.assertEqual(len(plan.batches), 1)
        self.assertEqual(plan.batches[0][0], ("data.bz2", 2))
        self.assertEqual(plan.batches[0][1:], [(name, 1) for name in zips])
        self.assertEqual(slots(plan.batches[0]), 10)
        self.assertEqual(plan.plain, [])
        self.assert_plan_within_budget(plan, files, 10, 10, utils.archive_thread_cap)

    def test_many_bzip2_archives_use_one_thread_each(self):
        four = [f"a{index}.tar.bz2" for index in range(4)]
        plan = utils.plan_extraction(four, 10, 10, utils.archive_thread_cap)
        self.assertEqual(plan.batches, [[(name, 2) for name in four]])
        self.assertEqual(slots(plan.batches[0]), 8)

        six = [f"a{index}.bz2" for index in range(6)]
        plan = utils.plan_extraction(six, 10, 10, utils.archive_thread_cap)
        self.assertEqual(plan.batches, [[(name, 1) for name in six]])
        self.assertEqual(slots(plan.batches[0]), 6)

    def test_bzip2_wave_fills_spare_slots_with_wide_then_plain(self):
        files = [
            "w0.7z",
            "w1.7z",
            "b0.bz2",
            "b1.bz2",
            "p0.zip",
            "p1.zip",
            "p2.zip",
            "p3.zip",
        ]
        plan = utils.plan_extraction(files, 10, 10, utils.archive_thread_cap)
        self.assertEqual(len(plan.batches), 1)
        self.assertEqual(
            plan.batches[0],
            [
                ("b0.bz2", 2),
                ("b1.bz2", 2),
                ("w0.7z", 2),
                ("w1.7z", 2),
                ("p0.zip", 1),
                ("p1.zip", 1),
            ],
        )
        self.assertEqual(slots(plan.batches[0]), 10)
        self.assertEqual(plan.plain, ["p2.zip", "p3.zip"])
        self.assertEqual(plan.workers, 2)
        self.assert_plan_within_budget(plan, files, 10, 10, utils.archive_thread_cap)

    def test_budget_of_one_serializes_everything(self):
        files = ["a.7z", "b.zip", "c.tar.xz"]
        plan = utils.plan_extraction(files, 10, 1, utils.archive_thread_cap)
        self.assertEqual(plan.batches, [[("a.7z", 1)], [("c.tar.xz", 1)]])
        self.assertEqual(plan.plain, ["b.zip"])
        self.assertEqual(plan.workers, 1)
        self.assert_plan_within_budget(plan, files, 10, 1, utils.archive_thread_cap)

    def test_worker_upper_bounds_are_preserved_on_high_core_machines(self):
        budget = utils.cpu_budget(128)
        self.assertEqual(budget, 126)

        gma_files = [f"a{index}.gma" for index in range(40)]
        gma_plan = utils.plan_extraction(gma_files, 16, budget)
        self.assertEqual(gma_plan.batches, [])
        self.assertEqual(gma_plan.plain, gma_files)
        self.assertEqual(gma_plan.workers, 16)

        archive_files = [f"a{index}.7z" for index in range(15)]
        archive_plan = utils.plan_extraction(
            archive_files, 10, budget, utils.archive_thread_cap
        )
        self.assertEqual([len(batch) for batch in archive_plan.batches], [10, 5])
        self.assertEqual(slots(archive_plan.batches[0]), budget)
        self.assertEqual(slots(archive_plan.batches[1]), budget)
        self.assertEqual(archive_plan.plain, [])

        zip_files = [f"a{index}.zip" for index in range(25)]
        zip_plan = utils.plan_extraction(
            zip_files, 10, budget, utils.archive_thread_cap
        )
        self.assertEqual(zip_plan.batches, [])
        self.assertEqual(zip_plan.plain, zip_files)
        self.assertEqual(zip_plan.workers, 10)

    def test_global_active_slot_invariant_across_simulated_capacities(self):
        for cores in (1, 2, 4, 6, 8, 12, 16, 32, 64, 128):
            budget = utils.cpu_budget(cores)
            for max_workers in (10, 16):
                files = (
                    [f"m{index}.7z" for index in range(7)]
                    + [f"x{index}.tar.xz" for index in range(3)]
                    + [f"b{index}.tar.bz2" for index in range(4)]
                    + [f"n{index}.bz2" for index in range(3)]
                    + [f"s{index}.zip" for index in range(12)]
                    + [f"t{index}.tar.gz" for index in range(5)]
                    + [f"u{index}.rar" for index in range(3)]
                )
                plan = utils.plan_extraction(
                    files, max_workers, budget, utils.archive_thread_cap
                )
                with self.subTest(cores=cores, max_workers=max_workers):
                    self.assert_plan_within_budget(
                        plan,
                        files,
                        max_workers,
                        budget,
                        utils.archive_thread_cap,
                    )


class CommandThreadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wd-concurrency-test-"))
        self._old_cwd = os.getcwd()
        os.chdir(self.tmp)

    def tearDown(self):
        os.chdir(self._old_cwd)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_bridge_passes_threads_and_uses_expected_arguments(self):
        calls = []

        def fake_run(command, **kwargs):
            calls.append((command, kwargs))
            return subprocess.CompletedProcess(command, 2, "", "no report")

        original = utils.run_tracked
        utils.run_tracked = fake_run
        try:
            utils.run_sevenzip_extraction(
                "7zbridge.exe", Path("a.7z"), Path("out"), threads=3
            )
            utils.run_sevenzip_extraction("7zbridge.exe", Path("a.zip"), Path("out"))
        finally:
            utils.run_tracked = original

        first = calls[0][0]
        self.assertIn("--threads", first)
        self.assertEqual(first[first.index("--threads") + 1], "3")
        self.assertIn("--report", first)
        second = calls[1][0]
        self.assertEqual(second[second.index("--threads") + 1], "1")
        self.assertEqual(calls[0][1]["stdin"], utils.DEVNULL)

    def test_extract_archive_forwards_threads(self):
        archive = self.tmp / "a.7z"
        archive.write_bytes(b"x")
        seen = {}

        def fake_run(path, source, output, threads=1):
            seen["threads"] = threads
            (output / "file.txt").write_text("x")
            return True, None, 0, ""

        (self.tmp / "Leftover").mkdir()
        original = extract_archives.run_sevenzip_extraction
        extract_archives.run_sevenzip_extraction = fake_run
        try:
            outcome = extract_archives.extract_archive(
                archive, self.tmp / "Leftover", "unused", threads=4
            )
        finally:
            extract_archives.run_sevenzip_extraction = original

        self.assertTrue(outcome["success"], outcome["error"])
        self.assertEqual(seen["threads"], 4)

    def test_fastgmad_is_capped_at_one_io_thread(self):
        gma = self.tmp / "a.gma"
        data = b"hello"
        crc = zlib.crc32(data) & 0xFFFFFFFF
        header = bytearray(
            b"GMAD"
            + bytes([3])
            + (0).to_bytes(8, "little")
            + (0).to_bytes(8, "little")
            + b"\x00"
        )
        header += b"Title\x00{}\x00Author\x00"
        header += (1).to_bytes(4, "little")
        header += (1).to_bytes(4, "little")
        header += b"a.txt\x00"
        header += len(data).to_bytes(8, "little")
        header += crc.to_bytes(4, "little")
        header += (0).to_bytes(4, "little")
        gma.write_bytes(bytes(header) + data)
        seen = {}

        def fake_run(command, **kwargs):
            seen["command"] = command
            out = Path(command[command.index("-out") + 1])
            (out / "a.txt").write_bytes(data)
            (out / "addon.json").write_text("{}", encoding="utf-8")
            report_path = Path(command[command.index("--report") + 1])
            report_path.write_text(
                json.dumps(
                    {
                        "v": 2,
                        "tool": "fastgmad",
                        "entries": [
                            {
                                "index": 0,
                                "path": "a.txt",
                                "output": "a.txt",
                                "declared_size": len(data),
                                "written": len(data),
                                "crc_expected": crc,
                                "crc_actual": crc,
                                "crc_status": "match",
                                "status": "ok",
                            }
                        ],
                        "summary": {
                            "entries": 1,
                            "bad_names": 0,
                            "crc_checked": 1,
                            "crc_mismatch": 0,
                        },
                    }
                ),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(command, 0, "", "")

        original = extract_addons.run
        extract_addons.run = fake_run
        try:
            outcome = extract_addons.extract_gma_file(gma, "fastgmad")
        finally:
            extract_addons.run = original

        self.assertTrue(outcome["success"], outcome["error"])
        command = seen["command"]
        index = command.index("-max-io-threads")
        self.assertEqual(command[index + 1], "1")

    def test_archive_pipeline_runs_batches_without_exceeding_budget(self):
        for name in ("a.7z", "b.7z", "c.7z", "d.7z"):
            (self.tmp / name).write_bytes(b"x")
        for index in range(8):
            (self.tmp / f"z{index}.zip").write_bytes(b"x")

        active = 0
        peak = 0
        observed = []
        lock = threading.Lock()

        def fake_extract(archive_path, leftover_dir, seven_zip_path, threads=1):
            nonlocal active, peak
            with lock:
                active += threads
                peak = max(peak, active)
                observed.append((Path(archive_path).name, threads))
            time.sleep(0.01)
            with lock:
                active -= threads
            return {
                "file": Path(archive_path),
                "success": True,
                "error": None,
                "warning": None,
            }

        original = extract_archives.extract_archive
        extract_archives.extract_archive = fake_extract
        try:
            with (
                mock.patch.object(extract_archives, "available_cpus", return_value=12),
                mock.patch.object(extract_archives, "cpu_budget", return_value=10),
            ):
                summary = extract_archives.run_archive_extraction(
                    seven_zip_path="unused"
                )
        finally:
            extract_archives.extract_archive = original

        self.assertEqual(summary["processed"], 12)
        self.assertLessEqual(peak, 10)
        seven_threads = sorted(
            threads for name, threads in observed if name.endswith(".7z")
        )
        self.assertEqual(seven_threads, [4, 4, 4, 4])
        zip_threads = [threads for name, threads in observed if name.endswith(".zip")]
        self.assertEqual(zip_threads, [1] * 8)


class DiagnosticLoggingTests(unittest.TestCase):
    def test_plan_is_logged_at_debug_level(self):
        logger = logging.getLogger("workshop.test.plan")
        plan = utils.plan_extraction(
            ["a.7z", "b.zip"], 10, 10, utils.archive_thread_cap
        )
        with self.assertLogs(logger, level="DEBUG") as captured:
            utils.log_extraction_plan(logger, "test stage", plan, 12, 10)
        text = "\n".join(captured.output)
        self.assertIn("12 usable CPUs, budget 10, 1 batches", text)
        self.assertIn("a.7z (8 threads)", text)
        self.assertIn("b.zip", text)

    def test_diagnostics_are_opt_in(self):
        root = logging.getLogger()
        old_level = root.level
        old_handlers = list(root.handlers)
        try:
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop(ui.DIAGNOSTICS_ENV, None)
                ui.configure_logging()
                self.assertEqual(root.level, logging.INFO)
            with mock.patch.dict(os.environ, {ui.DIAGNOSTICS_ENV: "1"}):
                ui.configure_logging()
                self.assertEqual(root.level, logging.DEBUG)
            with mock.patch.dict(os.environ, {ui.DIAGNOSTICS_ENV: "0"}):
                ui.configure_logging()
                self.assertEqual(root.level, logging.INFO)
        finally:
            root.handlers.clear()
            root.handlers.extend(old_handlers)
            root.setLevel(old_level)


class RegressionConcurrencyTests(unittest.TestCase):
    def setUp(self):
        utils.reset_cancel()
        self.tmp = Path(tempfile.mkdtemp(prefix="wd-concurrency-fix-"))
        self._old_cwd = os.getcwd()
        os.chdir(self.tmp)

    def tearDown(self):
        utils.reset_cancel()
        os.chdir(self._old_cwd)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_plan_respects_single_worker_limit(self):
        plan = utils.plan_extraction(
            ["a.7z", "b.7z", "c.zip"], 1, 10, utils.archive_thread_cap
        )
        self.assertTrue(all(len(batch) <= 1 for batch in plan.batches))
        self.assertEqual(len(plan.plain), 1)

    def test_unique_name_is_case_insensitive_on_case_insensitive_platforms(self):
        if platform.system() not in ("Windows", "Darwin"):
            self.skipTest("case-insensitive filesystem test")
        first = utils.unique_name(Path("Foo"))
        second = utils.unique_name(Path("foo"))
        self.assertNotEqual(str(first).casefold(), str(second).casefold())
        first.mkdir()
        second.mkdir()

    def test_cancel_running_processes_terminates_active_command(self):
        results = []

        def runner():
            results.append(
                utils.run_tracked(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    capture_output=True,
                    text=True,
                )
            )

        thread = threading.Thread(target=runner)
        thread.start()
        deadline = time.monotonic() + 5
        while not utils._active_processes and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(utils._active_processes)
        utils.cancel_running_processes()
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(results), 1)
        self.assertNotEqual(results[0].returncode, 0)

    def test_run_tracked_does_not_spawn_after_cancellation(self):
        utils.cancel_running_processes()
        with mock.patch.object(utils, "Popen") as popen:
            with self.assertRaises(OSError):
                utils.run_tracked(["unused"], capture_output=True)
            popen.assert_not_called()

    def test_process_parallel_interrupt_cancels_children(self):
        plan = utils.StagePlan([], [Path("a.gma")], 1)

        def worker(file, tool):
            raise KeyboardInterrupt

        with (
            mock.patch.object(extract_addons, "cancel_running_processes") as cancel,
            self.assertRaises(KeyboardInterrupt),
        ):
            extract_addons._process_parallel(
                plan,
                "gma",
                "Extracting",
                worker,
                "fastgmad",
                extract_addons._null_stage,
                "GMA",
            )
        cancel.assert_called_once()

    def test_process_parallel_interrupt_during_submission_cancels_children(self):
        plan = utils.StagePlan([], [Path("a.gma")], 1)
        shutdowns = []

        class FakeExecutor:
            def __init__(self, max_workers):
                self.max_workers = max_workers

            def submit(self, *args, **kwargs):
                raise KeyboardInterrupt

            def shutdown(self, **kwargs):
                shutdowns.append(kwargs)

        with (
            mock.patch.object(
                extract_addons, "ThreadPoolExecutor", return_value=FakeExecutor(1)
            ),
            mock.patch.object(extract_addons, "cancel_running_processes") as cancel,
            self.assertRaises(KeyboardInterrupt),
        ):
            extract_addons._process_parallel(
                plan,
                "gma",
                "Extracting",
                lambda file, tool: None,
                "fastgmad",
                extract_addons._null_stage,
                "GMA",
            )
        cancel.assert_called_once()
        self.assertIn({"wait": False, "cancel_futures": True}, shutdowns)
        self.assertNotIn({"wait": True}, shutdowns)

    def test_archive_parallel_interrupt_during_submission_cancels_children(self):
        plan = utils.StagePlan([], [Path("a.zip")], 1)
        shutdowns = []

        class FakeExecutor:
            def __init__(self, max_workers):
                self.max_workers = max_workers

            def submit(self, *args, **kwargs):
                raise KeyboardInterrupt

            def shutdown(self, **kwargs):
                shutdowns.append(kwargs)

        with (
            mock.patch.object(
                extract_archives,
                "ThreadPoolExecutor",
                return_value=FakeExecutor(1),
            ),
            mock.patch.object(extract_archives, "cancel_running_processes") as cancel,
            self.assertRaises(KeyboardInterrupt),
        ):
            extract_archives._process_parallel_archives(
                plan,
                "archive",
                "Extracting",
                lambda *args: None,
                Path("Leftover"),
                "7zz",
                extract_archives._null_stage,
            )
        cancel.assert_called_once()
        self.assertIn({"wait": False, "cancel_futures": True}, shutdowns)
        self.assertNotIn({"wait": True}, shutdowns)

    def test_cancel_running_processes_escalates_to_kill(self):
        class StuckProcess:
            def __init__(self):
                self.terminated = False
                self.killed = False

            def poll(self):
                return None if not self.killed else 1

            def terminate(self):
                self.terminated = True

            def wait(self, timeout=None):
                raise subprocess.TimeoutExpired("stuck", timeout)

            def kill(self):
                self.killed = True

        process = StuckProcess()
        with utils._active_processes_lock:
            utils._active_processes.add(process)
        try:
            utils.cancel_running_processes()
        finally:
            with utils._active_processes_lock:
                utils._active_processes.discard(process)
        self.assertTrue(process.terminated)
        self.assertTrue(process.killed)


if __name__ == "__main__":
    unittest.main()
