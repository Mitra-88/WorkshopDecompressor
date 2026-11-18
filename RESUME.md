# Resume after a fresh Windows install

Repository: https://github.com/Mitra-88/WorkshopDecompressor
Branch: `safe-extraction-testing` (code head `0d76180` when this file was written)
This file is one docs commit above that head.

Do not merge until the owner reviews the user-facing messages.

## Done

- Three outcomes: success, success with warning, failure.
- Failures move the source and partial output to `Failed-Extracts`, with `extraction-errors.log`.
- Strict mode, menu `[5]`, off by default and session only.
- Tar verification, zip local-header verification, fastgmad status line.
- fastgmad 0.8.0 bundled for Windows and Linux.
- Tests green on Windows 11 and WSL Ubuntu: 31 `test_sevenzip_detection`, 26 `test_tool_recovery`, 3 `test_no_color`, 4 `test_tool_versions`, 9 `test_update_check`.
- `test_gma_volume.py` passed once on each OS.

## Fresh setup

Windows:

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
git clone https://github.com/Mitra-88/WorkshopDecompressor.git
cd WorkshopDecompressor
git switch safe-extraction-testing
uv python install 3.15
uv sync --python 3.15
```

WSL Ubuntu, for the Linux tests:

```sh
wsl --install -d Ubuntu
# inside Ubuntu:
curl -LsSf https://astral.sh/uv/install.sh | sh
mkdir -p ~/wd-test
rsync -a --exclude .venv /mnt/c/Users/NotNullBeyond/WorkshopDecompressor/ ~/wd-test/
cd ~/wd-test
chmod +x Src/Bin/Linux/7zz Src/Bin/Linux/fastgmad
uv python install 3.15
uv sync --python 3.15
```

Adjust the Windows user name in the rsync path if it changes.

## Tests

Windows:

```powershell
.venv\Scripts\python.exe -m unittest discover -s Src/Test -p "test_sevenzip_detection.py"
.venv\Scripts\python.exe -m unittest discover -s Src/Test -p "test_tool_recovery.py"
.venv\Scripts\python.exe -m unittest discover -s Src/Test -p "test_no_color.py"
.venv\Scripts\python.exe -m unittest discover -s Src/Test -p "test_tool_versions.py"
.venv\Scripts\python.exe -m unittest discover -s Src/Test -p "test_update_check.py"
```

Linux:

```sh
uv run --python 3.15 python -m unittest discover -s Src/Test -p test_sevenzip_detection.py
uv run --python 3.15 python -m unittest discover -s Src/Test -p test_tool_recovery.py
uv run --python 3.15 python -m unittest discover -s Src/Test -p test_no_color.py
uv run --python 3.15 python -m unittest discover -s Src/Test -p test_tool_versions.py
uv run --python 3.15 python -m unittest discover -s Src/Test -p test_update_check.py
```

Lint:

```sh
uv run --python 3.15 ruff check .
uv run --python 3.15 ruff format --check .
```

`test_gma_volume.py` writes 800 MiB. Run it once, then delete `/tmp/wd-gma-volume-*` or `%TEMP%\wd-gma-volume-*`.

## Pending

- macOS: `Src/Bin/Darwin/fastgmad` is still the old build. Replace it with the fastgmad 0.8.0 macOS build from https://github.com/Mitra-88/fastgmad and rerun the tests on macOS. Until then every addon shows "Checksums were not verified", and strict mode turns that warning into a failure.
- Owner review: the zip cut-at-end rule is a behaviour change. Check the messages before merge.
- `TODO.md` does not exist. It was checked on request, not created.
- Drop `640e70b chore: pre-existing working-tree changes` before merge if those changes should not ship.
- Optional later: a CLI polish pass for the terminal output.

## Bundled fastgmad hashes

```
76daa78f5270ecff2f00351f35f178c8600e1eeb02c0c5682d644177909b2072  Windows
70f4f0f82916aefb34bb21fa2a9b0c7eb2b7aa3fe72533ec4ba863efd96c607f  Linux
e16414ac43e9281b3beccddb6c6900ebc29f5634e071a9d9336bfaf5b2ca5b71  Darwin, old build, replace
```

## Notes

- Python 3.15.2, uv 0.13.9 in WSL. `rg` is not installed in WSL, use `grep`.
- The WSL copy is only for tests. GitHub is the source of truth.
- No passwords belong in this file.
