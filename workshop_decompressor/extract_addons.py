import logging
import os
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from os import sep
from pathlib import Path
from shutil import move
from subprocess import DEVNULL, TimeoutExpired
from time import time

from . import ui
from .extraction_report import ReportError, load_fastgmad_report
from .get_executable import _SMOKE_TEST_TIMEOUT, ensure_executable_paths
from .gma_index import GmaIndexError, read_gma_manifest
from .legacy_bin import LegacyBinError, extract_legacy_bin
from .utils import (
    _path_is_within,
    _path_key,
    available_cpus,
    cancel_running_processes,
    cpu_budget,
    existing_empty_directories,
    format_time,
    is_excluded_directory,
    log_extraction_plan,
    plan_extraction,
    plural,
    record_failure,
    remove_empty_directories,
    reset_cancel,
    reset_unique_names,
    strict_enabled,
    unique_name,
)
from .utils import prepare_writable_folder as _prepare_writable_folder
from .utils import run_tracked as run
from .verify_outputs import audit_gma_output

logger = logging.getLogger("workshop.addons")

MAX_WORKERS = 16

ADDON_WARNING_LINES = (
    "Please close ALL programs using:",
    "- .gma addon files",
    "- .bin files",
    "If these files are in use, errors may occur.",
    "These errors are NOT handled by this program.",
)

_warning_confirmed = False


def _null_stage(stage, description, total):
    return nullcontext(lambda: None)


def _outcome(file, success, returncode=None, error=None, warning=None, partial=None):
    return {
        "file": file,
        "success": success,
        "returncode": returncode,
        "error": error,
        "warning": warning,
        "partial": partial,
    }


def _log_extraction_failure(outcome):
    name = outcome["file"].name
    reason = outcome.get("error") or "Unknown cause."
    code = outcome.get("returncode")

    if code is None:
        logger.error("Could not extract %s. %s", name, reason)
    else:
        logger.error("Could not extract %s (code %s). %s", name, code, reason)


def find_files_with_extension(extension, start_dir=".", skip_paths=()):
    files = []
    skip_keys = {_path_key(path) for path in skip_paths}

    for root, dirnames, filenames in Path(start_dir).walk():
        dirnames[:] = [
            d
            for d in dirnames
            if not d.startswith(".")
            and not is_excluded_directory(d)
            and not _path_is_within(root / d, skip_keys)
        ]
        for filename in filenames:
            if filename.startswith(".") or not filename.lower().endswith(extension):
                continue
            path = root / filename
            if path.is_file() and not _path_is_within(path, skip_keys):
                files.append(path)

    return files


def _is_gma_file(path):
    try:
        with open(path, "rb") as file:
            return file.read(4) == b"GMAD"
    except OSError:
        return False


def add_extension_to_files_without_format(start_dir=".", failures=None, skip_paths=()):
    renamed = 0
    skip_keys = {_path_key(path) for path in skip_paths}

    for root, dirnames, filenames in Path(start_dir).walk():
        dirnames[:] = [
            d
            for d in dirnames
            if not d.startswith(".")
            and not is_excluded_directory(d)
            and not _path_is_within(root / d, skip_keys)
        ]

        for filename in filenames:
            lowered = filename.lower()
            if (
                filename.startswith(".")
                or lowered.endswith((".gma", ".bin"))
                or filename == "WorkshopDecompressor"
            ):
                continue

            src = root / filename
            if _path_is_within(src, skip_keys):
                continue
            if not src.is_file() or not _is_gma_file(src):
                continue

            target = src.with_name(src.name + ".gma")
            if os.path.lexists(target):
                error = f"Could not rename {filename}: {target.name} already exists."
                logger.error(error)
                if failures is not None:
                    failures.append({"file": src, "success": False, "error": error})
                continue

            try:
                src.rename(target)
                renamed += 1
            except OSError as exc:
                error = (
                    f"Could not rename {filename}. Check that the file is not "
                    f"open or locked. Reason: {exc}"
                )
                logger.error(error)
                if failures is not None:
                    failures.append({"file": src, "success": False, "error": error})

    return renamed


