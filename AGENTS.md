# Workshop Decompressor

Cross-platform console tool that unpacks Garry's Mod `.gma` / `.bin` addons and common archives. Python only discovers files, runs the bundled `7zz` and `fastgmad` under a thread pool, and renders Rich UI. All extraction happens inside those binaries.

## Commands
| Task | Command |
|------|---------|
| Sync environment | `uv sync --frozen` |
| Run from source (cwd is the folder to extract into, never the repo root) | `.venv/Scripts/python.exe Src/core/cli.py` |
| Full suite, writes ~1 GB to temp | `.venv/Scripts/python.exe -m unittest discover -s Src/Test -v` |
| Fast subset, what CI runs | `.venv/Scripts/python.exe -m unittest discover -s Src/Test -p "test_sevenzip_detection.py" -v` |
| Single test | append `-k test_name` to either command |
| Format, then lint | `uv run ruff format .` and `uv run ruff check .` |
| Fake addons for manual testing (written to `dist/volume`) | `uv run python Src/Test/test_gma_volume.py --dist` |
| Build | `BUILD.md`; `.github/workflows/build.yml` is the real source of truth |

## Layout
- `Src/core/cli.py`: entrypoint, menu loop, per-choice crash guard.
- `Src/core/extract_addons.py`, `extract_archives.py`: the two pipelines (scan, pool, Leftover, summary).
- `Src/core/utils.py`: 7-Zip runner, `unique_name`, worker math, version identity.
- `Src/core/get_executable.py`: tool discovery, self-repair, CPU smoke test.
- `Src/core/ui.py`: the only module that talks to the terminal.
- `Src/core` uses flat imports (`import ui`), not a package. Do not convert it.
- Tests put `Src/core` on `sys.path` and import modules flat; fixtures are the sample archives in `Src/Test`.

## Behaviour that is easy to break
- A 7-Zip pass is only benign at exit 0, exit 1, or exit 2 whose lines all carry the legacy `.bin` substring "There are some data after the end of the payload data". Any other nonzero code, including exit 2 with empty stderr, is a failure even when partial files landed.
- Compound archives (`.tar.gz`, `.tar.xz`, `.tar.bz2`) and plain `.tar` are judged by the tar itself: `_tar_is_complete` walks the headers, requires every declared byte and checks extracted sizes. Complete plus a nonzero 7-Zip code is success with a warning (cut at the end or checksum mismatch); incomplete is failure.
- `.zip` is judged from its local headers, not the central directory: stored and deflated entries (including deflated data descriptors) must match CRC32 and size, and each output file must have its declared size. Complete plus a nonzero 7-Zip code is a warning; the first cut or CRC-mismatched entry fails the archive and is named in the reason. Encrypted, ZIP64, unsupported methods and prefixed/SFX zips are unverifiable and fall back to the 7-Zip verdict, where a cut stays a failure.
- `.tar.gz`, `.xz` and `.bz2` yield one inner `.tar`: second 7-Zip pass, then delete it only when the tar verified complete.
- Walkers prune `excluded_directories` in place (`Bin`, `Leftover`, `_internal`, `Extracted-Addons`, `Failed-Extracts`), or the tool eats its own output and retries failures forever.
- A failure moves the source and any non-empty partial output to `Failed-Extracts` beside the source and appends `extraction-errors.log` there (time, file, reason). Nothing is deleted, and `Extracted-Bin` failures land inside `Extracted-Bin/Failed-Extracts`, which the scan prunes.
- Only successful sources move to `Leftover`; warnings count as successful unless strict mode is on.
- fastgmad status line: `v` 1 and all five fields (`entries`, `bad_names`, `crc_checked`, `crc_mismatch`) required. Only `crc_mismatch` changes the outcome: 0 is success, above 0 is a warning. A missing, partial or unparsable line means an old binary: trust the exit code and warn that checksums were not verified.
- `--strict` is passed only when the binary advertises it (old binaries exit 2 on the flag). Strict mode turns every app-side warning into a failure.
- `_sevenzip_pass` passes `stdin=DEVNULL`; without it 7-Zip waits for a password on encrypted archives.
- Parallel output names must come from `unique_name`; it reserves candidates under a lock.
- Bundled tools need x86-64-v3 (AVX2). `_startup_failure` is the only CPU check: `--help` with exit 0 or any output means the tool runs, so its reason is a hint, not proof.
- Self-repair installs into `Bin/<OS>` beside the exe (`Src/Bin/<OS>` in dev), never into `_MEIPASS`; that directory wins lookup over the embedded copy.
- `APP_VERSION` in `utils.py` must match `version.txt` and the `pyproject.toml` version.
- Frozen builds read `build_commit.txt` and `build_tools.txt` from `_MEIPASS`. Both are gitignored and CI-generated, and an unknown version prints `N/A`, never a guess.

## Packaging
- `--add-data` separator is `:` except on Windows, where CI passes `;`; a missing source path aborts the build.
- Onefile per OS, each embedding only its own `Src/Bin/<OS>` pair. PyInstaller drops exec bits and macOS quarantine xattrs there, so `prepare_executables` reapplies them every launch.

## Edit rules
- Build only what the task needs: no abstraction, options, or "for later" code.
- Names carry the meaning; rationale belongs in this file, not inline comments (only `shortcut:` markers).
- No em dashes, anywhere.
- Profile with `test_gma_volume.py` before optimizing.
- Keep the `except Exception  # noqa: BLE001` boundaries and the `except A, B:` form (PEP 758, Python 3.14+ syntax that ruff normalizes).
- `uv.lock` changes only through uv; `Src/Bin/**` changes only as whole per-OS pairs.
- Conventional Commits, work on `master`, no AI attribution byline.

## References
| Need | File |
|------|------|
| Machine-wide tooling (uv, rtk, headroom, doc mirrors) | `C:\Users\NotNullBeyond\.config\opencode\AGENTS.md` |
| Build steps and per-OS PyInstaller lines | `BUILD.md` |
| Release history | `CHANGELOG.md` |
| User-facing behavior | `README.md` |
