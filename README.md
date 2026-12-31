<div align="center">

<img src="assets/icon/WorkshopDecompressor-README.webp" alt="Workshop Decompressor icon" width="160" height="160">

# Workshop Decompressor

**A fast, cross-platform CLI tool that unpacks Garry's Mod addons and archives. No installation, no dependencies: drop it in and run it.**

<p align="center">
<a href="https://www.python.org/"><img alt="Python" src="https://img.shields.io/badge/Python-3.15%2B-3776AB?style=flat-square&logo=python&logoColor=FFD43B" /></a>
<a href="https://rich.readthedocs.io/en/latest/"><img alt="Rich" src="https://img.shields.io/badge/Rich-15.0-FA6C55?style=flat-square" /></a>
<a href="https://www.pyinstaller.org/"><img alt="PyInstaller" src="https://img.shields.io/badge/PyInstaller-6.22-F6820A?style=flat-square" /></a>
<a href="https://en.wikipedia.org/wiki/Cross-platform_software"><img alt="Cross Platform" src="https://img.shields.io/badge/Cross--Platform-00A3E0?style=flat-square&logo=windows&logoColor=white" /></a>
<a href="https://github.com/Mitra-88/WorkshopDecompressor/actions/workflows/build.yml"><img alt="Build" src="https://img.shields.io/github/actions/workflow/status/Mitra-88/WorkshopDecompressor/build.yml?branch=master&label=Build&color=10B981&style=flat-square" /></a>
<a href="https://github.com/Mitra-88/WorkshopDecompressor/releases"><img alt="Latest Release" src="https://img.shields.io/github/release/Mitra-88/WorkshopDecompressor?color=3B82F6&style=flat-square" /></a>
<a href="https://github.com/Mitra-88/WorkshopDecompressor/issues"><img alt="Open Issues" src="https://img.shields.io/github/issues/Mitra-88/WorkshopDecompressor?color=EF4444&style=flat-square" /></a>
</p>

> [!TIP]
> Enjoy the project? A star on GitHub helps others find it.

![The Workshop Decompressor console window showing the main menu](assets/preview.png)

</div>

## Overview

Workshop Decompressor is a free, open-source command-line tool for Garry's Mod players who need to unpack addon files. It handles modern `.gma` addons and legacy `.bin` addons through bundled fastgmad and 7-Zip binaries, and also works as a general archive extractor. Put it in your addon folder, pick an option, and let it do the work.

## Features

- Extracts modern `.gma` and legacy `.bin` addons from SteamCMD, websites, or offline installs.
- Extracts `.zip`, `.rar`, `.7z`, `.tar`, `.tar.gz`, `.tar.xz`, `.tar.bz2`, `.xz`, and `.bz2` archives with the bundled 7-Zip.
- Scales CPU use from the available headroom, so the PC stays responsive.
- Shows numbered steps, progress counts, per-file warnings, and a completion summary in a Rich console UI.
- Ships as one native executable per OS, with extraction tools already inside.
- Replaces GWTool for users who want a cross-platform option.

## Coming from GWTool?

Both tools extract Garry's Mod addons, but they differ in scope.

| What people care about | GWTool | Workshop Decompressor |
|---|---|---|
| Windows | Yes | Yes |
| macOS and Linux | No | Yes |
| Modern `.gma` files | Yes | Yes |
| Legacy `.bin` files | Manual steps | Drop in and run |
| ZIP, RAR, 7Z, TAR... | No | Yes |
| Still maintained | Last updated 2012 | Yes |

## System Requirements

### Operating systems

| Operating system | Supported versions | Architecture |
|---|---|---|
| Windows | 11, 10 (1809 or later) | 64-bit |
| GNU/Linux | Debian 13, Ubuntu 22.04, Fedora 44, Arch Linux, OpenSUSE | 64-bit |
| macOS | 14.4 (Sonoma) or higher | ARM64 |

macOS builds target Apple Silicon. They are not verified on real hardware, but should work.

### CPU

The bundled 7-Zip and fastgmad binaries need an x86-64-v3 CPU with AVX2: roughly Intel from 2013 or AMD from 2015 onward. A few entry-level chips from those years lack it. The macOS build is ARM64 and does not have this requirement.

You do not need to check this yourself. Before extraction, the program tests both tools and, if your CPU cannot run them, explains the problem and lets you point it at your own 7-Zip or fastgmad build.

