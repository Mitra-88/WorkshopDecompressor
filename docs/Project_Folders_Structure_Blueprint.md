# Project Folder Structure Blueprint

Last updated: 2026-12-29

## 1. Structural Overview

Workshop Decompressor is a Python command-line application with a conventional package layout, a separate test suite, a separate benchmark harness, prebuilt extraction tools per operating system, and three Git submodules for native tool sources.

The repository groups files by purpose:

- `workshop_decompressor/` is the Python package and only runtime application code.
- `tests/` contains `unittest` tests, benchmark tests, test helpers, and binary test fixtures.
- `benchmarks/` contains the concurrency benchmark harness and its fixture, measurement, and regression helpers.
- `resources/bin/` contains the bundled `7zz` and `fastgmad` binaries and licenses.
- `assets/` contains the application icon and README images.
- `docs/` contains build, benchmarking, and structure documentation.
- `scripts/` contains CI and maintenance scripts.
- `third_party/` contains the `7zip`, `fastgmad`, and `gmad` submodules.
- `.github/` contains issue templates and the build workflow.

The repository is a single Python application with native submodules. It has no frontend or microservices. The root `Cargo.toml` mirrors the fastgmad workspace for editor support and root-level Cargo commands, while `third_party/fastgmad/Cargo.toml` remains the standalone workspace used by fastgmad CI.

## 2. Directory Visualization

Generated and ignored directories such as `.venv`, `.ruff_cache`, `build`, `dist`, `target`, `graphify-out`, `.memsearch`, and `__pycache__` are omitted.

```text
WorkshopDecompressor/
├── .cargo/
│   └── config.toml
├── .github/
│   ├── ISSUE_TEMPLATE/
│   │   └── bug_report.yml
│   └── workflows/
│       └── build.yml
├── assets/
│   ├── icon/
│   │   ├── WorkshopDecompressor-README.webp
│   │   └── WorkshopDecompressor.ico
│   ├── preview.png
│   └── steamcmd-preview.png
├── benchmarks/
│   ├── bench_concurrency.py
│   ├── bench_fixtures.py
│   ├── bench_measurement.py
│   └── bench_regression.py
├── docs/
│   ├── BENCHMARKING.md
│   ├── BUILD.md
│   └── Project_Folders_Structure_Blueprint.md
├── resources/
│   └── bin/
│       ├── Linux/
│       └── Windows/
├── scripts/
│   ├── freeze_tool_versions.py
│   └── run_fast_tests.py
├── tests/
│   ├── fixtures/
│   │   ├── Legacy-Addon.bin
│   │   ├── Modern-Addon.gma
│   │   └── Sample.*
│   ├── bench_test_support.py
│   ├── test_bench_*.py
│   └── test_*.py
├── third_party/
│   ├── 7zip/ (submodule)
│   ├── fastgmad/ (submodule)
│   └── gmad/ (submodule)
├── workshop_decompressor/
│   ├── __init__.py
│   ├── __main__.py
│   ├── cli.py
│   ├── extract_addons.py
│   ├── extract_archives.py
│   ├── get_executable.py
│   ├── ui.py
│   ├── update_check.py
│   └── utils.py
├── .gitattributes
├── .gitignore
├── .gitmodules
├── .python-version
├── AGENTS.md
├── Cargo.lock
├── Cargo.toml
├── LICENSE
├── README.md
├── main.py
├── pyproject.toml
├── uv.lock
└── version.txt
```

## 3. Key Directory Analysis

| Path | Purpose | Contents | Conventions |
|---|---|---|---|
| `workshop_decompressor/` | Python application package | 7 modules plus package entry files | Relative imports inside the package; `cli.py` is the entry point |
| `tests/` | Correctness and benchmark tests | 13 test modules, 1 helper, 9 fixtures | `test_*.py` modules; fixtures live in `tests/fixtures/` |
| `benchmarks/` | Benchmark harness | 4 benchmark modules | Runs with or without `-m benchmarks.bench_concurrency`; imports from the package and works against a chosen core directory |
| `resources/bin/` | Bundled native tools | `Linux`, `Windows` directories | Each OS directory contains `7zz`, `7zbridge`, `7z.dll`/`7z.so`, `fastgmad`, and licenses |
| `assets/` | Documentation assets | Icon files, README images, screenshot | Binary image files; referenced by README and build commands |
| `docs/` | Project documentation | `BUILD.md`, `BENCHMARKING.md`, this blueprint | Long-form guides live here; root README and AGENTS link here |
| `scripts/` | Repository helper scripts | `run_fast_tests.py`, `freeze_tool_versions.py` | Standard-library Python scripts run from the repository root |
| `.github/` | GitHub automation | `workflows/build.yml`, issue template | Windows and Linux build jobs; checkout includes submodules recursively |
| `third_party/` | Native submodules | `7zip`, `fastgmad`, `gmad` | Each directory is a separate repository with its own `AGENTS.md` and commit history |

