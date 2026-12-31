import copy
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

TEST_DIR = Path(__file__).resolve().parent

try:
    from benchmarks import bench_fixtures
except ImportError as exc:
    bench_fixtures = None
    FIXTURES_IMPORT_ERROR = exc
else:
    FIXTURES_IMPORT_ERROR = None

try:
    from workshop_decompressor import extract_addons, extract_archives, utils
except ImportError as exc:
    extract_addons = extract_archives = utils = None
    CORE_IMPORT_ERROR = exc
else:
    CORE_IMPORT_ERROR = None

try:
    from test_bench_fixtures import bundled_tools, tiny_recipe
except Exception as exc:  # noqa: BLE001
    bundled_tools = None
    tiny_recipe = None
    HELPER_IMPORT_ERROR = exc
else:
    HELPER_IMPORT_ERROR = None


def _basename(value):
    return str(value).replace("\\", "/").rsplit("/", 1)[-1]


def normalize_summary(summary):
    data = dict(summary)
    data["warnings"] = [
        {"file": _basename(item.get("file", "")), "message": item.get("message", "")}
        for item in summary.get("warnings", [])
    ]
    data["failures"] = [
        {"file": _basename(item.get("file", "")), "error": item.get("error", "")}
        for item in summary.get("failures", [])
    ]
    return data


def run_archive_workload(workload_id, tools):
    populated = bench_fixtures.populate_workload(
        workload_id, tools["cache"], tools["run_dir"], tools["paths"]
    )
    work = Path(populated["cwd"])
    old_cwd = os.getcwd()
    os.chdir(work)
    try:
        summary = extract_archives.run_archive_extraction(
            seven_zip_path=tools["paths"]["seven_zip"]
        )
    finally:
        os.chdir(old_cwd)
    return work, normalize_summary(summary)


def run_addon_workload(workload_id, tools):
    populated = bench_fixtures.populate_workload(
        workload_id, tools["cache"], tools["run_dir"], tools["paths"]
    )
    work = Path(populated["cwd"])
    old_cwd = os.getcwd()
    os.chdir(work)
    try:
        summary = extract_addons.run_addon_extraction(
            {
                "7z": tools["paths"]["seven_zip"],
                "fastgmad": tools["paths"]["fastgmad"],
            }
        )
    finally:
        os.chdir(old_cwd)
    return work, normalize_summary(summary)


def _require_fixtures_and_core(testcase):
    if bench_fixtures is None:
        testcase.skipTest(f"bench_fixtures unavailable: {FIXTURES_IMPORT_ERROR}")
    if extract_addons is None or extract_archives is None:
        testcase.skipTest(f"workshop_decompressor unavailable: {CORE_IMPORT_ERROR}")
    if tiny_recipe is None or bundled_tools is None:
        testcase.skipTest(f"fixture helpers unavailable: {HELPER_IMPORT_ERROR}")


def _skip_if_tools_missing(testcase, paths):
    for name in ("seven_zip", "fastgmad"):
        if not Path(paths[name]).is_file():
            testcase.skipTest(f"bundled tool unavailable: {name}")


