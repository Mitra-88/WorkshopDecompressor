import logging
import platform
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from pathlib import Path
from shutil import move
from time import time

from . import ui
from .get_executable import ensure_executable_paths
from .utils import (
    _check_cancelled,
    _path_key,
    archive_thread_cap,
    available_cpus,
    cancel_running_processes,
    cpu_budget,
    existing_empty_directories,
    format_time,
    is_excluded_directory,
    log_extraction_plan,
    plan_extraction,
    plural,
    prepare_writable_folder,
    record_failure,
    remove_empty_directories,
    reset_cancel,
    reset_unique_names,
    run_sevenzip_extraction,
    sevenzip_warning_text,
    strict_enabled,
    unique_name,
)

logger = logging.getLogger("workshop.archives")

MAX_WORKERS = 10

ARCHIVE_EXTENSIONS = frozenset(
    {
        ".zip",
        ".rar",
        ".7z",
        ".tar",
        ".tar.gz",
        ".tar.xz",
        ".tar.bz2",
        ".xz",
        ".bz2",
    }
)

ARCHIVE_WARNING_LINES = (
    "Archive extraction modifies files.",
    "Ensure files are not in use.",
)

_warning_confirmed = False


def _null_stage(stage, description, total):
    return nullcontext(lambda: None)


def _log_archive_failure(outcome):
    name = outcome["file"].name
    reason = outcome.get("error") or "Unknown cause."
    logger.error("Could not extract %s. %s", name, reason)


def _get_archive_extension(filename):
    path = Path(filename)
    name_lower = path.name.lower()

    for compound_ext in [".tar.gz", ".tar.xz", ".tar.bz2"]:
        if name_lower.endswith(compound_ext):
            return compound_ext

    return path.suffix.lower()


def find_archives(start_dir="."):
    archives = []

    for root, dirnames, filenames in Path(start_dir).walk():
        dirnames[:] = [
            d
            for d in dirnames
            if not d.startswith(".") and not is_excluded_directory(d)
        ]
        for filename in filenames:
            if filename.startswith("."):
                continue
            ext = _get_archive_extension(filename)
            if ext in ARCHIVE_EXTENSIONS:
                path = Path(root) / filename
                if path.is_file():
                    archives.append(path)

    return archives


def extract_archive(archive_path, leftover_dir, seven_zip_path, threads=1):
    archive_path = Path(archive_path)
    output_dir = None

    try:
        extension = _get_archive_extension(archive_path.name)
        stem = archive_path.name[: -len(extension)] or "archive"
        if platform.system() == "Windows":
            stem = stem.rstrip(". ") or "archive"
        output_dir = unique_name(archive_path.parent / stem)
        while is_excluded_directory(output_dir.name):
            output_dir = unique_name(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)

        ok, kind, _returncode, message = run_sevenzip_extraction(
            seven_zip_path, archive_path, output_dir, threads
        )
        _check_cancelled()

        if not ok:
            raise RuntimeError(message)

        warning = sevenzip_warning_text(kind, message)

        if warning and strict_enabled():
            raise RuntimeError(
                f"Strict mode turned a warning into a failure. {warning}"
            )

        if warning:
            logger.warning("Extracted %s. %s", archive_path.name, warning)

        dest = unique_name(leftover_dir / archive_path.name)
        _check_cancelled()
        move(archive_path, dest)

        return {
            "file": archive_path,
            "success": True,
            "error": None,
            "warning": warning,
            "output": output_dir,
        }

    except Exception as e:  # noqa: BLE001
        error_msg = str(e)
        if not error_msg:
            error_msg = f"{type(e).__name__}: Unknown error"

        return {
            "file": archive_path,
            "success": False,
            "error": error_msg,
            "partial": output_dir,
        }