Application module roles:

- `cli.py`: menu loop, user choices, and entry point.
- `extract_addons.py`: `.gma` and `.bin` extraction pipeline.
- `extract_archives.py`: general archive extraction pipeline.
- `get_executable.py`: bundled tool discovery, self-repair, and startup validation.
- `ui.py`: Rich theme, logging, prompts, and terminal output.
- `update_check.py`: background GitHub release check.
- `utils.py`: 7-Zip runner, naming, cleanup, CPU planning, validation, and version identity.
- `__main__.py` and root `main.py`: launch `cli.main` for `python -m workshop_decompressor` and script execution.

## 4. File Placement Patterns

- Runtime application code goes in `workshop_decompressor/`.
- Tests go in `tests/` with a `test_` prefix.
- Benchmark harness code goes in `benchmarks/` with a `bench_` prefix.
- Benchmark tests stay in `tests/` with a `test_bench_` prefix.
- Binary fixtures stay in `tests/fixtures/` and are marked binary in `.gitattributes`.
- Prebuilt tools and licenses go under `resources/bin/<OS>`; never hand-edit binaries.
- Images and icons go under `assets/`.
- Build, benchmark, and structure documentation goes under `docs/`.
- CI helper scripts go under `scripts/`; GitHub workflow files stay under `.github/workflows/`.
- Tool and reference sources go in the corresponding `third_party/<name>` submodule.

## 5. Naming and Organization Conventions

- Python package names use lowercase snake_case: `workshop_decompressor`.
- Python modules and package files use lowercase snake_case; entry files are `__init__.py` and `__main__.py`.
- Tests use `test_*.py`; benchmark harness modules use `bench_*.py`; benchmark support in tests uses `bench_test_support.py`.
- OS directories under `resources/bin/` use Python `platform.system()` names: `Windows`, `Linux`.
- Resource, documentation, script, benchmark, test, and asset directories use lowercase plural names except `tests/` and `benchmarks/`.
- Submodule directories use lowercase project names: `third_party/7zip`, `third_party/fastgmad`, `third_party/gmad`.
- Root metadata files use standard names: `README.md`, `LICENSE`, `pyproject.toml`, `uv.lock`, `version.txt`, `Cargo.toml`, `Cargo.lock`, `AGENTS.md`, and `main.py`.
- Hidden configuration uses dot prefixes: `.github`, `.cargo`, `.gitmodules`, `.gitattributes`, `.gitignore`, `.python-version`.

## 6. Navigation and Development Workflow

- Start with `README.md` for user-facing behavior and `docs/BUILD.md` for build steps.
- Start application changes in `workshop_decompressor/cli.py` or the pipeline module named by the feature.
- Add or update tests in `tests/`; use `scripts/run_fast_tests.py` for the CI allowlist.
- Use `docs/BENCHMARKING.md` and `benchmarks/bench_concurrency.py` for performance work.
- Read the root `AGENTS.md` and the relevant submodule `AGENTS.md` before editing a submodule.
- Initialize submodules with `git submodule update --init --recursive`.
- Run Python from the repository root for dev commands so package and tests resolve without path hacks.
- Run Cargo from the repository root or from `third_party/fastgmad`; each location selects its own workspace root and lockfile.

## 7. Build and Output Organization