@unittest.skipIf(
    bench_fixtures is None or extract_archives is None,
    "benchmark modules not available",
)
class ArchiveOutputValidationTests(unittest.TestCase):
    WORKLOAD = "mix_4_0_2"

    @classmethod
    def setUpClass(cls):
        cls.base = Path(tempfile.mkdtemp(prefix="wd-correct-archive-"))
        cls._recipe = tiny_recipe()
        cls._recipe.__enter__()
        paths = bundled_tools()
        cls.tools = {
            "paths": paths,
            "cache": cls.base / "cache",
            "run_dir": cls.base / "template-run",
        }
        if not all(Path(value).is_file() for value in paths.values()):
            cls._recipe.__exit__(None, None, None)
            shutil.rmtree(cls.base, ignore_errors=True)
            raise unittest.SkipTest("bundled tools unavailable for this platform")
        bench_fixtures.ensure_fixtures(cls.tools["cache"], [cls.WORKLOAD], paths)
        cls.capabilities = bench_fixtures.collect_tool_capabilities(paths)
        old_cwd = os.getcwd()
        try:
            cls.template_work, cls.worker = run_archive_workload(
                cls.WORKLOAD, cls.tools
            )
        finally:
            os.chdir(old_cwd)

    @classmethod
    def tearDownClass(cls):
        cls._recipe.__exit__(None, None, None)
        shutil.rmtree(cls.base, ignore_errors=True)

    def setUp(self):
        self._case_dir = Path(tempfile.mkdtemp(prefix="wd-correct-case-"))
        self.addCleanup(shutil.rmtree, self._case_dir, True)
        self.work = self._case_dir / "data"
        shutil.copytree(self.template_work, self.work)
        self.summary = copy.deepcopy(self.worker)
        self.layout = bench_fixtures._archive_output_layout(self.WORKLOAD)

    def validate(self, summary=None, work=None, capabilities=None):
        return bench_fixtures.validate_output(
            self.WORKLOAD,
            work or self.work,
            self.summary if summary is None else summary,
            self.capabilities if capabilities is None else capabilities,
        )

    def first_output(self):
        dirname = min(self.layout)
        filename = min(self.layout[dirname])
        return dirname, filename, self.work / dirname / filename

    def test_valid_tiny_archives_pass_with_expected_counts(self):
        result = self.validate()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["reasons"], [])
        self.assertEqual(result["details"], [])
        self.assertEqual(result["expected_warnings"], {})
        self.assertEqual(result["observed_warnings"], {})
        self.assertEqual(result["files"], sum(len(v) for v in self.layout.values()))
        self.assertEqual(
            result["bytes"],
            sum(
                size
                for members in self.layout.values()
                for size, _sha in members.values()
            ),
        )
        self.assertIsInstance(result["seconds"], float)
        self.assertGreaterEqual(result["seconds"], 0.0)

    def test_tiny_standalone_archive_workloads_pass(self):
        for workload in ("archive_standalone_xz", "archive_standalone_bz2"):
            with self.subTest(workload=workload):
                run_base = self._case_dir / f"standalone-{workload}"
                tools = dict(self.tools)
                tools["run_dir"] = run_base
                bench_fixtures.ensure_fixtures(
                    tools["cache"], [workload], tools["paths"]
                )
                work, summary = run_archive_workload(workload, tools)
                result = bench_fixtures.validate_output(
                    workload, work, summary, self.capabilities
                )
                self.assertEqual(result["status"], "ok", result)
                self.assertEqual(result["files"], 1)

    def test_missing_output_file(self):
        dirname, filename, path = self.first_output()
        path.unlink()
        result = self.validate()
        self.assertEqual(result["status"], "missing_output")
        self.assertIn("missing_output_file", result["reasons"])
        self.assertIn(f"{dirname}/{filename}", result["details"])

    def test_wrong_size_output_file(self):
        _dirname, _filename, path = self.first_output()
        data = path.read_bytes()
        path.write_bytes(data[:-1])
        result = self.validate()
        self.assertEqual(result["status"], "corrupted_output")
        self.assertIn("output_size_mismatch", result["reasons"])

    def test_same_size_corrupted_output_file(self):
        _dirname, _filename, path = self.first_output()
        data = bytearray(path.read_bytes())
        data[len(data) // 2] ^= 0xFF
        path.write_bytes(bytes(data))
        result = self.validate()
        self.assertEqual(result["status"], "corrupted_output")
        self.assertIn("output_checksum_mismatch", result["reasons"])

    def test_unexpected_root_file_and_directory(self):
        (self.work / "stray.txt").write_text("x", encoding="utf-8")
        result = self.validate()
        self.assertEqual(result["status"], "unexpected_output")
        self.assertIn("unexpected_work_entry", result["reasons"])
        self.assertIn("stray.txt", result["details"])

    def test_unexpected_file_inside_output_directory(self):
        dirname = min(self.layout)
        (self.work / dirname / "stray.bin").write_text("x", encoding="utf-8")
        result = self.validate()
        self.assertEqual(result["status"], "unexpected_output")
        self.assertIn("unexpected_output_file", result["reasons"])

    def test_unexpected_directory_inside_output_directory(self):
        dirname = min(self.layout)
        (self.work / dirname / "nested").mkdir()
        result = self.validate()
        self.assertEqual(result["status"], "unexpected_output")
        self.assertIn("unexpected_output_directory", result["reasons"])

    def test_missing_output_directory(self):
        dirname = min(self.layout)
        shutil.rmtree(self.work / dirname)
        result = self.validate()
        self.assertEqual(result["status"], "missing_output")
        self.assertIn("missing_output_directory", result["reasons"])
        self.assertIn("output_file_count_mismatch", result["reasons"])

    def test_summary_processed_and_found_mismatch_is_wrong_count(self):
        self.summary["processed"] = self.summary["processed"] - 1
        result = self.validate()
        self.assertEqual(result["status"], "wrong_count")
        self.assertIn("summary_processed_mismatch", result["reasons"])

    def test_summary_missing_field_is_wrong_count(self):
        del self.summary["processed"]
        result = self.validate()
        self.assertEqual(result["status"], "wrong_count")
        self.assertIn("summary_processed_missing", result["reasons"])
        self.summary = copy.deepcopy(self.worker)
        self.summary["processed"] = "6"
        result = self.validate()
        self.assertEqual(result["status"], "wrong_count")
        self.assertIn("summary_processed_invalid", result["reasons"])

    def test_unexpected_warning_is_wrong_warning(self):
        self.summary["warnings"] = [
            {"file": "wide_00.7z", "message": "Some checksum did not match"}
        ]
        self.summary["warned"] = 1
        result = self.validate()
        self.assertEqual(result["status"], "wrong_warning")
        self.assertIn("unexpected_warnings", result["reasons"])
        self.assertEqual(result["observed_warnings"].get("gma_checksum_mismatch"), 1)

    def test_summary_warned_count_inconsistent_with_warning_list(self):
        self.summary["warned"] = 1
        result = self.validate()
        self.assertEqual(result["status"], "wrong_warning")
        self.assertIn("summary_warnings_length_mismatch", result["reasons"])

    def test_missing_warning_list_is_wrong_warning(self):
        del self.summary["warnings"]
        result = self.validate()
        self.assertEqual(result["status"], "wrong_warning")
        self.assertIn("summary_warnings_missing", result["reasons"])

    def test_failed_extracts_directory_is_failure(self):
        (self.work / "Failed-Extracts").mkdir()
        result = self.validate()
        self.assertEqual(result["status"], "failed")
        self.assertIn("failed_extracts_present", result["reasons"])

    def test_worker_failures_list_is_failure(self):
        self.summary["failures"] = [{"file": "wide_00.7z", "error": "boom"}]
        self.summary["failed"] = 1
        result = self.validate()
        self.assertEqual(result["status"], "failed")
        self.assertIn("summary_failures_nonempty", result["reasons"])
        self.assertIn("summary_failed_nonzero", result["reasons"])

    def test_worker_error_is_failure(self):
        self.summary["error"] = "synthetic worker error"
        result = self.validate()
        self.assertEqual(result["status"], "failed")
        self.assertIn("worker_error", result["reasons"])

    def test_failure_count_inconsistent_with_list_is_failed(self):
        self.summary["failed"] = 1
        result = self.validate()
        self.assertEqual(result["status"], "failed")
        self.assertIn("summary_failed_nonzero", result["reasons"])
        self.assertIn("summary_failures_length_mismatch", result["reasons"])

    def test_leftover_missing_extra_and_corrupt(self):
        leftover = self.work / "Leftover"
        expected = sorted(path.name for path in leftover.iterdir())
        self.assertTrue(expected)
        victim = leftover / expected[0]
        saved = victim.read_bytes()

        victim.unlink()
        result = self.validate()
        self.assertEqual(result["status"], "missing_output")
        self.assertIn("missing_leftover_file", result["reasons"])
        self.assertIn(f"Leftover/{expected[0]}", result["details"])

        victim.write_bytes(saved)
        (leftover / "extra-archive.7z").write_bytes(b"x")
        result = self.validate()
        self.assertEqual(result["status"], "unexpected_output")
        self.assertIn("unexpected_leftover_file", result["reasons"])
        (leftover / "extra-archive.7z").unlink()

        corrupt = bytearray(saved)
        corrupt[0] ^= 0xFF
        victim.write_bytes(bytes(corrupt))
        result = self.validate()
        self.assertEqual(result["status"], "corrupted_output")
        self.assertIn("leftover_checksum_mismatch", result["reasons"])
        victim.write_bytes(saved[:-1])
        result = self.validate()
        self.assertEqual(result["status"], "corrupted_output")
        self.assertIn("leftover_size_mismatch", result["reasons"])

    def test_leftover_directory_missing_or_contains_directory(self):
        leftover = self.work / "Leftover"
        saved = {path.name: path.read_bytes() for path in leftover.iterdir()}
        shutil.rmtree(leftover)
        result = self.validate()
        self.assertEqual(result["status"], "missing_output")
        self.assertIn("missing_leftover_dir", result["reasons"])
        leftover.mkdir()
        for name, data in saved.items():
            (leftover / name).write_bytes(data)
        (leftover / "nested").mkdir()
        result = self.validate()
        self.assertEqual(result["status"], "unexpected_output")
        self.assertIn("unexpected_leftover_directory", result["reasons"])

    def test_intermediate_tar_at_root_and_inside_output(self):
        (self.work / "plain_00.tar").write_bytes(b"not empty")
        result = self.validate()
        self.assertEqual(result["status"], "unexpected_output")
        self.assertIn("intermediate_tar_present", result["reasons"])
        (self.work / "plain_00.tar").unlink()
        dirname = min(self.layout)
        (self.work / dirname / "nested.tar").write_bytes(b"not empty")
        result = self.validate()
        self.assertEqual(result["status"], "unexpected_output")
        self.assertIn("intermediate_tar_present", result["reasons"])

    def test_source_left_at_root_is_unexpected_and_missing_leftover(self):
        source_name = min(p.name for p in (self.work / "Leftover").iterdir())
        leftover_source = self.work / "Leftover" / source_name
        (self.work / source_name).write_bytes(leftover_source.read_bytes())
        leftover_source.unlink()
        result = self.validate()
        self.assertEqual(result["status"], "missing_output")
        self.assertIn("missing_leftover_file", result["reasons"])
        self.assertIn("unexpected_work_entry", result["reasons"])

    def test_invalid_worker_result_and_missing_work_dir(self):
        result = bench_fixtures.validate_output(
            self.WORKLOAD, self.work, None, self.capabilities
        )
        self.assertEqual(result["status"], "failed")
        self.assertIn("worker_result_invalid", result["reasons"])
        result = self.validate(work=self.work / "missing")
        self.assertEqual(result["status"], "missing_output")
        self.assertIn("missing_work_dir", result["reasons"])

    def test_unknown_workload_rejected(self):
        with self.assertRaises(ValueError):
            bench_fixtures.validate_output(
                "unknown", self.work, self.summary, self.capabilities
            )

    def test_validation_reports_relative_details_only(self):
        dirname = min(self.layout)
        (self.work / dirname / "stray.bin").write_text("x", encoding="utf-8")
        result = self.validate()
        text = json.dumps(result)
        self.assertNotIn(str(self._case_dir), text)
        self.assertNotIn(str(self.work), text)
        self.assertTrue(
            all(not Path(detail).is_absolute() for detail in result["details"])
        )


@unittest.skipIf(
    bench_fixtures is None or extract_addons is None, "benchmark modules not available"
)
class AddonOutputValidationTests(unittest.TestCase):
    WORKLOAD = "fastgmad_single"

    @classmethod
    def setUpClass(cls):
        cls.base = Path(tempfile.mkdtemp(prefix="wd-correct-addon-"))
        cls._recipe = tiny_recipe()
        cls._recipe.__enter__()
        paths = bundled_tools()
        cls.tools = {
            "paths": paths,
            "cache": cls.base / "cache",
            "run_dir": cls.base / "template-run",
        }
        if not all(Path(value).is_file() for value in paths.values()):
            cls._recipe.__exit__(None, None, None)
            shutil.rmtree(cls.base, ignore_errors=True)
            raise unittest.SkipTest("bundled tools unavailable for this platform")
        bench_fixtures.ensure_fixtures(cls.tools["cache"], [cls.WORKLOAD], paths)
        cls.capabilities = bench_fixtures.collect_tool_capabilities(paths)
        old_cwd = os.getcwd()
        try:
            cls.template_work, cls.worker = run_addon_workload(cls.WORKLOAD, cls.tools)
        finally:
            os.chdir(old_cwd)

    @classmethod
    def tearDownClass(cls):
        cls._recipe.__exit__(None, None, None)
        shutil.rmtree(cls.base, ignore_errors=True)

    def setUp(self):
        self._case_dir = Path(tempfile.mkdtemp(prefix="wd-correct-addon-case-"))
        self.addCleanup(shutil.rmtree, self._case_dir, True)
        self.work = self._case_dir / "data"
        shutil.copytree(self.template_work, self.work)
        self.summary = copy.deepcopy(self.worker)
        self.capabilities = dict(self.capabilities)

    def validate(self, summary=None, capabilities=None):
        return bench_fixtures.validate_output(
            self.WORKLOAD,
            self.work,
            self.summary if summary is None else summary,
            self.capabilities if capabilities is None else capabilities,
        )

    def addon_dirs(self):
        return sorted((self.work / "Extracted-Addons").iterdir(), key=lambda p: p.name)

    def payload_file(self):
        for addon_dir in self.addon_dirs():
            payload = addon_dir / "build" / "single.bin"
            if payload.is_file():
                return payload
        self.fail("no extracted payload file found")

    def test_valid_tiny_gma_run_passes(self):
        result = self.validate()
        if self.capabilities.get("fastgmad_summary_v1"):
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["expected_warnings"], {})
            self.assertEqual(result["observed_warnings"], {})
        else:
            self.assertEqual(result["status"], "ok_with_expected_warnings")
            self.assertEqual(
                result["expected_warnings"], {"gma_checksum_unverified": 8}
            )
        self.assertEqual(result["files"], 8)
        self.assertEqual(result["reasons"], [])

    def test_old_fastgmad_capability_requires_unverified_warning(self):
        capabilities = {"fastgmad_summary_v1": False, "strict_supported": False}
        old_style = copy.deepcopy(self.summary)
        old_style["warnings"] = []
        old_style["warned"] = 8
        old_style["succeeded"] = self.summary["gma_processed"] - 8
        result = self.validate(summary=old_style, capabilities=capabilities)
        self.assertEqual(result["status"], "wrong_warning", result)
        self.assertIn("missing_expected_warnings", result["reasons"])
        self.assertEqual(result["expected_warnings"], {"gma_checksum_unverified": 8})

        summary = copy.deepcopy(old_style)
        summary["warnings"] = [
            {
                "file": f"single_{index}.gma",
                "message": "Checksums were not verified because this fastgmad build does not report them.",
            }
            for index in range(8)
        ]
        summary["warned"] = 8
        summary["succeeded"] = summary["gma_processed"] - 8
        result = self.validate(summary=summary, capabilities=capabilities)
        self.assertEqual(result["status"], "ok_with_expected_warnings", result)
        self.assertEqual(result["observed_warnings"], {"gma_checksum_unverified": 8})
        self.assertEqual(result["expected_warnings"], {"gma_checksum_unverified": 8})

    def test_same_size_corrupted_gma_output(self):
        path = self.payload_file()
        data = bytearray(path.read_bytes())
        data[10] ^= 0xFF
        path.write_bytes(bytes(data))
        result = self.validate()
        self.assertEqual(result["status"], "corrupted_output")
        self.assertIn("output_checksum_mismatch", result["reasons"])

    def test_wrong_size_gma_output(self):
        path = self.payload_file()
        path.write_bytes(path.read_bytes()[:-1])
        result = self.validate()
        self.assertEqual(result["status"], "corrupted_output")
        self.assertIn("output_size_mismatch", result["reasons"])

    def test_missing_gma_output_file(self):
        path = self.payload_file()
        path.unlink()
        result = self.validate()
        self.assertEqual(result["status"], "missing_output")
        self.assertIn("missing_output_file", result["reasons"])

    def test_extra_gma_output_file(self):
        addon_dir = self.addon_dirs()[0]
        (addon_dir / "build" / "extra.bin").write_bytes(b"extra")
        result = self.validate()
        self.assertEqual(result["status"], "unexpected_output")
        self.assertIn("unexpected_output_file", result["reasons"])

    def test_missing_or_invalid_addon_json(self):
        addon_dir = self.addon_dirs()[0]
        addon_json = addon_dir / "addon.json"
        saved = addon_json.read_text(encoding="utf-8")
        addon_json.unlink()
        result = self.validate()
        self.assertEqual(result["status"], "missing_output")
        self.assertIn("missing_addon_json", result["reasons"])
        addon_json.write_text("{broken", encoding="utf-8")
        result = self.validate()
        self.assertEqual(result["status"], "corrupted_output")
        self.assertIn("invalid_addon_json", result["reasons"])
        document = json.loads(saved)
        document["title"] = "Wrong Title"
        addon_json.write_text(json.dumps(document), encoding="utf-8")
        result = self.validate()
        self.assertEqual(result["status"], "corrupted_output")
        self.assertIn("addon_title_mismatch", result["reasons"])

    def test_unexpected_addon_directory(self):
        unexpected = self.work / "Extracted-Addons" / "StrayAddon"
        unexpected.mkdir()
        result = self.validate()
        self.assertEqual(result["status"], "unexpected_output")
        self.assertIn("unexpected_addon_directory", result["reasons"])

    def test_extra_addon_directory_is_count_mismatch(self):
        addon_dirs = self.addon_dirs()
        clone = self.work / "Extracted-Addons" / "Addon-99"
        shutil.copytree(addon_dirs[0], clone)
        result = self.validate()
        self.assertIn("addon_directory_count_mismatch", result["reasons"])
        self.assertEqual(result["status"], "unexpected_output")

    def test_failed_extracts_and_leftover_problems(self):
        failed = self.work / "Failed-Extracts"
        failed.mkdir()
        result = self.validate()
        self.assertEqual(result["status"], "failed")
        self.assertIn("failed_extracts_present", result["reasons"])
        shutil.rmtree(failed)
        leftover = self.work / "Leftover"
        leftover_file = leftover / "single_0.gma"
        leftover_file.unlink()
        result = self.validate()
        self.assertEqual(result["status"], "missing_output")
        self.assertIn("missing_leftover_file", result["reasons"])

    def test_wrong_summary_counts_and_warnings(self):
        self.summary["gma_processed"] -= 1
        result = self.validate()
        self.assertEqual(result["status"], "wrong_count")
        self.assertIn("summary_gma_processed_mismatch", result["reasons"])
        self.summary = copy.deepcopy(self.worker)
        self.summary["warnings"] = [
            {
                "file": "single_0.gma",
                "message": "fastgmad reported: 1 file did not match its checksum and may be damaged.",
            }
        ]
        self.summary["warned"] = 1
        self.summary["failed"] = 0
        self.summary["failures"] = []
        result = self.validate()
        self.assertEqual(result["status"], "wrong_warning")
        self.assertIn("unexpected_warnings", result["reasons"])


