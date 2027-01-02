# Agent Instructions

Workshop Decompressor: Python CLI (3.15, uv-managed, Rich UI) that unpacks Garry's Mod addons (`.gma` via fastgmad, `.bin` via Python `lzma` then fastgmad) and archives (via `7zbridge` and the upstream 7-Zip shared library). Python discovers files, runs the bundled native tools under a thread pool, validates their per-entry JSON reports and independently audits extracted files, moves or quarantines outputs, and renders the UI. Shipped per OS as a PyInstaller one-file executable.

## Commands

| Task | Command |
|------|---------|
| Install | `uv python install 3.15` then `uv sync --frozen` |
| Run CLI (CWD = folder to extract, never the repo root) | `uv run python main.py` |
| Fast test subset (what CI runs) | `uv run python scripts/run_fast_tests.py` |
| Full suite (writes ~800 MiB fixtures, ~1.8 GiB peak with outputs) | `uv run python -m unittest discover -s tests -v` |
| Volume fixtures only | `uv run python -m tests.test_gma_volume --generate-only` |
| Format, then lint | `uv run ruff format .` and `uv run ruff check .` |
| Concurrency benchmark (Windows Job Object CPU/memory) | `uv run python benchmarks/bench_concurrency.py --cases volume,archive_multi_7z --repeats 5 --output results.json` |
| Build | `docs/BUILD.md`; `.github/workflows/build.yml` is the real source of truth |

Debian 13 WSL is installed as `wsl -d Debian`. Use it to test and compile Linux programs and binaries. Run `wsl --terminate Debian` when the WSL session is no longer needed.

## Layout

- `workshop_decompressor/cli.py`: entry point and menu loop. `main.py` and `workshop_decompressor/__main__.py` launch it.
- `workshop_decompressor/`: Python package containing `extract_addons.py`, `extract_archives.py`, `extraction_report.py`, `gma_index.py`, `verify_outputs.py`, `legacy_bin.py`, `utils.py`, `get_executable.py`, `ui.py`, and `update_check.py`. Modules use relative imports; tests and tools import from `workshop_decompressor`.
- `tests/`: `unittest` modules, benchmark tests, and binary fixtures in `tests/fixtures/`.
- `benchmarks/`: concurrency benchmark harness and its fixture, measurement, and regression helpers.
- `scripts/`: CI helper scripts for the fast test allowlist and build-time bundled tool version capture.
- `resources/bin/<Windows|Linux>/`: prebuilt `7zbridge`, `7z.dll`/`7z.so`, `fastgmad`, `7zz` (archive fixture creation and benchmarks), and licenses, bundled into the executable and used directly in dev runs.
- `assets/`: application icon and README images.
- `docs/`: build, benchmarking, and folder structure documentation.

## Subprojects

| Path | Role | Output |
|------|------|--------|
| `third_party/7zip` | fork of ip7z/7zip; upstream source unchanged, fork adds `.github/`, `CPP/7zip/UI/Bridge/`, README, AGENTS | `resources/bin/<OS>/7zbridge[.exe]` + `7z.dll`/`7z.so`; `7zz[.exe]` kept for benchmarks |
| `third_party/fastgmad` | Rust fork, the `.gma` extraction engine | `resources/bin/<OS>/fastgmad[.exe]` |
| `third_party/gmad` | original C++ gmad, reference only | not built or shipped |

- `third_party/7zip`, `third_party/fastgmad`, and `third_party/gmad` are Git submodules. Initialize them with `git submodule update --init --recursive`. Each submodule has its own repository and `AGENTS.md`; read it, commit and push inside that repository, then commit the updated submodule pointer in this repository.
- The root `Cargo.toml` mirrors the fastgmad workspace for editor support and root-level Cargo commands. `third_party/fastgmad/Cargo.toml` remains the source of truth for standalone builds and CI; keep the workspace profiles, `[workspace.package]` version, and both `Cargo.lock` files in sync. The root `.cargo/config.toml` includes fastgmad's target configuration.
- Binaries in `resources/bin`: `7zbridge` and `7z.dll`/`7z.so` come from the 7zip `nightly` release (`26.07`, fork build with bridge); `7zz` remains the matching upstream console binary for fixture creation; `fastgmad` comes from the fastgmad `nightly` release (`0.8.0`, report-v2 build). Replace only as whole per-OS bundles; never hand-edit.

## Behaviour that is easy to break

