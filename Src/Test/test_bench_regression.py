import copy
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

TEST_DIR = Path(__file__).resolve().parent
CORE_DIR = TEST_DIR.parent / "core"
for path in (TEST_DIR, CORE_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import bench_regression as reg
import bench_test_support as support

WORKLOAD = "mix_4_0_2"


def make_policy(**metric_overrides):
    policy = reg.default_policy()
    required = metric_overrides.pop("required_metrics", None)
    for key, value in metric_overrides.items():
        policy["metrics"][key].update(value)
    if required is not None:
        policy["required_metrics"] = required
    return policy


def _pick(value, index, default):
    if value is None:
        return default
    if isinstance(value, (list, tuple)):
        if index >= len(value):
            return default
        return value[index]
    return value


def build_report(
    workload=WORKLOAD,
    *,
    walls=(10.0, 10.0, 10.0, 10.0, 10.0),
    cpu=None,
    memory=None,
    jitter=None,
    samples=None,
    statuses=None,
    valids=None,
    environment=None,
    conditions=None,
    definitions=None,
    manifests=None,
    run_id="run-synthetic-001",
    harness_version=support.HARNESS_VERSION,
):
    if samples is None:
        samples = []
        count = len(walls)
        for index in range(count):
            status = _pick(statuses, index, "ok")
            valid = _pick(valids, index, True)
            sample = support.make_sample(
                workload,
                index,
                wall=_pick(walls, index, 10.0),
                cpu=_pick(cpu, index, 2.0),
                memory=_pick(memory, index, 100.0),
                jitter=_pick(jitter, index, 1.0),
                valid=valid,
                correctness_status=status,
                reasons=[]
                if status in ("ok", "ok_with_expected_warnings")
                else ["validation_failed"],
                exit_code=0 if valid else 1,
                validation_status=status,
            )
            samples.append(sample)
    return support.make_run_report(
        samples,
        run_id=run_id,
        harness_version=harness_version,
        environment=environment,
        conditions=conditions,
        workload_definitions=definitions,
        fixture_manifests=manifests,
    )


def compare(baseline, candidate, policy=None):
    return reg.compare_reports(baseline, candidate, policy)


@unittest.skipIf(
    not hasattr(reg, "compare_reports"), "bench_regression.py not available"
)
class PolicyAndAggregateTests(unittest.TestCase):
    def test_default_policy_is_independent_deep_copy(self):
        first = reg.default_policy()
        second = reg.default_policy()
        self.assertEqual(first, second)
        first["metrics"]["wall"]["min_samples"] = 99
        self.assertNotEqual(first, reg.default_policy())
        self.assertNotEqual(first, second)
        validated = reg.validate_policy(second)
        self.assertIsNot(validated, second)
        validated["metrics"]["wall"]["enabled"] = False
        self.assertTrue(second["metrics"]["wall"]["enabled"])

    def test_default_policy_matches_required_starting_thresholds(self):
        policy = reg.default_policy()
        self.assertEqual(policy["metrics"]["wall"]["min_samples"], 5)
        self.assertEqual(policy["metrics"]["wall"]["min_relative_change"], 0.10)
        self.assertEqual(policy["metrics"]["wall"]["min_absolute_change"], 0.05)
        self.assertEqual(policy["metrics"]["wall"]["major_relative_change"], 0.20)
        self.assertEqual(policy["metrics"]["wall"]["critical_relative_change"], 0.40)
        self.assertEqual(policy["metrics"]["cpu"]["min_samples"], 5)
        self.assertEqual(policy["metrics"]["cpu"]["min_relative_change"], 0.15)
        self.assertEqual(policy["metrics"]["cpu"]["min_absolute_change"], 0.10)
        self.assertEqual(policy["metrics"]["cpu"]["major_relative_change"], 0.30)
        self.assertEqual(policy["metrics"]["cpu"]["critical_relative_change"], 0.60)
        self.assertEqual(policy["metrics"]["memory"]["min_samples"], 5)
        self.assertEqual(policy["metrics"]["memory"]["min_relative_change"], 0.15)
        self.assertEqual(policy["metrics"]["memory"]["min_absolute_change"], 8.0)
        self.assertEqual(policy["metrics"]["memory"]["major_relative_change"], 0.30)
        self.assertEqual(policy["metrics"]["memory"]["critical_relative_change"], 0.60)
        self.assertFalse(policy["metrics"]["scheduling_jitter"]["enabled"])
        self.assertGreaterEqual(
            policy["metrics"]["wall"]["major_relative_change"],
            policy["metrics"]["wall"]["min_relative_change"],
        )
        self.assertGreaterEqual(
            policy["metrics"]["wall"]["critical_relative_change"],
            policy["metrics"]["wall"]["major_relative_change"],
        )

    def test_policy_rejects_unknown_missing_and_invalid_values(self):
        base = reg.default_policy()
        mutations = []
        bad = copy.deepcopy(base)
        bad["unexpected"] = 1
        mutations.append(bad)
        bad = copy.deepcopy(base)
        del bad["metrics"]["wall"]
        mutations.append(bad)
        bad = copy.deepcopy(base)
        bad["metrics"]["wall"]["unknown"] = 1
        mutations.append(bad)
        bad = copy.deepcopy(base)
        bad["metrics"]["wall"]["min_samples"] = 1
        mutations.append(bad)
        bad = copy.deepcopy(base)
        bad["metrics"]["wall"]["min_relative_change"] = 0
        mutations.append(bad)
        bad = copy.deepcopy(base)
        bad["metrics"]["wall"]["min_relative_change"] = float("nan")
        mutations.append(bad)
        bad = copy.deepcopy(base)
        bad["metrics"]["wall"]["major_relative_change"] = 0.01
        bad["metrics"]["wall"]["min_relative_change"] = 0.05
        mutations.append(bad)
        bad = copy.deepcopy(base)
        bad["metrics"]["cpu"]["critical_relative_change"] = 0.10
        bad["metrics"]["cpu"]["major_relative_change"] = 0.20
        mutations.append(bad)
        bad = copy.deepcopy(base)
        bad["required_metrics"] = ["wall", "wall"]
        mutations.append(bad)
        bad = copy.deepcopy(base)
        bad["required_metrics"] = ["nope"]
        mutations.append(bad)
        bad = copy.deepcopy(base)
        bad["required_metrics"] = ["scheduling_jitter"]
        mutations.append(bad)
        bad = copy.deepcopy(base)
        bad["schema_version"] = 2
        mutations.append(bad)
        for index, policy in enumerate(mutations):
            with self.subTest(index=index), self.assertRaises(reg.RegressionError):
                reg.validate_policy(policy)

    def test_load_policy_rejects_malformed_and_non_finite_json(self):
        tmp = Path(tempfile.mkdtemp(prefix="wd-policy-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        bad = tmp / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        with self.assertRaises(reg.RegressionError):
            reg.load_policy(bad)
        nan_file = tmp / "nan.json"
        nan_file.write_text('{"schema_version": 1, "metrics": NaN}', encoding="utf-8")
        with self.assertRaises(reg.RegressionError):
            reg.load_policy(nan_file)
        good = tmp / "good.json"
        good.write_text(json.dumps(reg.default_policy()), encoding="utf-8")
        self.assertEqual(
            reg.load_policy(good), reg.validate_policy(reg.default_policy())
        )

    def test_aggregate_uses_only_valid_samples_and_reports_mad_percentiles(self):
        samples = [
            support.make_sample(
                WORKLOAD, 0, wall=10.0, cpu=1.0, memory=100.0, jitter=1.0
            ),
            support.make_sample(
                WORKLOAD, 1, wall=12.0, cpu=2.0, memory=110.0, jitter=2.0
            ),
            support.make_sample(
                WORKLOAD,
                2,
                wall=100.0,
                cpu=50.0,
                memory=500.0,
                jitter=20.0,
                valid=False,
                correctness_status="failed",
                validation_status="failed",
            ),
            support.make_sample(
                WORKLOAD,
                3,
                wall=14.0,
                cpu=3.0,
                memory=120.0,
                jitter=3.0,
                correctness_status="ok_with_expected_warnings",
                validation_status="ok_with_expected_warnings",
            ),
        ]
        aggregated = reg.aggregate_samples(samples)[WORKLOAD]
        self.assertEqual(aggregated["attempted"], 4)
        self.assertEqual(aggregated["valid"], 3)
        self.assertEqual(aggregated["invalid"], 1)
        self.assertFalse(aggregated["correctness_ok"])
        wall = aggregated["metrics"]["wall"]
        self.assertEqual(wall["n"], 3)
        self.assertEqual(wall["min"], 10.0)
        self.assertEqual(wall["median"], 12.0)
        self.assertEqual(wall["max"], 14.0)
        self.assertEqual(wall["mad"], 2.0)
        self.assertIsNone(wall["percentiles"]["p50"])
        self.assertIsNone(wall["percentiles"]["p90"])
        self.assertEqual(aggregated["metrics"]["cpu"]["median"], 2.0)
        self.assertEqual(aggregated["metrics"]["memory"]["median"], 110.0)
        self.assertEqual(aggregated["metrics"]["scheduling_jitter"]["median"], 2.0)

    def test_aggregate_percentiles_require_enough_samples(self):
        four = [
            support.make_sample(WORKLOAD, index, wall=value)
            for index, value in enumerate((10.0, 12.0, 14.0, 16.0))
        ]
        wall = reg.aggregate_samples(four)[WORKLOAD]["metrics"]["wall"]
        self.assertIsNotNone(wall["percentiles"]["p25"])
        self.assertEqual(wall["percentiles"]["p50"], 13.0)
        self.assertIsNotNone(wall["percentiles"]["p75"])
        self.assertIsNone(wall["percentiles"]["p90"])
        twenty = [
            support.make_sample(WORKLOAD, index, wall=float(index + 1))
            for index in range(20)
        ]
        wall = reg.aggregate_samples(twenty)[WORKLOAD]["metrics"]["wall"]
        self.assertIsNotNone(wall["percentiles"]["p90"])
        self.assertIsNotNone(wall["percentiles"]["p95"])

    def test_aggregate_only_clean_workload_has_correctness_ok(self):
        clean = support.make_sample(WORKLOAD, 0)
        aggregated = reg.aggregate_samples([clean])[WORKLOAD]
        self.assertTrue(aggregated["correctness_ok"])
        self.assertEqual(reg.aggregate_samples([]), {})


@unittest.skipIf(
    not hasattr(reg, "validate_run_report"), "bench_regression.py not available"
)
class ReportAndBaselineSchemaTests(unittest.TestCase):
    def test_valid_report_and_baseline_roundtrip(self):
        report = build_report()
        reg.validate_run_report(report)
        baseline = reg.make_baseline(report, saved_at="2026-01-02T03:04:05Z")
        self.assertEqual(baseline["schema_version"], 1)
        self.assertEqual(baseline["kind"], "baseline")
        self.assertRegex(baseline["baseline_id"], r"^[0-9a-f]{64}$")
        self.assertIsNot(baseline["run"], report)
        self.assertEqual(reg.validate_baseline(baseline), report)
        json.dumps(baseline)

    def test_external_null_identity_fields_are_accepted(self):
        report = build_report()
        report["application_identity"]["commit"] = None
        report["application_identity"]["dirty"] = None
        reg.validate_run_report(report)
        self.assertIsNone(
            reg.validate_baseline(
                reg.make_baseline(report, policy=make_policy(wall={"min_samples": 2}))
            )["application_identity"]["commit"]
        )

    def test_report_schema_rejects_tampered_or_malformed_reports(self):
        base = build_report()
        bad_reports = []

        def mutated(mutator):
            report = copy.deepcopy(base)
            mutator(report)
            return report

        bad_reports.append(mutated(lambda r: r.update(kind="baseline")))
        bad_reports.append(mutated(lambda r: r.update(schema_version=2)))
        bad_reports.append(mutated(lambda r: r.pop("timestamp_utc")))
        bad_reports.append(mutated(lambda r: r.update(timestamp_utc="not-a-timestamp")))
        bad_reports.append(mutated(lambda r: r.update(samples=[])))
        bad_reports.append(mutated(lambda r: r["application_identity"].update(name="")))
        bad_reports.append(
            mutated(lambda r: r["application_identity"].update(version=None))
        )
        bad_reports.append(
            mutated(lambda r: r["workload_definitions"][WORKLOAD].update(mode="other"))
        )
        bad_reports.append(mutated(lambda r: r["fixture_manifests"].pop(WORKLOAD)))
        bad_reports.append(
            mutated(
                lambda r: r["samples"][0]["metrics"].update(wall_seconds=float("nan"))
            )
        )
        bad_reports.append(
            mutated(lambda r: r["samples"][0]["metrics"].update(wall_seconds="10"))
        )
        bad_reports.append(mutated(lambda r: r["samples"][0].pop("validation")))
        bad_reports.append(
            mutated(lambda r: r["samples"][0]["validation"].pop("expected_warnings"))
        )
        bad_reports.append(
            mutated(lambda r: r["samples"][0].update(workload="unknown_workload"))
        )
        bad_reports.append(mutated(lambda r: r["samples"][0].update(attempt=-1)))
        bad_reports.append(
            mutated(lambda r: r["samples"][0]["allocation"].update(stages={}))
        )
        bad_reports.append(
            mutated(lambda r: r["environment"]["cpu"].update(logical_cpus=0))
        )
        bad_reports.append(
            mutated(lambda r: r["environment"]["tools"]["seven_zip"].update(sha256=""))
        )
        bad_reports.append(
            mutated(lambda r: r["measurement_conditions"].update(timeout_seconds=0))
        )
        bad_reports.append(mutated(lambda r: r["aggregates"].pop(WORKLOAD)))
        bad_reports.append(
            mutated(lambda r: r["aggregates"][WORKLOAD].update(valid=-1))
        )
        bad_reports.append(mutated(lambda r: r["totals"].update(valid="1")))
        for index, report in enumerate(bad_reports):
            with self.subTest(index=index), self.assertRaises(reg.RegressionError):
                reg.validate_run_report(report)

    def test_baseline_tampering_is_detected_by_canonical_id(self):
        baseline = reg.make_baseline(build_report(), saved_at="2026-01-02T03:04:05Z")
        tampered = copy.deepcopy(baseline)
        tampered["run"]["samples"][0]["metrics"]["wall_seconds"] = 9.0
        with self.assertRaises(reg.RegressionError):
            reg.validate_baseline(tampered)
        bad = copy.deepcopy(baseline)
        bad["baseline_id"] = "0" * 64
        with self.assertRaises(reg.RegressionError):
            reg.validate_baseline(bad)
        bad = copy.deepcopy(baseline)
        bad["baseline_id"] = "XYZ"
        with self.assertRaises(reg.RegressionError):
            reg.validate_baseline(bad)
        bad = copy.deepcopy(baseline)
        bad["kind"] = "benchmark_run"
        with self.assertRaises(reg.RegressionError):
            reg.validate_baseline(bad)
        bad = copy.deepcopy(baseline)
        bad["harness_version"] = "9.9.9"
        with self.assertRaises(reg.RegressionError):
            reg.validate_baseline(bad)
        bad = copy.deepcopy(baseline)
        del bad["run"]
        with self.assertRaises(reg.RegressionError):
            reg.validate_baseline(bad)

    def test_make_baseline_refuses_invalid_or_insufficient_runs(self):
        invalid = build_report(
            valids=(True, True, True, True, False),
            statuses=("ok", "ok", "ok", "ok", "failed"),
        )
        with self.assertRaises(reg.RegressionError):
            reg.make_baseline(invalid)
        short = build_report(walls=(10.0, 10.0, 10.0, 10.0))
        with self.assertRaises(reg.RegressionError):
            reg.make_baseline(short)
        accepted = reg.make_baseline(short, policy=make_policy(wall={"min_samples": 4}))
        self.assertEqual(accepted["kind"], "baseline")


@unittest.skipIf(
    not hasattr(reg, "check_compatibility"), "bench_regression.py not available"
)
class CompatibilityTests(unittest.TestCase):
    def test_identical_reports_are_compatible(self):
        result = reg.check_compatibility(build_report(), build_report(run_id="run-2"))
        self.assertEqual(result["status"], "compatible")
        self.assertEqual(result["mismatches"], [])
        self.assertTrue(
            any(item["field"] == "harness_version" for item in result["informational"])
            is False
        )

    def test_baseline_document_can_be_compared_directly(self):
        policy = make_policy(
            wall={
                "min_samples": 2,
                "min_relative_change": 0.10,
                "min_absolute_change": 0.05,
                "major_relative_change": 0.20,
                "critical_relative_change": 0.40,
            }
        )
        baseline_doc = reg.make_baseline(
            build_report(walls=[10.0, 10.0]),
            saved_at="2026-01-02T03:04:05Z",
            policy=policy,
        )
        candidate = build_report(walls=[8.0, 8.0], run_id="candidate")
        comparison = reg.compare_reports(baseline_doc, candidate, policy)
        self.assertEqual(comparison["baseline"]["run_id"], "run-synthetic-001")
        self.assertEqual(
            comparison["workloads"][WORKLOAD]["metrics"]["wall"]["verdict"],
            "improvement",
        )
        self.assertEqual(comparison["outcome"]["classification"], "improvement")

    def test_hard_environment_and_protocol_mismatches_are_incompatible(self):
        baseline = build_report()
        mutations = {
            "harness_version": lambda r: r.update(harness_version="2.0.0"),
            "environment.os.machine": lambda r: r["environment"]["os"].update(
                machine="ARM64"
            ),
            "environment.python.version": lambda r: r["environment"]["python"].update(
                version="3.16.0"
            ),
            "environment.cpu.cpu_budget": lambda r: r["environment"]["cpu"].update(
                cpu_budget=4
            ),
            "environment.cpu.affinity.count": lambda r: r["environment"]["cpu"][
                "affinity"
            ].update(count=4),
            "environment.tools.seven_zip.sha256": lambda r: r["environment"]["tools"][
                "seven_zip"
            ].update(sha256="b" * 64),
            "environment.tools.fastgmad.version": lambda r: r["environment"]["tools"][
                "fastgmad"
            ].update(version="9.9.9"),
            "measurement_conditions.warmup_samples": lambda r: r[
                "measurement_conditions"
            ].update(warmup_samples=2),
            "measurement_conditions.timeout_seconds": lambda r: r[
                "measurement_conditions"
            ].update(timeout_seconds=10.0),
            f"workload_definitions.{WORKLOAD}.definition_sha256": lambda r: r[
                "workload_definitions"
            ][WORKLOAD].update(definition_sha256="c" * 64),
            f"fixture_manifests.{WORKLOAD}.tree_sha256": lambda r: r[
                "fixture_manifests"
            ][WORKLOAD].update(tree_sha256="d" * 64),
            f"fixture_manifests.{WORKLOAD}.total_bytes": lambda r: r[
                "fixture_manifests"
            ][WORKLOAD].update(total_bytes=2048),
        }
        for field, mutate in mutations.items():
            with self.subTest(field=field):
                candidate = build_report(run_id="candidate")
                mutate(candidate)
                result = reg.check_compatibility(baseline, candidate)
                self.assertEqual(result["status"], "incompatible")
                fields = {item["field"] for item in result["mismatches"]}
                self.assertIn(field, fields)

    def test_informational_differences_do_not_block_compatibility(self):
        baseline = build_report()
        candidate = build_report(run_id="candidate")
        candidate["environment"]["memory"]["total_bytes"] += 1024
        candidate["application_identity"]["commit"] = None
        candidate["application_identity"]["dirty"] = None
        candidate["environment"]["cpu"]["affinity"]["source"] = "different-probe"
        result = reg.check_compatibility(baseline, candidate)
        self.assertEqual(result["status"], "compatible")
        fields = {item["field"] for item in result["informational"]}
        self.assertIn("environment.memory.total_bytes", fields)
        self.assertIn("application_identity.commit", fields)

    def test_workload_definition_mismatch_is_scoped_to_its_workload(self):
        other = "mix_1_1_8"
        baseline = build_report(
            definitions={
                WORKLOAD: support.make_definition(WORKLOAD),
                other: support.make_definition(other),
            },
            manifests={
                WORKLOAD: support.make_manifest(WORKLOAD),
                other: support.make_manifest(other),
            },
            samples=[
                support.make_sample(WORKLOAD, 0),
                support.make_sample(WORKLOAD, 1),
                support.make_sample(other, 0),
                support.make_sample(other, 1),
            ],
        )
        candidate = copy.deepcopy(baseline)
        candidate["run_id"] = "candidate"
        candidate["workload_definitions"][other]["parameters"]["changed"] = True
        result = reg.check_compatibility(baseline, candidate)
        self.assertEqual(result["status"], "incompatible")
        self.assertTrue(
            all(
                item["field"].startswith(f"workload_definitions.{other}")
                for item in result["mismatches"]
            )
        )
        comparison = reg.compare_reports(
            baseline, candidate, policy=make_policy(wall={"min_samples": 2})
        )
        self.assertEqual(comparison["compatibility"]["status"], "incompatible")
        self.assertEqual(
            comparison["workloads"][other]["classification"], "incompatible"
        )
        self.assertEqual(
            comparison["workloads"][WORKLOAD]["compatibility"]["status"], "compatible"
        )
        self.assertIn(other, comparison["outcome"]["incomparable_workloads"])


@unittest.skipIf(
    not hasattr(reg, "compare_reports"), "bench_regression.py not available"
)
class RegressionThresholdTests(unittest.TestCase):
    def _walls(self, baseline, candidate, policy=None):
        return compare(
            build_report(walls=baseline),
            build_report(walls=candidate, run_id="run-candidate"),
            policy,
        )

    def test_constant_slower_candidate_is_regression_with_severity(self):
        comparison = self._walls([10.0] * 5, [11.0] * 5)
        wall = comparison["workloads"][WORKLOAD]["metrics"]["wall"]
        self.assertEqual(wall["verdict"], "regression")
        self.assertEqual(wall["reason"], "exceeded_required_delta")
        self.assertEqual(wall["severity"], "minor")
        self.assertAlmostEqual(wall["delta"], 1.0)
        self.assertAlmostEqual(wall["relative_change"], 0.1)
        self.assertEqual(wall["gate"]["required_delta"], 1.0)
        self.assertEqual(comparison["outcome"]["classification"], "regression")
        self.assertEqual(comparison["workloads"][WORKLOAD]["regressions"], ["wall"])
        self.assertEqual(len(comparison["outcome"]["regressions"]), 1)
        entry = comparison["outcome"]["regressions"][0]
        self.assertEqual(entry["workload"], WORKLOAD)
        self.assertEqual(entry["metric"], "wall")
        self.assertEqual(entry["severity"], "minor")
        self.assertAlmostEqual(entry["delta"], 1.0)
        self.assertAlmostEqual(entry["relative_change"], 0.1)

    def test_within_threshold_and_exact_boundary(self):
        inside = self._walls([10.0] * 5, [10.9] * 5)
        wall = inside["workloads"][WORKLOAD]["metrics"]["wall"]
        self.assertEqual(wall["verdict"], "unchanged")
        self.assertEqual(wall["reason"], "below_relative_threshold")
        self.assertEqual(inside["outcome"]["classification"], "stable")
        boundary = self._walls([10.0] * 5, [11.0] * 5)
        self.assertEqual(
            boundary["workloads"][WORKLOAD]["metrics"]["wall"]["verdict"], "regression"
        )

    def test_absolute_floor_applies_for_tiny_baselines(self):
        policy = make_policy(
            wall={"min_relative_change": 0.05, "min_absolute_change": 0.05}
        )
        comparison = self._walls([0.5] * 5, [0.54] * 5, policy)
        wall = comparison["workloads"][WORKLOAD]["metrics"]["wall"]
        self.assertEqual(wall["verdict"], "unchanged")
        self.assertEqual(wall["reason"], "below_absolute_floor")
        self.assertEqual(wall["gate"]["required_delta"], 0.05)
        comparison = self._walls([0.5] * 5, [0.55] * 5, policy)
        self.assertEqual(
            comparison["workloads"][WORKLOAD]["metrics"]["wall"]["verdict"],
            "regression",
        )

    def test_cpu_and_memory_have_independent_thresholds(self):
        policy = make_policy(
            cpu={"min_relative_change": 0.08, "min_absolute_change": 0.05},
            memory={"min_relative_change": 0.05, "min_absolute_change": 1.0},
        )
        comparison = compare(
            build_report(cpu=[10.0] * 5, memory=[100.0] * 5),
            build_report(cpu=[10.7] * 5, memory=[104.0] * 5, run_id="candidate"),
            policy,
        )
        metrics = comparison["workloads"][WORKLOAD]["metrics"]
        self.assertEqual(metrics["cpu"]["verdict"], "unchanged")
        self.assertEqual(metrics["cpu"]["reason"], "below_relative_threshold")
        self.assertEqual(metrics["memory"]["verdict"], "unchanged")
        self.assertEqual(metrics["memory"]["reason"], "below_relative_threshold")
        self.assertEqual(comparison["outcome"]["classification"], "stable")
        comparison = compare(
            build_report(cpu=[10.0] * 5, memory=[100.0] * 5),
            build_report(cpu=[11.0] * 5, memory=[106.0] * 5, run_id="candidate"),
            policy,
        )
        metrics = comparison["workloads"][WORKLOAD]["metrics"]
        self.assertEqual(metrics["cpu"]["verdict"], "regression")
        self.assertEqual(metrics["memory"]["verdict"], "regression")
        self.assertEqual(
            comparison["workloads"][WORKLOAD]["regressions"], ["cpu", "memory"]
        )

    def test_memory_absolute_floor(self):
        policy = make_policy(
            memory={"min_relative_change": 0.05, "min_absolute_change": 1.0}
        )
        comparison = compare(
            build_report(memory=[10.0] * 5),
            build_report(memory=[10.7] * 5, run_id="candidate"),
            policy,
        )
        memory = comparison["workloads"][WORKLOAD]["metrics"]["memory"]
        self.assertEqual(memory["verdict"], "unchanged")
        self.assertEqual(memory["reason"], "below_absolute_floor")

    def test_jitter_disabled_by_default_and_enabled_with_absolute_thresholds(self):
        default = compare(
            build_report(jitter=[1.0] * 5),
            build_report(jitter=[50.0] * 5, run_id="candidate"),
        )
        jitter = default["workloads"][WORKLOAD]["metrics"]["scheduling_jitter"]
        self.assertEqual(jitter["verdict"], "disabled")
        self.assertEqual(jitter["reason"], "disabled_by_policy")
        policy = make_policy(
            scheduling_jitter={
                "enabled": True,
                "min_absolute_change": 2.0,
                "major_absolute_change": 5.0,
                "critical_absolute_change": 10.0,
            }
        )
        minor = compare(
            build_report(jitter=[1.0] * 5),
            build_report(jitter=[4.0] * 5, run_id="candidate"),
            policy,
        )["workloads"][WORKLOAD]["metrics"]["scheduling_jitter"]
        self.assertEqual(minor["verdict"], "regression")
        self.assertEqual(minor["severity"], "minor")
        major = compare(
            build_report(jitter=[1.0] * 5),
            build_report(jitter=[6.0] * 5, run_id="candidate"),
            policy,
        )["workloads"][WORKLOAD]["metrics"]["scheduling_jitter"]
        self.assertEqual(major["severity"], "major")
        critical = compare(
            build_report(jitter=[1.0] * 5),
            build_report(jitter=[11.0] * 5, run_id="candidate"),
            policy,
        )["workloads"][WORKLOAD]["metrics"]["scheduling_jitter"]
        self.assertEqual(critical["severity"], "critical")

    def test_disabled_wall_metric(self):
        policy = make_policy(wall={"enabled": False}, required_metrics=[])
        comparison = self._walls([10.0] * 5, [100.0] * 5, policy)
        wall = comparison["workloads"][WORKLOAD]["metrics"]["wall"]
        self.assertEqual(wall["verdict"], "disabled")
        self.assertEqual(comparison["outcome"]["classification"], "stable")


@unittest.skipIf(
    not hasattr(reg, "compare_reports"), "bench_regression.py not available"
)
class NoiseAndOutlierTests(unittest.TestCase):
    def _walls(self, baseline, candidate, policy=None):
        return compare(
            build_report(walls=baseline),
            build_report(walls=candidate, run_id="run-candidate"),
            policy,
        )

    def test_noisy_baseline_absorbs_moderate_shift(self):
        comparison = self._walls(
            [5.0, 8.0, 10.0, 12.0, 15.0], [8.0, 11.0, 13.0, 15.0, 18.0]
        )
        wall = comparison["workloads"][WORKLOAD]["metrics"]["wall"]
        self.assertEqual(wall["baseline"]["mad"], 2.0)
        self.assertEqual(wall["candidate"]["mad"], 2.0)
        self.assertEqual(wall["verdict"], "unchanged")
        self.assertEqual(wall["reason"], "within_noise_margin")
        self.assertGreater(wall["gate"]["noise_margin"], 2.0)
        self.assertEqual(comparison["outcome"]["classification"], "stable")

    def test_noisy_baseline_large_shift_still_regresses(self):
        comparison = self._walls(
            [5.0, 8.0, 10.0, 12.0, 15.0], [9.0, 12.0, 14.0, 16.0, 19.0]
        )
        wall = comparison["workloads"][WORKLOAD]["metrics"]["wall"]
        self.assertEqual(wall["verdict"], "regression")
        self.assertEqual(comparison["outcome"]["classification"], "regression")

    def test_zero_noise_k_removes_noise_margin(self):
        policy = make_policy(wall={"noise_k": 0.0})
        comparison = self._walls(
            [5.0, 8.0, 10.0, 12.0, 15.0],
            [8.0, 11.0, 13.0, 15.0, 18.0],
            policy,
        )
        wall = comparison["workloads"][WORKLOAD]["metrics"]["wall"]
        self.assertEqual(wall["verdict"], "regression")
        self.assertEqual(wall["gate"]["noise_margin"], 0.0)

    def test_single_candidate_outlier_does_not_move_median(self):
        comparison = self._walls([10.0] * 5, [10.0, 10.0, 10.0, 10.0, 25.0])
        wall = comparison["workloads"][WORKLOAD]["metrics"]["wall"]
        self.assertEqual(wall["verdict"], "unchanged")
        self.assertEqual(wall["candidate"]["median"], 10.0)
        self.assertEqual(wall["candidate"]["max"], 25.0)
        self.assertEqual(comparison["outcome"]["classification"], "stable")

    def test_baseline_fast_outlier_does_not_mask_regression(self):
        comparison = self._walls([1.0, 10.0, 10.0, 10.0, 10.0], [12.0] * 5)
        wall = comparison["workloads"][WORKLOAD]["metrics"]["wall"]
        self.assertEqual(wall["baseline"]["median"], 10.0)
        self.assertEqual(wall["verdict"], "regression")

    def test_baseline_high_outlier_does_not_hide_regression(self):
        comparison = self._walls([10.0, 10.0, 10.0, 10.0, 30.0], [12.0] * 5)
        wall = comparison["workloads"][WORKLOAD]["metrics"]["wall"]
        self.assertEqual(wall["baseline"]["median"], 10.0)
        self.assertEqual(wall["verdict"], "regression")

    def test_skewed_baseline_uses_median_not_mean(self):
        comparison = self._walls([5.0, 9.0, 10.0, 10.0, 10.0, 50.0], [10.0] * 6)
        wall = comparison["workloads"][WORKLOAD]["metrics"]["wall"]
        self.assertEqual(wall["baseline"]["median"], 10.0)
        self.assertEqual(wall["verdict"], "unchanged")
        self.assertEqual(comparison["outcome"]["classification"], "stable")

    def test_severity_scales_for_slow_candidates(self):
        minor = self._walls([10.0] * 5, [11.5] * 5)
        wall = minor["workloads"][WORKLOAD]["metrics"]["wall"]
        self.assertEqual(wall["verdict"], "regression")
        self.assertEqual(wall["severity"], "minor")
        major = self._walls([10.0] * 5, [12.5] * 5)
        wall = major["workloads"][WORKLOAD]["metrics"]["wall"]
        self.assertEqual(wall["verdict"], "regression")
        self.assertEqual(wall["severity"], "major")
        self.assertEqual(major["outcome"]["severity"], "major")
        critical = self._walls([10.0] * 5, [14.0] * 5)
        wall = critical["workloads"][WORKLOAD]["metrics"]["wall"]
        self.assertEqual(wall["verdict"], "regression")
        self.assertEqual(wall["severity"], "critical")
        self.assertEqual(critical["outcome"]["severity"], "critical")


@unittest.skipIf(
    not hasattr(reg, "compare_reports"), "bench_regression.py not available"
)
class CoverageImprovementAndCorrectnessTests(unittest.TestCase):
    def test_improvement_is_reported(self):
        comparison = compare(
            build_report(walls=[10.0] * 5),
            build_report(walls=[8.0] * 5, run_id="candidate"),
        )
        wall = comparison["workloads"][WORKLOAD]["metrics"]["wall"]
        self.assertEqual(wall["verdict"], "improvement")
        self.assertEqual(wall["severity"], "none")
        self.assertEqual(comparison["workloads"][WORKLOAD]["improvements"], ["wall"])
        self.assertEqual(comparison["outcome"]["classification"], "improvement")
        self.assertEqual(comparison["outcome"]["regressions"], [])
        self.assertEqual(len(comparison["outcome"]["improvements"]), 1)

    def test_mixed_improvement_and_regression_is_regression(self):
        comparison = compare(
            build_report(cpu=[10.0] * 5, memory=[100.0] * 5),
            build_report(cpu=[8.0] * 5, memory=[120.0] * 5, run_id="candidate"),
        )
        self.assertEqual(comparison["outcome"]["classification"], "regression")
        metrics = comparison["workloads"][WORKLOAD]["metrics"]
        self.assertEqual(metrics["cpu"]["verdict"], "improvement")
        self.assertEqual(metrics["memory"]["verdict"], "regression")

    def test_insufficient_samples_blocks_verdict(self):
        policy = make_policy(wall={"min_samples": 5})
        comparison = compare(
            build_report(walls=[10.0] * 5),
            build_report(walls=[11.0] * 4, run_id="candidate"),
            policy,
        )
        wall = comparison["workloads"][WORKLOAD]["metrics"]["wall"]
        self.assertEqual(wall["verdict"], "insufficient_data")
        self.assertEqual(wall["reason"], "below_min_samples")
        self.assertIn("wall", comparison["workloads"][WORKLOAD]["missing_metrics"])
        self.assertEqual(
            comparison["workloads"][WORKLOAD]["classification"], "insufficient_data"
        )
        self.assertEqual(comparison["outcome"]["classification"], "insufficient_data")
        self.assertEqual(comparison["outcome"]["insufficient_workloads"], [WORKLOAD])

    def test_required_metric_gap_vs_optional_metric_gap(self):
        baseline = build_report(cpu=[10.0] * 5, walls=[10.0] * 5)
        candidate = build_report(
            cpu=[10.0, 10.0, 10.0, None, None], walls=[10.0] * 5, run_id="candidate"
        )
        optional = compare(baseline, candidate)
        self.assertEqual(
            optional["workloads"][WORKLOAD]["metrics"]["cpu"]["verdict"],
            "insufficient_data",
        )
        self.assertIn("cpu", optional["workloads"][WORKLOAD]["missing_metrics"])
        self.assertEqual(optional["outcome"]["classification"], "stable")
        required_policy = make_policy(required_metrics=["wall", "cpu"])
        required = compare(baseline, candidate, required_policy)
        self.assertEqual(required["outcome"]["classification"], "insufficient_data")

    def test_nonpositive_baseline_median_is_insufficient(self):
        comparison = compare(
            build_report(walls=[0.0] * 5),
            build_report(walls=[10.0] * 5, run_id="candidate"),
        )
        wall = comparison["workloads"][WORKLOAD]["metrics"]["wall"]
        self.assertEqual(wall["verdict"], "insufficient_data")
        self.assertEqual(wall["reason"], "nonpositive_baseline_median")

    def test_missing_workload_coverage(self):
        other = "mix_1_1_8"
        baseline = build_report()
        candidate = copy.deepcopy(baseline)
        candidate["run_id"] = "candidate"
        candidate["workload_definitions"][other] = support.make_definition(other)
        candidate["fixture_manifests"][other] = support.make_manifest(other)
        candidate["samples"].extend(
            support.make_sample(other, index) for index in range(5)
        )
        candidate["aggregates"] = reg.aggregate_samples(candidate["samples"])
        comparison = compare(baseline, candidate)
        new = comparison["workloads"][other]
        self.assertEqual(new["coverage"], "not_in_baseline")
        self.assertEqual(new["metrics"]["wall"]["verdict"], "not_comparable")
        self.assertEqual(new["metrics"]["wall"]["reason"], "workload_not_in_baseline")
        self.assertEqual(new["classification"], "stable")

        candidate_missing = copy.deepcopy(baseline)
        candidate_missing["run_id"] = "candidate-missing"
        candidate_missing["workload_definitions"][other] = support.make_definition(
            other
        )
        candidate_missing["fixture_manifests"][other] = support.make_manifest(other)
        candidate_missing["samples"].extend(
            support.make_sample(other, index) for index in range(5)
        )
        candidate_missing["aggregates"] = reg.aggregate_samples(
            candidate_missing["samples"]
        )
        reverse = compare(candidate_missing, baseline)
        missing = reverse["workloads"][other]
        self.assertEqual(missing["coverage"], "missing_in_candidate")
        self.assertEqual(missing["classification"], "insufficient_data")
        self.assertTrue(missing["missing_metrics"])
        self.assertEqual(reverse["outcome"]["classification"], "insufficient_data")
        self.assertIn(other, reverse["outcome"]["insufficient_workloads"])

    def test_correctness_failure_takes_precedence_over_regression(self):
        baseline = build_report(walls=[10.0] * 5)
        candidate = build_report(
            walls=[11.0, 11.0, 11.0, 11.0, 11.0, 1.0],
            valids=(True, True, True, True, True, False),
            statuses=("ok", "ok", "ok", "ok", "ok", "failed"),
            run_id="candidate",
        )
        comparison = compare(baseline, candidate)
        workload = comparison["workloads"][WORKLOAD]
        self.assertEqual(workload["metrics"]["wall"]["verdict"], "regression")
        self.assertEqual(workload["classification"], "correctness_failure")
        self.assertEqual(workload["severity"], "critical")
        self.assertEqual(workload["correctness"]["candidate_correctness_failures"], 1)
        self.assertEqual(comparison["outcome"]["classification"], "correctness_failure")
        self.assertEqual(comparison["outcome"]["severity"], "critical")

    def test_invalid_candidate_samples_without_correctness_failure_are_insufficient(
        self,
    ):
        baseline = build_report(walls=[10.0] * 5)
        candidate = build_report(
            walls=[10.0, 10.0, 10.0, 10.0, 10.0, 10.0],
            valids=(True, True, True, True, True, False),
            statuses=("ok", "ok", "ok", "ok", "ok", "ok"),
            run_id="candidate",
        )
        comparison = compare(baseline, candidate)
        workload = comparison["workloads"][WORKLOAD]
        self.assertEqual(workload["metrics"]["wall"]["verdict"], "unchanged")
        self.assertEqual(workload["classification"], "insufficient_data")
        self.assertEqual(workload["correctness"]["candidate_invalid_samples"], 1)

    def test_ok_with_expected_warnings_is_valid(self):
        comparison = compare(
            build_report(walls=[10.0] * 5),
            build_report(
                walls=[10.0] * 5,
                statuses=("ok_with_expected_warnings",) * 5,
                run_id="candidate",
            ),
        )
        self.assertEqual(comparison["outcome"]["classification"], "stable")
        self.assertEqual(
            comparison["workloads"][WORKLOAD]["correctness"][
                "candidate_correctness_failures"
            ],
            0,
        )

    def test_incompatible_environment_marks_workloads_incomparable(self):
        baseline = build_report()
        candidate = build_report(run_id="candidate")
        candidate["environment"]["cpu"]["logical_cpus"] = 16
        comparison = compare(baseline, candidate)
        self.assertEqual(comparison["compatibility"]["status"], "incompatible")
        workload = comparison["workloads"][WORKLOAD]
        self.assertEqual(workload["classification"], "incompatible")
        self.assertEqual(workload["metrics"]["wall"]["verdict"], "not_comparable")
        self.assertEqual(
            workload["metrics"]["wall"]["reason"], "incompatible_environment"
        )
        self.assertEqual(comparison["outcome"]["classification"], "incompatible")
        self.assertIn(WORKLOAD, comparison["outcome"]["incomparable_workloads"])

    def test_invalid_documents_raise(self):
        with self.assertRaises(reg.RegressionError):
            reg.compare_reports({"kind": "wrong"}, build_report())
        with self.assertRaises(reg.RegressionError):
            reg.compare_reports(build_report(), {"kind": "wrong"})
        broken = build_report()
        broken["samples"][0]["valid"] = "yes"
        with self.assertRaises(reg.RegressionError):
            reg.compare_reports(build_report(), broken)

    def test_format_comparison_string_mentions_workload_and_metrics(self):
        comparison = compare(
            build_report(walls=[10.0] * 5),
            build_report(walls=[11.0] * 5, run_id="candidate"),
        )
        text = reg.format_comparison(comparison)
        self.assertIsInstance(text, str)
        self.assertIn(WORKLOAD, text)
        self.assertIn("wall", text.lower())
        self.assertIn("regression", text.lower())


@unittest.skipIf(
    not hasattr(reg, "update_baseline"), "bench_regression.py not available"
)
class BaselineUpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wd-baseline-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.policy = make_policy(wall={"min_samples": 2})
        self.baseline_path = self.tmp / "baseline.json"

    def _report(self, wall=10.0, run_id="run-a"):
        return build_report(walls=[wall, wall], run_id=run_id)

    def test_new_baseline_is_written_and_validated(self):
        result = reg.update_baseline(self.baseline_path, self._report(), self.policy)
        self.assertEqual(result["path"], str(self.baseline_path))
        self.assertIsNone(result["archived"])
        doc = json.loads(self.baseline_path.read_text(encoding="utf-8"))
        self.assertEqual(reg.validate_baseline(doc)["run_id"], "run-a")
        self.assertEqual(doc["baseline_id"], result["baseline_id"])

    def test_existing_baseline_is_archived_before_atomic_replacement(self):
        first = reg.update_baseline(self.baseline_path, self._report(), self.policy)
        old_bytes = self.baseline_path.read_bytes()
        second = reg.update_baseline(
            self.baseline_path, self._report(wall=10.2, run_id="run-b"), self.policy
        )
        old_id = first["baseline_id"]
        archive = (
            self.baseline_path.parent
            / f"{self.baseline_path.name}.history"
            / f"{old_id}.json"
        )
        self.assertEqual(second["archived"], str(archive))
        self.assertEqual(archive.read_bytes(), old_bytes)
        self.assertNotEqual(second["baseline_id"], old_id)
        doc = json.loads(self.baseline_path.read_text(encoding="utf-8"))
        self.assertEqual(reg.validate_baseline(doc)["run_id"], "run-b")
        leftovers = [
            path.name
            for path in self.tmp.iterdir()
            if path.is_file() and path.name not in ("baseline.json",)
        ]
        self.assertEqual(leftovers, [])

    def test_refusals_leave_existing_baseline_untouched(self):
        reg.update_baseline(self.baseline_path, self._report(), self.policy)
        original = self.baseline_path.read_bytes()
        refusals = []
        incompatible = self._report(wall=10.0, run_id="run-incompatible")
        incompatible["environment"]["tools"]["seven_zip"]["sha256"] = "e" * 64
        refusals.append(("incompatible", incompatible))
        different_set = copy.deepcopy(self._report(wall=10.0, run_id="run-other-set"))
        other = "mix_1_1_8"
        different_set["workload_definitions"][other] = support.make_definition(other)
        different_set["fixture_manifests"][other] = support.make_manifest(other)
        refusals.append(("different workload set", different_set))
        invalid = self._report(wall=10.0, run_id="run-invalid")
        invalid["samples"][1]["valid"] = False
        invalid["samples"][1]["correctness_status"] = "failed"
        invalid["aggregates"] = reg.aggregate_samples(invalid["samples"])
        refusals.append(("invalid sample", invalid))
        too_few = build_report(walls=[10.0], run_id="run-short")
        refusals.append(("too few samples", too_few))
        for label, report in refusals:
            with self.subTest(label=label):
                with self.assertRaises(reg.RegressionError):
                    reg.update_baseline(self.baseline_path, report, self.policy)
                self.assertEqual(self.baseline_path.read_bytes(), original)
                self.assertFalse((self.tmp / "baseline.json.history").exists())

    def test_corrupt_existing_baseline_is_refused_untouched(self):
        self.baseline_path.write_text("{broken", encoding="utf-8")
        original = self.baseline_path.read_bytes()
        with self.assertRaises(reg.RegressionError):
            reg.update_baseline(self.baseline_path, self._report(), self.policy)
        self.assertEqual(self.baseline_path.read_bytes(), original)

    def test_required_metric_samples_are_checked_individually(self):
        policy = make_policy(
            required_metrics=["cpu"],
            wall={"enabled": False, "min_samples": 50},
            cpu={"min_samples": 2},
        )
        report = build_report(walls=[10.0, 10.0], cpu=[2.0, 2.0], run_id="cpu-only")
        result = reg.update_baseline(self.baseline_path, report, policy)
        self.assertEqual(result["path"], str(self.baseline_path))

        self.baseline_path.unlink()
        strict = make_policy(
            required_metrics=["cpu"],
            wall={"min_samples": 2},
            cpu={"min_samples": 10},
        )
        with self.assertRaises(reg.RegressionError):
            reg.update_baseline(self.baseline_path, report, strict)

    def test_existing_history_collision_with_different_content_is_refused(self):
        first = reg.update_baseline(self.baseline_path, self._report(), self.policy)
        old_id = first["baseline_id"]
        history_dir = self.baseline_path.parent / "baseline.json.history"
        history_dir.mkdir()
        collision = history_dir / f"{old_id}.json"
        collision.write_text("different", encoding="utf-8")
        original = self.baseline_path.read_bytes()
        with self.assertRaises(reg.RegressionError):
            reg.update_baseline(
                self.baseline_path, self._report(wall=10.2, run_id="run-b"), self.policy
            )
        self.assertEqual(self.baseline_path.read_bytes(), original)
        self.assertEqual(collision.read_text(encoding="utf-8"), "different")

    def test_destination_directory_is_refused(self):
        directory = self.tmp / "a-dir"
        directory.mkdir()
        with self.assertRaises(reg.RegressionError):
            reg.update_baseline(directory, self._report(), self.policy)


if __name__ == "__main__":
    unittest.main()