def _gma_warning_text(verification):
    parts = []
    bad_names = sum(
        1 for problem in verification.warnings if problem.code == "bad_name"
    )
    if bad_names:
        parts.append(
            f"fastgmad redirected {plural(bad_names, 'entry', 'entries')} "
            "with unsafe names to badnames/."
        )
    mismatched = sum(
        1 for problem in verification.warnings if problem.code == "crc_mismatch"
    )
    if mismatched:
        parts.append(
            f"fastgmad reported: {plural(mismatched, 'file')} did not match "
            f"{'its' if mismatched == 1 else 'their'} checksum and may be damaged. "
            f"Check {'it' if mismatched == 1 else 'them'} before use."
        )
    for problem in verification.warnings:
        if problem.code not in ("bad_name", "crc_mismatch"):
            parts.append(problem.message)
    return " ".join(parts) or None


def _gma_failure_text(verification):
    first = verification.failures[0]
    extra = len(verification.failures) - 1
    message = (
        f"fastgmad extraction could not be verified. {first.message} [{first.code}]"
    )
    if extra:
        message += f" (and {plural(extra, 'more problem')})"
    return message


_STRICT_PROBE_TIMEOUT = _SMOKE_TEST_TIMEOUT
_strict_probe_cache = {}
_strict_probe_lock = threading.Lock()


def _strict_supported(fastgmad_path):
    with _strict_probe_lock:
        if fastgmad_path in _strict_probe_cache:
            return _strict_probe_cache[fastgmad_path]

        try:
            result = run(
                [fastgmad_path],
                capture_output=True,
                text=True,
                errors="replace",
                check=False,
                stdin=DEVNULL,
                timeout=_STRICT_PROBE_TIMEOUT,
            )
        except TimeoutExpired, OSError:
            _strict_probe_cache[fastgmad_path] = False
            return False

        supported = "--strict" in result.stderr
        _strict_probe_cache[fastgmad_path] = supported
        return supported


def _fastgmad_reason(stderr, returncode):
    lines = [line for line in stderr.splitlines() if line.strip()]
    if not lines:
        return f"it exited with code {returncode}"

    errors = [line for line in lines if line.startswith("E")]
    first = (
        errors[-1]
        if errors
        else next((line for line in lines if line.startswith("W")), lines[0].strip())
    )

    if len(first) > 1 and first[0] in ("E", "W"):
        first = first[1:]

    return first.strip()


def _bin_destination_name(bin_file):
    stem = Path(bin_file).stem
    if stem.lower().endswith(".bin") or stem == "WorkshopDecompressor":
        return f"{stem}.gma"
    return stem


def _bin_gma_name(bin_file):
    stem = Path(bin_file).stem
    if stem.lower().endswith(".gma"):
        return stem
    return f"{stem}.gma"


def _unlink_quiet(path):
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


def extract_bin_file(bin_file, _fastgmad_path=None):
    bin_file = Path(bin_file)
    extract_dir = None
    destination = None

    try:
        extract_dir = unique_name(bin_file.parent / "Extracted-Bin")
        try:
            extract_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return _outcome(
                bin_file,
                False,
                error=f"Could not create output folder ({exc}). Check that the folder is writable.",
                partial=extract_dir,
            )

        destination = extract_dir / _bin_destination_name(bin_file)
        result = extract_legacy_bin(bin_file, destination)
        logger.debug(
            "Extracted %s (%d bytes, %d trailing bytes)%s.",
            bin_file.name,
            result.written_size,
            result.trailing_bytes,
            (
                f", declared {result.declared_size} bytes"
                if result.declared_size is not None
                else ""
            ),
        )
        return _outcome(bin_file, True, warning=None)

    except LegacyBinError as exc:
        if destination is not None:
            _unlink_quiet(destination)
        return _outcome(
            bin_file,
            False,
            error=str(exc),
            partial=extract_dir,
        )
    except OSError as exc:
        if destination is not None:
            _unlink_quiet(destination)
        return _outcome(
            bin_file,
            False,
            error=f"Could not extract {bin_file.name} ({exc}).",
            partial=extract_dir,
        )
    except Exception as exc:  # noqa: BLE001
        return _outcome(
            bin_file,
            False,
            error=f"Unexpected problem extracting this file: {exc}",
            partial=extract_dir,
        )


