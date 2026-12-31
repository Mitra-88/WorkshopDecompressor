"""Run the fast unittest allowlist used by CI.

Runs the selected existing correctness modules plus every test_bench_*.py
module in tests. test_gma_volume.py is intentionally excluded: it writes
about 1 GB and is a manual/full-suite test.

Run from the repository root:

    uv run --frozen python scripts/run_fast_tests.py
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEST_DIR = ROOT / "tests"
EXISTING_MODULES = (
    "test_sevenzip_detection.py",
    "test_extraction_report.py",
    "test_gma_index.py",
    "test_verify_outputs.py",
    "test_legacy_bin.py",
    "test_concurrency.py",
    "test_no_color.py",
    "test_tool_recovery.py",
    "test_tool_versions.py",
    "test_helper_scripts.py",
    "test_update_check.py",
)
BENCH_PATTERN = "test_bench_*.py"
EXCLUDED_MODULES = frozenset({"test_gma_volume.py"})


def fast_test_files():
    missing = [name for name in EXISTING_MODULES if not (TEST_DIR / name).is_file()]
    if missing:
        raise SystemExit(
            "Fast test runner: missing allowlisted module(s) in "
            f"{TEST_DIR}: {', '.join(missing)}"
        )
    bench_files = sorted(
        path.name
        for path in TEST_DIR.glob(BENCH_PATTERN)
        if path.is_file() and path.name not in EXCLUDED_MODULES
    )
    if not bench_files:
        raise SystemExit(
            f"Fast test runner: no benchmark test modules found for {BENCH_PATTERN} in {TEST_DIR}"
        )
    return [*EXISTING_MODULES, *bench_files]


def main():
    files = fast_test_files()
    for path in (ROOT, TEST_DIR):
        value = str(path)
        while value in sys.path:
            sys.path.remove(value)
        sys.path.insert(0, value)
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for filename in files:
        try:
            tests = loader.loadTestsFromName(filename[:-3])
        except Exception as exc:  # noqa: BLE001
            print(
                f"Fast test runner: could not load {filename}: {exc}",
                file=sys.stderr,
            )
            return 1
        if tests.countTestCases() == 0:
            print(
                f"Fast test runner: {filename} contains no tests",
                file=sys.stderr,
            )
            return 1
        suite.addTests(tests)
    print(f"Fast test runner: {len(files)} modules, {suite.countTestCases()} tests")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
