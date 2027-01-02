"""Reproducible benchmarks and regression checks for Workshop Decompressor.

Run from the repository root with the project environment:

    uv run python -m benchmarks.bench_concurrency --profile quick
    uv run python -m benchmarks.bench_concurrency --profile full --output report.json
    uv run python -m benchmarks.bench_concurrency --profile full --compare baseline.json
    uv run python -m benchmarks.bench_concurrency --profile full --update-baseline baseline.json

The harness builds deterministic fixtures outside the repository, runs each
measured repetition in a fresh temporary directory and subprocess, measures
wall time plus process-tree accounting, validates extracted output after
timing, and writes machine-readable reports. Baselines are only written by the
explicit --update-baseline operation.
"""

import argparse
import hashlib
import importlib
import importlib.util
import json
import math
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import traceback
import types
import uuid
from datetime import UTC, datetime
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))

from benchmarks import bench_fixtures, bench_measurement, bench_regression

WINDOWS = platform.system() == "Windows"
DEFAULT_PROFILE = "full"
TIMEOUT_SECONDS = bench_measurement.DEFAULT_TIMEOUT_SECONDS
JITTER_INTERVAL_MS = 5.0
SCHEMA_VERSION = bench_regression.SCHEMA_VERSION
HARNESS_VERSION = bench_regression.HARNESS_VERSION
WORKER_ENV_FLAG = "WD_BENCH_ACTIVE"


def binary_path(name):
    system = platform.system()
    suffix = ".exe" if system == "Windows" else ""
    return PROJECT / "resources" / "bin" / system / f"{name}{suffix}"


def _tool_paths():
    base = PROJECT / "resources" / "bin" / platform.system()
    return {
        "seven_zip": str(binary_path("7zz")),
        "sevenzip_bridge": str(binary_path("7zbridge")),
        "sevenzip_library": str(base / ("7z.dll" if WINDOWS else "7z.so")),
        "fastgmad": str(binary_path("fastgmad")),
    }


def _now_utc():
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_bytes(value):
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _write_json_atomic(path, value):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, indent=2, ensure_ascii=True, allow_nan=False)
            handle.write("\n")
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _safe_core_call(utils, name, default=None):
    function = getattr(utils, name, None)
    if not callable(function):
        return default
    try:
        value = function()
        return int(value)
    except Exception:  # noqa: BLE001
        return default