def extract_gma_file(gma_file, fastgmad_path):
    gma_file = Path(gma_file)
    addon_dir = None

    try:
        addon_dir = unique_name(Path("Extracted-Addons") / "Addon")
        try:
            addon_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return _outcome(
                gma_file,
                False,
                error=f"Could not create output folder ({exc}). Check that the folder is writable.",
                partial=addon_dir,
            )

        with tempfile.TemporaryDirectory(prefix="wd-fastgmad-report-") as report_dir:
            report_path = Path(report_dir) / "report.json"
            command = [fastgmad_path, "extract"]

            if strict_enabled() and _strict_supported(fastgmad_path):
                command.append("--strict")

            command += [
                "--report",
                str(report_path),
                "-max-io-threads",
                "1",
                "-file",
                str(gma_file),
                "-out",
                str(addon_dir),
            ]

            result = run(
                command,
                stdin=DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                check=False,
            )

            if result.returncode != 0:
                reason = _fastgmad_reason(result.stderr, result.returncode)
                reason = reason.replace(f"{addon_dir}{sep}", "")
                return _outcome(
                    gma_file,
                    False,
                    result.returncode,
                    f"fastgmad could not extract this file. {reason}",
                    partial=addon_dir,
                )

            try:
                report = load_fastgmad_report(report_path)
            except ReportError as exc:
                return _outcome(
                    gma_file,
                    False,
                    result.returncode,
                    f"fastgmad did not write a valid extraction report. {exc}",
                    partial=addon_dir,
                )

        try:
            manifest = read_gma_manifest(gma_file)
        except GmaIndexError as exc:
            return _outcome(
                gma_file,
                False,
                result.returncode,
                f"fastgmad extraction could not be verified. {exc}",
                partial=addon_dir,
            )

        verification = audit_gma_output(report, manifest, addon_dir)
        if verification.failures:
            return _outcome(
                gma_file,
                False,
                result.returncode,
                _gma_failure_text(verification),
                partial=addon_dir,
            )

        warning = _gma_warning_text(verification)

        if warning and strict_enabled():
            return _outcome(
                gma_file,
                False,
                result.returncode,
                f"Strict mode turned a warning into a failure. {warning}",
                partial=addon_dir,
            )

        if warning:
            logger.warning("Extracted %s. %s", gma_file.name, warning)

        return _outcome(gma_file, True, result.returncode, warning=warning)

    except OSError as exc:
        return _outcome(
            gma_file,
            False,
            error=f"Could not run fastgmad ({exc}). Check that the executable exists and is not blocked.",
            partial=addon_dir,
        )
    except Exception as exc:  # noqa: BLE001
        return _outcome(
            gma_file,
            False,
            error=f"Unexpected problem extracting this file: {exc}",
            partial=addon_dir,
        )


def move_files_to_leftover(files, leftover_dir, failures=None):
    leftover = Path(leftover_dir)
    leftover.mkdir(parents=True, exist_ok=True)

    moved = 0

    for file in files:
        file = Path(file)

        if not os.path.lexists(file):
            continue

        dest = leftover / file.name
        dest = unique_name(dest)

        try:
            move(file, dest)
            moved += 1
        except OSError as exc:
            error = (
                f"Could not move {file.name}. Check that the file is not open "
                f"and you have permission. Reason: {exc}"
            )
            logger.error(error)
            if failures is not None:
                failures.append({"file": file, "success": False, "error": error})

    return moved