def _process_parallel_archives(
    plan,
    stage,
    description,
    worker,
    leftover_dir,
    tool_path,
    progress_factory,
):
    processed = 0
    failures = []
    warnings = []
    outputs = []
    total = sum(len(batch) for batch in plan.batches) + len(plan.plain)
    runs = [
        (
            len(batch),
            [(file, leftover_dir, tool_path, threads) for file, threads in batch],
        )
        for batch in plan.batches
    ]
    if plan.plain:
        runs.append(
            (
                plan.workers,
                [(file, leftover_dir, tool_path, 1) for file in plan.plain],
            )
        )

    with progress_factory(stage, description, total) as advance:
        for workers_allowed, tasks in runs:
            executor = ThreadPoolExecutor(max_workers=workers_allowed)
            aborted = False
            try:
                futures = {executor.submit(worker, *args): args[0] for args in tasks}

                for future in as_completed(futures):
                    source = futures[future]

                    try:
                        outcome = future.result()
                    except Exception as exc:  # noqa: BLE001
                        outcome = {
                            "file": Path(source),
                            "success": False,
                            "error": f"Unexpected problem: {exc}",
                        }
                        logger.debug("Archive extraction exception: %s", exc)

                    processed += 1

                    if not outcome["success"]:
                        info = record_failure(
                            outcome["file"],
                            outcome.get("partial"),
                            outcome.get("error") or "Unknown cause.",
                        )
                        outcome["quarantined"] = info["quarantined"]
                        if info["errors"]:
                            outcome["error"] = (
                                f"{outcome.get('error') or 'Unknown cause.'} "
                                f"Cleanup problems: {'; '.join(info['errors'])}"
                            )
                            if outcome.get("partial"):
                                outputs.append(outcome["partial"])
                        failures.append(outcome)
                        _log_archive_failure(outcome)
                    else:
                        output = outcome.get("output")
                        if output is not None:
                            outputs.append(output)
                        if outcome.get("warning"):
                            warnings.append(
                                {
                                    "file": Path(source),
                                    "message": outcome["warning"],
                                }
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

    return processed, failures, warnings, outputs


def run_archive_extraction(progress_factory=None, seven_zip_path=None):
    progress_factory = progress_factory or _null_stage

    logger.info("[1/3] Scanning for archives...")
    reset_unique_names()
    archives = find_archives()

    if not archives:
        logger.info("Found 0 archives, nothing to do.")
        return {
            "elapsed_seconds": 0.0,
            "elapsed": format_time(0.0),
            "found": 0,
            "processed": 0,
            "directories_cleaned": 0,
            "succeeded": 0,
            "warned": 0,
            "failed": 0,
            "warnings": [],
            "failures": [],
        }

    logger.info("Found %s", plural(len(archives), "archive"))
    preserved_dirs = existing_empty_directories(".")

    prepare_writable_folder(Path("."))
    leftover_dir = Path("Leftover")
    prepare_writable_folder(leftover_dir)

    start_time = time()
    reset_cancel()
    capacity = available_cpus()
    budget = cpu_budget(capacity)
    logger.debug(
        "CPU capacity: %d logical CPUs, budget: %d thread slots", capacity, budget
    )
    plan = plan_extraction(archives, MAX_WORKERS, budget, archive_thread_cap)
    log_extraction_plan(logger, "archive stage", plan, capacity, budget)
    workers = max(
        [len(batch) for batch in plan.batches] + ([plan.workers] if plan.plain else [0])
    )

    logger.info(
        "[2/3] Extracting archives (%s, %d workers)...",
        plural(len(archives), "file"),
        workers,
    )
    processed, failures, warnings, outputs = _process_parallel_archives(
        plan,
        "archive",
        "Extracting archives",
        extract_archive,
        leftover_dir,
        seven_zip_path,
        progress_factory,
    )
    logger.info(
        "Extracted %d of %s",
        processed - len(failures),
        plural(len(archives), "archive"),
    )

    logger.info("[3/3] Cleaning up...")
    preserve = set(preserved_dirs)
    preserve.update(_path_key(output) for output in outputs)
    deleted_dirs_count = remove_empty_directories(".", preserve=preserve)

    if deleted_dirs_count:
        logger.info(
            "Removed %s",
            plural(deleted_dirs_count, "empty directory", "empty directories"),
        )

    elapsed_time = time() - start_time

    summary = {
        "elapsed_seconds": elapsed_time,
        "elapsed": format_time(elapsed_time),
        "found": len(archives),
        "processed": processed,
        "directories_cleaned": deleted_dirs_count,
        "succeeded": processed - len(warnings) - len(failures),
        "warned": len(warnings),
        "failed": len(failures),
        "warnings": warnings,
        "failures": failures,
    }

    logger.info("Archive extraction completed in %s", summary["elapsed"])
    logger.debug(
        "Archive throughput: %.1f files/s",
        processed / elapsed_time if elapsed_time else 0.0,
    )
    return summary


def main():
    global _warning_confirmed

    if not _warning_confirmed:
        confirmed = ui.confirm_continue("WARNING", ARCHIVE_WARNING_LINES)

        if not confirmed:
            return

        _warning_confirmed = True
    else:
        logger.info("File-in-use warning already acknowledged for this session.")

    exec_paths = ensure_executable_paths(names=("7z",))
    summary = run_archive_extraction(ui.stage_progress, exec_paths["7z"])

    ui.render_archive_summary(summary)
