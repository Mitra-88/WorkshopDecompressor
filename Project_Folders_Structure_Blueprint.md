# Project Folder Structure Blueprint

Last updated: 2026-12-29

## 1. Structural Overview

Workshop Decompressor is a Python command-line application with a flat core module layout, a `unittest` and benchmark suite, and prebuilt extraction binaries per operating system. Rust, C/C++, and original reference sources live in three Git submodules under `third_party/`.

The repository is organized by role:

- `Src/Core` holds the Python application modules.
- `Src/Test` holds correctness tests, benchmark tooling, and binary fixtures.
- `Src/Bin` holds the bundled `7zz` and `fastgmad` executables and their licenses.
- `third_party` holds submodule checkouts for the source of those tools and the reference implementation.
- `.github` and `.cargo` hold automation and editor/command configuration.
- Root files hold project metadata, documentation, dependency lockfiles, and build configuration.

It is a single Python application with submodules, not a microservices monorepo or a frontend application. The root `Cargo.toml` provides a convenience workspace for the fastgmad submodule, while `third_party/fastgmad/Cargo.toml` remains the standalone workspace used by fastgmad CI.

## 2. Directory Visualization

Generated and ignored directories such as `.venv`, `.ruff_cache`, `build`, `dist`, `target`, `graphify-out`, `.memsearch`, and `__pycache__` are omitted.

```text
WorkshopDecompressor/
├── .cargo/
│   └── config.toml
├── .github/
│   ├── ISSUE_TEMPLATE/
│   │   └── bug_report.yml
│   ├── scripts/
│   │   ├── freeze_tool_versions.py
│   │   └── run_fast_tests.py
│   └── workflows/
│       └── build.yml
├── Assets/
│   ├── Icon/
│   │   ├── WorkshopDecompressor-README.webp
│   │   └── WorkshopDecompressor.ico
│   ├── preview.png
│   └── steamcmd-preview.png
├── Src/
│   ├── Bin/
│   │   ├── Darwin/
│   │   ├── Linux/
│   │   └── Windows/
│   ├── Core/
│   │   ├── cli.py
│   │   ├── extract_addons.py
│   │   ├── extract_archives.py
│   │   ├── get_executable.py
│   │   ├── ui.py
│   │   ├── update_check.py
│   │   └── utils.py
│   └── Test/
│       ├── Legacy-Addon.bin
│       ├── Modern-Addon.gma
│       ├── Sample.*
│       ├── bench_*.py
│       ├── test_bench_*.py
│       └── test_*.py
├── third_party/
│   ├── 7zip/ (submodule)
│   ├── fastgmad/ (submodule)
│   └── gmad/ (submodule)
├── .gitattributes
├── .gitignore
├── .gitmodules
├── .python-version
├── AGENTS.md
├── BENCHMARKING.md
├── BUILD.md
├── Cargo.lock
├── Cargo.toml
├── LICENSE
├── Project_Folders_Structure_Blueprint.md
├── README.md
├── pyproject.toml
├── uv.lock
└── version.txt
```

## 3. Key Directory Analysis

| Path | Purpose | Contents | Conventions |
|---|---|---|---|
| `.cargo/` | Root Cargo config | `config.toml` | Includes fastgmad's target configuration for root workspace builds |
| `.github/` | GitHub automation | `build.yml`, helper scripts, issue template | Workflow jobs use per-OS build commands; fast test allowlist lives in `run_fast_tests.py` |
| `Assets/` | Documentation and icon assets | App icon, README image, screenshots | Binary image files; referenced by README and build commands |
| `Src/Core/` | Python application logic | 7 Python modules | Flat imports, no package `__init__.py`; `cli.py` is the entry point |
| `Src/Test/` | Tests, benchmarks, and fixtures | 12 test modules, 5 benchmark modules, 9 fixture files | `test_*.py` for correctness, `bench_*.py` for workload harnesses, fixtures at directory root |
| `Src/Bin/` | Bundled native tools | `Darwin`, `Linux`, `Windows` directories | Each OS directory contains `7zz`, `fastgmad`, and their licenses |
| `third_party/` | Submodule checkouts | `7zip`, `fastgmad`, `gmad` | Each directory is a separate repository with its own `AGENTS.md` and commit history |

The core modules have distinct roles:

- `cli.py`: menu loop and entry point.
- `extract_addons.py`: `.gma` and `.bin` extraction pipeline.
- `extract_archives.py`: general archive extraction pipeline.
- `get_executable.py`: bundled tool discovery and self-repair.
- `ui.py`: Rich theme, logging, prompts, and terminal output.
- `update_check.py`: background GitHub release check.
- `utils.py`: 7-Zip runner, naming, cleanup, CPU planning, validation, and version identity.

## 4. File Placement Patterns

- Application logic goes in `Src/Core` as flat Python modules imported by module name.
- Correctness tests go in `Src/Test` with a `test_` prefix.
- Benchmark harnesses and their support modules go in `Src/Test` with a `bench_` prefix; benchmark tests use `test_bench_` prefix.
- Binary fixtures stay directly under `Src/Test` and are marked binary in `.gitattributes`.
- Prebuilt tools and licenses go under `Src/Bin/<OS>`; never hand-edit binaries.
- GitHub workflows, issue templates, and CI helper scripts go under `.github/`.
- Documentation, project configuration, lockfiles, and root build files stay at the repository root.
- Tool and reference sources go in the corresponding `third_party/<name>` submodule, not in `Src`.

## 5. Naming and Organization Conventions