def _process_parallel(
    plan,
    stage,
    description,
    worker,
    tool_path,
    progress_factory,
    debug_label,
    source_map=None,
):
    processed = 0
    failures = []
    warnings = []
    total = sum(len(batch) for batch in plan.batches) + len(plan.plain)
    runs = [
        (len(batch), [(file, tool_path) for file, _threads in batch])
        for batch in plan.batches
    ]
    if plan.plain:
        runs.append((plan.workers, [(file, tool_path) for file in plan.plain]))

    with progress_factory(stage, description, total) as advance:
        for workers_allowed, tasks in runs:
            executor = ThreadPoolExecutor(max_workers=workers_allowed)
            aborted = False
            try:
                futures = {executor.submit(worker, *args): args[0] for args in tasks}

                for future in as_completed(futures):
                    source = futures[future]
                    report_source = Path(source)
                    extra_partials = ()
                    if source_map is not None:
                        mapped = source_map.get(_path_key(source))
                        if mapped is not None:
                            report_source, extra_partials = mapped

                    try:
                        outcome = future.result()
                    except Exception as exc:  # noqa: BLE001
                        outcome = _outcome(
                            Path(source),
                            False,
                            error=f"Unexpected problem while extracting: {exc}",
                        )
                        logger.debug("%s extraction exception: %s", debug_label, exc)

                    processed += 1

                    if not outcome["success"]:
                        partial = outcome.get("partial")
                        partials = []
                        if partial:
                            if isinstance(partial, (list, tuple)):
                                partials.extend(partial)
                            else:
                                partials.append(partial)
                        partials.extend(extra_partials)
                        info = record_failure(
                            report_source,
                            partials or None,
                            outcome.get("error") or "Unknown cause.",
                        )
                        outcome["file"] = report_source
                        outcome["input_file"] = Path(source)
                        outcome["quarantined"] = info["quarantined"]
                        if info["errors"]:
                            outcome["error"] = (
                                f"{outcome.get('error') or 'Unknown cause.'} "
                                f"Cleanup problems: {'; '.join(info['errors'])}"
                            )
                        failures.append(outcome)
                        _log_extraction_failure(outcome)
                    elif outcome.get("warning"):
                        warnings.append(
                            {"file": Path(source), "message": outcome["warning"]}
                        )

                    advance()
            except KeyboardInterrupt:
                aborted = True
                cancel_running_processes()
                executor.shutdown(wait=False, cancel_futures=True)
                raise
            finally:
                if not aborted:
                    executor.shutdown(wait=True)

    return processed, failures, warnings


def _derived_gma_sources(bin_files, gma_files):
    candidates_by_parent = {}
    for gma_file in gma_files:
        gma_path = Path(gma_file)
        parent = gma_path.parent
        if not parent.name.startswith("Extracted-Bin"):
            continue
        candidates_by_parent.setdefault(_path_key(parent.parent), []).append(gma_path)
    mapping = {}
    for bin_file in bin_files:
        bin_path = Path(bin_file)
        expected_name = _bin_gma_name(bin_path)
        for gma_path in candidates_by_parent.get(_path_key(bin_path.parent), ()):
            if gma_path.name == expected_name:
                mapping[_path_key(gma_path)] = (bin_path, (gma_path,))
                break
    return mapping