### Resource footprint

- RAM: about 38 MB peak while extracting 800 MB of addons in one batch; about 37 MB for three files.
- Disk: about 15 MB for the program, plus space for extracted files and the `Leftover` copies.

## Good to Know

- The first launch of a newly downloaded or built version can show a blank window for several seconds, up to 15 seconds with strict antivirus. The single executable unpacks itself while the antivirus inspects it. Later starts take about a second.

- Legacy addons (`.bin`) are LZMA-compressed `.gma` files. The tool decompresses them directly, verifies that the stream ends cleanly and contains a GMA, then extracts and verifies the inner add-on. Extra bytes after the compressed payload are normal and do not produce a warning.

> [!NOTE]
> Legacy `.bin` trailing data is expected and does not affect the result.

- Results fall into three groups: success means every file came out complete and every existing checksum matched. A warning means the files came out complete, but the archive was cut off at the end or a checksum did not match. A failure means data is missing or broken: the source and its partial output move to `Failed-Extracts`, and `extraction-errors.log` records the file, reason, and time.
- Strict mode is off by default. Toggle it with `[5]` to treat every warning as a failure for that session.

> [!CAUTION]
> The folder you run it from must be writable. The tool checks this up front and tells you if it is not.

- On Linux and macOS, run `chmod +x WorkshopDecompressor` once. The bundled tools fix their own permissions.

> [!NOTE]
> Colors follow the `NO_COLOR` standard. Set it to any non-empty value to drop ANSI colors while keeping bold and underline styling.

## How to Use It

1. Download the program for your OS from the [latest release page](https://github.com/Mitra-88/WorkshopDecompressor/releases/latest).
2. Put it in the folder with your addons. For SteamCMD this is usually `steamapps/workshop/content/4000`.

<img src="assets/steamcmd-preview.png" alt="Program placed in the SteamCMD addon folder" width="900">

3. Run it and pick an option: `[1]` extracts addons, `[2]` extracts archives, `[3]` shows help, `[5]` toggles strict mode, `[6]` exits.

When it finishes, unpacked files are in `Extracted-Addons`, or in a folder next to each archive. Successful originals move to `Leftover` as a backup copy. Anything that could not be extracted, plus its partial output, moves to `Failed-Extracts` beside it. Nothing is deleted. Delete `Leftover` and `Failed-Extracts` when you are satisfied.

## Building from Source

See [docs/BUILD.md](docs/BUILD.md). Clone with `git clone --recurse-submodules https://github.com/Mitra-88/WorkshopDecompressor.git`, or run `git submodule update --init --recursive` in an existing checkout, to include `third_party/`. With [uv](https://docs.astral.sh/uv/) installed, setup is:

```sh
uv sync --frozen
```

Benchmark profiles, baselines, and regression checks are documented in [docs/BENCHMARKING.md](docs/BENCHMARKING.md).

## How to Contribute

1. Found a bug? Open an [issue](https://github.com/Mitra-88/WorkshopDecompressor/issues) with reproduction steps and the version string from the Build Info menu.
2. Have an idea? Open a [feature request](https://github.com/Mitra-88/WorkshopDecompressor/issues).
3. Want to contribute code? Fork the repo, make your changes, and submit a [pull request](https://github.com/Mitra-88/WorkshopDecompressor/pulls).

Check existing issues and PRs first to avoid duplicates.

## License

This project is licensed under the [GNU General Public License v3.0](LICENSE).

## Credits

### Tools and technologies

- [7-Zip](https://www.7-zip.org/): extracts `.bin`, `.rar`, and other archive formats (bundled, forked).
- [fastgmad](https://github.com/WilliamVenner/fastgmad): fast gmad reimplementation for `.gma` extraction (bundled, forked).
- [Rich](https://rich.readthedocs.io/en/latest/): console formatting, progress bars, and enhanced terminal output.
- [PyInstaller](https://www.pyinstaller.org/): standalone executables.
- [Ruff](https://docs.astral.sh/ruff/): Python linter and formatter.
- [uv](https://docs.astral.sh/uv/): Python project and environment management.

## Disclaimer

This project is not affiliated with or endorsed by Facepunch Studios or Valve. Garry's Mod and Steam Workshop are the property of their respective owners. The bundled 7-Zip and fastgmad binaries are distributed under their own licenses, included in `resources/bin` and in every download.

_Made with care by Mitra-88_