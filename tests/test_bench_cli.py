import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bench_test_support as support

try:
    from benchmarks import bench_concurrency as cli
except ImportError as exc:
    cli = None
    IMPORT_ERROR = exc
else:
    IMPORT_ERROR = None


def run_cli(argv, env=None):
    stdout = io.StringIO()
    stderr = io.StringIO()
    environment = os.environ.copy()
    if env:
        for key, value in env.items():
            if value is None:
                environment.pop(key, None)
            else:
                environment[key] = value
    with (
        mock.patch.dict(os.environ, environment, clear=True),
        contextlib.redirect_stdout(stdout),
        contextlib.redirect_stderr(stderr),
    ):
        try:
            code = cli.main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
    return code, stdout.getvalue(), stderr.getvalue()


def make_invalid_sample(workload, attempt=0, status="invalid_measurement"):
    sample = support.make_sample(
        workload,
        attempt,
        wall=None,
        reported=None,
        cpu=None,
        memory=None,
        jitter=None,
        valid=False,
        correctness_status=status,
        reasons=["measurement_error"],
        exit_code=None,
        validation_status=status,
        processes_total=None,
        processes_active_at_query=None,
        accounting=None,
    )
    sample["metrics"]["cpu_utilization"] = None
    sample["metrics"]["files_per_second"] = None
    sample["metrics"]["mib_per_second"] = None
    sample["allocation"] = {
        "available": False,
        "capacity": None,
        "budget": None,
        "within_budget": None,
        "peak_slots": None,
        "stages": [],
    }
    return sample