@unittest.skipIf(
    bench_fixtures is None or extract_addons is None, "benchmark modules not available"
)
class VolumeOutputValidationTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="wd-correct-volume-"))
        self.addCleanup(shutil.rmtree, self.base, True)
        if bench_fixtures is None:
            self.skipTest(f"bench_fixtures unavailable: {FIXTURES_IMPORT_ERROR}")
        if extract_addons is None:
            self.skipTest(f"workshop_decompressor unavailable: {CORE_IMPORT_ERROR}")

    def test_tiny_volume_pass_and_legacy_warning_enforcement(self):
        with tiny_recipe():
            paths = bundled_tools()
            _skip_if_tools_missing(self, paths)
            tools = {
                "paths": paths,
                "cache": self.base / "cache",
                "run_dir": self.base / "run",
            }
            bench_fixtures.ensure_fixtures(tools["cache"], ["volume"], paths)
            capabilities = bench_fixtures.collect_tool_capabilities(paths)
            old_cwd = os.getcwd()
            try:
                work, summary = run_addon_workload("volume", tools)
            finally:
                os.chdir(old_cwd)
            result = bench_fixtures.validate_output(
                "volume", work, summary, capabilities
            )
            summary_v1 = capabilities.get("fastgmad_summary_v1")
            expected = {} if summary_v1 else {"gma_checksum_unverified": 75}
            self.assertEqual(result["expected_warnings"], expected)
            self.assertEqual(result["observed_warnings"], expected)
            expected_status = "ok" if summary_v1 else "ok_with_expected_warnings"
            self.assertEqual(result["status"], expected_status, result)
            self.assertEqual(result["files"], 75)
            self.assertEqual(len(summary["failures"]), 0)

            mutated = copy.deepcopy(summary)
            if mutated["warnings"]:
                mutated["warnings"] = mutated["warnings"][1:]
            else:
                mutated["warnings"] = [
                    {"file": "unexpected.gma", "message": "checksum mismatch"}
                ]
            mutated["warned"] = len(mutated["warnings"])
            result = bench_fixtures.validate_output(
                "volume", work, mutated, capabilities
            )
            self.assertEqual(result["status"], "wrong_warning")
            if summary_v1:
                self.assertIn("unexpected_warnings", result["reasons"])
            else:
                self.assertIn("warning_counts_mismatch", result["reasons"])
            self.assertIn("summary_warned_mismatch", result["reasons"])


if __name__ == "__main__":
    unittest.main()
