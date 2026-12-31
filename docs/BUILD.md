# Building Workshop Decompressor

## Requirements

- Python 3.15 or later
- PyInstaller 6.22.3 or later
- Rich 15.0.0 or later
- Ruff 0.17.8 or later
- uv 0.14.0 or later

> [!NOTE]
> Clone with `git clone --recurse-submodules https://github.com/Mitra-88/WorkshopDecompressor.git`, or run `git submodule update --init --recursive` in an existing checkout, to populate `third_party/`.

## Windows

In PowerShell:

```sh
cd WorkshopDecompressor
uv python install 3.15
uv sync --frozen
git rev-parse --short HEAD | Out-File -Encoding ascii build_commit.txt
uv run python scripts/freeze_tool_versions.py
```

> [!NOTE]
> The `git rev-parse` line is optional only if you also omit `--add-data "build_commit.txt..."` from the PyInstaller command; without that file the version string shows `(release)` or `(dev)` instead of the commit hash. `freeze_tool_versions.py` is likewise optional only if you omit `--add-data "build_tools.txt..."` and `--add-data "build_date.txt..."`; then Build Info shows `N/A` for package versions and `unknown` for the build date. PyInstaller fails if an `--add-data` source file does not exist.

```sh
uv run pyinstaller --noconfirm --onefile --console --icon "assets/icon/WorkshopDecompressor.ico" --name "WorkshopDecompressor" --clean --optimize 2 --version-file "version.txt" --add-data "build_commit.txt;." --add-data "build_tools.txt;." --add-data "build_date.txt;." --add-data "resources/bin/Windows;resources/bin/Windows" --paths . "main.py"
```

## Linux and macOS

In a terminal:

```sh
cd WorkshopDecompressor
uv python install 3.15
uv sync --frozen
git rev-parse --short HEAD > build_commit.txt
uv run python scripts/freeze_tool_versions.py
```

```sh
uv run pyinstaller --noconfirm --onefile --console --strip --name "WorkshopDecompressor" --clean --optimize 2 --add-data "build_commit.txt:." --add-data "build_tools.txt:." --add-data "build_date.txt:." --add-data "resources/bin/Linux:resources/bin/Linux" --paths . "main.py"
```

Replace `Linux` with `Darwin` for macOS. Linux and macOS builds need `fastgmad` and the 7-Zip bridge bundle (`7zbridge` plus `7z.so`) under `resources/bin/<OS>`; `7zz` is kept for archive fixture creation and benchmarks.

> [!NOTE]
> The Linux and macOS commands omit `--version-file` and `--icon` because those options are Windows-specific in this workflow. They also add `--strip` to reduce the executable size.

## Bundled tools

`resources/bin/<OS>` contains the prebuilt `7zz` and `fastgmad` binaries used by the executable and by local test runs. Keep each operating system's pair together and replace both files as a pair.

## Tests

Fast suite, run from the repository root:

```sh
uv run python scripts/run_fast_tests.py
```

Full suite, about 1 GB of temporary files:

```sh
uv run python -m unittest discover -s tests -v
```

Volume workload test:

```sh
uv run python -m tests.test_gma_volume --generate-only
```

`--generate-only` writes 60 `.gma` and 15 `.bin` files to `dist/volume` and skips extraction. `--dist` does the same and then runs the full extraction test. Both clear previous contents of `dist/volume` first. Use `--dist` to inspect extracted output yourself.

## Notes

- `workshop_decompressor/` is a Python package. Run the CLI with `uv run python main.py` or `uv run python -m workshop_decompressor`.
- `third_party/7zip`, `third_party/fastgmad`, and `third_party/gmad` are Git submodules. Build or edit those tools in their own repositories, then update the parent submodule pointer.
- The root `Cargo.toml` mirrors the fastgmad workspace for root-level Cargo commands and editor support. `third_party/fastgmad/Cargo.toml` remains the standalone workspace used by its CI; keep the profiles, `[workspace.package]` version, and both `Cargo.lock` files in sync.
- The version string `3.0.0` must match in `workshop_decompressor/utils.py` (`APP_VERSION`), `version.txt`, and `pyproject.toml`.
- `build_commit.txt`, `build_tools.txt`, and `build_date.txt` are generated at the repository root, ignored by Git, and bundled into the executable. `build_tools.txt` records PyInstaller, Rich, 7-Zip `name version`, and Fastgmad `--version` when the bundled binary supports it. `build_date.txt` records the UTC build timestamp from `freeze_tool_versions.py`; if it is missing, Build Info shows `unknown`.