@unittest.skipIf(cli is None, f"bench_concurrency.py unavailable: {IMPORT_ERROR}")
class CliArgumentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wd-cli-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_help_exits_zero(self):
        code, stdout, _stderr = run_cli(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("--profile", stdout)
        self.assertIn("--repeats", stdout)
        self.assertIn("--compare", stdout)
        self.assertIn("--update-baseline", stdout)

    def test_invalid_repeats_and_warmup_rejected_before_fixtures(self):
        with mock.patch.object(cli.bench_fixtures, "ensure_fixtures") as ensure:
            for args in (["--repeats", "0"], ["--repeats", "-2"], ["--warmup", "-1"]):
                with self.subTest(args=args):
                    code, _out, err = run_cli(args)
                    self.assertEqual(code, 2)
                    self.assertTrue(err.strip())
            ensure.assert_not_called()

    def test_profile_and_cases_are_mutually_exclusive(self):
        code, _out, err = run_cli(["--profile", "quick", "--cases", "volume"])
        self.assertEqual(code, 2)
        self.assertTrue(err.strip())

    def test_invalid_profile_and_cases_rejected_without_fixture_work(self):
        with mock.patch.object(cli.bench_fixtures, "ensure_fixtures") as ensure:
            code, _out, _err = run_cli(["--profile", "bogus"])
            self.assertEqual(code, 2)
            with mock.patch.object(
                cli.bench_fixtures,
                "resolve_workloads",
                side_effect=ValueError("bad case"),
            ):
                code, _out, err = run_cli(["--cases", "nope"])
            self.assertEqual(code, 2)
            self.assertIn("invalid workload selection", err)
            ensure.assert_not_called()

    def test_missing_core_dir_rejected(self):
        code, _out, err = run_cli(["--core-dir", str(self.tmp / "missing-core")])
        self.assertEqual(code, 2)
        self.assertIn("core directory does not exist", err)

    def test_output_target_validation(self):
        existing_dir = self.tmp / "a-directory"
        existing_dir.mkdir()
        cases = (
            (["--output", str(existing_dir)], "not a directory"),
            (
                ["--output", str(self.tmp / "missing-parent" / "report.json")],
                "parent directory",
            ),
            (
                ["--comparison-output", str(self.tmp / "comparison.json")],
                "requires --compare",
            ),
            (["--fail-on-regression"], "requires --compare"),
            (
                [
                    "--output",
                    str(self.tmp / "same.json"),
                    "--update-baseline",
                    str(self.tmp / "same.json"),
                ],
                "must not overwrite",
            ),
            (
                [
                    "--output",
                    str(self.tmp / "both.json"),
                    "--comparison-output",
                    str(self.tmp / "both.json"),
                    "--compare",
                    str(self.tmp / "baseline.json"),
                ],
                "must not share",
            ),
        )
        with mock.patch.object(cli.bench_fixtures, "ensure_fixtures") as ensure:
            for args, message in cases:
                with self.subTest(args=args):
                    code, _out, err = run_cli(args)
                    self.assertEqual(code, 2)
                    self.assertIn(message, err)
            ensure.assert_not_called()

    def test_compare_and_update_baseline_are_mutually_exclusive(self):
        code, _out, err = run_cli(
            ["--compare", "a.json", "--update-baseline", "b.json"]
        )
        self.assertEqual(code, 2)
        self.assertTrue(err.strip())

    def test_invalid_policy_baseline_and_update_target_rejected_early(self):
        bad_json = self.tmp / "bad.json"
        bad_json.write_text("{not json", encoding="utf-8")
        with mock.patch.object(cli.bench_fixtures, "ensure_fixtures") as ensure:
            for args in (
                ["--policy", str(bad_json)],
                ["--compare", str(bad_json)],
                ["--compare", str(self.tmp / "missing-baseline.json")],
                ["--update-baseline", str(bad_json)],
            ):
                with self.subTest(args=args):
                    code, _out, err = run_cli(args)
                    self.assertEqual(code, 2)
                    self.assertTrue(err.strip())
            ensure.assert_not_called()

    def test_missing_bundled_tools_returns_runtime_error(self):
        with mock.patch.object(
            cli,
            "_tool_paths",
            return_value={
                "seven_zip": str(self.tmp / "no-7z"),
                "fastgmad": str(self.tmp / "no-fg"),
            },
        ):
            code, _out, err = run_cli(["--cases", "mix_4_0_2"])
        self.assertEqual(code, 1)
        self.assertIn("missing bundled tools", err)


@unittest.skipIf(cli is None, f"bench_concurrency.py unavailable: {IMPORT_ERROR}")
class WorkerSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wd-cli-worker-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.old_cwd = os.getcwd()

    def tearDown(self):
        os.chdir(self.old_cwd)

    def test_worker_mode_requires_internal_env_flag(self):
        os.chdir(self.tmp)
        with mock.patch.object(cli, "run_worker") as worker:
            code, _out, err = run_cli(
                ["--worker-mode", "archives"], env={cli.WORKER_ENV_FLAG: None}
            )
        self.assertEqual(code, 2)
        self.assertIn("internal benchmark entry point", err)
        worker.assert_not_called()

    def test_worker_mode_refuses_cwd_inside_repository_even_with_flag(self):
        os.chdir(cli.PROJECT)
        with mock.patch.object(cli, "run_worker") as worker:
            code, _out, err = run_cli(
                ["--worker-mode", "archives"], env={cli.WORKER_ENV_FLAG: "1"}
            )
        self.assertEqual(code, 2)
        self.assertIn("refusing to run benchmark worker inside the repository", err)
        worker.assert_not_called()

    def test_worker_mode_success_and_failure_exit_codes(self):
        os.chdir(self.tmp)
        with mock.patch.object(cli, "run_worker") as worker:
            code, _out, _err = run_cli(
                ["--worker-mode", "addons"], env={cli.WORKER_ENV_FLAG: "1"}
            )
        self.assertEqual(code, 0)
        worker.assert_called_once()
        with mock.patch.object(cli, "run_worker", side_effect=RuntimeError("boom")):
            code, _out, err = run_cli(
                ["--worker-mode", "addons"], env={cli.WORKER_ENV_FLAG: "1"}
            )
        self.assertEqual(code, 1)
        self.assertIn("boom", err)

    def test_worker_result_parser_handles_missing_duplicate_and_invalid(self):
        from benchmarks import bench_concurrency

        self.assertEqual(
            bench_concurrency._parse_worker_result("noise only"),
            (None, "result_missing"),
        )
        self.assertEqual(
            bench_concurrency._parse_worker_result("RESULT {}\nRESULT {}\n"),
            (None, "result_duplicate"),
        )
        self.assertEqual(
            bench_concurrency._parse_worker_result("RESULT {bad json}\n"),
            (None, "result_invalid"),
        )
        self.assertEqual(
            bench_concurrency._parse_worker_result("RESULT []\n"),
            (None, "result_invalid"),
        )
        parsed, error = bench_concurrency._parse_worker_result(
            'banner\nRESULT {"elapsed_seconds": 1.0}\ntrailer\n'
        )
        self.assertIsNone(error)
        self.assertEqual(parsed, {"elapsed_seconds": 1.0})

    def test_atomic_json_write_replaces_and_leaves_no_temp_file(self):
        from benchmarks import bench_concurrency

        target = self.tmp / "nested" / "report.json"
        bench_concurrency._write_json_atomic(target, {"a": 1})
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"a": 1})
        bench_concurrency._write_json_atomic(target, {"a": 2})
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"a": 2})
        leftovers = [p.name for p in target.parent.iterdir() if p.name != target.name]
        self.assertEqual(leftovers, [])
        with self.assertRaises(ValueError):
            bench_concurrency._write_json_atomic(target, {"a": float("nan")})
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"a": 2})
        leftovers = [p.name for p in target.parent.iterdir() if p.name != target.name]
        self.assertEqual(leftovers, [])

    def test_worker_mode_subprocess_refuses_repo_and_runs_empty_outside(self):
        script = str(Path(cli.__file__).resolve())
        base_env = os.environ.copy()
        base_env.pop(cli.WORKER_ENV_FLAG, None)
        denied = subprocess.run(
            [sys.executable, script, "--worker-mode", "archives"],
            cwd=str(self.tmp),
            env=base_env,
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )
        self.assertEqual(denied.returncode, 2)
        self.assertIn("internal benchmark entry point", denied.stderr)
        self.assertNotIn("RESULT ", denied.stdout)
        self.assertEqual(list(self.tmp.iterdir()), [])

        repo_denied = subprocess.run(
            [sys.executable, script, "--worker-mode", "archives"],
            cwd=str(cli.PROJECT),
            env={**base_env, cli.WORKER_ENV_FLAG: "1"},
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )
        self.assertEqual(repo_denied.returncode, 2)
        self.assertIn(
            "refusing to run benchmark worker inside the repository", repo_denied.stderr
        )
        for name in (
            "Extracted-Addons",
            "Extracted-Bin",
            "Leftover",
            "Failed-Extracts",
        ):
            self.assertFalse((cli.PROJECT / name).exists())

        allowed = subprocess.run(
            [sys.executable, script, "--worker-mode", "archives"],
            cwd=str(self.tmp),
            env={**base_env, cli.WORKER_ENV_FLAG: "1"},
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        result_lines = [
            line for line in allowed.stdout.splitlines() if line.startswith("RESULT ")
        ]
        self.assertEqual(len(result_lines), 1)
        payload = json.loads(result_lines[0][7:])
        self.assertEqual(payload["found"], 0)
        self.assertEqual(payload["processed"], 0)
        self.assertEqual(payload["failed"], 0)
        self.assertIn("allocation", payload)

    def test_application_identity_for_external_core_has_null_git_fields(self):
        from benchmarks import bench_concurrency

        core = self.tmp / "external-core"
        core.mkdir()
        (core / "utils.py").write_text("APP_VERSION = '9.9.9'\n", encoding="utf-8")
        identity = bench_concurrency._application_identity(core, None)
        self.assertEqual(identity["version"], "9.9.9")
        self.assertIsNone(identity["commit"])
        self.assertIsNone(identity["dirty"])
        self.assertRegex(identity["core_sha256"], r"^[0-9a-f]{64}$")


@unittest.skipIf(cli is None, f"bench_concurrency.py unavailable: {IMPORT_ERROR}")
class CliFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wd-cli-flow-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.calls = []

    def _fake_run_sample(self, valid=True, invalid_workload=None):
        def fake(workload_id, attempt, **kwargs):
            self.calls.append(
                {
                    "workload": workload_id,
                    "attempt": attempt,
                    "label": kwargs.get("label"),
                }
            )
            if not valid and (
                invalid_workload is None or workload_id == invalid_workload
            ):
                sample = make_invalid_sample(workload_id, attempt)
            else:
                sample = support.make_sample(workload_id, attempt)
            return sample, support.make_manifest(workload_id), {}

        return fake

    @contextlib.contextmanager
    def _patched_environment(self, run_sample, compare_result=None):
        patches = [
            mock.patch.object(cli, "_load_core_utils", return_value=None),
            mock.patch.object(
                cli,
                "_application_identity",
                return_value={
                    "name": "WorkshopDecompressor",
                    "version": "2.9.0",
                    "commit": None,
                    "dirty": None,
                    "core_sha256": "a" * 64,
                },
            ),
            mock.patch.object(
                cli.bench_measurement,
                "collect_environment",
                return_value=support.make_environment(),
            ),
            mock.patch.object(cli.bench_fixtures, "ensure_fixtures", return_value={}),
            mock.patch.object(
                cli.bench_fixtures,
                "collect_tool_capabilities",
                return_value={"fastgmad_report_v2": True, "strict_supported": True},
            ),
            mock.patch.object(
                cli.bench_fixtures,
                "workload_definition",
                side_effect=support.make_definition,
            ),
            mock.patch.object(
                cli.bench_regression, "aggregate_samples", return_value={}
            ),
            mock.patch.object(
                cli.bench_regression, "validate_run_report", return_value=None
            ),
            mock.patch.object(cli.bench_regression, "default_policy", return_value={}),
            mock.patch.object(cli.bench_regression, "load_policy", return_value={}),
            mock.patch.object(cli, "_run_sample", side_effect=run_sample),
        ]
        if compare_result is not None:
            patches.extend(
                [
                    mock.patch.object(
                        cli.bench_regression,
                        "validate_baseline",
                        return_value={"synthetic": True},
                    ),
                    mock.patch.object(
                        cli.bench_regression,
                        "compare_reports",
                        return_value=compare_result,
                    ),
                    mock.patch.object(
                        cli.bench_regression,
                        "format_comparison",
                        return_value="comparison",
                    ),
                ]
            )
        with contextlib.ExitStack() as stack:
            mocks = [stack.enter_context(patch) for patch in patches]
            yield mocks

    def test_quick_profile_defaults_to_one_repeat_without_warmup(self):
        output = self.tmp / "quick.json"
        with self._patched_environment(self._fake_run_sample()):
            code, _out, err = run_cli(["--profile", "quick", "--output", str(output)])
        self.assertEqual(code, 0, err)
        quick = ["archive_single_7z", "mix_4_0_2", "mix_0_2_6", "mix_1_1_8"]
        self.assertEqual([call["workload"] for call in self.calls], quick)
        self.assertTrue(all(call["attempt"] == 0 for call in self.calls))
        self.assertFalse(any("warmup" in (call["label"] or "") for call in self.calls))
        report = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(report["kind"], "benchmark_run")
        self.assertEqual(len(report["samples"]), 4)
        self.assertEqual(list(report["workload_definitions"]), quick)

    def test_full_profile_defaults_to_five_repeats(self):
        with self._patched_environment(self._fake_run_sample()):
            code, _out, err = run_cli(["--profile", "full"])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.calls), 14 * 5)
        self.assertEqual([call["attempt"] for call in self.calls[:14]], [0] * 14)
        self.assertEqual([call["attempt"] for call in self.calls[-14:]], [4] * 14)

    def test_targeted_cases_default_to_five_repeats_and_allow_override(self):
        with self._patched_environment(self._fake_run_sample()):
            code, _out, err = run_cli(["--cases", "mix_4_0_2"])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.calls), 5)
        self.assertEqual([call["attempt"] for call in self.calls], [0, 1, 2, 3, 4])
        self.calls.clear()
        with self._patched_environment(self._fake_run_sample()):
            code, _out, err = run_cli(["--cases", "mix_4_0_2", "--repeats", "2"])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.calls), 2)

    def test_warmup_runs_are_excluded_from_report(self):
        output = self.tmp / "warm.json"
        with self._patched_environment(self._fake_run_sample()):
            code, _out, err = run_cli(
                [
                    "--cases",
                    "mix_4_0_2",
                    "--repeats",
                    "2",
                    "--warmup",
                    "1",
                    "--output",
                    str(output),
                ]
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.calls), 3)
        self.assertIn("warmup", self.calls[0]["label"])
        self.assertNotIn("warmup", self.calls[1]["label"])
        self.assertEqual([call["attempt"] for call in self.calls[1:]], [0, 1])
        report = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(len(report["samples"]), 2)
        self.assertEqual([sample["attempt"] for sample in report["samples"]], [0, 1])
        self.assertEqual(report["measurement_conditions"]["warmup_samples"], 1)

    def test_failed_warmup_aborts_before_measured_samples(self):
        calls = []

        def fake(workload_id, attempt, **kwargs):
            calls.append(kwargs.get("label"))
            return (
                make_invalid_sample(workload_id, attempt),
                support.make_manifest(workload_id),
                {},
            )

        with self._patched_environment(fake):
            code, _out, err = run_cli(
                ["--cases", "mix_4_0_2", "--repeats", "2", "--warmup", "1"]
            )
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), 1)
        self.assertIn("warm-up failed", err)

    def test_invalid_measured_sample_returns_one_and_report_keeps_it(self):
        output = self.tmp / "invalid.json"
        with self._patched_environment(self._fake_run_sample(valid=False)):
            code, _out, err = run_cli(
                ["--cases", "mix_4_0_2", "--repeats", "2", "--output", str(output)]
            )
        self.assertEqual(code, 1)
        self.assertIn("samples were invalid", err)
        report = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(len(report["samples"]), 2)
        self.assertTrue(all(not sample["valid"] for sample in report["samples"]))
        self.assertTrue(
            all(
                sample["correctness_status"] == "invalid_measurement"
                for sample in report["samples"]
            )
        )
        self.assertTrue(
            all(
                sample["validation"]["status"] == "invalid_measurement"
                for sample in report["samples"]
            )
        )

    def test_fail_on_regression_exit_mapping(self):
        baseline = self.tmp / "baseline.json"
        baseline.write_text("{}", encoding="utf-8")
        cases = {
            "stable": 0,
            "improvement": 0,
            "regression": 3,
            "incompatible": 4,
            "insufficient_data": 4,
            "correctness_failure": 1,
        }
        for classification, expected in cases.items():
            with self.subTest(classification=classification):
                comparison_output = self.tmp / f"comparison-{classification}.json"
                comparison = {
                    "outcome": {"classification": classification},
                    "marker": classification,
                }
                with self._patched_environment(
                    self._fake_run_sample(), compare_result=comparison
                ):
                    code, _out, err = run_cli(
                        [
                            "--cases",
                            "mix_4_0_2",
                            "--repeats",
                            "1",
                            "--compare",
                            str(baseline),
                            "--fail-on-regression",
                            "--comparison-output",
                            str(comparison_output),
                        ]
                    )
                self.assertEqual(code, expected, err)
                self.assertEqual(
                    json.loads(comparison_output.read_text(encoding="utf-8")),
                    comparison,
                )

    def test_comparison_without_fail_flag_is_informational(self):
        baseline = self.tmp / "baseline.json"
        baseline.write_text("{}", encoding="utf-8")
        comparison = {"outcome": {"classification": "regression"}}
        with self._patched_environment(
            self._fake_run_sample(), compare_result=comparison
        ):
            code, _out, err = run_cli(
                ["--cases", "mix_4_0_2", "--repeats", "1", "--compare", str(baseline)]
            )
        self.assertEqual(code, 0, err)

    def test_update_baseline_calls_library_and_maps_refusal(self):
        target = self.tmp / "baseline.json"
        saved = {"path": str(target), "archived": None, "baseline_id": "abc"}
        with (
            self._patched_environment(self._fake_run_sample()),
            mock.patch.object(
                cli.bench_regression, "update_baseline", return_value=saved
            ) as update,
        ):
            code, out, err = run_cli(
                [
                    "--cases",
                    "mix_4_0_2",
                    "--repeats",
                    "1",
                    "--update-baseline",
                    str(target),
                ]
            )
        self.assertEqual(code, 0, err)
        update.assert_called_once()
        self.assertIn("Baseline saved", out)
        with (
            self._patched_environment(self._fake_run_sample()),
            mock.patch.object(
                cli.bench_regression,
                "update_baseline",
                side_effect=cli.bench_regression.RegressionError("refused"),
            ),
        ):
            code, _out, err = run_cli(
                [
                    "--cases",
                    "mix_4_0_2",
                    "--repeats",
                    "1",
                    "--update-baseline",
                    str(target),
                ]
            )
        self.assertEqual(code, 2)
        self.assertIn("baseline update refused", err)