def run_addon_extraction(exec_paths, progress_factory=None):
    progress_factory = progress_factory or _null_stage

    missing_tools = [tool for tool in ("fastgmad",) if tool not in exec_paths]
    if missing_tools:
        raise RuntimeError("Missing required tool paths: " + ", ".join(missing_tools))

    start_time = time()
    reset_cancel()
    reset_unique_names()
    capacity = available_cpus()
    budget = cpu_budget(capacity)
    logger.debug(
        "CPU capacity: %d logical CPUs, budget: %d thread slots", capacity, budget
    )
    preserved_dirs = existing_empty_directories(".")

    logger.info("[1/6] Preparing output folder...")
    _prepare_writable_folder(Path("Leftover"))
    _prepare_writable_folder(Path("Extracted-Addons"))

    logger.info("[2/6] Scanning for .bin files...")
    bin_files = find_files_with_extension(".bin")

    bin_processed = 0
    bin_failures = []
    bin_warnings = []

    if bin_files:
        bin_plan = plan_extraction(bin_files, MAX_WORKERS, budget)
        log_extraction_plan(logger, ".bin stage", bin_plan, capacity, budget)
        bin_workers = bin_plan.workers
        logger.info("Found %s", plural(len(bin_files), ".bin file"))
        logger.info(
            "[3/6] Extracting .bin files (%s, %d workers)...",
            plural(len(bin_files), "file"),
            bin_workers,
        )
        bin_started = time()
        bin_processed, bin_failures, bin_warnings = _process_parallel(
            bin_plan,
            "bin",
            "Extracting .bin files",
            extract_bin_file,
            exec_paths["fastgmad"],
            progress_factory,
            "BIN",
        )
        bin_elapsed = time() - bin_started
        logger.info(
            "Extracted %d of %s",
            bin_processed - len(bin_failures),
            plural(len(bin_files), ".bin file"),
        )
        logger.debug(
            ".bin stage finished in %.3fs (%.1f files/s)",
            bin_elapsed,
            bin_processed / bin_elapsed if bin_elapsed else 0.0,
        )
    else:
        logger.info("Found 0 .bin files, skipping extraction")

    failed_partials = [
        Path(outcome["partial"])
        for outcome in bin_failures
        if outcome.get("partial") and os.path.lexists(outcome["partial"])
    ]

    logger.info("[4/6] Fixing missing extensions...")
    rename_failures = []
    renamed_count = add_extension_to_files_without_format(
        failures=rename_failures, skip_paths=failed_partials
    )

    if renamed_count:
        logger.info("Fixed %s", plural(renamed_count, "file"))

    logger.info("[5/6] Scanning and extracting .gma files...")
    gma_files = find_files_with_extension(".gma", skip_paths=failed_partials)
    derived_gma_sources = _derived_gma_sources(bin_files, gma_files)

    gma_processed = 0
    gma_failures = []
    gma_warnings = []

    if gma_files:
        gma_plan = plan_extraction(gma_files, MAX_WORKERS, budget)
        log_extraction_plan(logger, ".gma stage", gma_plan, capacity, budget)
        gma_workers = gma_plan.workers
        logger.info("Found %s", plural(len(gma_files), ".gma file"))
        logger.info(
            "Extracting .gma files (%s, %d workers)...",
            plural(len(gma_files), "file"),
            gma_workers,
        )
        gma_started = time()
        gma_processed, gma_failures, gma_warnings = _process_parallel(
            gma_plan,
            "gma",
            "Extracting .gma files",
            extract_gma_file,
            exec_paths["fastgmad"],
            progress_factory,
            "GMA",
            source_map=derived_gma_sources,
        )
        gma_elapsed = time() - gma_started
        logger.info(
            "Extracted %d of %s",
            gma_processed - len(gma_failures),
            plural(len(gma_files), ".gma file"),
        )
        logger.debug(
            ".gma stage finished in %.3fs (%.1f files/s)",
            gma_elapsed,
            gma_processed / gma_elapsed if gma_elapsed else 0.0,
        )
    else:
        logger.info("Found 0 .gma files, skipping extraction")

    logger.info("[6/6] Moving processed files and cleaning up...")
    extraction_failures = bin_failures + gma_failures
    warnings = bin_warnings + gma_warnings
    failed_sources = {outcome["file"] for outcome in extraction_failures}
    failed_sources.update(
        outcome["input_file"]
        for outcome in extraction_failures
        if outcome.get("input_file") is not None
    )
    succeeded = [file for file in bin_files + gma_files if file not in failed_sources]
    move_failures = []
    moved_count = move_files_to_leftover(
        succeeded, Path("Leftover"), failures=move_failures
    )
    move_failed_files = {outcome["file"] for outcome in move_failures}
    warnings = [entry for entry in warnings if entry["file"] not in move_failed_files]
    warned_files = {entry["file"] for entry in warnings}
    clean_succeeded = [
        file
        for file in succeeded
        if file not in move_failed_files and file not in warned_files
    ]
    failures = extraction_failures + rename_failures + move_failures
    cleaned_count = remove_empty_directories(".", preserve=preserved_dirs)

    if cleaned_count:
        logger.info(
            "Removed %s", plural(cleaned_count, "empty directory", "empty directories")
        )

    elapsed_time = time() - start_time

    summary = {
        "elapsed_seconds": elapsed_time,
        "elapsed": format_time(elapsed_time),
        "bin_found": len(bin_files),
        "gma_found": len(gma_files),
        "bin_processed": bin_processed,
        "gma_processed": gma_processed,
        "renamed": renamed_count,
        "moved": moved_count,
        "directories_cleaned": cleaned_count,
        "succeeded": len(clean_succeeded),
        "warned": len(warnings),
        "failed": len(failures),
        "warnings": warnings,
        "failures": failures,
    }

    logger.info("Addon extraction completed in %s", summary["elapsed"])
    logger.debug(
        "Addon throughput: %.1f files/s",
        (bin_processed + gma_processed) / elapsed_time if elapsed_time else 0.0,
    )
    return summary


def main():
    global _warning_confirmed

    if not _warning_confirmed:
        if not ui.confirm_continue("WARNING", ADDON_WARNING_LINES):
            return
        _warning_confirmed = True
    else:
        logger.info("File-in-use warning already acknowledged for this session.")

    exec_paths = ensure_executable_paths(names=("fastgmad",))
    summary = run_addon_extraction(exec_paths, ui.stage_progress)
    ui.render_addon_summary(summary)