- 7-Zip bridge: `_run_bridge_once` runs `7zbridge extract --archive ... --out ... --report ... [--threads N]` with `stdin=DEVNULL`, requires exit 0 and a valid v1 JSON report, then audits outputs with `audit_archive_output` (paths, presence, types, sizes, CRCs, symlink targets). Verdicts come from the report (operation-result names mapped from `IArchive.h` codes, open flags, archive status) plus audit problems, never stderr text; stderr is only quoted as a failure detail when the bridge exits nonzero. An entry `data_after_end` fails for archives (open `warning_flags` `data_after_end` only warns), `unexpected_end` is a warning only after outputs validate, and extraction failure/open errors are fatal.
- Legacy `.bin`: `legacy_bin.extract_legacy_bin` decompresses `FORMAT_ALONE` LZMA with Python (requires `eof`, records trailing bytes, requires GMAD magic and, when the LZMA header declares a size, matching declared size; `0xFFFFFFFFFFFFFFFF` skips the size check). Trailing data is a clean success including in strict mode; the inner GMA is then extracted and audited through fastgmad. A failed derived GMA is attributed to its source `.bin`, so the source is quarantined rather than moved to `Leftover`.
- Archive formats: extraction supports `.zip`, `.rar`, and `.7z` only. `.zip` is judged from local headers (stored/deflated including signed stored data-descriptor entries, CRC32, declared and extracted sizes, zero-length entries, and duplicate names using the last occurrence), with Info-ZIP Unicode Path extra field `0x7075` handling and central-directory/EOCD structure validation; empty EOCD-only ZIPs are valid. Unsigned stored data descriptors fall back to the 7-Zip verdict; symlink entries are accepted when the extracted symlink size and safe target match; entries whose names 7-Zip sanitizes skip exact path checks. Complete plus a cut warning is a warning; fatal exits, entry-data cuts, malformed central stubs, and mismatched entries fail (entry-data cuts and mismatches name the entry, header/file-list damage is generic). Unknown bytes before the central directory, encrypted, ZIP64 records, unsupported methods and prefixed/SFX zips fall back to the 7-Zip verdict; a cut reported there as `unexpected_end` follows the warning path unless another fatal condition is present. Windows path keys use `os.path.normcase` (case-insensitive, separator-normalized); Linux path keys use exact POSIX names.
- Walkers prune `excluded_directories` (`Bin`, `Leftover`, `_internal`, `Extracted-Addons`, `Failed-Extracts`), hidden directories/files, symlinks to directories, and unconsumed partial roots from failed `.bin` extractions; discovery and legacy extension fixing apply the same hidden-path rule. Archive output folders go beside each archive and avoid excluded folder names, including Windows trailing-dot/space stems that the filesystem would normalize.
- Failure moves source and non-empty partial output to `Failed-Extracts` beside the source, removes empty partial output directories, and appends `extraction-errors.log` (time, file, reason; a source or partial whose name matches `extraction-errors.log` under the platform key, case-insensitive and ignoring trailing dots/spaces on Windows, is quarantined as `extraction-errors.log.files`, suffixed on collision). Cleanup errors are appended to the failure text and shown in the UI; empty-partial `rmdir` failures are recorded, and failure log text uses UTF-8 with backslash replacement for surrogate filenames. `record_failure` returns `{"quarantined", "errors"}`. Only successful sources (warnings included unless strict mode) move to `Leftover`. `unique_name` and extension fixing use `lexists` so dangling links are not reused or overwritten, and per-run reservations reset at the start of addon/archive extractions.
- fastgmad report v2: `--report <path>` on success must produce the per-entry JSON schema (v2, tool, entries, summary); `extract_gma_file` requires the report, independently parses the GMA index with `gma_index.py`, audits output sizes/CRCs with `verify_outputs.py`, fails closed on missing or invalid reports and report, manifest, size, CRC, or tree mismatches, and warns on `bad_name` entries or engine-reported CRC mismatches (strict turns warnings into failures). The stdout v1 summary line is no longer used for verdicts. `--protocol` advertises report v2 during tool startup.
- `--strict` is passed only when the binary advertises it; the capability probe uses the same 20-second startup budget and is single-flight and cached per path under the probe lock, including negative timeout/launch results. Strict mode turns extraction warnings into failures. `_fastgmad_reason` selects the last `E`-prefixed line (falling back to the first `W` line or first line) and strips its `E`/`W` prefix, so warning lines cannot override an error reason.
- The bridge command uses `stdin=DEVNULL`; `7zbridge` password callbacks return `E_ABORT` instead of prompting. Parallel output names must come from `unique_name` (locked reservation). Ctrl+C during submission or result handling cancels active children (`terminate`, short wait, then `kill`), and archive validation (including ZIP central-directory and finish loops) and the archive leftover-move path check cancellation before continuing. Both addon and archive extraction check writability up front, and the embedded fallback tool is prepared before its startup smoke test.
- Concurrency: `available_cpus(cores=None)` returns `max(1, cores)` when given, else `process_cpu_count() or 2` capped by `_windows_affinity_cpus()` when available and floored at 1; `cpu_budget(cores=None)` = `max(1, available_cpus(cores) - 2)`. Windows count uses `GetProcessGroupAffinity`: one group uses `GetProcessAffinityMask` bits when available, else `GetActiveProcessorCount(group)`; multiple groups sum `GetActiveProcessorCount(group)` (CPU Sets are soft, not used). `archive_thread_cap()` gives `.7z` no cap (budget) and everything else 1. `plan_extraction()` builds sequential waves: mixed wide waves pair two archives at `max(1, (budget - 2) // 2)` threads plus plain files; lone wide with plain uses `max(1, budget - 2)` threads plus plain; pure wide keeps even split (`3,3,2,2` at budget 10); leftover plain files use one pool of `min(MAX_WORKERS, budget, files)` workers. Waves run sequentially, so active child thread slots never exceed the budget. Fastgmad extraction calls get `-max-io-threads 1`; 7zbridge extraction calls get `--threads {slots}`.
- Tools need x86-64-v3/AVX2. `_startup_failure` is the only CPU check: `7zbridge --protocol` must print valid JSON with `v=1`, `report_v=1`, and a `library_version` string (its `7z.dll`/`7z.so` must sit beside it); `fastgmad --protocol` must print `v=1`, `report_v=2`, and a `version` string. Return codes count as CPU failures when negative or the unsigned value is >= 0xC0000000; for located tools, timeout, launch, and protocol/identity failures show the tool-startup panel. A downloaded tool that times out is kept, logged, remains missing, and falls through to the path prompt; other startup or extraction failures are removed and reported distinctly. Recovery stages extraction outside the registered bundle names and installs only after startup validation, so existing side files are preserved on failure. The smoke-test timeout is 20 seconds. `extract_archives.main()` requests only the `7z` tool (`7zbridge`); addon extraction requires only `fastgmad`; `run_addon_extraction` still accepts extra keys. Self-repair installs the `7zbridge-*` bundle (`7zbridge` plus `7z.dll`/`7z.so`) into `resources/bin/<OS>` beside the frozen exe, which wins lookup over the embedded copy; if the side copy fails its startup check, the embedded copy is tried before prompting.
- Update check runs only when stdout is a TTY and `WORKSHOP_DECOMPRESSOR_NO_UPDATE_CHECK` is not truthy (`1`/`true`/`yes`/`on`, trimmed and case-insensitive); state is cached per user as `WorkshopDecompressor/update-check.json` under `%LOCALAPPDATA%` (or `~/AppData/Local`) on Windows and `$XDG_CONFIG_HOME` (or `~/.config`) on Linux. The cache holds the last-notified tag, last validated release and ETag, `checked_at`, and `retry_at`; it is written atomically, read defensively, and never stores secrets. A fresh cache (24 h TTL) is used synchronously and skips the network/thread; stale cache revalidates with `If-None-Match` and falls back to cached release data on errors. Requests send a User-Agent, `Accept: application/vnd.github+json`, `X-GitHub-Api-Version: 2022-11-28`, no credentials, a 3 s timeout, a 256 KiB response cap, safe same-host HTTPS redirects only, and strict tag/URL validation. GitHub 403/429 rate limits honor `Retry-After` or `X-RateLimit-Reset` (15 min fallback), `X-Poll-Interval` defers the next request, and all other failures persist a 15 min `retry_at` backoff; rate limits and invalid responses log warnings, transient network/5xx errors log debug, and updates never write `last_notified` until `take_notice()` returns the notice.
- Version `3.0.0` must match in `workshop_decompressor/utils.py` `APP_VERSION`, `version.txt` (4-part) and `pyproject.toml`. Frozen builds read `build_commit.txt`, `build_tools.txt`, and `build_date.txt` from `_MEIPASS` (gitignored, CI-generated); missing or unreadable frozen metadata prints `release`, `N/A`, or `unknown`, a failed non-frozen git lookup prints `dev`, and non-frozen Build Date uses the current local date.
- PyInstaller `--add-data` separator is `:` except on Windows, where CI passes `;`; a missing source aborts the build. Each one-file executable embeds only its own OS `resources/bin` bundle (`7zbridge`, `7z.dll`/`7z.so`, `fastgmad`, and `7zz` for benchmarks).