def _load_core_utils(core_dir):
    utils_path = Path(core_dir) / "utils.py"
    if not utils_path.is_file():
        return None
    package_name = f"_wd_bench_core_{uuid.uuid4().hex}"
    package = types.ModuleType(package_name)
    package.__path__ = [str(Path(core_dir).resolve())]
    package.__package__ = package_name
    module_name = f"{package_name}.utils"
    spec = importlib.util.spec_from_file_location(module_name, utils_path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules[package_name] = package
    try:
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
    except Exception:  # noqa: BLE001
        sys.modules.pop(module_name, None)
        sys.modules.pop(package_name, None)
        return None
    return module


def _core_hash(core_dir):
    root = Path(core_dir)
    if not root.is_dir():
        return None
    records = []
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        relative = path.relative_to(root).as_posix()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        records.append(f"{relative}\0{digest}\n")
    return _sha256_bytes("".join(records).encode("utf-8"))


def _core_version(core_dir, utils):
    value = getattr(utils, "APP_VERSION", None) if utils is not None else None
    if isinstance(value, str) and value:
        return value
    utils_path = Path(core_dir) / "utils.py"
    try:
        for line in utils_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("APP_VERSION"):
                _, _, raw = stripped.partition("=")
                parsed = raw.strip().strip('"').strip("'")
                if parsed:
                    return parsed
    except OSError:
        pass
    return None


def _git_identity(core_dir):
    root = Path(core_dir).resolve()
    try:
        top = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if top.returncode != 0:
            return None, None
        repo = Path(top.stdout.strip())
        if not repo.is_dir():
            return None, None
        relative = root.relative_to(repo).as_posix()
        commit = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        status = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain", "--", relative],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        commit_value = commit.stdout.strip() if commit.returncode == 0 else None
        dirty_value = bool(status.stdout.strip()) if status.returncode == 0 else None
        return commit_value or None, dirty_value
    except OSError, ValueError, subprocess.SubprocessError:
        return None, None


def _application_identity(core_dir, utils):
    commit, dirty = _git_identity(core_dir)
    return {
        "name": "WorkshopDecompressor",
        "version": _core_version(core_dir, utils) or "unknown",
        "commit": commit,
        "dirty": dirty,
        "core_sha256": _core_hash(core_dir),
    }


def _protocol_conditions(warmup):
    body = {
        "schema_version": SCHEMA_VERSION,
        "harness_version": HARNESS_VERSION,
        "wall_scope": "external_monotonic_process_tree",
        "validation_outside_timing": True,
        "jitter_probe_interval_ms": JITTER_INTERVAL_MS,
        "timeout_seconds": TIMEOUT_SECONDS,
        "sample_order": "round_robin_workloads",
        "fixture_preparation": "fresh_copy_per_sample",
        "filesystem_cache": "uncontrolled",
        "background_load": "uncontrolled",
        "warmup_samples": warmup,
    }
    conditions = {
        key: value
        for key, value in body.items()
        if key not in ("schema_version", "harness_version")
    }
    conditions["protocol_sha256"] = _sha256_bytes(_canonical_bytes(body))
    return conditions


def _normalize_warnings(warnings):
    normalized = []
    for warning in warnings or []:
        normalized.append(
            {
                "file": Path(warning.get("file", "")).name,
                "message": str(warning.get("message", "")),
            }
        )
    return normalized


def _normalize_failures(failures):
    normalized = []
    for failure in failures or []:
        normalized.append(
            {
                "file": Path(failure.get("file", "")).name,
                "error": str(failure.get("error") or ""),
            }
        )
    return normalized


def _json_summary(summary):
    result = {}
    for key, value in summary.items():
        if key == "warnings":
            result[key] = _normalize_warnings(value)
        elif key == "failures":
            result[key] = _normalize_failures(value)
        elif isinstance(value, (str, int, float, bool)) or value is None:
            if isinstance(value, float) and not math.isfinite(value):
                continue
            result[key] = value
    return result


def _plan_stage_label(mode, names, index):
    lowered = [name.lower() for name in names]
    if mode == "archives":
        return "archive stage"
    if lowered and all(name.endswith(".bin") for name in lowered):
        return ".bin stage"
    if lowered and all(name.endswith(".gma") for name in lowered):
        return ".gma stage"
    return f"stage {index}"


def _install_plan_recorder(pipeline_module, mode, capacity, fallback_budget):
    original = getattr(pipeline_module, "plan_extraction", None)
    stages = []
    if not callable(original):
        return {
            "available": False,
            "capacity": capacity,
            "budget": fallback_budget,
            "within_budget": None,
            "peak_slots": None,
            "stages": [],
            "error": "core has no plan_extraction",
        }

    def wrapper(files, max_workers, budget, *args, **kwargs):
        plan = original(files, max_workers, budget, *args, **kwargs)
        try:
            batches = []
            for batch in plan.batches:
                batches.append(
                    [
                        {"file": Path(file).name, "threads": int(threads)}
                        for file, threads in batch
                    ]
                )
            plain = [Path(file).name for file in plan.plain]
            workers = int(plan.workers)
            names = [item["file"] for batch in batches for item in batch] + plain
            batch_slots = [sum(item["threads"] for item in batch) for batch in batches]
            peak_slots = max(batch_slots + ([workers] if plan.plain else [0]))
            within_budget = all(slots <= int(budget) for slots in batch_slots)
            within_budget = within_budget and (not plan.plain or workers <= int(budget))
            within_workers = all(len(batch) <= int(max_workers) for batch in batches)
            within_workers = within_workers and (
                not plan.plain or workers <= int(max_workers)
            )
            stages.append(
                {
                    "stage": _plan_stage_label(mode, names, len(stages) + 1),
                    "budget": int(budget),
                    "max_workers": int(max_workers),
                    "batches": batches,
                    "plain": plain,
                    "plain_workers": workers,
                    "peak_slots": peak_slots,
                    "within_budget": within_budget and within_workers,
                }
            )
        except Exception:  # noqa: BLE001
            stages.append(
                {
                    "stage": f"stage {len(stages) + 1}",
                    "budget": int(budget) if isinstance(budget, int) else None,
                    "max_workers": None,
                    "batches": [],
                    "plain": [],
                    "plain_workers": 0,
                    "peak_slots": None,
                    "within_budget": False,
                }
            )
        return plan

    pipeline_module.plan_extraction = wrapper

    # Expose the collected stages after the run through a small holder object.
    class AllocationState:
        def result(self):
            if not stages:
                return {
                    "available": False,
                    "capacity": capacity,
                    "budget": fallback_budget,
                    "within_budget": None,
                    "peak_slots": None,
                    "stages": [],
                }
            budgets = [
                stage["budget"] for stage in stages if stage["budget"] is not None
            ]
            peaks = [
                stage["peak_slots"]
                for stage in stages
                if stage["peak_slots"] is not None
            ]
            return {
                "available": True,
                "capacity": capacity,
                "budget": budgets[0] if budgets else fallback_budget,
                "within_budget": all(stage["within_budget"] for stage in stages),
                "peak_slots": max(peaks) if peaks else None,
                "stages": stages,
            }

    return AllocationState()


def run_worker(core_dir, mode):
    core_dir = Path(core_dir).resolve()
    sys.path.insert(0, str(core_dir.parent))
    package = core_dir.name
    utils = importlib.import_module(f"{package}.utils")
    capacity = _safe_core_call(utils, "available_cpus")
    budget = _safe_core_call(utils, "cpu_budget")
    if budget is None and capacity is not None:
        budget = max(1, capacity - 2)

    if mode == "addons":
        pipeline = importlib.import_module(f"{package}.extract_addons")
        recorder = _install_plan_recorder(pipeline, mode, capacity, budget)
        summary = pipeline.run_addon_extraction(
            {
                "7z": str(binary_path("7zz")),
                "fastgmad": str(binary_path("fastgmad")),
            }
        )
    elif mode == "archives":
        pipeline = importlib.import_module(f"{package}.extract_archives")
        recorder = _install_plan_recorder(pipeline, mode, capacity, budget)
        summary = pipeline.run_archive_extraction(
            seven_zip_path=str(binary_path("7zbridge"))
        )
    else:
        raise ValueError(f"unknown worker mode: {mode}")

    result = _json_summary(summary)
    result["capacity"] = capacity
    result["budget"] = budget
    result["allocation"] = (
        recorder.result() if hasattr(recorder, "result") else recorder
    )
    print(
        "RESULT " + json.dumps(result, ensure_ascii=True, allow_nan=False), flush=True
    )


def _parse_worker_result(stdout):
    lines = [line for line in stdout.splitlines() if line.startswith("RESULT ")]
    if not lines:
        return None, "result_missing"
    if len(lines) != 1:
        return None, "result_duplicate"
    try:
        parsed = json.loads(lines[0][7:])
    except TypeError, ValueError:
        return None, "result_invalid"
    if not isinstance(parsed, dict):
        return None, "result_invalid"
    return parsed, None


def _probe_jitter():
    try:
        probe = bench_measurement.TimerJitterProbe(interval_ms=JITTER_INTERVAL_MS)
        probe.start()
        return probe
    except Exception:  # noqa: BLE001
        return None


def _stop_jitter(probe):
    if probe is None:
        return None
    try:
        result = probe.stop()
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(result, dict) or not result.get("samples"):
        return None
    return result


def _empty_validation(status, reasons):
    return {
        "status": status,
        "reasons": list(reasons),
        "details": [],
        "files": 0,
        "bytes": 0,
        "expected_warnings": {},
        "observed_warnings": {},
        "seconds": 0.0,
    }


def _unavailable_allocation(capacity, budget):
    return {
        "available": False,
        "capacity": capacity,
        "budget": budget,
        "within_budget": None,
        "peak_slots": None,
        "stages": [],
    }


def _finite_number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _run_sample(
    workload_id,
    attempt,
    *,
    cache_dir,
    run_root,
    tool_paths,
    tool_capabilities,
    core_dir,
    env_budget,
    env_capacity,
    keep_failed,
    label,
):
    run_dir = Path(
        tempfile.mkdtemp(prefix=f"wd-bench-{workload_id}-{attempt}-", dir=run_root)
    )
    fixture_manifest = None
    work_cwd = None
    measurement = None
    worker_result = None
    measurement_reasons = []
    reported_seconds = None
    validation = None
    validation_ran = False
    probe = None
    fixture_reasons = []
    jitter = None

    try:
        try:
            populated = bench_fixtures.populate_workload(
                workload_id, cache_dir, run_dir, tool_paths
            )
            if isinstance(populated, dict):
                work_cwd = Path(populated["cwd"])
                fixture_manifest = populated.get("fixture_manifest")
            else:
                work_cwd = Path(populated)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            fixture_reasons.append("fixture_populate_error")
            work_cwd = run_dir / "data"

        if not fixture_reasons:
            env = os.environ.copy()
            env[WORKER_ENV_FLAG] = "1"
            probe = _probe_jitter()
            try:
                measurement = bench_measurement.run_process_tree(
                    [
                        sys.executable,
                        str(Path(__file__).resolve()),
                        "--worker-mode",
                        "addons"
                        if bench_fixtures.workload_definition(workload_id)["mode"]
                        == "addons"
                        else "archives",
                        "--core-dir",
                        str(core_dir),
                    ],
                    str(work_cwd),
                    env=env,
                    timeout_seconds=TIMEOUT_SECONDS,
                )
            except Exception:  # noqa: BLE001
                traceback.print_exc()
                measurement_reasons.append("measurement_error")
            jitter = _stop_jitter(probe)
            probe = None

            if measurement is not None:
                if measurement.get("timed_out"):
                    measurement_reasons.append("timeout")
                if measurement.get("error"):
                    measurement_reasons.append("measurement_error")
                if measurement.get("returncode") != 0:
                    measurement_reasons.append("worker_exit_nonzero")
                if measurement.get(
                    "accounting"
                ) == "windows_job_object" and measurement.get(
                    "processes_active_at_query"
                ) not in (0, None):
                    measurement_reasons.append("active_processes_remaining")
                worker_result, result_error = _parse_worker_result(
                    measurement.get("stdout", "")
                )
                if result_error:
                    measurement_reasons.append(result_error)
            else:
                jitter = None

            if worker_result is not None:
                elapsed = worker_result.get("elapsed_seconds")
                if _finite_number(elapsed) and elapsed > 0:
                    reported_seconds = float(elapsed)
                else:
                    measurement_reasons.append("reported_time_invalid")

                allocation = worker_result.get("allocation")
                if isinstance(allocation, dict) and allocation.get("available"):
                    stage_list = allocation.get("stages") or []
                    budget = allocation.get("budget")
                    if allocation.get("within_budget") is False:
                        measurement_reasons.append("allocation_budget_exceeded")
                    if _finite_number(budget):
                        for stage in stage_list:
                            peak = stage.get("peak_slots")
                            if _finite_number(peak) and peak > budget:
                                measurement_reasons.append("allocation_budget_exceeded")
                                break

                try:
                    validation = bench_fixtures.validate_output(
                        workload_id,
                        work_cwd,
                        worker_result,
                        tool_capabilities,
                    )
                    validation_ran = True
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
                    validation = _empty_validation("failed", ["validation_error"])
                    validation_ran = True
        else:
            jitter = None
    finally:
        if probe is not None:
            _stop_jitter(probe)

    if validation is None:
        validation = _empty_validation("invalid_measurement", measurement_reasons)
        validation_ran = False

    reasons = []
    for code in (
        fixture_reasons + measurement_reasons + list(validation.get("reasons", []))
    ):
        if code not in reasons:
            reasons.append(code)

    validation_ok = validation.get("status") in ("ok", "ok_with_expected_warnings")
    measurement_valid = (
        measurement is not None
        and not measurement.get("timed_out")
        and not measurement.get("error")
        and measurement.get("returncode") == 0
        and worker_result is not None
        and reported_seconds is not None
        and not measurement_reasons
    )
    valid = measurement_valid and validation_ok and not fixture_reasons

    if validation_ok and not measurement_valid:
        correctness_status = "invalid_measurement"
    elif validation_ran:
        correctness_status = validation.get("status", "failed")
    elif fixture_reasons:
        correctness_status = "failed"
    else:
        correctness_status = "invalid_measurement"

    wall_seconds = None
    if measurement is not None and _finite_number(measurement.get("wall_seconds")):
        wall_seconds = float(measurement["wall_seconds"])
        if wall_seconds <= 0:
            reasons.append("wall_invalid")
            wall_seconds = None
    elif measurement is not None and "wall_invalid" not in reasons:
        reasons.append("wall_invalid")
    elif (
        measurement is None
        and not fixture_reasons
        and "measurement_error" not in reasons
    ):
        reasons.append("measurement_error")

    wall_ok = wall_seconds is not None and wall_seconds > 0
    valid = (
        valid
        and wall_ok
        and not (
            measurement is not None
            and measurement.get("processes_active_at_query") not in (0, None)
        )
    )
    if validation_ok and not (measurement_valid and wall_ok):
        correctness_status = "invalid_measurement"

    cpu_seconds = None
    peak_memory_mib = None
    peak_memory_kind = None
    processes_total = None
    processes_active = None
    accounting = None
    if measurement is not None:
        if _finite_number(measurement.get("cpu_seconds")):
            cpu_seconds = float(measurement["cpu_seconds"])
        if _finite_number(measurement.get("peak_memory_mib")):
            peak_memory_mib = float(measurement["peak_memory_mib"])
        peak_memory_kind = measurement.get("peak_memory_kind")
        processes_total = measurement.get("processes_total")
        processes_active = measurement.get("processes_active_at_query")
        accounting = measurement.get("accounting")

    cpu_utilization = None
    if cpu_seconds is not None and wall_seconds and wall_seconds > 0:
        cpu_utilization = cpu_seconds / wall_seconds

    files_per_second = None
    mib_per_second = None
    if (
        valid
        and wall_seconds
        and wall_seconds > 0
        and _finite_number(validation.get("files"))
        and _finite_number(validation.get("bytes"))
    ):
        files_per_second = validation["files"] / wall_seconds
        mib_per_second = validation["bytes"] / 1048576.0 / wall_seconds

    if worker_result is not None and isinstance(worker_result.get("allocation"), dict):
        allocation = worker_result["allocation"]
    else:
        allocation = _unavailable_allocation(env_capacity, env_budget)

    sample = {
        "workload": workload_id,
        "attempt": attempt,
        "valid": bool(valid),
        "correctness_status": correctness_status,
        "reasons": reasons,
        "exit_code": measurement.get("returncode") if measurement is not None else None,
        "metrics": {
            "wall_seconds": wall_seconds,
            "reported_seconds": reported_seconds,
            "cpu_seconds": cpu_seconds,
            "peak_memory_mib": peak_memory_mib,
            "peak_memory_kind": peak_memory_kind,
            "cpu_utilization": cpu_utilization,
            "files_per_second": files_per_second,
            "mib_per_second": mib_per_second,
            "jitter": jitter,
        },
        "processes_total": processes_total,
        "processes_active_at_query": processes_active,
        "accounting": accounting,
        "allocation": allocation,
        "observed_processes": {"available": False, "reason": "not sampled"},
        "validation": validation,
    }

    if not valid and keep_failed:
        print(f"Kept failed benchmark directory: {run_dir}", file=sys.stderr)
    else:
        shutil.rmtree(run_dir, ignore_errors=True)

    print(
        f"{label} sample {attempt + 1}: "
        f"{'valid' if sample['valid'] else 'INVALID'}"
        + (f" wall={wall_seconds:.3f}s" if wall_seconds is not None else ""),
        flush=True,
    )
    return sample, fixture_manifest, worker_result


def _select_workloads(profile, cases):
    if cases is not None:
        return bench_fixtures.resolve_workloads(cases=cases)
    return bench_fixtures.resolve_workloads(profile=profile or DEFAULT_PROFILE)


def _load_existing_baseline(path):
    baseline_path = Path(path)
    if not baseline_path.exists():
        return None
    data = json.loads(baseline_path.read_text(encoding="utf-8"))
    return bench_regression.validate_baseline(data)


def _resolved_path_key(value):
    return os.path.normcase(str(Path(value).resolve()))


def _validate_output_targets(args):
    outputs = [
        (option, value)
        for option, value in (
            ("--output", args.output),
            ("--comparison-output", args.comparison_output),
        )
        if value
    ]
    inputs = [
        (option, value)
        for option, value in (
            ("--compare", args.compare),
            ("--update-baseline", args.update_baseline),
            ("--policy", args.policy),
        )
        if value
    ]
    seen = {}
    for option, value in outputs:
        target = Path(value)
        if target.exists() and target.is_dir():
            return f"{option} must name a file, not a directory: {target}"
        if not target.parent.exists():
            return f"{option} parent directory does not exist: {target.parent}"
        key = _resolved_path_key(target)
        for input_option, input_value in inputs:
            if key == _resolved_path_key(input_value):
                return f"{option} must not overwrite {input_option}: {target}"
        if key in seen:
            return f"{option} must not share a path with {seen[key]}: {target}"
        seen[key] = option
    if args.comparison_output and not args.compare:
        return "--comparison-output requires --compare"
    if args.fail_on_regression and not args.compare:
        return "--fail-on-regression requires --compare"
    return None


def _build_report(
    *,
    workloads,
    samples,
    fixture_manifests,
    application_identity,
    environment,
    conditions,
):
    aggregates = bench_regression.aggregate_samples(samples)
    workload_definitions = {
        workload_id: bench_fixtures.workload_definition(workload_id)
        for workload_id in workloads
    }
    totals = {
        "attempted": len(samples),
        "valid": sum(1 for sample in samples if sample["valid"]),
        "invalid": sum(1 for sample in samples if not sample["valid"]),
        "correctness_failures": sum(
            1
            for sample in samples
            if bench_regression._is_correctness_failure_status(
                sample.get("correctness_status")
            )
        ),
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "benchmark_run",
        "harness_version": HARNESS_VERSION,
        "run_id": uuid.uuid4().hex,
        "timestamp_utc": _now_utc(),
        "application_identity": application_identity,
        "workload_definitions": workload_definitions,
        "fixture_manifests": fixture_manifests,
        "environment": environment,
        "measurement_conditions": conditions,
        "samples": samples,
        "aggregates": aggregates,
        "totals": totals,
    }


def _get_fixture_manifests(workloads, cache_dir, tool_paths, populated_manifests):
    manifests = {}
    for workload_id in workloads:
        manifest = populated_manifests.get(workload_id)
        if manifest is None:
            function = getattr(bench_fixtures, "fixture_manifest", None)
            if callable(function):
                try:
                    manifest = function(workload_id, cache_dir, tool_paths)
                except TypeError:
                    manifest = function(workload_id, cache_dir)
        if manifest is not None:
            manifests[workload_id] = manifest
    return manifests


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=(
            "Run reproducible Workshop Decompressor benchmarks with process-tree "
            "accounting, output validation and optional baseline regression checks."
        )
    )
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--profile",
        choices=("quick", "full"),
        default=None,
        help="workload profile (default: full)",
    )
    selection.add_argument(
        "--cases",
        default=None,
        help="comma-separated targeted workload IDs",
    )
    parser.add_argument(
        "--repeats",
        type=int,
        default=None,
        help="measured repetitions (default: 1 for quick, 5 otherwise)",
    )
    parser.add_argument("--warmup", type=int, default=0, help="unmeasured warm-up runs")
    parser.add_argument(
        "--core-dir",
        default=str(PROJECT / "workshop_decompressor"),
        help="directory containing the core modules to benchmark",
    )
    parser.add_argument(
        "--fixture-cache", default=None, help="persistent fixture cache directory"
    )
    parser.add_argument(
        "--keep-failed",
        action="store_true",
        help="keep temporary directories for invalid samples",
    )
    parser.add_argument("--output", default=None, help="write the run report JSON here")
    parser.add_argument("--policy", default=None, help="regression policy JSON file")
    baseline_group = parser.add_mutually_exclusive_group()
    baseline_group.add_argument(
        "--compare", default=None, help="baseline JSON file to compare against"
    )
    baseline_group.add_argument(
        "--update-baseline",
        default=None,
        help="explicitly create or update a baseline JSON file",
    )
    parser.add_argument(
        "--fail-on-regression",
        action="store_true",
        help="exit nonzero when the comparison gate fails",
    )
    parser.add_argument(
        "--comparison-output",
        default=None,
        help="write the comparison report JSON here",
    )
    parser.add_argument(
        "--worker-mode",
        choices=("addons", "archives"),
        default=None,
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)

    if args.worker_mode:
        if os.environ.get(WORKER_ENV_FLAG) != "1":
            print(
                "error: --worker-mode is an internal benchmark entry point",
                file=sys.stderr,
            )
            return 2
        cwd = Path.cwd().resolve()
        project = PROJECT.resolve()
        if cwd == project or project in cwd.parents:
            print(
                "error: refusing to run benchmark worker inside the repository",
                file=sys.stderr,
            )
            return 2
        try:
            run_worker(args.core_dir, args.worker_mode)
            return 0
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            return 1

    if args.repeats is not None and args.repeats < 1:
        print("error: --repeats must be at least 1", file=sys.stderr)
        return 2
    if args.warmup < 0:
        print("error: --warmup must be zero or greater", file=sys.stderr)
        return 2
    output_error = _validate_output_targets(args)
    if output_error:
        print(f"error: {output_error}", file=sys.stderr)
        return 2

    core_dir = Path(args.core_dir).expanduser().resolve()
    if not core_dir.is_dir():
        print(f"error: core directory does not exist: {core_dir}", file=sys.stderr)
        return 2

    try:
        workloads = _select_workloads(args.profile, args.cases)
    except Exception as exc:  # noqa: BLE001
        print(f"error: invalid workload selection: {exc}", file=sys.stderr)
        return 2

    if args.cases is None and args.profile == "quick":
        default_repeats = 1
    else:
        default_repeats = 5
    repeats = args.repeats if args.repeats is not None else default_repeats
    profile_label = args.profile or (
        "targeted" if args.cases is not None else DEFAULT_PROFILE
    )

    try:
        policy = (
            bench_regression.load_policy(args.policy)
            if args.policy
            else bench_regression.default_policy()
        )
    except Exception as exc:  # noqa: BLE001
        print(f"error: invalid regression policy: {exc}", file=sys.stderr)
        return 2

    baseline_run = None
    if args.compare:
        try:
            baseline_doc = json.loads(Path(args.compare).read_text(encoding="utf-8"))
            baseline_run = bench_regression.validate_baseline(baseline_doc)
        except Exception as exc:  # noqa: BLE001
            print(f"error: invalid baseline: {exc}", file=sys.stderr)
            return 2
    if args.update_baseline:
        try:
            _load_existing_baseline(args.update_baseline)
        except Exception as exc:  # noqa: BLE001
            print(f"error: existing baseline is invalid: {exc}", file=sys.stderr)
            return 2

    tool_paths = _tool_paths()
    missing_tools = [
        name for name, path in tool_paths.items() if not Path(path).is_file()
    ]
    if missing_tools:
        print(
            f"error: missing bundled tools: {', '.join(missing_tools)}", file=sys.stderr
        )
        return 1

    utils = _load_core_utils(core_dir)
    env_capacity = (
        _safe_core_call(utils, "available_cpus") if utils is not None else None
    )
    env_budget = _safe_core_call(utils, "cpu_budget") if utils is not None else None
    if env_budget is None and env_capacity is not None:
        env_budget = max(1, env_capacity - 2)
    try:
        environment = bench_measurement.collect_environment(
            tool_paths, capacity=env_capacity, budget=env_budget
        )
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        print(
            "error: could not collect benchmark environment metadata", file=sys.stderr
        )
        return 1

    application_identity = _application_identity(core_dir, utils)
    conditions = _protocol_conditions(args.warmup)
    fixture_cache = (
        Path(args.fixture_cache).expanduser().resolve() if args.fixture_cache else None
    )
    if fixture_cache is not None:
        project = PROJECT.resolve()
        if fixture_cache == project or project in fixture_cache.parents:
            print(
                "error: --fixture-cache must be outside the repository",
                file=sys.stderr,
            )
            return 2
        if fixture_cache.exists() and not fixture_cache.is_dir():
            print(
                "error: --fixture-cache exists and is not a directory",
                file=sys.stderr,
            )
            return 2
    ephemeral_cache = fixture_cache is None
    run_root = Path(tempfile.mkdtemp(prefix="wd-bench-run-"))
    cache_dir = None
    samples = []
    fixture_manifests = {}
    has_failed_samples = False
    try:
        if fixture_cache is None:
            cache_dir = Path(tempfile.mkdtemp(prefix="wd-bench-cache-"))
        else:
            try:
                fixture_cache.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                print(
                    f"error: could not create fixture cache directory: {exc}",
                    file=sys.stderr,
                )
                return 2
            cache_dir = fixture_cache
        if (
            PROJECT.resolve() in run_root.resolve().parents
            or run_root.resolve() == PROJECT.resolve()
        ):
            print(
                "error: temporary run directory resolved inside the repository",
                file=sys.stderr,
            )
            return 1

        try:
            bench_fixtures.ensure_fixtures(cache_dir, workloads, tool_paths)
            tool_capabilities = bench_fixtures.collect_tool_capabilities(tool_paths)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            print(f"error: fixture generation failed: {exc}", file=sys.stderr)
            return 1

        for warmup_index in range(args.warmup):
            for workload_id in workloads:
                sample, manifest, _result = _run_sample(
                    workload_id,
                    0,
                    cache_dir=cache_dir,
                    run_root=run_root,
                    tool_paths=tool_paths,
                    tool_capabilities=tool_capabilities,
                    core_dir=core_dir,
                    env_budget=env_budget,
                    env_capacity=env_capacity,
                    keep_failed=args.keep_failed,
                    label=f"warmup {warmup_index + 1}/{args.warmup} {workload_id}",
                )
                if manifest is not None:
                    fixture_manifests.setdefault(workload_id, manifest)
                if not sample["valid"]:
                    has_failed_samples = True
                    print(
                        f"error: warm-up failed for {workload_id}: {', '.join(sample['reasons'])}",
                        file=sys.stderr,
                    )
                    return 1

        for attempt in range(repeats):
            for workload_id in workloads:
                sample, manifest, _result = _run_sample(
                    workload_id,
                    attempt,
                    cache_dir=cache_dir,
                    run_root=run_root,
                    tool_paths=tool_paths,
                    tool_capabilities=tool_capabilities,
                    core_dir=core_dir,
                    env_budget=env_budget,
                    env_capacity=env_capacity,
                    keep_failed=args.keep_failed,
                    label=f"{workload_id} ({attempt + 1}/{repeats})",
                )
                if manifest is not None:
                    fixture_manifests.setdefault(workload_id, manifest)
                samples.append(sample)
                if not sample["valid"]:
                    has_failed_samples = True

        try:
            fixture_manifests = _get_fixture_manifests(
                workloads, cache_dir, tool_paths, fixture_manifests
            )
        except Exception as exc:  # noqa: BLE001
            print(
                f"error: could not load fixture manifests for report: {exc}",
                file=sys.stderr,
            )
            return 1
        report = _build_report(
            workloads=workloads,
            samples=samples,
            fixture_manifests=fixture_manifests,
            application_identity=application_identity,
            environment=environment,
            conditions=conditions,
        )
        try:
            bench_regression.validate_run_report(report)
        except Exception as exc:  # noqa: BLE001
            print(f"error: generated report failed validation: {exc}", file=sys.stderr)
            return 1

        if args.output:
            try:
                _write_json_atomic(args.output, report)
            except Exception as exc:  # noqa: BLE001
                print(f"error: could not write report: {exc}", file=sys.stderr)
                return 1

        invalid_samples = [sample for sample in samples if not sample["valid"]]
        if invalid_samples:
            print(
                f"error: {len(invalid_samples)} of {len(samples)} samples were invalid",
                file=sys.stderr,
            )
            for sample in invalid_samples:
                print(
                    f"  {sample['workload']} sample {sample['attempt'] + 1}: "
                    f"{', '.join(sample['reasons']) or sample['correctness_status']}",
                    file=sys.stderr,
                )
            return 1

        print(
            f"Completed {len(samples)} valid samples across {len(workloads)} workloads "
            f"(profile: {profile_label}, repeats: {repeats}, warmup: {args.warmup})"
        )

        if baseline_run is not None:
            try:
                comparison = bench_regression.compare_reports(
                    baseline_run, report, policy
                )
            except Exception as exc:  # noqa: BLE001
                print(f"error: comparison failed: {exc}", file=sys.stderr)
                return 2
            if args.comparison_output:
                try:
                    _write_json_atomic(args.comparison_output, comparison)
                except Exception as exc:  # noqa: BLE001
                    print(
                        f"error: could not write comparison report: {exc}",
                        file=sys.stderr,
                    )
                    return 1
            print(bench_regression.format_comparison(comparison))
            classification = comparison.get("outcome", {}).get("classification")
            if args.fail_on_regression:
                if classification == "regression":
                    return 3
                if classification in ("incompatible", "insufficient_data"):
                    return 4
                if classification == "correctness_failure":
                    return 1
            return 0

        if args.update_baseline:
            try:
                saved = bench_regression.update_baseline(
                    args.update_baseline, report, policy
                )
            except Exception as exc:  # noqa: BLE001
                print(f"error: baseline update refused: {exc}", file=sys.stderr)
                return 2
            print(f"Baseline saved: {saved.get('path')}")
            if saved.get("archived"):
                print(f"Previous baseline archived: {saved.get('archived')}")
            return 0

        return 0
    except KeyboardInterrupt:
        print("error: benchmark interrupted", file=sys.stderr)
        return 130
    finally:
        if ephemeral_cache and cache_dir is not None and cache_dir.exists():
            shutil.rmtree(cache_dir, ignore_errors=True)
        if args.keep_failed and has_failed_samples:
            print(f"Kept benchmark run directory: {run_root}", file=sys.stderr)
        elif run_root.exists():
            shutil.rmtree(run_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
