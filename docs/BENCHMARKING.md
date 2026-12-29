# Benchmarking and Regression Checks

This document describes how to generate benchmark fixtures, measure extraction runs, compare a run against a baseline, and avoid turning noisy timing into a false regression. Commands run from the repository root with the project environment (`uv run --frozen ...`).

## Table of Contents

- [Purpose and the Two Layers](#purpose-and-the-two-layers)
- [Quick Start](#quick-start)
- [Workload Catalogue and Profiles](#workload-catalogue-and-profiles)
- [Deterministic Fixtures and Cache](#deterministic-fixtures-and-cache)
- [Measurement Methods and Platform Differences](#measurement-methods-and-platform-differences)
- [Output Correctness Validation](#output-correctness-validation)
- [Statistics, Noise Model and Thresholds](#statistics-noise-model-and-thresholds)
- [Run Reports, Baselines and Compatibility](#run-reports-baselines-and-compatibility)
- [Baseline Management and Safe Updates](#baseline-management-and-safe-updates)
- [CLI Reference](#cli-reference)
- [Example Reports](#example-reports)
- [Controlled Local Runs and Reproduction](#controlled-local-runs-and-reproduction)
- [GitHub-Hosted CI vs Controlled Hardware](#github-hosted-ci-vs-controlled-hardware)
- [Common Failures](#common-failures)

## Purpose and the Two Layers

The benchmark system has two deliberately separate layers.

**Layer 1: fast tests in normal CI**

Every normal CI run on GitHub-hosted runners executes `scripts/run_fast_tests.py`. The runner is a standard-library `unittest` entry point with a controlled allowlist:

- `tests/test_sevenzip_detection.py`
- `tests/test_concurrency.py`
- every `tests/test_bench_*.py` module, which covers the benchmark harness, fixture definitions, measurement helpers, regression logic, CLI behavior, output correctness validation, and small real-binary checks.

`test_gma_volume.py` is explicitly excluded because it writes and extracts about 1 GB. CI applies no wall-clock thresholds, saves no baseline, and runs no full benchmark workload. The synthetic regression tests use fabricated run reports to test comparison logic. Tiny smoke tests use real binaries but assert exit codes, report structure, and correctness only, never elapsed time.

The three existing operating system jobs in `.github/workflows/build.yml` run the same fast runner command. The workflow keeps its existing triggers (`push` to `master` on selected paths and `workflow_dispatch`), permissions, job definitions, and all other steps. There is no self-hosted workflow, no scheduled performance job, and no timing gate.

**Layer 2: controlled local timing runs**

Real timing measurements run only on compatible hardware under controlled conditions, manually from a developer machine. Use `benchmarks/bench_concurrency.py` for measurements and comparisons. Results can be saved as JSON reports and baselines, but no CI job creates or updates them. See [GitHub-Hosted CI vs Controlled Hardware](#github-hosted-ci-vs-controlled-hardware).

## Quick Start

Install and sync once:

```sh
uv python install 3.15
uv sync --frozen
```

Run the same fast checks as CI:

```sh
uv run --frozen python scripts/run_fast_tests.py
```

Create a report directory for JSON output. The CLI requires the parent directory of `--output` and `--comparison-output` to exist already:

```sh
mkdir -p dist/bench
```

```powershell
New-Item -ItemType Directory -Force dist/bench | Out-Null
```

Run a quick local benchmark on the maintainer machine:

```sh
uv run --frozen python benchmarks/bench_concurrency.py --profile quick --output dist/bench/quick.json
```

`--profile quick` selects four workloads and defaults to one measured repeat. It creates real fixtures and extracts real archives, so it is a developer iteration profile, not a unit-test smoke test.

On a controlled machine, run the full profile and save a baseline explicitly:

```sh
uv run --frozen python benchmarks/bench_concurrency.py --profile full --warmup 1 --repeats 5 --fixture-cache ../wd-bench-cache --output dist/bench/full.json --update-baseline baselines/windows-x64.json
```

The fixture cache path must resolve outside the repository. `../wd-bench-cache` is an example sibling directory; pick a location on the machine being measured. Omit `--fixture-cache` to use an ephemeral cache that is deleted at the end of the run.

Compare a later run against that baseline on the same machine and with the same protocol settings:

```sh
uv run --frozen python benchmarks/bench_concurrency.py --profile full --warmup 1 --repeats 5 --fixture-cache ../wd-bench-cache --compare baselines/windows-x64.json --output dist/bench/candidate.json --comparison-output dist/bench/comparison.json
```

Do not run the interactive extractor or raw extraction commands in the repository root. The benchmark harness prepares fixtures and runs workers in temporary directories outside the repository.

## Workload Catalogue and Profiles

The sixteen canonical workload IDs are defined in `benchmarks/bench_fixtures.py` (`RECIPE_VERSION = 1`). Every run report embeds each selected workload's full `workload_definition` and `fixture_manifest`, including `definition_sha256`, parameters, expected outputs, and file checksums. Treat those embedded definitions as the authoritative specification for a report.

### Profiles

| Profile | Workloads | Default measured repeats | Use |
|---|---|---|---|
| `quick` | `archive_single_7z`, `mix_4_0_2`, `mix_0_2_6`, `mix_1_1_8` | 1 | Local iteration and harness smoke on real workloads |
| `full` | All 16 workloads | 5 | Controlled timing runs and tracked baselines |
| Targeted (`--cases`) | Comma-separated workload IDs | 5 | Isolating one or more workloads |

- `--profile` and `--cases` are mutually exclusive. With neither option, the CLI uses `full`.
- `--repeats` overrides the profile default. A targeted `--cases` run defaults to 5 repeats even when its IDs overlap the quick profile.
- `--warmup N` runs all selected workloads N times before measured samples, without recording those samples. A warm-up failure aborts the run.
- The default policy requires at least 5 valid wall samples per workload to create a baseline. Default `quick` has only 1 sample and cannot be saved as a baseline under the default policy.
- Use `full`, or the same explicit workload set and repeat count as the existing baseline, for controlled comparisons.

### Non-Mixed Workloads

| Workload ID | Mode | Input definition | Full profile |
|---|---|---|---|
| `volume` | addons | 60 `.gma` files and 15 legacy `.bin` files. GMA sizes range from 400 KiB to 60 MiB using seed `20260924` and a skewed `rng() ** 4` distribution. GMAs use version 3 headers, real CRC32 entries, and deterministic SHAKE256 fill; legacy `.bin` files contain LZMA-compressed GMA data plus the `WD-TRAILING-DATA` trailer. | Yes |
| `fastgmad_single` | addons | 8 copies of one single-entry GMA whose entry is 512 MiB (`512 * 1024 * 1024` bytes). Stresses large-file GMA throughput and the thread pool. | Yes |
| `fastgmad_multi` | addons | 4 copies of one GMA containing 4096 entries of 256 KiB each (1 GiB of payload per GMA). Stresses per-entry header and extraction overhead. | Yes |
| `archive_single_7z` | archives | One LZMA2 `.7z` containing one 128 MiB semi-random member. Exercises a lone wide archive receiving the full CPU budget. | Yes |
| `archive_standalone_xz` | archives | One `.xz` containing one 128 MiB semi-random member. Exercises an uncapped standalone multithreaded archive. | Yes |
| `archive_standalone_bz2` | archives | One `.bz2` containing one 128 MiB semi-random member. Exercises the two-thread BZip2 cap. | Yes |
| `archive_single_thread` | archives | Ten `.tar.gz` files, each containing one 64 MiB deterministic member. Exercises the shared single-threaded plain-file pool. | Yes |

Addon workloads run through the addon pipeline (`fastgmad` plus 7-Zip for legacy files). Archive workloads run through the archive pipeline with 7-Zip. File contents use deterministic SHAKE256 streams, fixed GMA/tar/gzip metadata, and fixed archive staging times, not OS randomness.

### Mixed Archive Workloads

The nine mixed combinations are written as `(wide .7z, narrow .bz2, plain .tar.gz)`. Wide archives are multithreaded LZMA2, narrow archives are BZip2 capped at two threads, and plain archives are single-threaded `.tar.gz` files. The combinations exercise batch packing, thread-slot budgets, spare-slot filling, and leftover plain-file pools.

| Workload ID | `(wide .7z, narrow .bz2, plain .tar.gz)` | Profiles |
|---|---|---|
| `archive_multi_7z` | `(4, 0, 0)` | full |
| `archive_mixed` | `(4, 0, 10)` | full |
| `mix_4_0_2` | `(4, 0, 2)` | quick, full |
| `mix_0_2_6` | `(0, 2, 6)` | quick, full |
| `mix_0_4_10` | `(0, 4, 10)` | full |
| `mix_2_2_10` | `(2, 2, 10)` | full |
| `mix_4_2_6` | `(4, 2, 6)` | full |
| `mix_4_4_4` | `(4, 4, 4)` | full |
| `mix_1_1_8` | `(1, 1, 8)` | quick, full |

Each wide `.7z` and narrow `.bz2` carries a 128 MiB member; each plain `.tar.gz` carries a 64 MiB member. The full profile and several mixed cases extract multiple GiB and retain fixture artifacts in the cache. Plan for roughly 10 GiB or more of free temporary and cache storage before a full run, and use `compile_plan()` in `bench_fixtures.py` for conservative preflight storage estimates. These are planning estimates, not exact byte predictions for 7-Zip or gzip outputs; actual sizes and checksums are recorded in each report's fixture manifests.

## Deterministic Fixtures and Cache

Fixtures are compiled from frozen recipes in `benchmarks/bench_fixtures.py`:

- Payload bytes come from SHAKE256 streams with fixed seeds and fixed lengths.
- GMA headers carry version 3 format, real CRC32 values, fixed titles, fixed descriptions, and fixed authors.
- Tar, gzip, and GMA metadata is fixed. 7-Zip containers are built from staging directories with fixed mtimes and relative member names.
- Container bytes built by 7-Zip are tied to the exact 7-Zip binary. The toolchain key for those artifacts is `7zz:<sha256>`. Artifacts built by Python use `python:<implementation>:<version>` as their toolchain key.

The cache lifecycle has these protections:

- `ensure_fixtures(cache_dir, workload_ids, tool_paths)` rejects any cache directory inside the repository, validates cached artifacts against the cache manifest, recipe version, toolchain key, file sizes, and SHA-256 checksums, and rebuilds missing, corrupt, or mismatched artifacts.
- Artifacts are built in a staging directory, validated, and published with an atomic directory replace. `manifest.json` is written last with an atomic replace, so an interrupted build does not publish a partial artifact as ready.
- `populate_workload(...)` validates cached checksums again while copying inputs into a fresh `run_dir/data` directory for every sample. The run directory must be outside the repository and outside the cache.
- Every report embeds a `fixture_manifest` per workload containing `definition_sha256`, `tree_sha256`, `total_bytes`, `artifact_names`, `files`, `members`, and `toolchain_key`.

Generated fixtures, caches, and run directories are never committed. By default the CLI creates `wd-bench-cache-*` and `wd-bench-run-*` directories under the operating system temporary directory and removes them in cleanup. A persistent `--fixture-cache` directory is kept for reuse and can be deleted at any time. It must be outside the repository; the fixture layer raises an error if the resolved path is inside the repository.

The harness probes bundled tool capabilities outside timing with `collect_tool_capabilities`. It checks whether `fastgmad` supports `--strict` and whether it emits the version 1 JSON summary line after extracting a tiny probe GMA in a temporary directory. `volume` always expects 15 `legacy_bin` warnings. When the summary line is unavailable, as with the older bundled Darwin build, GMA workloads expect additional `gma_checksum_unverified` warnings: 75 in `volume` (90 total warnings after the 15 legacy warnings), 8 in `fastgmad_single`, and 4 in `fastgmad_multi`. Expected warnings produce `ok_with_expected_warnings` rather than a correctness failure.

## Measurement Methods and Platform Differences

### What One Sample Measures

For each measured sample:

1. `populate_workload(...)` copies verified fixtures into a fresh `run_dir/data` outside the repository. This happens outside the timer.
2. The parent starts a `TimerJitterProbe`, then launches a fresh worker subprocess with `bench_measurement.run_process_tree`. The worker runs `bench_concurrency.py --worker-mode <addons|archives>` inside the fresh working directory, runs the selected core pipeline, and prints one `RESULT <json>` line. The worker refuses to run inside the repository and requires the internal `WD_BENCH_ACTIVE=1` environment flag set by the parent.
3. `wall_seconds` is the external monotonic `perf_counter` interval around the worker process. It includes process creation, Python startup, worker imports, extraction, and process teardown. `reported_seconds` is the worker's internal `elapsed_seconds` summary value; it is kept for context and sanity checks, not used as the comparison wall metric.
4. After the worker exits, `validate_output(...)` checks extracted files and reported results outside the timed interval. Validation duration is stored separately as `validation.seconds`.
5. A sample is valid only when the worker completed without timeout or measurement error, exited with code 0, printed exactly one parseable `RESULT` line, produced a positive finite wall time and reported time, stayed within the planned CPU budget, and passed output validation. Invalid samples remain in the report and are excluded from aggregates.

The default per-sample timeout is 900 seconds. A timeout terminates the worker process tree and marks the sample invalid; failed measurements never return zero-filled metrics. Measured attempts run in round-robin workload order: one pass over the selected workloads per attempt. There is no automatic retry. Use `--warmup` to reduce first-touch effects, and match the warm-up count between baseline and candidate because it is part of the protocol hash.

The worker also records a pass-through `plan_extraction` wrapper result in `allocation`: capacity, budget, whether each stage stayed within the budget and worker cap, peak planned slots, and per-stage batches, plain files, and plain workers. Wrapper overhead is part of the harness protocol. This block verifies planned allocation, not live operating-system process counts. `observed_processes` is reported as unavailable with reason `not sampled`.

### Windows: Job Object Accounting

On Windows, `bench_measurement.run_process_tree` creates a Job Object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, then creates the worker through `CreateProcessW` with `PROC_THREAD_ATTRIBUTE_JOB_LIST` and an explicit inherited standard-handle list. The worker and its descendants are in the job from creation, with no breakaway flag enabled. The job-list process attribute is documented for Windows 10 and Windows Server 2016 and later; this implementation uses no suspended-creation fallback. A timeout calls `TerminateJobObject` and waits for termination. After the worker exits, the harness waits for active processes to drain and queries the job's accounting information.

Windows reports:

- `accounting`: `windows_job_object`
- `cpu_seconds`: job `TotalUserTime + TotalKernelTime`, converted from 100-nanosecond units to seconds
- `peak_memory_mib`: `PeakJobMemoryUsed / 1048576.0`, with `peak_memory_kind` set to `job_commit`. This is job committed memory, not private working set or RSS.
- `processes_total`: cumulative job process count
- `processes_active_at_query`: active processes at accounting query time. A non-zero value makes the sample invalid with `active_processes_remaining`.

Setup or accounting failures raise `MeasurementError` and mark the sample invalid. Zero values are never substituted for failed measurements.

### Linux and macOS: POSIX `RUSAGE_CHILDREN` Accounting

On Linux and macOS, `run_process_tree` starts the worker in a new session and reads `resource.getrusage(resource.RUSAGE_CHILDREN)` before and after the process. `cpu_seconds` is the non-negative delta of child user plus system CPU time. On timeout, the worker process group is killed with `SIGKILL`.

POSIX reports:

- `accounting`: `posix_rusage_children`
- `cpu_seconds`: user plus system CPU time delta for waited children and their waited descendants
- `peak_memory_mib`: `null`
- `peak_memory_kind`: `null`
- `processes_total`: `null`
- `processes_active_at_query`: `null`

The POSIX `RUSAGE_CHILDREN` delta is an accounting total for waited processes, not a live process-tree sampler. It does not provide a reliable per-invocation aggregate peak memory for the process tree, and the harness deliberately reports unavailable metrics as `null` rather than guessing. Sample fields such as `peak_memory_mib`, `peak_memory_kind`, `processes_total`, and `processes_active_at_query` stay present with `null` values. Aggregates always include all four metric keys (`wall`, `cpu`, `memory`, `scheduling_jitter`); an unavailable metric has a summary with `n: 0` and null statistics, not an omitted key. The comparison lists unavailable metrics under `missing_metrics`. With the default policy, only `wall` is required, so the missing POSIX memory metric does not by itself make a workload insufficient. CPU time is available through `RUSAGE_CHILDREN`, with the coverage limits described above. If a custom policy lists `memory` in `required_metrics`, its unavailable verdict produces an `insufficient_data` classification.

**Linux specifics:** Linux uses the POSIX path above. Linux accounting research evaluated official kernel documentation for cgroup v2 (`cpu.stat`, `memory.peak`, delegation, and no-internal-process constraints), PSI, taskstats, `/proc`, and `getrusage`/`wait4`. In the WSL development environment cgroup v2 was available but not delegated to uid 1000, so per-run cgroup accounting would require root or delegated privileges. The harness therefore stays unprivileged and uses `RUSAGE_CHILDREN` for waited-descendant CPU, reporting peak memory and process counts as unavailable. The harness also does not control CPU frequency scaling, cgroup limits, container limits, page cache state, or background load. Parallel Linux runs in containers or on shared hosts are not comparable unless the environment is kept matched.

**macOS specifics:** macOS uses the same POSIX path, and its runtime behavior is unverified in this repository. The project marks macOS as untested in `README.md` and `docs/BUILD.md`, and the bundled Darwin `fastgmad` is an older build without summary v1 or `--strict`. Linux CI exercises the POSIX helpers, not macOS. Treat macOS timings and baselines as provisional until verified on the target Apple Silicon machine. Do not compare macOS results with Windows or Linux results, and do not expect strict-mode or checksum-verification behavior that the older Darwin binary does not provide.

### Scheduling Jitter Probe

`TimerJitterProbe` runs a thread in the harness process at a 5.0 ms target interval while the worker executes. It records how late each scheduled wake-up was, along with the number of missed intervals, and reports `interval_ms`, `samples`, `missed`, `p50_ms`, `p95_ms`, `p99_ms`, and `max_ms`. When no samples are collected, the numeric fields are `null`, not zero.

The regression metric `scheduling_jitter` uses `jitter.p99_ms`. It is a heuristic indicator of scheduler contention during the run. It is not a direct measurement of how often the worker was descheduled, and it cannot distinguish CPU contention from sleep/wakeup behavior. The default policy records it but disables it as a gate (`enabled: false`).

## Output Correctness Validation

`bench_fixtures.validate_output(workload_id, run_dir, worker_result, tool_capabilities)` runs after timing for every sample that produced a worker result. It verifies expected extracted files, byte sizes, and content checksums against the workload's frozen output contract; checks summary counts and failure counts; and compares observed warning counts and files against expected warnings derived from the workload and probed tool capabilities.

Validation returns:

- `status`: one of `ok`, `ok_with_expected_warnings`, `failed`, `missing_output`, `corrupted_output`, `unexpected_output`, `wrong_count`, or `wrong_warning`
- `reasons`: stable code strings
- `details`: relative-path detail strings, capped at 50 entries
- `files` and `bytes`: validated output counts and sizes
- `expected_warnings` and `observed_warnings`: warning-kind count mappings
- `seconds`: validation duration

Only `ok` and `ok_with_expected_warnings` are valid correctness statuses. A failed or missing validation marks the sample invalid even if the extraction process exited with code 0. File fields in worker results and report details are basenames or relative paths, never absolute paths. The harness also treats an allocation that exceeded the plan budget (`allocation_budget_exceeded`), a missing/duplicate/invalid `RESULT` line, a non-zero worker exit code, a timeout, active processes left in the Windows job, and a non-positive wall time as invalid sample reasons.

## Statistics, Noise Model and Thresholds

### Aggregation

`aggregate_samples` groups effective valid samples by workload. A sample contributes only when `valid` is `true` and `correctness_status` is `ok` or `ok_with_expected_warnings`. Each workload aggregate contains:

- `attempted`, `valid`, `invalid`, and `correctness_ok`
- `metrics` for `wall`, `cpu`, `memory`, and `scheduling_jitter`

Each metric summary contains `n`, `min`, `median`, `max`, `mad` (median absolute deviation from the median), `relative_variation` (`mad / median` when the median is positive, otherwise `null`), and `percentiles`. Quartiles `p25`, `p50`, and `p75` are computed when `n >= 4`; `p90` and `p95` when `n >= 20`. Missing metrics use `null` values, never zeros.

### Default Policy

`bench_regression.DEFAULT_POLICY` is:

| Metric | Enabled | `min_samples` | `min_relative_change` | `min_absolute_change` | `noise_k` | Major | Critical |
|---|---|---|---|---|---|---|---|
| `wall` | yes | 5 | 0.10 (10%) | 0.05 s | 2.0 | 0.20 (20%) | 0.40 (40%) |
| `cpu` | yes | 5 | 0.15 (15%) | 0.10 s | 2.0 | 0.30 (30%) | 0.60 (60%) |
| `memory` | yes | 5 | 0.15 (15%) | 8.0 MiB | 2.0 | 0.30 (30%) | 0.60 (60%) |

`scheduling_jitter` is disabled by default. Its absolute settings are `min_samples: 5`, `min_absolute_change: 2.0` ms, `major_absolute_change: 5.0` ms, and `critical_absolute_change: 10.0` ms.

`required_metrics` defaults to `["wall"]`. A custom policy loaded with `--policy FILE` must have `schema_version: 1`, include all four metric keys, and must not include unknown fields. For level metrics (`wall`, `cpu`, `memory`), `min_samples` must be at least 2, `min_relative_change` must be positive, `major_relative_change` must be greater than or equal to `min_relative_change`, and `critical_relative_change` must be greater than or equal to `major_relative_change`. Required metrics must be enabled.

### Gate Calculation

For an enabled level metric, `delta = candidate_median - baseline_median` and:

```text
relative_threshold_delta = min_relative_change * baseline_median
noise_margin = 1.4826 * noise_k * sqrt(
    baseline_mad^2 / baseline_n + candidate_mad^2 / candidate_n
)
required_delta = max(relative_threshold_delta, min_absolute_change, noise_margin)
```

A metric is a **regression** when `delta >= required_delta`, an **improvement** when `-delta >= required_delta`, and otherwise **unchanged**. Regression severity is `critical` when relative change reaches `critical_relative_change`, `major` when it reaches `major_relative_change`, and `minor` otherwise. For `scheduling_jitter`, the gate is absolute: regression when `delta >= min_absolute_change`, improvement when `-delta >= min_absolute_change`, with major and critical severity at the configured absolute thresholds.

A workload with fewer than `min_samples` valid values on either side is `insufficient_data` with reason `below_min_samples`. Non-positive baseline medians for level metrics, missing metrics, disabled metrics, incompatible environments, and workload coverage differences produce their own verdicts (`disabled`, `unavailable`, `insufficient_data`, `not_comparable`) instead of being treated as zero-change or zero-baseline comparisons.

Workload classification precedence is: candidate correctness failure, missing from candidate, incompatible workload, any metric regression, missing required metric or invalid samples, any improvement, otherwise stable. A workload present only in the candidate is classified stable with `not_comparable` metric rows and reason `workload_not_in_baseline`. Overall outcome precedence is: correctness failure, regression, incompatible, insufficient data, improvement, stable.

### Limitations of the Statistics and Noise Heuristic

The noise margin is a scaled robust-spread heuristic for the uncertainty of a median difference. It is **not** a confidence interval, a p-value, or a statistical significance test. Limitations to keep in mind:

- Five repeats is a small sample. MAD can be zero when samples happen to match, making the noise margin optimistic.
- Quantized timers, rounding, and coarse clock resolution can hide variation.
- Relative and absolute floors limit false claims but do not prove that a change is real or caused by the code.
- Filesystem cache state and background load are recorded as `uncontrolled` in `measurement_conditions`. Storage is marked unreliable with null kind, filesystem, and size.
- CPU frequency scaling, thermal throttling, power plans, scheduler placement, and other tenants are not controlled by the harness.
- The heuristic does not model cross-workload correlation or multiple-comparison effects.
- On POSIX, CPU accounting differs from Windows Job Object accounting, and memory and process metrics are unavailable. Missing metrics are not evidence of stable resource use.
- Scheduling jitter is a heuristic probe from the harness process, not a per-worker scheduler trace.

Treat a verdict as a signal to rerun, inspect raw samples and variation, and reproduce on the same controlled machine. Do not use these gates as proof in CI on shared runners.

## Run Reports, Baselines and Compatibility

Version fields depend on the document type. Benchmark run reports and comparison documents carry `schema_version: 1` and `harness_version: "1.0.0"`; generated baseline wrappers add `schema_version: 1` and `harness_version: "1.0.0"` around an embedded run report. Policy documents carry `schema_version: 1` without `harness_version`. Fixture manifests and cache manifests carry `schema_version: 1` and `recipe_version: 1` without `harness_version`; workload definitions identify themselves with `definition_sha256`, whose hashed payload includes the schema and recipe versions.

### Run Report Structure

A benchmark run report has these top-level keys:

- `schema_version`, `kind` (`benchmark_run`), `harness_version`, `run_id`, `timestamp_utc`
- `application_identity`: `name`, `version`, `commit`, `dirty`, `core_sha256`
- `workload_definitions`: per workload `definition_sha256`, `mode`, `parameters`, `expected`, `profiles`
- `fixture_manifests`: per workload the fixture checksums and toolchain identity
- `environment`: `os`, `python`, `cpu`, `memory`, `storage`, `tools`
- `measurement_conditions`: `protocol_sha256`, `warmup_samples`, `sample_order`, `timeout_seconds`, `jitter_probe_interval_ms`, `wall_scope`, `validation_outside_timing`, `fixture_preparation`, `filesystem_cache`, `background_load`
- `samples`: every attempted measured sample, including invalid ones
- `aggregates`: workload aggregates
- `totals`: attempted, valid, invalid, and correctness failure counts

Current measurement condition values are `wall_scope: external_monotonic_process_tree`, `sample_order: round_robin_workloads`, `validation_outside_timing: true`, `fixture_preparation: fresh_copy_per_sample`, `filesystem_cache: uncontrolled`, `background_load: uncontrolled`, a 900 second timeout, a 5.0 ms jitter interval, and the selected warm-up count. The protocol hash covers these settings, schema and harness versions, and warm-up count.

Environment data includes operating system fields, Python implementation and version, CPU model and core counts, available CPUs and CPU budget, affinity count and source, total memory, storage fields, and `seven_zip` and `fastgmad` entries with version (fastgmad has no version banner, so its version is `null`), SHA-256, and origin (`bundled`, `external`, or `missing`). Environment data contains no absolute paths, usernames, or hostnames.

### Baseline Wrapper

A baseline is a canonical wrapper around one complete run report. The abbreviated shape below shows the wrapper fields; `run` must contain the full `benchmark_run` object described above:

```json
{
  "schema_version": 1,
  "kind": "baseline",
  "harness_version": "1.0.0",
  "baseline_id": "example-canonical-sha256",
  "saved_at": "2026-01-01T00:00:00Z",
  "run": {
    "schema_version": 1,
    "kind": "benchmark_run",
    "run_id": "example-run"
  }
}
```

`baseline_id` is the SHA-256 of canonical JSON (`sort_keys`, compact separators, `ensure_ascii`, no NaN) of the embedded `run` object. `validate_baseline` verifies the wrapper structure, embedded report validity, and that `baseline_id` and `harness_version` match the embedded run. Do not hand-edit a baseline; create or update it through the API or `--update-baseline`. Keep baselines free of absolute user paths, home directories, temporary paths, usernames, and hostnames; the harness already sanitizes environment, validation, and file fields.

Baseline eligibility requires at least one workload, zero invalid samples for every workload, clean correctness, and at least the policy's `wall.min_samples` valid wall samples for every workload (5 with the default policy).

### Compatibility Rules

`check_compatibility(baseline_run, candidate_run)` compares protocol, environment, tools, workload definitions, and fixture manifests. It returns `status: compatible` or `incompatible`, a list of hard `mismatches`, and an `informational` list.

Hard mismatches (make a comparison incompatible) include:

- `harness_version`
- every `measurement_conditions` field, including protocol hash, warm-up count, timeout, jitter interval, and sample order
- operating system `system`, `release`, `version`, `build`, and `machine`
- Python implementation and version
- CPU model, physical cores, logical CPUs, available CPUs, CPU budget, and affinity count
- both tool SHA-256 values; tool versions are also hard-checked when both sides have a non-null version
- per-workload definition fields (`definition_sha256`, `mode`, `parameters`, `expected`) for workloads present in both runs
- per-workload fixture manifest fields (`definition_sha256`, `tree_sha256`, `total_bytes`, `artifact_names`, `files`, `members`, `toolchain_key`) when present in either run

Informational differences do not by themselves make a run incompatible:

- affinity source
- total system memory
- storage details when either side marks storage unreliable (currently both do)
- a tool version present on only one side
- tool origin (`bundled`, `external`, or `missing`)
- `application_identity` fields: name, version, commit, dirty flag, and core hash

Workload-specific definition or manifest mismatches mark only that workload incomparable; mismatches without a workload owner mark the whole comparison incompatible. A commit or core hash difference is informational, which is how two revisions can be compared on the same machine. `dirty` is also informational, so a dirty run is not blocked, but use a clean checkout when producing a baseline you intend to trust.

### Comparison Document

`compare_reports` returns a `kind: "comparison"` document with:

- `schema_version`, `kind`, `harness_version`, `timestamp_utc`
- `baseline` and `candidate` summaries (run ID, timestamp, harness version, application identity, workload list, totals)
- `policy`: the validated policy used
- `compatibility`: status, mismatches, informational differences
- `workloads`: per-workload coverage, compatibility, correctness, all four metric rows (with baseline and candidate summaries, delta, relative change, gate details, verdict, severity, reason), regressions, improvements, missing metrics, classification, and severity
- `outcome`: overall classification in `stable`, `improvement`, `regression`, `incompatible`, `insufficient_data`, or `correctness_failure`, plus severity, regressions, improvements, incomparable workloads, and insufficient workloads

## Baseline Management and Safe Updates

Baselines are created only by the explicit `--update-baseline PATH` option (or the `bench_regression` API). `--compare` reads a baseline and never writes one. CI never runs benchmarks or updates baselines.

Protection rules in `update_baseline`:

1. The candidate run report must validate, have zero invalid samples and clean correctness for every workload, and meet the minimum wall sample count.
2. If the destination exists, it must be a valid, eligible baseline.
3. The candidate workload definition set and sampled workload set must match the existing baseline exactly.
4. `check_compatibility` must report compatible. A changed OS build, CPU, Python, tool hash, protocol setting, warm-up count, workload definition, or fixture manifest refuses the update.
5. The previous baseline is archived as `<baseline_path>.history/<old_baseline_id>.json` before the new baseline is written atomically. If an archive file with that ID already exists with different content, the update is refused.
6. Any refusal returns exit code 2 and leaves the baseline destination unchanged.

A safe baseline update sequence:

1. Use a clean checkout at the commit you intend to measure.
2. Run on the controlled machine with a quiet system, stable power and thermal conditions, and the same protocol settings as the baseline (profile, workloads, warm-up count, repeats, timeout, bundled tools, Python).
3. Run once with `--output` to inspect raw samples, medians, MAD, jitter, validation status, and fixture/tool hashes. Confirm the repeated samples look stable enough for the policy.
4. Run `--compare` against the current baseline on the same machine and review the comparison before replacing anything.
5. Run with `--update-baseline <path>`. Review the generated baseline JSON and the archived history entry in a separate commit from code changes.
6. Never auto-update a baseline from CI, commit a baseline with absolute user paths or machine identifiers, or overwrite an incompatible environment's baseline. Create a new baseline scoped to the new environment instead.

Keep generated reports under the ignored `dist/` directory if they are not meant to be committed. If baselines are tracked in version control, keep them outside `dist/` and review them as data files. Do not commit generated fixtures or fixture caches.

## CLI Reference

The user-facing entry point is `benchmarks/bench_concurrency.py`. Run it from the repository root with `uv run --frozen python benchmarks/bench_concurrency.py`.

| Option | Meaning |
|---|---|
| `--profile {quick,full}` | Select a profile. Mutually exclusive with `--cases`. Default when neither is given: `full`. |
| `--cases ID,ID,...` | Targeted comma-separated workload IDs. Rejects empty values, leading/trailing whitespace around the list or IDs, duplicate IDs, and unknown IDs before any fixture work. Mutually exclusive with `--profile`. |
| `--repeats N` | Measured repetitions per workload, integer at least 1. Default: 1 for `--profile quick`, otherwise 5 (including targeted `--cases`). |
| `--warmup N` | Unmeasured full passes over all selected workloads before measured samples, integer at least 0. Default: 0. Warm-up failure aborts with exit code 1. |
| `--core-dir DIR` | Directory containing the core modules to benchmark. Default: `workshop_decompressor`. Another checkout's `workshop_decompressor` can be used for same-machine revision comparisons. The bundled tools still come from the current repository's `resources/bin/<OS>`. |
| `--fixture-cache DIR` | Persistent fixture cache directory. Must resolve outside the repository. Created if missing and kept after the run. Default: ephemeral temporary cache removed at exit. |
| `--keep-failed` | Keep temporary run directories for invalid samples and print the kept path for diagnosis. |
| `--output FILE` | Write the run report JSON here. Parent directory must already exist and the target must not be a directory. The report is written even if samples end up invalid, followed by exit code 1. |
| `--policy FILE` | JSON policy file for regression gates. Default: `bench_regression.default_policy()`. Invalid policies fail with exit code 2 before fixture work. |
| `--compare FILE` | Compare the run against a baseline JSON file after measuring. Mutually exclusive with `--update-baseline`. Invalid or missing baselines fail with exit code 2 before fixture work. |
| `--update-baseline FILE` | Explicitly create or update a baseline JSON file from a valid run. Mutually exclusive with `--compare`. Parent directory is created by the baseline writer. |
| `--comparison-output FILE` | Write the comparison JSON here. Requires `--compare`. Parent directory must already exist. |
| `--fail-on-regression` | With `--compare`, return exit code 3 for a `regression` outcome and exit code 4 for `incompatible` or `insufficient_data`. Requires `--compare`. Intended for controlled local runs, not hosted CI. |
| `--worker-mode {addons,archives}` | Internal worker entry point, hidden from help. Requires `WD_BENCH_ACTIVE=1` and a working directory outside the repository. Do not invoke directly. |

Exit codes:

- `0`: run completed with valid samples; without `--fail-on-regression`, comparisons are informational even when regressions are reported; also returned for `stable` and `improvement` gate outcomes.
- `1`: runtime, missing bundled tool, fixture, measurement, timeout, validation, or correctness failure; any invalid sample causes exit code 1 after the report is written.
- `2`: usage error, invalid selection or policy, invalid or missing baseline for `--compare`, invalid existing baseline for `--update-baseline`, refused baseline update, or invalid output target.
- `3`: `--fail-on-regression` comparison outcome `regression`.
- `4`: `--fail-on-regression` comparison outcome `incompatible` or `insufficient_data`.
- `130`: keyboard interrupt.

### Example Commands

```sh
# Targeted workloads, explicit repeats
uv run --frozen python benchmarks/bench_concurrency.py --cases mix_4_0_2,mix_0_2_6 --repeats 3 --output dist/bench/mixes.json

# Benchmark another core checkout with the current repository's bundled tools
uv run --frozen python benchmarks/bench_concurrency.py --profile quick --core-dir ../other-checkout/workshop_decompressor --output dist/bench/other-core.json

# Controlled comparison with an explicit policy and local gate exit codes
uv run --frozen python benchmarks/bench_concurrency.py --profile full --warmup 1 --repeats 5 --fixture-cache ../wd-bench-cache --compare baselines/windows-x64.json --policy baselines/strict-policy.json --fail-on-regression --output dist/bench/candidate.json --comparison-output dist/bench/comparison.json

# Keep an invalid sample's temporary working directory for inspection
uv run --frozen python benchmarks/bench_concurrency.py --profile quick --keep-failed --output dist/bench/diagnostic.json
```

Create `dist/bench` before commands that write output files. Use a policy file with the same shape as the default policy shown above; `baselines/windows-x64.json` and `baselines/strict-policy.json` are illustrative repository-relative paths, not files shipped with the project.

## Example Reports

### Run Report Excerpt

Illustrative POSIX-style values are shown. Numbers and IDs are examples, not recorded measurements.

```json
{
  "schema_version": 1,
  "kind": "benchmark_run",
  "harness_version": "1.0.0",
  "run_id": "example-run",
  "timestamp_utc": "2026-01-01T00:00:00Z",
  "application_identity": {
    "name": "WorkshopDecompressor",
    "version": "2.9.0",
    "commit": "abc1234",
    "dirty": false,
    "core_sha256": "example-core-sha256"
  },
  "workload_definitions": {
    "archive_single_7z": {
      "definition_sha256": "example-definition-sha256",
      "mode": "archives",
      "parameters": {"wide_7z": 1, "narrow_bz2": 0, "plain_tar_gz": 0, "standalone_xz": 0},
      "expected": {"found": 1, "processed": 1, "failed": 0},
      "profiles": ["quick", "full"]
    }
  },
  "fixture_manifests": {
    "archive_single_7z": {
      "definition_sha256": "example-definition-sha256",
      "tree_sha256": "example-tree-sha256",
      "total_bytes": 100000000,
      "artifact_names": ["archive_wide_7z"],
      "files": [{"name": "heavy.7z", "count": 1, "bytes": 100000000, "sha256": "example-file-sha256"}],
      "members": [{"name": "payload.bin", "bytes": 134217728, "sha256": "example-member-sha256"}],
      "toolchain_key": "7zz:example-tool-sha256"
    }
  },
  "environment": {
    "os": {"system": "Linux", "release": "example", "version": "example", "build": null, "machine": "x86_64"},
    "python": {"implementation": "CPython", "version": "3.15.0"},
    "cpu": {"model": "Example CPU", "physical_cores": 6, "logical_cpus": 12, "available_cpus": 12, "cpu_budget": 10, "affinity": {"count": 12, "source": "sched_getaffinity"}}
  },
  "samples": [
    {
      "workload": "archive_single_7z",
      "attempt": 0,
      "valid": true,
      "correctness_status": "ok",
      "reasons": [],
      "exit_code": 0,
      "metrics": {
        "wall_seconds": 6.42,
        "reported_seconds": 6.41,
        "cpu_seconds": 18.2,
        "peak_memory_mib": null,
        "peak_memory_kind": null,
        "cpu_utilization": 2.83,
        "files_per_second": 0.16,
        "mib_per_second": 19.95,
        "jitter": {"interval_ms": 5.0, "samples": 1200, "missed": 0, "p50_ms": 0.1, "p95_ms": 0.4, "p99_ms": 1.2, "max_ms": 4.0}
      },
      "processes_total": null,
      "processes_active_at_query": null,
      "accounting": "posix_rusage_children",
      "allocation": {"available": true, "budget": 10, "within_budget": true, "peak_slots": 10, "stages": []},
      "observed_processes": {"available": false, "reason": "not sampled"},
      "validation": {"status": "ok", "reasons": [], "details": [], "files": 1, "bytes": 134217728, "expected_warnings": {}, "observed_warnings": {}, "seconds": 0.12}
    }
  ],
  "aggregates": {"archive_single_7z": {"attempted": 5, "valid": 5, "invalid": 0, "correctness_ok": true}},
  "totals": {"attempted": 5, "valid": 5, "invalid": 0, "correctness_failures": 0}
}
```

On Windows, the same excerpt has `"accounting": "windows_job_object"`, `"peak_memory_mib": 310.5`, `"peak_memory_kind": "job_commit"`, `"processes_total": 34`, and `"processes_active_at_query": 0`. On Linux and macOS those fields are `null`. This excerpt is abbreviated; a real report includes full definitions, manifests, environment, all observed metrics, and all samples.

### Formatted Comparison Excerpt

`format_comparison` renders a human-readable report and every metric row, including missing metrics. This illustrative excerpt is abridged:

```text
Benchmark comparison: stable (severity: none)
Compatibility: compatible
Harness version: 1.0.0
Timestamp (UTC): 2026-01-02T00:00:00Z
Baseline: run_id=baseline-run app=2.9.0 commit=abc1234 dirty=False samples=5 valid=5 invalid=0
Candidate: run_id=candidate-run app=2.9.0 commit=def5678 dirty=False samples=5 valid=5 invalid=0
Compatibility mismatches: none
Informational differences:
  application_identity.commit: baseline=abc1234 candidate=def5678

Workload: archive_single_7z [coverage=compared] classification=stable severity=none
  correctness: baseline_ok=True candidate_ok=True candidate_correctness_failures=0 candidate_invalid_samples=0
  metric                  baseline median (n)  candidate median (n)  delta    rel. change  required delta  verdict      severity  reason
  wall [s]                6.42 (n=5)          6.55 (n=5)            0.13 s   +2.02%       0.642           unchanged    none      below_relative_threshold
  cpu [s]                 18.2 (n=5)          18.9 (n=5)            0.7 s    +3.85%       2.73            unchanged    none      below_relative_threshold
  memory [MiB]            n/a (n=0)           n/a (n=0)             n/a      n/a          n/a             unavailable  none      not_measured
  scheduling_jitter [ms]  1.2 (n=5)           1.25 (n=5)            0.05 ms  +4.17%       n/a             disabled     none      disabled_by_policy
  regressions: none; improvements: none; missing metrics: memory

Outcome:
  classification: stable
  severity: none
  regressions: none
  improvements: none
  incomparable workloads: none
  insufficient workloads: none
Note: the noise margin is a scaled robust-spread heuristic for median uncertainty, not a confidence interval or significance test.
```

Actual table spacing, reason codes, and required-delta values depend on the policy and data. Read the JSON comparison or raw report for exact values.

## Controlled Local Runs and Reproduction

Use this checklist for a timing run whose numbers you intend to keep:

1. **Fix the environment.** Use the same physical machine, operating system build, CPU configuration, Python version, virtual environment, and bundled `resources/bin/<OS>` tools as the baseline. Keep the machine on AC power, use a stable performance power plan, and avoid simultaneous builds, games, containers, virus scans, indexing, or downloads.
2. **Check out the code.** Prefer a clean checkout so `application_identity.dirty` is `false`. Confirm `git rev-parse` and the application identity in the report.
3. **Free disk and choose an external cache.** The cache must be outside the repository. Reusing a validated `--fixture-cache` saves fixture build time, but the harness still verifies checksums and toolchain identity and copies fresh inputs per sample.
4. **Match the protocol.** Use the same profile or explicit `--cases` list, the same `--warmup`, the same `--repeats`, the same timeout and harness version, and the same policy. The compatibility check enforces protocol settings; do not edit a baseline to bypass a mismatch.
5. **Run the baseline and candidate under the same conditions.** On one machine, run the baseline revision and candidate revision back to back in the same quiet session when possible. Use `--core-dir` to point at another checkout's `workshop_decompressor` while keeping the current repository's bundled tools. Remember that tool hashes and versions are hard compatibility fields.
6. **Run full, not quick, for baselines.** Default quick has one sample and is insufficient under the default policy. Full defaults to five repeats across all sixteen workloads. Use `--warmup 1` only if both sides use it.
7. **Inspect before deciding.** Check `compatibility`, `totals`, invalid samples, `missing_metrics`, `relative_variation`/MAD, scheduling jitter, and the raw sample rows. A regression flag with high variation is a reason to rerun, not proof. A baseline update is a separate explicit action.
8. **Keep artifacts clean.** Reports go under ignored `dist/bench/` if not intentionally tracked. Bootstrap and temporary directories stay outside the repository and are removed automatically unless `--keep-failed` or `--fixture-cache` keeps them. Use repo-relative paths in any tracked baseline and verify it contains no absolute user paths, usernames, or hostnames.

To reproduce a reported run, use the report's command-equivalent profile or cases, `application_identity.commit`, `measurement_conditions` (including warm-up count and protocol hash), `environment` (OS, CPU, available CPUs, budget, Python, tools), and `fixture_manifests`. A run on a different OS, CPU, toolchain, Python version, or protocol is expected to be incompatible; reproduce that environment or create a new baseline for it. For an invalid sample, rerun with `--keep-failed` to inspect the retained temporary directory, then delete it manually.

## GitHub-Hosted CI vs Controlled Hardware

GitHub's official documentation describes standard GitHub-hosted runners as fresh virtual machines for each job, except for single-CPU container runners, which this project does not use. Runner images and preinstalled software are maintained by GitHub in the `actions/runner-images` repository; GitHub states that software tools in GitHub-owned images are updated weekly over several days, and that `-latest` labels point to the latest stable GitHub-provided image, which may not be the newest OS version from the vendor. The reference table accessed on 2026-12-27 lists public-repository standard runners with 4 CPU, 16 GB RAM, and 14 GB SSD for `ubuntu-latest` and `windows-latest`, and 3 CPU (M1), 7 GB RAM, and 14 GB SSD arm64 for `macos-latest`; private-repository specs for Linux and Windows are listed with 2 CPU and 8 GB RAM. GitHub also notes that macOS jobs may wait longer to start during high demand.

Those facts make hosted runners suitable for correctness checks and unsuitable for comparing wall-clock performance across runs:

- Jobs may land on different VM instances, and `-latest` images change over time.
- Hosted runners are shared infrastructure with no retained performance tuning, power plan, or quiet state controlled by this project.
- Windows, Linux, and macOS runners have different architectures, tool builds, and available metrics.

Accordingly, `.github/workflows/build.yml` runs only the fast test runner on `windows-latest`, `ubuntu-latest`, and `macos-latest`. Its `workflow_dispatch` trigger and `push` path filters are unchanged from the normal build workflow. There is no scheduled performance workflow, no hosted timing gate, and no self-hosted runner requirement. If dedicated controlled hardware is added in the future, it should be an explicitly opted-in, separate manual workflow on that hardware with an explicit runner label; it is not part of this repository today.

Official references:

- GitHub-hosted runners reference: https://docs.github.com/en/actions/reference/runners/github-hosted-runners
- GitHub-hosted runners concepts: https://docs.github.com/en/actions/concepts/runners/github-hosted-runners
- Choosing the runner for a job: https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/choose-the-runner-for-a-job
- Triggering a workflow (`workflow_dispatch`): https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow

## Common Failures

| Symptom | Cause and action |
|---|---|
| `error: output parent directory does not exist` or exit code 2 for `--output`/`--comparison-output` | Create the destination directory first; the CLI validates parent directories before fixture work. |
| `error: fixture generation failed` mentioning repository path | `--fixture-cache` resolved inside the repository. Choose a directory outside the checkout. |
| `error: invalid workload selection` | Bad profile, duplicate/unknown/empty `--cases` ID, or both `--profile` and `--cases`. |
| Exit code 1 and `samples were invalid` | Inspect `samples[].reasons` and `validation` in the written report. Use `--keep-failed` and rerun on a controlled machine if the cause is environmental. |
| `ok_with_expected_warnings` on macOS | The older Darwin `fastgmad` lacks summary v1. Expected `gma_checksum_unverified` warnings are accepted when capability probing reports no summary v1. |
| Comparison outcome `incompatible` | A hard compatibility field differs, such as OS build, CPU, Python, tool hash, protocol, workload definition, or fixture manifest. Use a matching baseline or create a new one for that environment. |
| Baseline update refused with exit code 2 | Candidate invalid, insufficient samples, different workload set, incompatible environment, or invalid existing baseline. Nothing is overwritten. |
| Missing `memory`, `cpu`, or process metrics on Linux/macOS | POSIX reporting intentionally returns `null` for unavailable metrics. Check `missing_metrics`; only required metrics cause insufficiency. |