## Gotchas & quirks

- `add_extension_to_files_without_format()` walks `start_dir` (default `.`) recursively, skipping hidden/excluded paths and names ending in `.gma`/`.bin` (or exactly `WorkshopDecompressor`), and appends `.gma` to any other regular GMAD-content file; existing targets are skipped with an error. Addon extraction runs it on the CWD with failed partial roots excluded. Never run it in the repo.
- `app_version`, `build_date` and `tool_versions` are computed at import time; patch the owning module's attribute in tests. Worker counts are planned per stage, not at import.
- Windows `os.process_cpu_count()` is an alias of `os.cpu_count()` (`Lib/os.py`), so it ignores affinity there; `utils._windows_affinity_cpus()` covers that and `_windows_affinity_cpus`/`process_cpu_count` are patched in tests. On more than 64 logical CPUs, `GetProcessAffinityMask` only covers the primary group, so multi-group processes sum `GetActiveProcessorCount` over their `GetProcessGroupAffinity` groups.
- Set `WORKSHOP_DECOMPRESSOR_DIAGNOSTICS=1` to log DEBUG capacity, budget, per-file thread allocation, stage times and throughput; off by default.
- `tests/test_gma_volume.py` writes ~800 MiB of fixtures (60 `.gma` + 15 `.bin`; ~1.8 GiB peak with extracted outputs), extracts with `resources/bin/<platform.system()>` tools, and is excluded from the fast suite. `--dist` runs extraction and leaves files in `dist/volume`; `--generate-only` clears `dist/volume`, copies the packaged app if present, writes fixtures, and skips extraction.
- Tool recovery (`get_executable.py`) takes the single asset on the `Mitra-88/7zip` or `Mitra-88/fastgmad` `nightly` release whose name contains `windows` or `linux`; for 7zip it requires the `7zbridge-` prefix so it ignores the `7zz-` asset, then extracts both `7zbridge` and `7z.dll`/`7z.so`. It verifies the GitHub `digest` and `size`, smoke-tests each tool with its protocol handshake, and removes non-transient failures (including all partial bundle files). Asset names must contain the OS keyword (and start with `7zbridge-` for 7zip), and bundle members must keep their exact filenames; other asset renames do not break lookup. `scripts/freeze_tool_versions.py` records PyInstaller, Rich, the 7-Zip library version from `7zbridge --protocol` (falling back to `7-Zip N/A`), and the Fastgmad version from `--version` (falling back to `Fastgmad N/A`), and writes `build_date.txt` (UTC) for Build Info.
- Root repo: `origin` is `Mitra-88/WorkshopDecompressor`. `master` is the release branch; `safe-extraction-testing` is a feature branch, so do not merge it into `master` unasked.
- `.gitignore` covers `build_commit.txt`, `build_tools.txt`, `build_date.txt`, `.venv`, `dist/` and `graphify-out`; `uv.lock` changes only through uv. `third_party/` is tracked as submodules.
- `.gitattributes` enforces LF and marks `7zz`, `fastgmad`, `7zbridge`, `7z.dll`/`7z.so`, PNG/ICO images, and archive fixtures as binary; WEBP images are not marked binary.

## Edit rules

- Build only what the task needs: no abstraction, options, or "for later" code.
- Names carry the meaning; rationale belongs in this file, not inline comments (only `shortcut:` markers).
- Never use em dashes in files, messages or commits.
- Keep the `except Exception  # noqa: BLE001` boundaries and the `except A, B:` form (PEP 758; ruff normalizes it, but `as` requires parentheses).
- Conventional Commits; no AI attribution byline.
- Profile with `tests/test_gma_volume.py` or `benchmarks/bench_concurrency.py` before optimizing.

## External References

| Need | File |
|------|------|
| Per-OS build steps | `docs/BUILD.md` |
| User-facing behavior | `README.md` |
| Folder structure blueprint | `docs/Project_Folders_Structure_Blueprint.md` |
| Benchmarking guide | `docs/BENCHMARKING.md` |
| CI build/test matrix | `.github/workflows/build.yml` |
| Build-time bundled tool version capture | `scripts/freeze_tool_versions.py` |