- `pyproject.toml` and `uv.lock` define Python dependencies.
- `main.py` is the PyInstaller entry script; `docs/BUILD.md` and `.github/workflows/build.yml` hold the current commands.
- `build_commit.txt`, `build_tools.txt`, and `build_date.txt` are generated at the repository root during builds and ignored by Git; `build_date.txt` supplies the UTC timestamp shown in Build Info.
- CI writes built executables to `dist/`; local PyInstaller state goes in `build/` and `dist/`.
- Rust builds from the root go to `target/`; standalone fastgmad builds go to `third_party/fastgmad/target/`.
- Bundled release outputs are copied into `resources/bin/<OS>` as a complete bundle with licenses and embedded at `resources/bin/<OS>` in the one-file executable.
- Root and fastgmad Cargo workspaces share profile intentions; their separate `Cargo.lock` files must stay synchronized when dependencies change.

## 8. Technology-Specific Organization

### Python

- `workshop_decompressor` is a normal package with relative imports and an `__init__.py`.
- Tests import absolute package names such as `from workshop_decompressor import utils`.
- `pyproject.toml` uses `uv` with `package = false`.
- `get_executable.py` resolves tools under repository-root `resources/bin/<OS>` in development and under `_MEIPASS/resources/bin/<OS>` when frozen.
- `utils.py` resolves the repository root from the package location when reading the development Git commit.

### Rust and fastgmad

- `third_party/fastgmad` is a standalone Cargo workspace with `fastgmad-lib` and `fastgmad-bin` members.
- The root `Cargo.toml` mirrors workspace membership, profiles, and `Cargo.lock` so root Cargo commands and editor tooling can discover the crates.
- Root `.cargo/config.toml` includes `third_party/fastgmad/.cargo/config.toml` for linker and target CPU settings.
- Fastgmad `.cargo/config.toml` remains authoritative for standalone CI builds.

### Other subprojects

- `third_party/7zip` contains the 7-Zip fork used to produce `7zz` and `7zbridge` plus `7z.dll`/`7z.so`.
- `third_party/gmad` is the original C++ reference implementation and is not built or shipped by the parent project.

## 9. Extension and Evolution

- Add new application behavior as a focused module in `workshop_decompressor` and import it relatively from package code.
- Add new tests beside existing tests in `tests/`. Put external fixture files in `tests/fixtures/`.
- Add new benchmark scenarios to `benchmarks/bench_fixtures.py` and document them in `docs/BENCHMARKING.md`.
- Add new bundled tools or platform assets under the matching `resources/bin/<OS>` directory with their licenses.
- Add documentation under `docs/` and link it from `README.md` or `AGENTS.md`.
- Update submodules by committing and pushing in the submodule repository, then committing the changed pointer in the root repository.
- Keep root and fastgmad Cargo profiles and lockfiles synchronized when changing Rust dependencies.
- Update this blueprint when adding or renaming top-level folders or changing placement rules.

## 10. Structure Templates

### New core module template

```text
workshop_decompressor/
└── feature_name.py
```

Use relative imports from sibling modules and wire the entry point from `cli.py` or an existing pipeline.

### New correctness test template

```text
tests/
└── test_feature_name.py
```

Import from `workshop_decompressor`, keep fixtures under `tests/fixtures/`, and use the existing `unittest` style.

### New benchmark test template

```text
benchmarks/
└── bench_feature.py

tests/
└── test_bench_feature.py
```

Follow the existing benchmark fixture and measurement helpers, and document the workload in `docs/BENCHMARKING.md`.

### New subproject template

```text
third_party/
└── project-name/
    └── AGENTS.md
```

Add the repository as a Git submodule, keep its build and CI configuration inside it, and update `AGENTS.md` and `docs/BUILD.md` with its role and output path.

## 11. Structure Enforcement

- `git submodule update --init --recursive` is required after cloning to populate `third_party`.
- `.gitattributes` enforces LF line endings for text and marks binaries so Git does not diff or convert them.
- `.gitignore` excludes environment, build, cache, runtime state, and generated report directories.
- Tests resolve fixture, tool, and root paths from `__file__`; moving directories requires updating those constants and references in scripts and workflows.
- CI runs the fast test allowlist from `scripts/run_fast_tests.py` and builds per-OS executables from the paths in `.github/workflows/build.yml`.
- Document structural changes in `docs/Project_Folders_Structure_Blueprint.md` and update the last-updated date.
