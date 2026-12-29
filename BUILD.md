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
git rev-parse --short HEAD | Out-File -Encoding ascii Src\build_commit.txt

> [!NOTE]
> This line is optional. Without it, the build still works and the version string shows `(release)` or `(dev)` instead of the commit hash. The same applies to `freeze_tool_versions.py`.
uv run python .github/scripts/freeze_tool_versions.py
```

```sh
uv run pyinstaller --noconfirm --onefile --console --icon "Assets/Icon/WorkshopDecompressor.ico" --name "WorkshopDecompressor" --clean --optimize 2 --version-file "version.txt" --add-data "Src\build_commit.txt;." --add-data "Src\build_tools.txt;." --add-data "Src\Bin\Windows;Bin\Windows" "Src\Core\cli.py"
```

The `git rev-parse` line is optional. Without it, the build still works and the version string shows `(release)` or `(dev)` instead of the commit hash. The same applies to `freeze_tool_versions.py`, which writes `Src/build_tools.txt`. Skip it and Build Info shows `N/A` for package versions.

## Linux and macOS

In a terminal:

```sh
cd WorkshopDecompressor
uv python install 3.15
uv sync --frozen
git rev-parse --short HEAD > Src/build_commit.txt
uv run python .github/scripts/freeze_tool_versions.py
```

```sh
uv run pyinstaller --noconfirm --onefile --console --strip --name "WorkshopDecompressor" --clean --optimize 2 --add-data "Src/build_commit.txt:." --add-data "Src/build_tools.txt:." --add-data "Src/Bin/Linux:Bin/Linux" "Src/Core/cli.py"
```

Replace `Linux` with `Darwin` for macOS. Linux and macOS builds need `7zz` and `fastgmad` under `Src/Bin/<OS>`.

> [!NOTE]
> The Linux and macOS commands omit `--version-file` and `--icon` because those options are Windows-specific in this workflow. They also add `--strip` to reduce the executable size.

## Bundled tools

`Src/Bin/<OS>` contains the prebuilt `7zz` and `fastgmad` binaries used by the executable and by local test runs. Keep each operating system's pair together and replace both files as a pair.

## Tests

Fast suite, run from the repository root:

```sh
uv run python .github/scripts/run_fast_tests.py
```

Full suite, about 1 GB of temporary files:

```sh
uv run python -m unittest discover -s Src/Test -v
```

Volume workload test:

```sh
uv run python Src/Test/test_gma_volume.py --generate-only
```

`--generate-only` writes 60 `.gma` and 15 `.bin` files to `dist/volume` and skips extraction. `--dist` does the same and then runs the full extraction test. Both clear previous contents of `dist/volume` first. Use `--dist` to inspect extracted output yourself.

## Notes

- `Src/Core` is not a Python package. Modules import each other flatly, and tests add `Src/Core` to `sys.path`.
- `third_party/7zip`, `third_party/fastgmad`, and `third_party/gmad` are Git submodules. Build or edit those tools in their own repositories, then update the parent submodule pointer.
- The root `Cargo.toml` mirrors the fastgmad workspace for root-level Cargo commands and editor support. `third_party/fastgmad/Cargo.toml` remains the standalone workspace used by its CI; keep the profiles and both `Cargo.lock` files in sync.
- The version string `2.9.0` must match in `Src/Core/utils.py` (`APP_VERSION`), `version.txt`, and `pyproject.toml`.