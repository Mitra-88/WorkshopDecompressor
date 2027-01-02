"""Report validation, aggregation, compatibility and regression comparison.

This module is standard-library only. It consumes benchmark run reports,
builds canonical baselines, compares reports with noise-aware thresholds and
maintains explicit, protected baseline files.

Regression decisions are heuristic, not statistical proof. For level metrics
(wall, CPU, memory) the noise margin is::

    1.4826 * noise_k * sqrt(mad_baseline**2 / n_baseline
                           + mad_candidate**2 / n_candidate)

The 1.4826 factor scales the median absolute deviation (MAD) as a robust
spread estimate, and the margin is a scaled robust-spread heuristic for the
uncertainty of a median difference. It is not a confidence interval, not a
p-value and not a significance test. Small samples, zero MAD and quantized
metrics can make the margin optimistic. The relative threshold, absolute
floor and minimum sample count limit false claims, but do not establish
statistical proof.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import statistics
import tempfile
from datetime import UTC, datetime
from pathlib import Path

SCHEMA_VERSION = 1
HARNESS_VERSION = "1.0.0"

RUN_KIND = "benchmark_run"
BASELINE_KIND = "baseline"
COMPARISON_KIND = "comparison"

METRIC_KEYS = ("wall", "cpu", "memory", "scheduling_jitter")
LEVEL_METRIC_KEYS = ("wall", "cpu", "memory")
METRIC_UNITS = {"wall": "s", "cpu": "s", "memory": "MiB", "scheduling_jitter": "ms"}
VALID_CORRECTNESS_STATUSES = frozenset({"ok", "ok_with_expected_warnings"})
PERCENTILE_KEYS = ("p25", "p50", "p75", "p90", "p95")
MAD_SCALE = 1.4826
_SEVERITY_ORDER = {"none": 0, "minor": 1, "major": 2, "critical": 3}
_HEX_64 = re.compile(r"^[0-9a-f]{64}$")

DEFAULT_POLICY = {
    "schema_version": SCHEMA_VERSION,
    "required_metrics": ["wall"],
    "metrics": {
        "wall": {
            "enabled": True,
            "min_samples": 5,
            "min_relative_change": 0.10,
            "min_absolute_change": 0.05,
            "noise_k": 2.0,
            "major_relative_change": 0.20,
            "critical_relative_change": 0.40,
        },
        "cpu": {
            "enabled": True,
            "min_samples": 5,
            "min_relative_change": 0.15,
            "min_absolute_change": 0.10,
            "noise_k": 2.0,
            "major_relative_change": 0.30,
            "critical_relative_change": 0.60,
        },
        "memory": {
            "enabled": True,
            "min_samples": 5,
            "min_relative_change": 0.15,
            "min_absolute_change": 8.0,
            "noise_k": 2.0,
            "major_relative_change": 0.30,
            "critical_relative_change": 0.60,
        },
        "scheduling_jitter": {
            "enabled": False,
            "min_samples": 5,
            "min_absolute_change": 2.0,
            "major_absolute_change": 5.0,
            "critical_absolute_change": 10.0,
        },
    },
}

_TOP_LEVEL_RUN_FIELDS = (
    "schema_version",
    "kind",
    "harness_version",
    "run_id",
    "timestamp_utc",
    "application_identity",
    "workload_definitions",
    "fixture_manifests",
    "environment",
    "measurement_conditions",
    "samples",
    "aggregates",
    "totals",
)
_CONDITION_KEYS = (
    "protocol_sha256",
    "warmup_samples",
    "sample_order",
    "timeout_seconds",
    "jitter_probe_interval_ms",
    "wall_scope",
    "validation_outside_timing",
    "fixture_preparation",
    "filesystem_cache",
    "background_load",
)
_SAMPLE_REQUIRED_FIELDS = (
    "workload",
    "attempt",
    "valid",
    "correctness_status",
    "reasons",
    "exit_code",
    "metrics",
    "processes_total",
    "processes_active_at_query",
    "accounting",
    "allocation",
    "observed_processes",
    "validation",
)
_VALIDATION_REQUIRED_FIELDS = (
    "status",
    "reasons",
    "details",
    "files",
    "bytes",
    "expected_warnings",
    "observed_warnings",
    "seconds",
)
_COMPAT_CONDITION_FIELDS = _CONDITION_KEYS
_POLICY_TOP_KEYS = frozenset({"schema_version", "required_metrics", "metrics"})
_LEVEL_POLICY_KEYS = frozenset(
    {
        "enabled",
        "min_samples",
        "min_relative_change",
        "min_absolute_change",
        "noise_k",
        "major_relative_change",
        "critical_relative_change",
    }
)
_JITTER_POLICY_KEYS = frozenset(
    {
        "enabled",
        "min_samples",
        "min_absolute_change",
        "major_absolute_change",
        "critical_absolute_change",
    }
)


class RegressionError(ValueError):
    """Raised for invalid reports, policies, baselines and comparisons."""


def _fail(message):
    raise RegressionError(message)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _require_mapping(value, path):
    if not isinstance(value, dict):
        _fail(f"{path} must be an object")
    return value


def _require_field(mapping, key, path):
    if key not in mapping:
        _fail(f"{path} is missing required field '{key}'")
    return mapping[key]


def _require_nonempty_str(value, path, *, allow_none=False):
    if value is None and allow_none:
        return value
    if not isinstance(value, str) or not value.strip():
        _fail(f"{path} must be a non-empty string")
    return value


def _require_bool(value, path, *, allow_none=False):
    if value is None and allow_none:
        return value
    if not isinstance(value, bool):
        _fail(f"{path} must be a boolean")
    return value


def _require_int(value, path, *, allow_none=False, minimum=None):
    if value is None and allow_none:
        return value
    if not _is_int(value):
        _fail(f"{path} must be an integer")
    if minimum is not None and value < minimum:
        _fail(f"{path} must be at least {minimum}")
    return value


def _require_number(value, path, *, allow_none=False, minimum=None, positive=False):
    if value is None and allow_none:
        return value
    if not _is_number(value):
        _fail(f"{path} must be a finite number")
    if positive and value <= 0:
        _fail(f"{path} must be positive")
    if minimum is not None and value < minimum:
        _fail(f"{path} must be at least {minimum}")
    return value


def _check_json_safe(value, path="value", depth=0):
    if depth > 64:
        _fail(f"{path} is nested too deeply")
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            _fail(f"{path} must be a finite number")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _check_json_safe(item, f"{path}[{index}]", depth + 1)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                _fail(f"{path} keys must be strings")
            _check_json_safe(item, f"{path}.{key}", depth + 1)
        return
    _fail(f"{path} contains unsupported value type {type(value).__name__}")


def _parse_timestamp(value, path):
    _require_nonempty_str(value, path)
    text = value.strip()
    candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise RegressionError(f"{path} must be an ISO 8601 timestamp") from exc
    return value


def _utc_now():
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_json(value):
    _check_json_safe(value)
    try:
        return json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise RegressionError("value cannot be serialized canonically") from exc


def _canonical_sha256(value):
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _reject_json_constant(token):
    raise RegressionError(f"non-finite JSON constant '{token}' is not allowed")


def _loads_strict(text):
    try:
        return json.loads(text, parse_constant=_reject_json_constant)
    except RegressionError:
        raise
    except (json.JSONDecodeError, ValueError) as exc:
        raise RegressionError("malformed JSON document") from exc


def _read_json(path, label):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, TypeError, ValueError) as exc:
        raise RegressionError(f"cannot read {label}") from exc
    return _loads_strict(text)


def _atomic_write_bytes(path, data):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _atomic_write_text(path, text):
    _atomic_write_bytes(path, text.encode("utf-8"))


# ---------------------------------------------------------------------------
# Policy
# ---------------------------------------------------------------------------


def default_policy():
    """Return a deep copy of the default comparison policy."""
    return copy.deepcopy(DEFAULT_POLICY)


def _validate_level_policy(raw, key):
    path = f"policy.metrics.{key}"
    _require_mapping(raw, path)
    unknown = set(raw) - _LEVEL_POLICY_KEYS
    if unknown:
        _fail(f"{path} has unknown fields: {', '.join(sorted(unknown))}")
    enabled = _require_bool(raw.get("enabled", True), f"{path}.enabled")
    min_samples = _require_int(
        raw.get("min_samples", 5), f"{path}.min_samples", minimum=2
    )
    min_relative = _require_number(
        _require_field(raw, "min_relative_change", path),
        f"{path}.min_relative_change",
        positive=True,
    )
    min_absolute = _require_number(
        _require_field(raw, "min_absolute_change", path),
        f"{path}.min_absolute_change",
        minimum=0,
    )
    noise_k = _require_number(
        _require_field(raw, "noise_k", path), f"{path}.noise_k", minimum=0
    )
    major = _require_number(
        _require_field(raw, "major_relative_change", path),
        f"{path}.major_relative_change",
        minimum=0,
    )
    critical = _require_number(
        _require_field(raw, "critical_relative_change", path),
        f"{path}.critical_relative_change",
        minimum=0,
    )
    if major < min_relative:
        _fail(f"{path}.major_relative_change must be >= min_relative_change")
    if critical < major:
        _fail(f"{path}.critical_relative_change must be >= major_relative_change")
    return {
        "enabled": enabled,
        "min_samples": min_samples,
        "min_relative_change": float(min_relative),
        "min_absolute_change": float(min_absolute),
        "noise_k": float(noise_k),
        "major_relative_change": float(major),
        "critical_relative_change": float(critical),
    }


def _validate_jitter_policy(raw):
    key = "scheduling_jitter"
    path = f"policy.metrics.{key}"
    _require_mapping(raw, path)
    unknown = set(raw) - _JITTER_POLICY_KEYS
    if unknown:
        _fail(f"{path} has unknown fields: {', '.join(sorted(unknown))}")
    enabled = _require_bool(raw.get("enabled", False), f"{path}.enabled")
    min_samples = _require_int(
        raw.get("min_samples", 5), f"{path}.min_samples", minimum=2
    )
    minimum = _require_number(
        _require_field(raw, "min_absolute_change", path),
        f"{path}.min_absolute_change",
        minimum=0,
    )
    major = _require_number(
        _require_field(raw, "major_absolute_change", path),
        f"{path}.major_absolute_change",
        minimum=0,
    )
    critical = _require_number(
        _require_field(raw, "critical_absolute_change", path),
        f"{path}.critical_absolute_change",
        minimum=0,
    )
    if major < minimum:
        _fail(f"{path}.major_absolute_change must be >= min_absolute_change")
    if critical < major:
        _fail(f"{path}.critical_absolute_change must be >= major_absolute_change")
    return {
        "enabled": enabled,
        "min_samples": min_samples,
        "min_absolute_change": float(minimum),
        "major_absolute_change": float(major),
        "critical_absolute_change": float(critical),
    }


def validate_policy(policy):
    """Validate and normalize a comparison policy, returning a deep copy."""
    _require_mapping(policy, "policy")
    unknown = set(policy) - _POLICY_TOP_KEYS
    if unknown:
        _fail(f"policy has unknown fields: {', '.join(sorted(unknown))}")
    version = _require_field(policy, "schema_version", "policy")
    if not _is_int(version) or version != SCHEMA_VERSION:
        _fail(f"policy.schema_version must be {SCHEMA_VERSION}")
    raw_metrics = _require_mapping(
        _require_field(policy, "metrics", "policy"), "policy.metrics"
    )
    missing = [key for key in METRIC_KEYS if key not in raw_metrics]
    if missing:
        _fail(f"policy.metrics is missing: {', '.join(missing)}")
    unknown = set(raw_metrics) - set(METRIC_KEYS)
    if unknown:
        _fail(f"policy.metrics has unknown fields: {', '.join(sorted(unknown))}")
    normalized_metrics = {}
    for key in LEVEL_METRIC_KEYS:
        normalized_metrics[key] = _validate_level_policy(raw_metrics[key], key)
    normalized_metrics["scheduling_jitter"] = _validate_jitter_policy(
        raw_metrics["scheduling_jitter"]
    )
    if "required_metrics" in policy:
        raw_required = policy["required_metrics"]
        if not isinstance(raw_required, list) or not all(
            isinstance(item, str) for item in raw_required
        ):
            _fail("policy.required_metrics must be a list of metric names")
        if len(set(raw_required)) != len(raw_required):
            _fail("policy.required_metrics must not contain duplicates")
        required = list(raw_required)
    else:
        required = ["wall"] if normalized_metrics["wall"]["enabled"] else []
    unknown_required = [key for key in required if key not in METRIC_KEYS]
    if unknown_required:
        _fail(
            "policy.required_metrics has unknown metrics: "
            + ", ".join(sorted(unknown_required))
        )
    for key in required:
        if not normalized_metrics[key]["enabled"]:
            _fail(f"policy.required_metrics includes disabled metric '{key}'")
    return {
        "schema_version": SCHEMA_VERSION,
        "required_metrics": required,
        "metrics": normalized_metrics,
    }


def load_policy(path):
    """Load and validate a JSON policy file."""
    return validate_policy(_read_json(path, "policy file"))


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def _percentile(ordered, quantile):
    count = len(ordered)
    if count == 1:
        return float(ordered[0])
    position = quantile * (count - 1)
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return float(ordered[lower])
    fraction = position - lower
    return float(ordered[lower] + (ordered[upper] - ordered[lower]) * fraction)


def _empty_stats():
    return {
        "n": 0,
        "min": None,
        "median": None,
        "max": None,
        "mad": None,
        "relative_variation": None,
        "percentiles": {key: None for key in PERCENTILE_KEYS},
    }


def _summarize(values):
    if not values:
        return _empty_stats()
    ordered = sorted(values)
    count = len(ordered)
    median = float(statistics.median(ordered))
    deviations = [abs(value - median) for value in ordered]
    mad = float(statistics.median(deviations))
    relative = mad / median if median > 0 else None
    percentiles = {key: None for key in PERCENTILE_KEYS}
    if count >= 4:
        percentiles["p25"] = _percentile(ordered, 0.25)
        percentiles["p50"] = _percentile(ordered, 0.50)
        percentiles["p75"] = _percentile(ordered, 0.75)
    if count >= 20:
        percentiles["p90"] = _percentile(ordered, 0.90)
        percentiles["p95"] = _percentile(ordered, 0.95)
    return {
        "n": count,
        "min": float(ordered[0]),
        "median": median,
        "max": float(ordered[-1]),
        "mad": mad,
        "relative_variation": relative,
        "percentiles": percentiles,
    }


def _sample_metric_value(sample, metric_key):
    metrics = sample.get("metrics")
    if not isinstance(metrics, dict):
        return None
    if metric_key == "wall":
        value = metrics.get("wall_seconds")
    elif metric_key == "cpu":
        value = metrics.get("cpu_seconds")
    elif metric_key == "memory":
        value = metrics.get("peak_memory_mib")
    else:
        jitter = metrics.get("jitter")
        value = jitter.get("p99_ms") if isinstance(jitter, dict) else None
    return float(value) if _is_number(value) else None


def aggregate_samples(samples):
    """Aggregate samples by workload; only effective valid samples contribute.

    A sample is effectively valid only when ``valid is True`` and its
    ``correctness_status`` is ``ok`` or ``ok_with_expected_warnings``.
    """
    if not isinstance(samples, list):
        _fail("samples must be a list")
    buckets = {}
    for index, sample in enumerate(samples):
        _require_mapping(sample, f"samples[{index}]")
        workload = sample.get("workload")
        if not isinstance(workload, str) or not workload.strip():
            _fail(f"samples[{index}].workload must be a non-empty string")
        bucket = buckets.setdefault(
            workload,
            {
                "attempted": 0,
                "valid": 0,
                "invalid": 0,
                "correctness_ok": True,
                "values": {key: [] for key in METRIC_KEYS},
            },
        )
        bucket["attempted"] += 1
        correct = sample.get("correctness_status") in VALID_CORRECTNESS_STATUSES
        if not correct:
            bucket["correctness_ok"] = False
        if sample.get("valid") is not True or not correct:
            bucket["invalid"] += 1
            continue
        bucket["valid"] += 1
        for metric_key in METRIC_KEYS:
            value = _sample_metric_value(sample, metric_key)
            if value is not None:
                bucket["values"][metric_key].append(value)
    result = {}
    for workload in sorted(buckets):
        bucket = buckets[workload]
        result[workload] = {
            "attempted": bucket["attempted"],
            "valid": bucket["valid"],
            "invalid": bucket["invalid"],
            "correctness_ok": bucket["correctness_ok"] and bucket["attempted"] > 0,
            "metrics": {key: _summarize(bucket["values"][key]) for key in METRIC_KEYS},
        }
    return result


# ---------------------------------------------------------------------------
# Run report validation
# ---------------------------------------------------------------------------


def _validate_application_identity(identity):
    _require_mapping(identity, "application_identity")
    _require_nonempty_str(
        _require_field(identity, "name", "application_identity"),
        "application_identity.name",
    )
    _require_nonempty_str(
        _require_field(identity, "version", "application_identity"),
        "application_identity.version",
    )
    _require_nonempty_str(
        identity.get("commit"), "application_identity.commit", allow_none=True
    )
    _require_bool(identity.get("dirty"), "application_identity.dirty", allow_none=True)
    _require_nonempty_str(
        _require_field(identity, "core_sha256", "application_identity"),
        "application_identity.core_sha256",
    )


def _validate_workload_definitions(definitions):
    _require_mapping(definitions, "workload_definitions")
    if not definitions:
        _fail("workload_definitions must not be empty")
    for workload, definition in definitions.items():
        _require_nonempty_str(workload, "workload_definitions key")
        path = f"workload_definitions.{workload}"
        _require_mapping(definition, path)
        _require_nonempty_str(
            _require_field(definition, "definition_sha256", path),
            f"{path}.definition_sha256",
        )
        mode = _require_field(definition, "mode", path)
        if mode not in ("addons", "archives"):
            _fail(f"{path}.mode must be 'addons' or 'archives'")
        _require_mapping(
            _require_field(definition, "parameters", path), f"{path}.parameters"
        )
        expected = _require_mapping(
            _require_field(definition, "expected", path), f"{path}.expected"
        )
        for key in ("processed", "failed"):
            if key in expected:
                _require_int(expected[key], f"{path}.expected.{key}", minimum=0)
        if "profiles" in definition:
            profiles = definition["profiles"]
            if not isinstance(profiles, list) or not all(
                isinstance(item, str) for item in profiles
            ):
                _fail(f"{path}.profiles must be a list of strings")


def _validate_manifest_file_list(files, path):
    if not isinstance(files, list):
        _fail(f"{path} must be a list")
    for index, item in enumerate(files):
        _require_mapping(item, f"{path}[{index}]")
        if "name" in item:
            _require_nonempty_str(item["name"], f"{path}[{index}].name")
        if "bytes" in item:
            _require_int(item["bytes"], f"{path}[{index}].bytes", minimum=0)
        if "sha256" in item:
            _require_nonempty_str(item["sha256"], f"{path}[{index}].sha256")
        if "count" in item:
            _require_int(item["count"], f"{path}[{index}].count", minimum=0)


def _validate_fixture_manifests(manifests, definitions):
    _require_mapping(manifests, "fixture_manifests")
    if set(manifests) != set(definitions):
        _fail("fixture_manifests keys must match workload_definitions keys")
    for workload, manifest in manifests.items():
        path = f"fixture_manifests.{workload}"
        _require_mapping(manifest, path)
        _require_nonempty_str(
            _require_field(manifest, "definition_sha256", path),
            f"{path}.definition_sha256",
        )
        _require_nonempty_str(
            _require_field(manifest, "tree_sha256", path), f"{path}.tree_sha256"
        )
        _require_int(
            _require_field(manifest, "total_bytes", path),
            f"{path}.total_bytes",
            minimum=0,
        )
        if "artifact_names" in manifest:
            names = manifest["artifact_names"]
            if not isinstance(names, list) or not all(
                isinstance(name, str) and name.strip() for name in names
            ):
                _fail(f"{path}.artifact_names must be a list of non-empty strings")
        for key in ("files", "members"):
            if key in manifest:
                _validate_manifest_file_list(manifest[key], f"{path}.{key}")
        if "toolchain_key" in manifest:
            toolchain = manifest["toolchain_key"]
            if not isinstance(toolchain, (str, dict)) or not toolchain:
                _fail(f"{path}.toolchain_key must be a non-empty string or object")


def _validate_environment(environment):
    _require_mapping(environment, "environment")
    os_info = _require_mapping(
        _require_field(environment, "os", "environment"), "environment.os"
    )
    for key in ("system", "release", "version", "machine"):
        _require_nonempty_str(
            _require_field(os_info, key, "environment.os"), f"environment.os.{key}"
        )
    _require_nonempty_str(os_info.get("build"), "environment.os.build", allow_none=True)

    python_info = _require_mapping(
        _require_field(environment, "python", "environment"), "environment.python"
    )
    for key in ("implementation", "version"):
        _require_nonempty_str(
            _require_field(python_info, key, "environment.python"),
            f"environment.python.{key}",
        )

    cpu = _require_mapping(
        _require_field(environment, "cpu", "environment"), "environment.cpu"
    )
    _require_nonempty_str(
        _require_field(cpu, "model", "environment.cpu"), "environment.cpu.model"
    )
    _require_int(
        _require_field(cpu, "physical_cores", "environment.cpu"),
        "environment.cpu.physical_cores",
        allow_none=True,
        minimum=1,
    )
    for key in ("logical_cpus", "available_cpus", "cpu_budget"):
        _require_int(
            _require_field(cpu, key, "environment.cpu"),
            f"environment.cpu.{key}",
            minimum=1,
        )
    affinity = _require_mapping(
        _require_field(cpu, "affinity", "environment.cpu"),
        "environment.cpu.affinity",
    )
    _require_int(
        _require_field(affinity, "count", "environment.cpu.affinity"),
        "environment.cpu.affinity.count",
        minimum=1,
    )
    _require_nonempty_str(
        _require_field(affinity, "source", "environment.cpu.affinity"),
        "environment.cpu.affinity.source",
    )

    memory = _require_mapping(
        _require_field(environment, "memory", "environment"), "environment.memory"
    )
    _require_int(
        _require_field(memory, "total_bytes", "environment.memory"),
        "environment.memory.total_bytes",
        minimum=1,
    )

    storage = _require_mapping(
        _require_field(environment, "storage", "environment"),
        "environment.storage",
    )
    reliable = _require_bool(
        _require_field(storage, "reliable", "environment.storage"),
        "environment.storage.reliable",
    )
    _require_nonempty_str(
        storage.get("kind"), "environment.storage.kind", allow_none=not reliable
    )
    _require_nonempty_str(
        storage.get("filesystem"),
        "environment.storage.filesystem",
        allow_none=not reliable,
    )
    _require_int(
        storage.get("total_bytes"),
        "environment.storage.total_bytes",
        allow_none=not reliable,
        minimum=1,
    )

    tools = _require_mapping(
        _require_field(environment, "tools", "environment"), "environment.tools"
    )
    for tool in ("seven_zip", "sevenzip_bridge", "sevenzip_library", "fastgmad"):
        path = f"environment.tools.{tool}"
        info = _require_mapping(_require_field(tools, tool, "environment.tools"), path)
        _require_nonempty_str(info.get("version"), f"{path}.version", allow_none=True)
        _require_nonempty_str(_require_field(info, "sha256", path), f"{path}.sha256")
        _require_nonempty_str(
            _require_field(info, "origin", path), f"{path}.origin", allow_none=True
        )


def _validate_measurement_conditions(conditions):
    _require_mapping(conditions, "measurement_conditions")
    for key in _CONDITION_KEYS:
        _require_field(conditions, key, "measurement_conditions")
    _require_nonempty_str(
        conditions["protocol_sha256"], "measurement_conditions.protocol_sha256"
    )
    _require_int(
        conditions["warmup_samples"],
        "measurement_conditions.warmup_samples",
        minimum=0,
    )
    _require_nonempty_str(
        conditions["sample_order"], "measurement_conditions.sample_order"
    )
    _require_number(
        conditions["timeout_seconds"],
        "measurement_conditions.timeout_seconds",
        positive=True,
    )
    _require_number(
        conditions["jitter_probe_interval_ms"],
        "measurement_conditions.jitter_probe_interval_ms",
        positive=True,
    )
    _require_nonempty_str(conditions["wall_scope"], "measurement_conditions.wall_scope")
    outside = conditions["validation_outside_timing"]
    if not isinstance(outside, (bool, str)) or (
        isinstance(outside, str) and not outside.strip()
    ):
        _fail(
            "measurement_conditions.validation_outside_timing "
            "must be a boolean or non-empty string"
        )
    for key in ("fixture_preparation", "filesystem_cache", "background_load"):
        _require_nonempty_str(
            conditions[key], f"measurement_conditions.{key}", allow_none=True
        )


def _validate_optional_number(mapping, key, path, *, minimum=0):
    if key in mapping:
        _require_number(mapping[key], f"{path}.{key}", allow_none=True, minimum=minimum)


def _validate_metrics(metrics, path):
    _require_mapping(metrics, path)
    _require_field(metrics, "wall_seconds", path)
    for key in (
        "wall_seconds",
        "reported_seconds",
        "cpu_seconds",
        "peak_memory_mib",
        "cpu_utilization",
        "files_per_second",
        "mib_per_second",
    ):
        _validate_optional_number(metrics, key, path)
    if "peak_memory_kind" in metrics:
        _require_nonempty_str(
            metrics["peak_memory_kind"], f"{path}.peak_memory_kind", allow_none=True
        )
    if "jitter" in metrics and metrics["jitter"] is not None:
        jitter = _require_mapping(metrics["jitter"], f"{path}.jitter")
        for key in (
            "interval_ms",
            "samples",
            "missed",
            "p50_ms",
            "p95_ms",
            "p99_ms",
            "max_ms",
        ):
            if key not in jitter:
                continue
            if key in ("samples", "missed"):
                _require_int(
                    jitter[key], f"{path}.jitter.{key}", allow_none=True, minimum=0
                )
            elif key == "interval_ms":
                _require_number(
                    jitter[key], f"{path}.jitter.{key}", allow_none=True, minimum=0
                )
            else:
                _validate_optional_number(jitter, key, f"{path}.jitter")


def _validate_warning_mapping(value, path):
    _require_mapping(value, path)
    for key, count in value.items():
        _require_nonempty_str(key, f"{path} key")
        _require_int(count, f"{path}.{key}", minimum=0)


def _validate_validation_block(validation, path):
    _require_mapping(validation, path)
    for key in _VALIDATION_REQUIRED_FIELDS:
        _require_field(validation, key, path)
    _require_nonempty_str(validation["status"], f"{path}.status")
    for key in ("reasons", "details"):
        items = validation[key]
        if not isinstance(items, list) or not all(
            isinstance(item, str) for item in items
        ):
            _fail(f"{path}.{key} must be a list of strings")
    _require_int(validation["files"], f"{path}.files", allow_none=True, minimum=0)
    _require_int(validation["bytes"], f"{path}.bytes", allow_none=True, minimum=0)
    _validate_warning_mapping(
        validation["expected_warnings"], f"{path}.expected_warnings"
    )
    _validate_warning_mapping(
        validation["observed_warnings"], f"{path}.observed_warnings"
    )
    _require_number(
        validation["seconds"], f"{path}.seconds", allow_none=True, minimum=0
    )


def _validate_allocation(allocation, path):
    _require_mapping(allocation, path)
    if "available" in allocation:
        _require_bool(allocation["available"], f"{path}.available", allow_none=True)
    for key in ("capacity", "budget", "peak_slots"):
        if key in allocation:
            _require_int(allocation[key], f"{path}.{key}", allow_none=True, minimum=0)
    if "within_budget" in allocation:
        _require_bool(
            allocation["within_budget"], f"{path}.within_budget", allow_none=True
        )
    if "stages" in allocation:
        stages = allocation["stages"]
        if not isinstance(stages, list):
            _fail(f"{path}.stages must be a list")
        for index, stage in enumerate(stages):
            _require_mapping(stage, f"{path}.stages[{index}]")


def _validate_observed_processes(observed, path):
    _require_mapping(observed, path)
    if "available" in observed:
        _require_bool(observed["available"], f"{path}.available", allow_none=True)
    if "reason" in observed:
        _require_nonempty_str(observed["reason"], f"{path}.reason", allow_none=True)


def _validate_sample(sample, index, definitions):
    path = f"samples[{index}]"
    _require_mapping(sample, path)
    for key in _SAMPLE_REQUIRED_FIELDS:
        _require_field(sample, key, path)
    workload = _require_nonempty_str(sample["workload"], f"{path}.workload")
    if workload not in definitions:
        _fail(f"{path}.workload '{workload}' has no workload definition")
    _require_int(sample["attempt"], f"{path}.attempt", minimum=0)
    _require_bool(sample["valid"], f"{path}.valid")
    _require_nonempty_str(sample["correctness_status"], f"{path}.correctness_status")
    reasons = sample["reasons"]
    if not isinstance(reasons, list) or not all(
        isinstance(item, str) for item in reasons
    ):
        _fail(f"{path}.reasons must be a list of strings")
    _require_int(sample["exit_code"], f"{path}.exit_code", allow_none=True)
    _validate_metrics(sample["metrics"], f"{path}.metrics")
    _require_int(
        sample["processes_total"],
        f"{path}.processes_total",
        allow_none=True,
        minimum=0,
    )
    _require_int(
        sample["processes_active_at_query"],
        f"{path}.processes_active_at_query",
        allow_none=True,
        minimum=0,
    )
    _require_nonempty_str(sample["accounting"], f"{path}.accounting", allow_none=True)
    _validate_allocation(sample["allocation"], f"{path}.allocation")
    _validate_observed_processes(
        sample["observed_processes"], f"{path}.observed_processes"
    )
    _validate_validation_block(sample["validation"], f"{path}.validation")


def _validate_metric_stats(stats, path):
    _require_mapping(stats, path)
    _require_int(_require_field(stats, "n", path), f"{path}.n", minimum=0)
    for key in ("min", "median", "max", "mad", "relative_variation"):
        _require_number(
            _require_field(stats, key, path), f"{path}.{key}", allow_none=True
        )
    percentiles = _require_mapping(
        _require_field(stats, "percentiles", path), f"{path}.percentiles"
    )
    for key, value in percentiles.items():
        _require_nonempty_str(key, f"{path}.percentiles key")
        _require_number(value, f"{path}.percentiles.{key}", allow_none=True)


def _validate_aggregates(aggregates, sample_workloads):
    _require_mapping(aggregates, "aggregates")
    if set(aggregates) != sample_workloads:
        _fail("aggregates keys must match the workloads present in samples")
    for workload in sorted(aggregates):
        path = f"aggregates.{workload}"
        aggregate = _require_mapping(aggregates[workload], path)
        for key in ("attempted", "valid", "invalid"):
            _require_int(
                _require_field(aggregate, key, path), f"{path}.{key}", minimum=0
            )
        _require_bool(
            _require_field(aggregate, "correctness_ok", path),
            f"{path}.correctness_ok",
        )
        metrics = _require_mapping(
            _require_field(aggregate, "metrics", path), f"{path}.metrics"
        )
        for metric_key in METRIC_KEYS:
            if metric_key not in metrics:
                _fail(f"{path}.metrics is missing '{metric_key}'")
            _validate_metric_stats(metrics[metric_key], f"{path}.metrics.{metric_key}")


def validate_run_report(report):
    """Validate a benchmark run report, raising RegressionError on failure."""
    _check_json_safe(report, "report")
    _require_mapping(report, "report")
    for key in _TOP_LEVEL_RUN_FIELDS:
        _require_field(report, key, "report")
    version = report["schema_version"]
    if not _is_int(version) or version != SCHEMA_VERSION:
        _fail(f"schema_version must be {SCHEMA_VERSION}")
    if report["kind"] != RUN_KIND:
        _fail(f"kind must be '{RUN_KIND}'")
    _require_nonempty_str(report["harness_version"], "harness_version")
    _require_nonempty_str(report["run_id"], "run_id")
    _parse_timestamp(report["timestamp_utc"], "timestamp_utc")
    _validate_application_identity(report["application_identity"])
    definitions = report["workload_definitions"]
    _validate_workload_definitions(definitions)
    _validate_fixture_manifests(report["fixture_manifests"], definitions)
    _validate_environment(report["environment"])
    _validate_measurement_conditions(report["measurement_conditions"])
    samples = report["samples"]
    if not isinstance(samples, list) or not samples:
        _fail("samples must be a non-empty list")
    sample_workloads = set()
    for index, sample in enumerate(samples):
        _validate_sample(sample, index, definitions)
        sample_workloads.add(sample["workload"])
    _validate_aggregates(report["aggregates"], sample_workloads)
    totals = _require_mapping(report["totals"], "totals")
    for key in ("attempted", "valid", "invalid", "correctness_failures"):
        if key in totals:
            _require_int(totals[key], f"totals.{key}", minimum=0)


# ---------------------------------------------------------------------------
# Baselines
# ---------------------------------------------------------------------------


def _check_baseline_eligibility(run_report, policy):
    aggregates = aggregate_samples(run_report["samples"])
    if not aggregates:
        _fail("baseline requires at least one workload")
    for workload in sorted(aggregates):
        aggregate = aggregates[workload]
        if aggregate["invalid"] != 0:
            _fail(f"baseline requires no invalid samples for workload '{workload}'")
        if not aggregate["correctness_ok"]:
            _fail(f"baseline requires clean correctness for workload '{workload}'")
        for key in policy["required_metrics"]:
            minimum = policy["metrics"][key]["min_samples"]
            count = aggregate["metrics"][key]["n"]
            if count < minimum:
                _fail(
                    f"baseline workload '{workload}' has {count} valid {key} "
                    f"samples; at least {minimum} required"
                )


def make_baseline(run_report, saved_at=None, policy=None):
    """Build a canonical baseline wrapper after eligibility validation."""
    active_policy = validate_policy(policy) if policy is not None else default_policy()
    validate_run_report(run_report)
    _check_baseline_eligibility(run_report, active_policy)
    timestamp = _utc_now() if saved_at is None else saved_at
    _parse_timestamp(timestamp, "saved_at")
    run_copy = copy.deepcopy(run_report)
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": BASELINE_KIND,
        "harness_version": run_copy["harness_version"],
        "baseline_id": _canonical_sha256(run_copy),
        "saved_at": timestamp,
        "run": run_copy,
    }


def validate_baseline(doc):
    """Validate a baseline wrapper and return its embedded run report."""
    _check_json_safe(doc, "baseline")
    _require_mapping(doc, "baseline")
    if (
        not _is_int(doc.get("schema_version"))
        or doc.get("schema_version") != SCHEMA_VERSION
    ):
        _fail(f"baseline.schema_version must be {SCHEMA_VERSION}")
    if doc.get("kind") != BASELINE_KIND:
        _fail(f"baseline.kind must be '{BASELINE_KIND}'")
    baseline_id = _require_nonempty_str(doc.get("baseline_id"), "baseline.baseline_id")
    if not _HEX_64.fullmatch(baseline_id):
        _fail("baseline.baseline_id must be a lowercase SHA-256 hex digest")
    if "saved_at" in doc:
        _parse_timestamp(doc["saved_at"], "baseline.saved_at")
    run_report = _require_field(doc, "run", "baseline")
    validate_run_report(run_report)
    expected_id = _canonical_sha256(run_report)
    if baseline_id != expected_id:
        _fail("baseline_id does not match the embedded run report")
    if "harness_version" in doc:
        _require_nonempty_str(doc["harness_version"], "baseline.harness_version")
        if doc["harness_version"] != run_report["harness_version"]:
            _fail("baseline.harness_version does not match the embedded run report")
    return copy.deepcopy(run_report)


def _coerce_run(doc, name):
    if isinstance(doc, dict) and doc.get("kind") == BASELINE_KIND:
        return validate_baseline(doc)
    validate_run_report(doc)
    if not isinstance(doc, dict):
        _fail(f"{name} must be a benchmark run report")
    return doc


# ---------------------------------------------------------------------------
# Compatibility
# ---------------------------------------------------------------------------


def _diff_entry(field, baseline_value, candidate_value):
    return {
        "field": field,
        "baseline": copy.deepcopy(baseline_value),
        "candidate": copy.deepcopy(candidate_value),
    }


def _workload_mismatch_owner(field):
    for prefix in ("workload_definitions.", "fixture_manifests."):
        if field.startswith(prefix):
            rest = field[len(prefix) :]
            return rest.split(".", 1)[0]
    return None


def check_compatibility(baseline_run, candidate_run):
    """Compare environment, protocol, workload and fixture compatibility."""
    baseline = _coerce_run(baseline_run, "baseline_run")
    candidate = _coerce_run(candidate_run, "candidate_run")
    mismatches = []
    informational = []

    def hard(field, baseline_value, candidate_value):
        if baseline_value != candidate_value:
            mismatches.append(_diff_entry(field, baseline_value, candidate_value))

    def info(field, baseline_value, candidate_value):
        if baseline_value != candidate_value:
            informational.append(_diff_entry(field, baseline_value, candidate_value))

    hard("harness_version", baseline["harness_version"], candidate["harness_version"])
    bc = baseline["measurement_conditions"]
    cc = candidate["measurement_conditions"]
    for key in _COMPAT_CONDITION_FIELDS:
        hard(
            f"measurement_conditions.{key}",
            bc.get(key),
            cc.get(key),
        )

    be = baseline["environment"]
    ce = candidate["environment"]
    for key in ("system", "release", "version", "build", "machine"):
        hard(f"environment.os.{key}", be["os"].get(key), ce["os"].get(key))
    for key in ("implementation", "version"):
        hard(
            f"environment.python.{key}",
            be["python"].get(key),
            ce["python"].get(key),
        )
    for key in (
        "model",
        "physical_cores",
        "logical_cpus",
        "available_cpus",
        "cpu_budget",
    ):
        hard(f"environment.cpu.{key}", be["cpu"].get(key), ce["cpu"].get(key))
    hard(
        "environment.cpu.affinity.count",
        be["cpu"]["affinity"].get("count"),
        ce["cpu"]["affinity"].get("count"),
    )
    info(
        "environment.cpu.affinity.source",
        be["cpu"]["affinity"].get("source"),
        ce["cpu"]["affinity"].get("source"),
    )
    info(
        "environment.memory.total_bytes",
        be["memory"].get("total_bytes"),
        ce["memory"].get("total_bytes"),
    )

    bs = be["storage"]
    cs = ce["storage"]
    if bs.get("reliable") is True and cs.get("reliable") is True:
        for key in ("kind", "filesystem", "total_bytes"):
            hard(f"environment.storage.{key}", bs.get(key), cs.get(key))
    elif bs != cs:
        info("environment.storage", bs, cs)

    for tool in ("seven_zip", "sevenzip_bridge", "sevenzip_library", "fastgmad"):
        bt = be["tools"][tool]
        ct = ce["tools"][tool]
        hard(
            f"environment.tools.{tool}.sha256",
            bt.get("sha256"),
            ct.get("sha256"),
        )
        bv, cv = bt.get("version"), ct.get("version")
        if bv is not None and cv is not None:
            hard(f"environment.tools.{tool}.version", bv, cv)
        elif bv != cv:
            info(f"environment.tools.{tool}.version", bv, cv)
        info(f"environment.tools.{tool}.origin", bt.get("origin"), ct.get("origin"))

    for key in ("name", "version", "commit", "dirty", "core_sha256"):
        info(
            f"application_identity.{key}",
            baseline["application_identity"].get(key),
            candidate["application_identity"].get(key),
        )

    bdefs = baseline["workload_definitions"]
    cdefs = candidate["workload_definitions"]
    for workload in sorted(set(bdefs) & set(cdefs)):
        bdef, cdef = bdefs[workload], cdefs[workload]
        for key in ("definition_sha256", "mode", "parameters", "expected"):
            hard(
                f"workload_definitions.{workload}.{key}",
                bdef.get(key),
                cdef.get(key),
            )

    bfix = baseline["fixture_manifests"]
    cfix = candidate["fixture_manifests"]
    for workload in sorted(set(bfix) & set(cfix)):
        bman, cman = bfix[workload], cfix[workload]
        for key in (
            "definition_sha256",
            "tree_sha256",
            "total_bytes",
            "artifact_names",
            "files",
            "members",
            "toolchain_key",
        ):
            if key in ("definition_sha256", "tree_sha256", "total_bytes") or (
                key in bman or key in cman
            ):
                hard(
                    f"fixture_manifests.{workload}.{key}",
                    bman.get(key),
                    cman.get(key),
                )

    return {
        "status": "compatible" if not mismatches else "incompatible",
        "mismatches": mismatches,
        "informational": informational,
    }


def _workload_compatibility_mismatches(all_mismatches, workload=None):
    selected = []
    for mismatch in all_mismatches:
        owner = _workload_mismatch_owner(mismatch["field"])
        if workload is None:
            if owner is None:
                selected.append(mismatch)
        elif owner is None or owner == workload:
            selected.append(mismatch)
    return selected


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------


def _null_metric_stats():
    return _empty_stats()


def _metric_stats_copy(stats):
    if stats is None:
        return _null_metric_stats()
    return {
        "n": stats.get("n", 0),
        "min": stats.get("min"),
        "median": stats.get("median"),
        "max": stats.get("max"),
        "mad": stats.get("mad"),
        "relative_variation": stats.get("relative_variation"),
        "percentiles": copy.deepcopy(
            stats.get("percentiles", {key: None for key in PERCENTILE_KEYS})
        ),
    }


def _build_gate(metric_key, policy_metric, baseline_stats, candidate_stats):
    enabled = bool(policy_metric["enabled"])
    if metric_key in LEVEL_METRIC_KEYS:
        baseline_median = baseline_stats.get("median")
        candidate_median = candidate_stats.get("median")
        relative_threshold = (
            float(policy_metric["min_relative_change"]) * baseline_median
            if baseline_median is not None and baseline_median > 0
            else None
        )
        absolute_floor = float(policy_metric["min_absolute_change"])
        noise_margin = None
        b_n = baseline_stats.get("n", 0)
        c_n = candidate_stats.get("n", 0)
        if (
            b_n >= 1
            and c_n >= 1
            and baseline_stats.get("mad") is not None
            and candidate_stats.get("mad") is not None
        ):
            noise_margin = (
                MAD_SCALE
                * float(policy_metric["noise_k"])
                * math.sqrt(
                    baseline_stats["mad"] ** 2 / b_n + candidate_stats["mad"] ** 2 / c_n
                )
            )
        required_delta = None
        if (
            enabled
            and relative_threshold is not None
            and noise_margin is not None
            and candidate_median is not None
        ):
            required_delta = max(relative_threshold, absolute_floor, noise_margin)
        return {
            "mode": "relative_plus_noise",
            "enabled": enabled,
            "min_samples": policy_metric["min_samples"],
            "noise_k": policy_metric["noise_k"],
            "min_relative_change": policy_metric["min_relative_change"],
            "min_absolute_change": policy_metric["min_absolute_change"],
            "major_relative_change": policy_metric["major_relative_change"],
            "critical_relative_change": policy_metric["critical_relative_change"],
            "relative_threshold_delta": relative_threshold,
            "absolute_floor_delta": absolute_floor,
            "noise_margin": noise_margin,
            "required_delta": required_delta,
        }
    required_delta = float(policy_metric["min_absolute_change"]) if enabled else None
    return {
        "mode": "absolute",
        "enabled": enabled,
        "min_samples": policy_metric["min_samples"],
        "min_absolute_change": policy_metric["min_absolute_change"],
        "major_absolute_change": policy_metric["major_absolute_change"],
        "critical_absolute_change": policy_metric["critical_absolute_change"],
        "absolute_floor_delta": float(policy_metric["min_absolute_change"]),
        "required_delta": required_delta,
    }


def _max_severity(severities):
    result = "none"
    for severity in severities:
        if _SEVERITY_ORDER.get(severity, 0) > _SEVERITY_ORDER[result]:
            result = severity
    return result


def _level_severity(relative_change, policy_metric):
    if relative_change >= policy_metric["critical_relative_change"]:
        return "critical"
    if relative_change >= policy_metric["major_relative_change"]:
        return "major"
    return "minor"


def _jitter_severity(delta, policy_metric):
    if delta >= policy_metric["critical_absolute_change"]:
        return "critical"
    if delta >= policy_metric["major_absolute_change"]:
        return "major"
    return "minor"


def _unchanged_reason(metric_key, delta, gate):
    magnitude = abs(delta)
    if metric_key in LEVEL_METRIC_KEYS:
        relative = gate.get("relative_threshold_delta")
        absolute = gate.get("absolute_floor_delta")
        noise = gate.get("noise_margin")
        if relative is not None and magnitude < relative:
            return "below_relative_threshold"
        if absolute is not None and magnitude < absolute:
            return "below_absolute_floor"
        if noise is not None and magnitude < noise:
            return "within_noise_margin"
    return "below_required_delta"


def _evaluate_metric(
    metric_key,
    baseline_stats,
    candidate_stats,
    policy_metric,
    *,
    coverage,
    global_incompatible,
    workload_incompatible,
):
    baseline = _metric_stats_copy(baseline_stats)
    candidate = _metric_stats_copy(candidate_stats)
    baseline_median = baseline.get("median")
    candidate_median = candidate.get("median")
    delta = None
    relative_change = None
    if baseline_median is not None and candidate_median is not None:
        delta = candidate_median - baseline_median
        if baseline_median > 0:
            relative_change = delta / baseline_median
    gate = _build_gate(metric_key, policy_metric, baseline, candidate)
    enabled = bool(policy_metric["enabled"])

    if coverage == "missing_in_candidate":
        verdict, reason, severity = (
            "not_comparable",
            "workload_missing_in_candidate",
            "none",
        )
    elif coverage == "not_in_baseline":
        verdict, reason, severity = (
            "not_comparable",
            "workload_not_in_baseline",
            "none",
        )
    elif global_incompatible or workload_incompatible:
        verdict = "not_comparable"
        reason = (
            "incompatible_environment"
            if global_incompatible
            else "incompatible_workload"
        )
        severity = "none"
    elif not enabled:
        verdict, reason, severity = "disabled", "disabled_by_policy", "none"
    else:
        b_n = baseline["n"]
        c_n = candidate["n"]
        if b_n == 0 and c_n == 0:
            verdict, reason, severity = "unavailable", "not_measured", "none"
        elif b_n == 0:
            verdict, reason, severity = (
                "insufficient_data",
                "missing_in_baseline",
                "none",
            )
        elif c_n == 0:
            verdict, reason, severity = (
                "insufficient_data",
                "missing_in_candidate",
                "none",
            )
        elif b_n < policy_metric["min_samples"] or c_n < policy_metric["min_samples"]:
            verdict, reason, severity = (
                "insufficient_data",
                "below_min_samples",
                "none",
            )
        elif metric_key in LEVEL_METRIC_KEYS and (
            baseline_median is None or baseline_median <= 0
        ):
            verdict, reason, severity = (
                "insufficient_data",
                "nonpositive_baseline_median",
                "none",
            )
        elif delta is None or gate["required_delta"] is None:
            verdict, reason, severity = (
                "insufficient_data",
                "not_enough_numeric_data",
                "none",
            )
        else:
            required = gate["required_delta"]
            if required <= 0:
                is_regression = delta > 0
                is_improvement = delta < 0
            else:
                is_regression = delta >= required
                is_improvement = -delta >= required
            if is_regression:
                verdict = "regression"
                reason = "exceeded_required_delta"
                if metric_key == "scheduling_jitter":
                    severity = _jitter_severity(delta, policy_metric)
                else:
                    severity = _level_severity(relative_change, policy_metric)
            elif is_improvement:
                verdict, reason, severity = (
                    "improvement",
                    "exceeded_required_delta",
                    "none",
                )
            else:
                verdict = "unchanged"
                severity = "none"
                reason = _unchanged_reason(metric_key, delta, gate)
    return {
        "unit": METRIC_UNITS[metric_key],
        "baseline": baseline,
        "candidate": candidate,
        "delta": delta,
        "relative_change": relative_change,
        "gate": gate,
        "verdict": verdict,
        "severity": severity,
        "reason": reason,
    }


def _is_correctness_failure_status(status):
    return status not in VALID_CORRECTNESS_STATUSES and status != "invalid_measurement"


def _side_correctness(samples):
    if not samples:
        return {"ok": None, "invalid": 0, "correctness_failures": 0, "samples": 0}
    invalid = 0
    correctness_failures = 0
    for sample in samples:
        status = sample.get("correctness_status")
        correct = status in VALID_CORRECTNESS_STATUSES
        if _is_correctness_failure_status(status):
            correctness_failures += 1
        if sample.get("valid") is not True or not correct:
            invalid += 1
    return {
        "ok": invalid == 0,
        "invalid": invalid,
        "correctness_failures": correctness_failures,
        "samples": len(samples),
    }


def _samples_by_workload(run):
    grouped = {}
    for sample in run["samples"]:
        grouped.setdefault(sample["workload"], []).append(sample)
    return grouped


def _compare_workload(
    workload,
    coverage,
    baseline_aggregate,
    candidate_aggregate,
    baseline_samples,
    candidate_samples,
    policy,
    global_incompatible,
    all_mismatches,
):
    if coverage == "compared":
        compatibility_mismatches = _workload_compatibility_mismatches(
            all_mismatches, workload
        )
        workload_compatibility = {
            "status": "incompatible" if compatibility_mismatches else "compatible",
            "mismatches": compatibility_mismatches,
        }
        workload_incompatible = bool(compatibility_mismatches)
    else:
        workload_compatibility = {"status": "compatible", "mismatches": []}
        workload_incompatible = False

    b_correct = _side_correctness(baseline_samples)
    c_correct = _side_correctness(candidate_samples)
    correctness = {
        "baseline_ok": b_correct["ok"],
        "candidate_ok": c_correct["ok"],
        "baseline_samples": b_correct["samples"],
        "candidate_samples": c_correct["samples"],
        "baseline_invalid_samples": b_correct["invalid"],
        "candidate_invalid_samples": c_correct["invalid"],
        "candidate_correctness_failures": c_correct["correctness_failures"],
    }

    metrics = {}
    for metric_key in METRIC_KEYS:
        b_stats = (
            baseline_aggregate["metrics"][metric_key]
            if baseline_aggregate is not None
            else None
        )
        c_stats = (
            candidate_aggregate["metrics"][metric_key]
            if candidate_aggregate is not None
            else None
        )
        metrics[metric_key] = _evaluate_metric(
            metric_key,
            b_stats,
            c_stats,
            policy["metrics"][metric_key],
            coverage=coverage,
            global_incompatible=global_incompatible,
            workload_incompatible=workload_incompatible,
        )

    regressions = [
        key for key in METRIC_KEYS if metrics[key]["verdict"] == "regression"
    ]
    improvements = [
        key for key in METRIC_KEYS if metrics[key]["verdict"] == "improvement"
    ]
    missing_metrics = []
    if coverage == "compared":
        missing_metrics = [
            key
            for key in METRIC_KEYS
            if policy["metrics"][key]["enabled"]
            and metrics[key]["verdict"] in ("insufficient_data", "unavailable")
        ]
    elif coverage == "missing_in_candidate":
        missing_metrics = [
            key for key in METRIC_KEYS if policy["metrics"][key]["enabled"]
        ]

    if c_correct["correctness_failures"] > 0:
        classification = "correctness_failure"
        severity = "critical"
    elif coverage == "not_in_baseline":
        classification = "stable"
        severity = "none"
    elif coverage == "missing_in_candidate":
        classification = "insufficient_data"
        severity = "none"
    elif workload_incompatible:
        classification = "incompatible"
        severity = "none"
    else:
        required_missing = any(
            metrics[key]["verdict"] in ("insufficient_data", "unavailable")
            for key in policy["required_metrics"]
        )
        invalid_samples = b_correct["invalid"] > 0 or c_correct["invalid"] > 0
        if regressions:
            classification = "regression"
            severity = _max_severity(metrics[key]["severity"] for key in regressions)
        elif required_missing or invalid_samples:
            classification = "insufficient_data"
            severity = "none"
        elif improvements:
            classification = "improvement"
            severity = "none"
        else:
            classification = "stable"
            severity = "none"

    return {
        "coverage": coverage,
        "compatibility": workload_compatibility,
        "correctness": correctness,
        "metrics": metrics,
        "regressions": regressions,
        "improvements": improvements,
        "missing_metrics": missing_metrics,
        "classification": classification,
        "severity": severity,
    }


def _run_summary(run):
    aggregates = aggregate_samples(run["samples"])
    totals = {
        "attempts": sum(item["attempted"] for item in aggregates.values()),
        "valid": sum(item["valid"] for item in aggregates.values()),
        "invalid": sum(item["invalid"] for item in aggregates.values()),
        "correctness_failures": sum(
            1
            for sample in run["samples"]
            if _is_correctness_failure_status(sample.get("correctness_status"))
        ),
    }
    return {
        "run_id": run["run_id"],
        "timestamp_utc": run["timestamp_utc"],
        "harness_version": run["harness_version"],
        "application_identity": copy.deepcopy(run["application_identity"]),
        "workloads": sorted(run["workload_definitions"]),
        "totals": totals,
    }


def compare_reports(baseline_run, candidate_run, policy=None):
    """Compare a candidate run against a baseline run.

    Invalid documents raise RegressionError. Valid but incompatible or
    insufficient documents produce a comparison document with the
    corresponding classification instead of raising.
    """
    baseline = _coerce_run(baseline_run, "baseline_run")
    candidate = _coerce_run(candidate_run, "candidate_run")
    active_policy = validate_policy(policy) if policy is not None else default_policy()
    compatibility = check_compatibility(baseline, candidate)
    all_mismatches = compatibility["mismatches"]
    global_incompatible = bool(_workload_compatibility_mismatches(all_mismatches, None))

    baseline_aggregates = aggregate_samples(baseline["samples"])
    candidate_aggregates = aggregate_samples(candidate["samples"])
    baseline_grouped = _samples_by_workload(baseline)
    candidate_grouped = _samples_by_workload(candidate)

    baseline_ids = set(baseline["workload_definitions"])
    candidate_ids = set(candidate["workload_definitions"])
    all_ids = sorted(baseline_ids | candidate_ids)

    workloads = {}
    for workload in all_ids:
        in_baseline = workload in baseline_ids
        in_candidate = workload in candidate_ids
        if in_baseline and in_candidate:
            coverage = "compared"
        elif in_baseline:
            coverage = "missing_in_candidate"
        else:
            coverage = "not_in_baseline"
        workloads[workload] = _compare_workload(
            workload,
            coverage,
            baseline_aggregates.get(workload),
            candidate_aggregates.get(workload),
            baseline_grouped.get(workload, []),
            candidate_grouped.get(workload, []),
            active_policy,
            global_incompatible,
            all_mismatches,
        )

    outcome_regressions = []
    outcome_improvements = []
    incomparable_workloads = []
    insufficient_workloads = []
    any_correctness_failure = False
    for workload in all_ids:
        result = workloads[workload]
        if (
            result["coverage"] == "compared"
            and result["compatibility"]["status"] == "incompatible"
        ):
            incomparable_workloads.append(workload)
        if result["classification"] == "insufficient_data":
            insufficient_workloads.append(workload)
        if result["correctness"]["candidate_correctness_failures"] > 0:
            any_correctness_failure = True
        for metric_key in METRIC_KEYS:
            row = result["metrics"][metric_key]
            if row["verdict"] == "regression":
                outcome_regressions.append(
                    {
                        "workload": workload,
                        "metric": metric_key,
                        "severity": row["severity"],
                        "delta": row["delta"],
                        "relative_change": row["relative_change"],
                    }
                )
            elif row["verdict"] == "improvement":
                outcome_improvements.append(
                    {
                        "workload": workload,
                        "metric": metric_key,
                        "severity": row["severity"],
                        "delta": row["delta"],
                        "relative_change": row["relative_change"],
                    }
                )

    classifications = {result["classification"] for result in workloads.values()}
    if any_correctness_failure:
        outcome_classification = "correctness_failure"
        outcome_severity = "critical"
    elif "regression" in classifications:
        outcome_classification = "regression"
        outcome_severity = _max_severity(
            item["severity"] for item in outcome_regressions
        )
    elif "incompatible" in classifications or global_incompatible:
        outcome_classification = "incompatible"
        outcome_severity = "none"
    elif "insufficient_data" in classifications:
        outcome_classification = "insufficient_data"
        outcome_severity = "none"
    elif "improvement" in classifications:
        outcome_classification = "improvement"
        outcome_severity = "none"
    else:
        outcome_classification = "stable"
        outcome_severity = "none"

    return {
        "schema_version": SCHEMA_VERSION,
        "kind": COMPARISON_KIND,
        "harness_version": HARNESS_VERSION,
        "timestamp_utc": _utc_now(),
        "baseline": _run_summary(baseline),
        "candidate": _run_summary(candidate),
        "policy": active_policy,
        "compatibility": compatibility,
        "workloads": workloads,
        "outcome": {
            "classification": outcome_classification,
            "severity": outcome_severity,
            "regressions": outcome_regressions,
            "improvements": outcome_improvements,
            "incomparable_workloads": incomparable_workloads,
            "insufficient_workloads": insufficient_workloads,
        },
    }


# ---------------------------------------------------------------------------
# Human-readable formatting
# ---------------------------------------------------------------------------


def _format_number(value, digits=4):
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return str(value)
    if not _is_number(value):
        return "n/a"
    if value == 0:
        return "0"
    magnitude = abs(value)
    if magnitude >= 10000 or magnitude < 0.001:
        return f"{value:.3g}"
    text = f"{value:.{digits}f}".rstrip("0").rstrip(".")
    return text if text not in ("", "-0") else "0"


def _format_percent(value):
    if not _is_number(value):
        return "n/a"
    return f"{value * 100:+.2f}%"


def _format_median_cell(summary):
    if not isinstance(summary, dict) or summary.get("n", 0) == 0:
        return "n/a (n=0)"
    return f"{_format_number(summary.get('median'))} (n={summary.get('n')})"


def _format_delta_cell(row):
    delta = row.get("delta")
    if delta is None:
        return "n/a"
    unit = row.get("unit", "")
    return f"{_format_number(delta, 5)} {unit}".strip()


def _short_value(value, limit=100):
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    except TypeError, ValueError:
        text = repr(value)
    if len(text) > limit:
        text = text[: limit - 3] + "..."
    return text


def _format_table(headers, rows):
    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))
    lines = []
    header_line = "  ".join(
        header.ljust(widths[index]) for index, header in enumerate(headers)
    )
    lines.append(header_line.rstrip())
    lines.append("  ".join("-" * width for width in widths).rstrip())
    for row in rows:
        lines.append(
            "  ".join(
                cell.ljust(widths[index]) for index, cell in enumerate(row)
            ).rstrip()
        )
    return "\n".join(lines)


def format_comparison(comparison):
    """Render a concise human-readable report showing every metric row."""
    if not isinstance(comparison, dict):
        _fail("comparison must be an object")
    outcome = comparison.get("outcome")
    if not isinstance(outcome, dict):
        _fail("comparison.outcome must be an object")
    workloads = comparison.get("workloads")
    if not isinstance(workloads, dict):
        _fail("comparison.workloads must be an object")
    compatibility = comparison.get("compatibility") or {}
    lines = []
    lines.append(
        f"Benchmark comparison: {outcome.get('classification', 'unknown')} "
        f"(severity: {outcome.get('severity', 'none')})"
    )
    lines.append(f"Compatibility: {compatibility.get('status', 'unknown')}")
    lines.append(f"Harness version: {comparison.get('harness_version', 'n/a')}")
    lines.append(f"Timestamp (UTC): {comparison.get('timestamp_utc', 'n/a')}")
    for side in ("baseline", "candidate"):
        summary = comparison.get(side) or {}
        identity = summary.get("application_identity") or {}
        commit = identity.get("commit")
        commit_text = str(commit) if commit else "null"
        totals = summary.get("totals") or {}
        lines.append(
            f"{side.capitalize()}: run_id={summary.get('run_id', 'n/a')} "
            f"app={identity.get('version', 'n/a')} commit={commit_text} "
            f"dirty={identity.get('dirty')} "
            f"samples={totals.get('attempts', 'n/a')} valid={totals.get('valid', 'n/a')} "
            f"invalid={totals.get('invalid', 'n/a')}"
        )
    mismatches = compatibility.get("mismatches") or []
    if mismatches:
        lines.append("Compatibility mismatches:")
        for item in mismatches:
            lines.append(
                f"  {item.get('field')}: baseline={_short_value(item.get('baseline'))} "
                f"candidate={_short_value(item.get('candidate'))}"
            )
    else:
        lines.append("Compatibility mismatches: none")
    informational = compatibility.get("informational") or []
    if informational:
        lines.append("Informational differences:")
        for item in informational:
            lines.append(
                f"  {item.get('field')}: baseline={_short_value(item.get('baseline'))} "
                f"candidate={_short_value(item.get('candidate'))}"
            )
    lines.append("")

    for workload in sorted(workloads):
        result = workloads[workload]
        lines.append(
            f"Workload: {workload} [coverage={result.get('coverage', 'unknown')}] "
            f"classification={result.get('classification', 'unknown')} "
            f"severity={result.get('severity', 'none')}"
        )
        correctness = result.get("correctness") or {}
        lines.append(
            "  correctness: "
            f"baseline_ok={correctness.get('baseline_ok')} "
            f"candidate_ok={correctness.get('candidate_ok')} "
            f"candidate_correctness_failures="
            f"{correctness.get('candidate_correctness_failures', 0)} "
            f"candidate_invalid_samples={correctness.get('candidate_invalid_samples', 0)}"
        )
        rows = []
        metrics = result.get("metrics") or {}
        for metric_key in METRIC_KEYS:
            row = metrics.get(metric_key) or {}
            gate = row.get("gate") or {}
            required = gate.get("required_delta")
            verdict = str(row.get("verdict", "missing"))
            severity = str(row.get("severity", "none"))
            unit = row.get("unit", METRIC_UNITS.get(metric_key, ""))
            rows.append(
                [
                    f"{metric_key} [{unit}]",
                    _format_median_cell(row.get("baseline")),
                    _format_median_cell(row.get("candidate")),
                    _format_delta_cell(row),
                    _format_percent(row.get("relative_change")),
                    _format_number(required, 5),
                    verdict,
                    severity,
                    str(row.get("reason", "n/a")),
                ]
            )
        headers = [
            "metric",
            "baseline median (n)",
            "candidate median (n)",
            "delta",
            "rel. change",
            "required delta",
            "verdict",
            "severity",
            "reason",
        ]
        lines.append(_format_table(headers, rows))
        lines.append(
            "  regressions: "
            + (", ".join(result.get("regressions") or []) or "none")
            + "; improvements: "
            + (", ".join(result.get("improvements") or []) or "none")
            + "; missing metrics: "
            + (", ".join(result.get("missing_metrics") or []) or "none")
        )
        lines.append("")

    lines.append("Outcome:")
    lines.append(f"  classification: {outcome.get('classification')}")
    lines.append(f"  severity: {outcome.get('severity')}")
    regressions = outcome.get("regressions") or []
    if regressions:
        lines.append("  regressions:")
        for item in regressions:
            if isinstance(item, dict):
                lines.append(
                    f"    - {item.get('workload')}.{item.get('metric')} "
                    f"severity={item.get('severity')} "
                    f"delta={_format_number(item.get('delta'), 5)} "
                    f"rel={_format_percent(item.get('relative_change'))}"
                )
            else:
                lines.append(f"    - {item}")
    else:
        lines.append("  regressions: none")
    improvements = outcome.get("improvements") or []
    if improvements:
        lines.append("  improvements:")
        for item in improvements:
            if isinstance(item, dict):
                lines.append(
                    f"    - {item.get('workload')}.{item.get('metric')} "
                    f"delta={_format_number(item.get('delta'), 5)} "
                    f"rel={_format_percent(item.get('relative_change'))}"
                )
            else:
                lines.append(f"    - {item}")
    else:
        lines.append("  improvements: none")
    lines.append(
        "  incomparable workloads: "
        + (", ".join(outcome.get("incomparable_workloads") or []) or "none")
    )
    lines.append(
        "  insufficient workloads: "
        + (", ".join(outcome.get("insufficient_workloads") or []) or "none")
    )
    lines.append(
        "Note: the noise margin is a scaled robust-spread heuristic for median "
        "uncertainty, not a confidence interval or significance test."
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Protected baseline update
# ---------------------------------------------------------------------------


def update_baseline(baseline_path, run_report, policy=None):
    """Explicitly replace a compatible baseline, preserving its predecessor.

    The existing baseline must validate, be eligible under the policy, be
    compatible with the candidate environment, and cover the same workload
    set. The old baseline is archived as
    ``<baseline_path>.history/<old_baseline_id>.json`` before the new baseline
    is written atomically. Any refusal leaves the destination untouched.
    """
    active_policy = validate_policy(policy) if policy is not None else default_policy()
    validate_run_report(run_report)
    _check_baseline_eligibility(run_report, active_policy)
    try:
        target = Path(baseline_path)
    except TypeError as exc:
        raise RegressionError("baseline_path must be a path") from exc
    archived_result = None

    if target.exists():
        if not target.is_file():
            _fail("baseline destination exists and is not a file")
        try:
            old_bytes = target.read_bytes()
        except OSError as exc:
            raise RegressionError("cannot read existing baseline") from exc
        try:
            old_text = old_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise RegressionError("existing baseline is not UTF-8") from exc
        old_doc = _loads_strict(old_text)
        old_run = validate_baseline(old_doc)
        try:
            _check_baseline_eligibility(old_run, active_policy)
        except RegressionError as exc:
            raise RegressionError(f"existing baseline is not eligible: {exc}") from exc
        old_workloads = set(old_run["workload_definitions"])
        new_workloads = set(run_report["workload_definitions"])
        old_sampled = {sample["workload"] for sample in old_run["samples"]}
        new_sampled = {sample["workload"] for sample in run_report["samples"]}
        if old_workloads != new_workloads or old_sampled != new_sampled:
            _fail("workload set differs from existing baseline")
        compatibility = check_compatibility(old_run, run_report)
        if compatibility["status"] != "compatible":
            fields = ", ".join(item["field"] for item in compatibility["mismatches"])
            _fail(f"candidate environment is incompatible with baseline: {fields}")
        old_id = old_doc["baseline_id"]
        history_dir = Path(str(target) + ".history")
        archive_path = history_dir / f"{old_id}.json"
        archived_result = str(archive_path)
        if archive_path.exists():
            try:
                archived_bytes = archive_path.read_bytes()
            except OSError as exc:
                raise RegressionError("cannot read baseline history archive") from exc
            if archived_bytes != old_bytes:
                _fail("baseline history archive exists with different content")
        else:
            try:
                _atomic_write_bytes(archive_path, old_bytes)
            except OSError as exc:
                raise RegressionError("cannot archive existing baseline") from exc

    new_doc = make_baseline(run_report, policy=active_policy)
    try:
        rendered = (
            json.dumps(
                new_doc,
                indent=2,
                sort_keys=True,
                ensure_ascii=False,
                allow_nan=False,
            )
            + "\n"
        )
    except (TypeError, ValueError) as exc:
        raise RegressionError("cannot serialize new baseline") from exc
    try:
        _atomic_write_text(target, rendered)
    except OSError as exc:
        raise RegressionError("cannot write baseline") from exc
    return {
        "path": str(baseline_path),
        "archived": archived_result,
        "baseline_id": new_doc["baseline_id"],
    }
