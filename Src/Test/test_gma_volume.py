import os
import platform
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from time import perf_counter

CORE_DIR = Path(__file__).resolve().parent.parent / "Core"
TEST_DIR = Path(__file__).resolve().parent
for path in (TEST_DIR, CORE_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import bench_fixtures
import extract_addons

SYSTEM = platform.system()
BIN_DIR = TEST_DIR.parent.parent / "Src" / "Bin" / SYSTEM
EXE_SUFFIX = ".exe" if SYSTEM == "Windows" else ""

TOTAL_GMAS = bench_fixtures.VOLUME_TOTAL_GMAS
TOTAL_BINS = bench_fixtures.VOLUME_TOTAL_BINS
MIN_SIZE = bench_fixtures.VOLUME_MIN_SIZE
MAX_SIZE = bench_fixtures.VOLUME_MAX_SIZE
SEED = bench_fixtures.VOLUME_SEED
WRITE_CHUNK = 1024 * 1024
DIST_MODE = (
    "--dist" in sys.argv or os.environ.get("WD_VOLUME_TARGET", "").lower() == "dist"
)
GENERATE_ONLY = "--generate-only" in sys.argv
REPO_ROOT = TEST_DIR.parent.parent


def build_gma(entry_name, entry_size):
    return bench_fixtures.build_legacy_gma_bytes(entry_name, entry_size)


def write_gma(path, entry_name, entry_size, rng=None):
    match = re.fullmatch(r"build/data_(\d+)\.bin", entry_name)
    if match:
        index = int(match.group(1))
        if 0 <= index < TOTAL_GMAS:
            bench_fixtures.write_volume_gma(path, index, entry_size)
            return
    seed = f"wd-volume-legacy|{entry_name}".encode()
    bench_fixtures.write_filled_gma_file(path, entry_name, entry_size, seed)


class GmaVolumeTests(unittest.TestCase):
    def test_volume_roundtrip_gmas_and_bins(self):
        if DIST_MODE or GENERATE_ONLY:
            tmp = REPO_ROOT / "dist" / "volume"
            keep = True
            if tmp.exists():
                shutil.rmtree(tmp)
        else:
            tmp = Path(tempfile.mkdtemp(prefix="wd-gma-volume-"))
            keep = False

        old_cwd = os.getcwd()

        tmp.mkdir(parents=True, exist_ok=True)
        os.chdir(tmp)
        self.addCleanup(
            lambda: None if keep else shutil.rmtree(tmp, ignore_errors=True)
        )
        self.addCleanup(os.chdir, old_cwd)

        start = perf_counter()
        generated = bench_fixtures.write_volume_fixture_files(tmp)
        total_bytes = generated["total_bytes"]
        expected_sizes = generated["expected_sizes"]

        if GENERATE_ONLY:
            copy_app_bundle(tmp)
            print(
                f"\ngenerated {TOTAL_GMAS} .gma + {TOTAL_BINS} .bin "
                f"({total_bytes / (1024 * 1024):.1f} MiB) in {tmp}"
            )
            print("copy or point the program at this folder and choose Extract Addons.")
            return

        exec_paths = {
            "7z": str(BIN_DIR / f"7zz{EXE_SUFFIX}"),
            "fastgmad": str(BIN_DIR / f"fastgmad{EXE_SUFFIX}"),
        }
        summary = extract_addons.run_addon_extraction(exec_paths)
        capabilities = bench_fixtures.collect_tool_capabilities(exec_paths)
        expected_warnings = TOTAL_BINS
        if not capabilities.get("fastgmad_summary_v1", True):
            expected_warnings += TOTAL_GMAS + TOTAL_BINS

        self.assertEqual(summary["gma_found"], TOTAL_GMAS + TOTAL_BINS)
        self.assertEqual(summary["bin_found"], TOTAL_BINS)
        self.assertEqual(summary["gma_processed"], TOTAL_GMAS + TOTAL_BINS)
        self.assertEqual(summary["bin_processed"], TOTAL_BINS)
        self.assertEqual(summary["failures"], [])
        self.assertEqual(len(summary["warnings"]), expected_warnings)
        self.assertEqual(summary["moved"], TOTAL_GMAS + TOTAL_BINS * 2)

        addon_dirs = list((tmp / "Extracted-Addons").glob("Addon*"))
        self.assertEqual(len(addon_dirs), TOTAL_GMAS + TOTAL_BINS)

        extracted_sizes = {
            p.name: p.stat().st_size
            for p in (tmp / "Extracted-Addons").glob("Addon*/build/*.bin")
        }
        self.assertEqual(extracted_sizes, expected_sizes)

        leftover_gmas = list((tmp / "Leftover").glob("*.gma"))
        self.assertEqual(len(leftover_gmas), TOTAL_GMAS + TOTAL_BINS)
        leftover_bins = list((tmp / "Leftover").glob("*.bin"))
        self.assertEqual(len(leftover_bins), TOTAL_BINS)

        elapsed = perf_counter() - start
        print(
            f"\nvolume roundtrip: {TOTAL_GMAS} .gma + {TOTAL_BINS} .bin, "
            f"{total_bytes / (1024 * 1024):.1f} MiB of generated files in {elapsed:.1f}s"
        )
        if keep:
            print(f"files left in place for inspection: {tmp}")


def copy_app_bundle(target):
    exe = next(REPO_ROOT.glob("dist/WorkshopDecompressor*"), None)
    if exe is None:
        print("packaged program not found in dist, copy it there manually to test.")
        return
    shutil.copy2(exe, target / exe.name)
    bin_src = REPO_ROOT / "dist" / "Bin"
    if bin_src.is_dir():
        shutil.copytree(bin_src, target / "Bin", dirs_exist_ok=True)
    print("copied the packaged program and Bin folder next to the generated files.")


if __name__ == "__main__":
    unittest.main(
        argv=[sys.argv[0]]
        + [a for a in sys.argv[1:] if a not in ("--dist", "--generate-only")]
    )
