"""Shared synthetic data builders for benchmark tests (QA-owned helper)."""

import copy
import hashlib
from datetime import UTC, datetime

SCHEMA_VERSION = 1
HARNESS_VERSION = "1.0.0"


def _sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def allocation_block(within_budget=True):
    return {
        "available": True,
        "capacity": 8,
        "budget": 6,
        "within_budget": within_budget,
        "peak_slots": 4,
        "stages": [
            {
                "stage": "archive",
                "batches": [[{"file": "sample.7z", "threads": 4}]],
                "plain": ["sample.zip"],
                "plain_workers": 2,
                "peak_slots": 4,
            }
        ],
    }


def validation_block(status="ok", reasons=None):
    return {
        "status": status,
        "reasons": list(reasons or []),
        "details": [],
        "files": 0,
        "bytes": 0,
        "expected_warnings": {},
        "observed_warnings": {},
        "seconds": 0.0,
    }


def jitter_block(p99_ms=1.0):
    if p99_ms is None:
        return None
    return {
        "interval_ms": 5.0,
        "samples": 10,
        "missed": 0,
        "p50_ms": p99_ms * 0.4,
        "p95_ms": p99_ms * 0.8,
        "p99_ms": p99_ms,
        "max_ms": p99_ms * 1.2,
    }


def make_sample(
    workload,
    attempt=0,
    *,
    wall=10.0,
    reported=None,
    cpu=2.0,
    memory=100.0,
    jitter=1.0,
    valid=True,
    correctness_status="ok",
    reasons=None,
    exit_code=0,
    validation_status=None,
    processes_total=10,
    processes_active_at_query=0,
    accounting="windows_job_object",
):
    status = validation_status or correctness_status
    return {
        "workload": workload,
        "attempt": attempt,
        "valid": valid,
        "correctness_status": correctness_status,
        "reasons": list(reasons or []),
        "exit_code": exit_code,
        "metrics": {
            "wall_seconds": wall,
            "reported_seconds": wall if reported is None else reported,
            "cpu_seconds": cpu,
            "peak_memory_mib": memory,
            "peak_memory_kind": "job_commit" if memory is not None else None,
            "cpu_utilization": (cpu / wall) if cpu is not None and wall else None,
            "files_per_second": None,
            "mib_per_second": None,
            "jitter": jitter_block(jitter),
        },
        "processes_total": processes_total,
        "processes_active_at_query": processes_active_at_query,
        "accounting": accounting,
        "allocation": allocation_block(),
        "observed_processes": {"available": False, "reason": "not sampled"},
        "validation": validation_block(status, reasons),
    }


def make_definition(workload):
    if workload in ("volume", "fastgmad_single", "fastgmad_multi"):
        mode = "addons"
    else:
        mode = "archives"
    return {
        "definition_sha256": _sha256("definition:" + workload),
        "mode": mode,
        "parameters": {"workload": workload},
        "expected": {},
        "profiles": ["full"]
        + (
            ["quick"]
            if workload in ("archive_single_7z", "mix_4_0_2", "mix_0_2_6", "mix_1_1_8")
            else []
        ),
    }


def make_manifest(workload):
    return {
        "definition_sha256": _sha256("definition:" + workload),
        "tree_sha256": _sha256("tree:" + workload),
        "total_bytes": 1024,
        "artifact_names": [f"{workload}.bin"],
        "files": [
            {
                "name": f"{workload}.bin",
                "count": 1,
                "bytes": 1024,
                "sha256": _sha256("file:" + workload),
            }
        ],
        "members": [
            {
                "name": f"{workload}.bin",
                "bytes": 1024,
                "sha256": _sha256("file:" + workload),
            }
        ],
        "toolchain_key": "toolchain-1",
    }


def make_environment():
    return {
        "os": {
            "system": "Windows",
            "release": "10",
            "version": "10.0.26100",
            "build": "26100",
            "machine": "AMD64",
        },
        "python": {"implementation": "CPython", "version": "3.15.0"},
        "cpu": {
            "model": "Synthetic CPU",
            "physical_cores": 8,
            "logical_cpus": 8,
            "available_cpus": 8,
            "cpu_budget": 6,
            "affinity": {"count": 8, "source": "synthetic"},
        },
        "memory": {"total_bytes": 16 * 1024 * 1024 * 1024},
        "storage": {
            "reliable": False,
            "kind": None,
            "filesystem": None,
            "total_bytes": None,
        },
        "tools": {
            "seven_zip": {
                "version": "26.04",
                "sha256": _sha256("7zz"),
                "origin": "bundled",
            },
            "sevenzip_bridge": {
                "version": None,
                "sha256": _sha256("7zbridge"),
                "origin": "bundled",
            },
            "sevenzip_library": {
                "version": None,
                "sha256": _sha256("7z.so"),
                "origin": "bundled",
            },
            "fastgmad": {
                "version": "0.8.0",
                "sha256": _sha256("fastgmad"),
                "origin": "bundled",
            },
        },
    }


def make_conditions():
    return {
        "protocol_sha256": _sha256("protocol"),
        "warmup_samples": 1,
        "sample_order": "interleaved",
        "timeout_seconds": 900.0,
        "jitter_probe_interval_ms": 5.0,
        "wall_scope": "external_monotonic_process_tree",
        "validation_outside_timing": True,
        "fixture_preparation": "outside_timing",
        "filesystem_cache": "not_controlled",
        "background_load": "not_controlled",
    }


def make_run_report(
    samples,
    *,
    run_id="run-synthetic-001",
    harness_version=HARNESS_VERSION,
    environment=None,
    conditions=None,
    workload_definitions=None,
    fixture_manifests=None,
):
    samples = copy.deepcopy(list(samples))
    workloads = []
    for sample in samples:
        if sample["workload"] not in workloads:
            workloads.append(sample["workload"])
    definitions = workload_definitions or {w: make_definition(w) for w in workloads}
    manifests = fixture_manifests or {w: make_manifest(w) for w in workloads}
    valid = sum(
        1
        for sample in samples
        if sample["valid"] is True
        and sample["correctness_status"] in ("ok", "ok_with_expected_warnings")
    )
    total = len(samples)
    try:
        from benchmarks import bench_regression

        aggregates = bench_regression.aggregate_samples(samples)
    except ImportError:
        aggregates = {}
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "benchmark_run",
        "harness_version": harness_version,
        "run_id": run_id,
        "timestamp_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "application_identity": {
            "name": "WorkshopDecompressor",
            "version": "2.9.0",
            "commit": "abc1234",
            "dirty": False,
            "core_sha256": _sha256("core"),
        },
        "workload_definitions": definitions,
        "fixture_manifests": manifests,
        "environment": environment or make_environment(),
        "measurement_conditions": conditions or make_conditions(),
        "samples": samples,
        "aggregates": aggregates,
        "totals": {
            "attempted": total,
            "attempts": total,
            "valid": valid,
            "invalid": total - valid,
            "correctness_failures": total - valid,
        },
    }