- Project folders under `Src` use PascalCase: `Src/Core`, `Src/Test`, `Src/Bin`.
- Operating system directories under `Src/Bin` use Python's `platform.system()` names: `Windows`, `Linux`, `Darwin`.
- Python modules use lowercase snake_case names.
- Test modules use `test_` or `test_bench_` prefixes; benchmark support modules use `bench_` prefixes.
- Fixture names use mixed readable words and format extensions, for example `Modern-Addon.gma` and `Sample.tar.gz`.
- Submodule directories use lowercase project names: `third_party/7zip`, `third_party/fastgmad`, `third_party/gmad`.
- Root documentation and metadata use uppercase filenames such as `README.md`, `BUILD.md`, `AGENTS.md`, and `BENCHMARKING.md`, except the blueprint filename chosen by the generator skill.
- Hidden configuration files use dot prefixes: `.github`, `.cargo`, `.gitmodules`, `.gitattributes`, `.gitignore`, `.python-version`.

## 6. Navigation and Development Workflow

- Start with `README.md` for user behavior and `BUILD.md` for build steps.
- Start application changes in `Src/Core/cli.py` or the pipeline module named by the feature.
- Add or update tests in `Src/Test`; use `run_fast_tests.py` for the CI allowlist.
- Use `BENCHMARKING.md` and `Src/Test/bench_concurrency.py` for performance work.
- Use `AGENTS.md` in the root for repository rules and each submodule's `AGENTS.md` before editing that subproject.
- Initialize submodules with `git submodule update --init --recursive`.
- Run Cargo commands from the repository root or from `third_party/fastgmad`; each location selects its own workspace root and lockfile.

## 7. Build and Output Organization

- `pyproject.toml` and `uv.lock` define Python dependencies.
- `WorkshopDecompressor.spec` is a local PyInstaller spec file; build commands in `.github/workflows/build.yml` and `BUILD.md` are authoritative.
- `Src/build_commit.txt` and `Src/build_tools.txt` are generated during builds and are ignored by Git.
- CI writes built executables to `dist/`; local PyInstaller state goes in `build/` and `dist/`.
- Rust builds from the root go to `target/`; standalone fastgmad builds go to `third_party/fastgmad/target/`.
- Bundled release outputs are copied into `Src/Bin/<OS>` as a pair with licenses.
- Root and fastgmad Cargo workspaces share the same profile intentions; the lockfiles are separate files that must stay synchronized when dependencies change.

## 8. Technology-Specific Organization

### Python

- `Src/Core` is intentionally flat, not a package. Tests and scripts add `Src/Core` to `sys.path`.
- `pyproject.toml` uses `uv` with `package = false`.
- Paths to `Src/Core`, `Src/Test`, and `Src/Bin` are computed from `__file__` or explicit repository-root relative strings; update both when moving directories.

### Rust and fastgmad

- `third_party/fastgmad` is a standalone Cargo workspace with `fastgmad-lib` and `fastgmad-bin` members.
- The root `Cargo.toml` mirrors the workspace membership, profiles, and `Cargo.lock` so root Cargo commands and editor tooling can discover the crates.
- Root `.cargo/config.toml` includes `third_party/fastgmad/.cargo/config.toml` for linker and target CPU settings.
- Fastgmad `.cargo/config.toml` remains authoritative for standalone CI builds and uses platform-specific linkers and x86-64-v3 or Apple Silicon target settings.

### Other subprojects

- `third_party/7zip` contains the 7-Zip fork used to produce `7zz`.
- `third_party/gmad` is the original C++ reference implementation and is not built or shipped by the parent project.

## 9. Extension and Evolution

- Add new application behavior as a focused module in `Src/Core` and import it flat by module name.
- Add new tests beside existing tests in `Src/Test` and include them in the appropriate allowlist if they belong to CI.
- Add new benchmark scenarios to `bench_fixtures.py` and document them in `BENCHMARKING.md`.
- Add new bundled tools or platform assets under the matching `Src/Bin/<OS>` directory with their licenses.
- Update submodules by committing and pushing in the submodule repository, then committing the changed pointer in the root repository.
- Keep root and fastgmad Cargo profiles and lockfiles synchronized when changing Rust dependencies.
- Update this blueprint when adding or renaming top-level folders or changing the placement rules.

## 10. Structure Templates

### New core module template

```text
Src/Core/
└── feature_name.py
```

Place helper logic in the module, add flat imports, and wire the entry point from `cli.py` or an existing pipeline.

### New correctness test template

```text
Src/Test/
└── test_feature_name.py
```

Compute `CORE_DIR` from `__file__`, insert `Src/Core` and `Src/Test` into `sys.path` as needed, and use the existing `unittest` style.

### New benchmark test template

```text
Src/Test/
├── bench_feature.py
└── test_bench_feature.py
```

Follow the existing benchmark fixture and measurement helpers, and document the workload in `BENCHMARKING.md`.

### New subproject template

```text
third_party/
└── project-name/
    └── AGENTS.md
```

Add the repository as a Git submodule, keep its own build and CI configuration inside it, and update `AGENTS.md` and `BUILD.md` with its role and output path.

## 11. Structure Enforcement

- `git submodule update --init --recursive` is required after cloning to populate `third_party`.
- `.gitattributes` enforces LF line endings for text and marks binaries so Git does not diff or convert them.
- `.gitignore` excludes environment, build, cache, runtime state, and generated report directories.
- `Src/Test` modules resolve repository paths from `__file__`; moving `Src/Core` or `Src/Test` requires updating those constants and path references in scripts and workflows.
- CI runs the fast test allowlist from `.github/scripts/run_fast_tests.py` and builds the per-OS executables from the paths in `.github/workflows/build.yml`.
- Document structural changes in this blueprint and update the last-updated date.