@unittest.skipIf(cli is None, f"bench_concurrency.py unavailable: {IMPORT_ERROR}")
class CliRegressionIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wd-cli-integration-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    @contextlib.contextmanager
    def _environment(self, wall, environment=None):
        calls = []

        def fake_run_sample(workload_id, attempt, **kwargs):
            calls.append((workload_id, attempt))
            return (
                support.make_sample(workload_id, attempt, wall=wall),
                support.make_manifest(workload_id),
                {},
            )

        env = environment or support.make_environment()
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                mock.patch.object(cli, "_load_core_utils", return_value=None)
            )
            stack.enter_context(
                mock.patch.object(
                    cli,
                    "_application_identity",
                    return_value={
                        "name": "WorkshopDecompressor",
                        "version": "2.9.0",
                        "commit": None,
                        "dirty": None,
                        "core_sha256": "a" * 64,
                    },
                )
            )
            stack.enter_context(
                mock.patch.object(
                    cli.bench_measurement, "collect_environment", return_value=env
                )
            )
            stack.enter_context(
                mock.patch.object(
                    cli.bench_fixtures, "ensure_fixtures", return_value={}
                )
            )
            stack.enter_context(
                mock.patch.object(
                    cli.bench_fixtures,
                    "collect_tool_capabilities",
                    return_value={
                        "fastgmad_report_v2": True,
                        "strict_supported": True,
                    },
                )
            )
            stack.enter_context(
                mock.patch.object(
                    cli.bench_fixtures,
                    "workload_definition",
                    side_effect=support.make_definition,
                )
            )
            stack.enter_context(
                mock.patch.object(cli, "_run_sample", side_effect=fake_run_sample)
            )
            yield calls

    def test_baseline_compare_and_fail_on_regression_end_to_end(self):
        baseline = self.tmp / "baseline.json"
        run_report = self.tmp / "run.json"
        with self._environment(10.0) as calls:
            code, _out, err = run_cli(
                [
                    "--cases",
                    "mix_4_0_2",
                    "--repeats",
                    "5",
                    "--update-baseline",
                    str(baseline),
                    "--output",
                    str(run_report),
                ]
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(len(calls), 5)
        self.assertTrue(baseline.is_file())
        self.assertTrue(run_report.is_file())
        baseline_doc = json.loads(baseline.read_text(encoding="utf-8"))
        self.assertEqual(baseline_doc["kind"], "baseline")
        self.assertRegex(baseline_doc["baseline_id"], r"^[0-9a-f]{64}$")

        stable_output = self.tmp / "stable.json"
        with self._environment(10.0):
            code, _out, err = run_cli(
                [
                    "--cases",
                    "mix_4_0_2",
                    "--repeats",
                    "5",
                    "--compare",
                    str(baseline),
                    "--fail-on-regression",
                    "--comparison-output",
                    str(stable_output),
                ]
            )
        self.assertEqual(code, 0, err)
        stable = json.loads(stable_output.read_text(encoding="utf-8"))
        self.assertEqual(stable["kind"], "comparison")
        self.assertEqual(stable["outcome"]["classification"], "stable")

        slower_output = self.tmp / "slower.json"
        with self._environment(12.0):
            code, _out, err = run_cli(
                [
                    "--cases",
                    "mix_4_0_2",
                    "--repeats",
                    "5",
                    "--compare",
                    str(baseline),
                    "--fail-on-regression",
                    "--comparison-output",
                    str(slower_output),
                ]
            )
        self.assertEqual(code, 3, err)
        slower = json.loads(slower_output.read_text(encoding="utf-8"))
        self.assertEqual(slower["outcome"]["classification"], "regression")
        self.assertEqual(slower["outcome"]["regressions"][0]["metric"], "wall")

        with self._environment(12.0):
            code, _out, err = run_cli(
                [
                    "--cases",
                    "mix_4_0_2",
                    "--repeats",
                    "5",
                    "--compare",
                    str(baseline),
                ]
            )
        self.assertEqual(code, 0, err)

        insufficient_output = self.tmp / "insufficient.json"
        with self._environment(10.0):
            code, _out, err = run_cli(
                [
                    "--cases",
                    "mix_4_0_2",
                    "--repeats",
                    "2",
                    "--compare",
                    str(baseline),
                    "--fail-on-regression",
                    "--comparison-output",
                    str(insufficient_output),
                ]
            )
        self.assertEqual(code, 4, err)
        insufficient = json.loads(insufficient_output.read_text(encoding="utf-8"))
        self.assertEqual(insufficient["outcome"]["classification"], "insufficient_data")

        changed_env = support.make_environment()
        changed_env["cpu"]["logical_cpus"] = 16
        incompatible_output = self.tmp / "incompatible.json"
        with self._environment(10.0, environment=changed_env):
            code, _out, err = run_cli(
                [
                    "--cases",
                    "mix_4_0_2",
                    "--repeats",
                    "5",
                    "--compare",
                    str(baseline),
                    "--fail-on-regression",
                    "--comparison-output",
                    str(incompatible_output),
                ]
            )
        self.assertEqual(code, 4, err)
        incompatible = json.loads(incompatible_output.read_text(encoding="utf-8"))
        self.assertEqual(incompatible["outcome"]["classification"], "incompatible")

    def test_baseline_update_refuses_incompatible_environment(self):
        baseline = self.tmp / "baseline.json"
        with self._environment(10.0):
            code, _out, err = run_cli(
                [
                    "--cases",
                    "mix_4_0_2",
                    "--repeats",
                    "5",
                    "--update-baseline",
                    str(baseline),
                ]
            )
        self.assertEqual(code, 0, err)
        original = baseline.read_bytes()
        changed_env = support.make_environment()
        changed_env["tools"]["seven_zip"]["sha256"] = "f" * 64
        with self._environment(10.0, environment=changed_env):
            code, _out, err = run_cli(
                [
                    "--cases",
                    "mix_4_0_2",
                    "--repeats",
                    "5",
                    "--update-baseline",
                    str(baseline),
                ]
            )
        self.assertEqual(code, 2, err)
        self.assertIn("baseline update refused", err)
        self.assertEqual(baseline.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
