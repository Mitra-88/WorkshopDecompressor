import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from functools import cache
from os import sep
from pathlib import Path
from shutil import move
from subprocess import run
from time import time

import ui
from get_executable import ensure_executable_paths
from utils import (
    excluded_directories,
    extraction_workers,
    format_time,
    plural,
    record_failure,
    remove_empty_directories,
    run_sevenzip_extraction,
    sevenzip_warning_text,
    strict_enabled,
    unique_name,
)

logger = logging.getLogger("workshop.addons")

MAX_WORKERS = 16
workers = extraction_workers(MAX_WORKERS)

ADDON_WARNING_LINES = (
    "Please close ALL programs using:",
    "• .gma addon files",
    "• .bin files",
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


def find_files_with_extension(extension, start_dir="."):
    files = []

    for root, dirnames, filenames in Path(start_dir).walk():
        dirnames[:] = [d for d in dirnames if d not in excluded_directories]
        files.extend(
            root / filename
            for filename in filenames
            if filename.lower().endswith(extension)
        )

    return files


def add_extension_to_files_without_format(start_dir="."):
    renamed = 0

    for root, dirnames, filenames in Path(start_dir).walk():
        dirnames[:] = [d for d in dirnames if d not in excluded_directories]

        for filename in filenames:
            if "." in filename or filename == "WorkshopDecompressor":
                continue

            src = root / filename

            try:
                src.rename(src.with_suffix(".gma"))
                renamed += 1
            except OSError as exc:
                logger.error(
                    "Could not rename %s. Check that the file is not open or locked. Reason: %s",
                    filename,
                    exc,
                )

    return renamed


_FASTMAD_SUMMARY_FIELDS = ("entries", "bad_names", "crc_checked", "crc_mismatch")


def _read_fastgmad_summary(stdout):
    try:
        summary = json.loads(stdout)
    except ValueError:
        return None

    if not isinstance(summary, dict) or summary.get("v") != 1:
        return None

    if not all(
        isinstance(summary.get(field), int) for field in _FASTMAD_SUMMARY_FIELDS
    ):
        return None

    return summary


def _summary_warning(summary):
    mismatched = summary["crc_mismatch"]

    if not mismatched:
        return None

    return (
        f"fastgmad reported: {plural(mismatched, 'file')} did not match "
        f"{'its' if mismatched == 1 else 'their'} checksum and may be damaged. "
        f"Check {'it' if mismatched == 1 else 'them'} before use."
    )


@cache
def _strict_supported(fastgmad_path):
    try:
        result = run(
            [fastgmad_path],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )
    except OSError:
        return False

    return "--strict" in result.stderr


def _fastgmad_reason(stderr, returncode):
    first = next((line.strip() for line in stderr.splitlines() if line.strip()), "")

    if not first:
        return f"it exited with code {returncode}"

    if len(first) > 1 and first[0] in ("E", "W"):
        first = first[1:]

    return first


def extract_bin_file(bin_file, seven_zip_path):
    bin_file = Path(bin_file)
    extract_dir = None

    try:
        extract_dir = unique_name(bin_file.parent / "Extracted-Bin")
        extract_dir.mkdir(parents=True, exist_ok=True)

        ok, kind, returncode, message = run_sevenzip_extraction(
            seven_zip_path, bin_file, extract_dir
        )

        if not ok:
            return _outcome(
                bin_file,
                False,
                returncode,
                message,
                partial=extract_dir,
            )

        warning = sevenzip_warning_text(kind, message)

        if warning and strict_enabled():
            return _outcome(
                bin_file,
                False,
                returncode,
                f"Strict mode turned a warning into a failure. {warning}",
                partial=extract_dir,
            )

        if warning:
            logger.warning("Extracted %s. %s", bin_file.name, warning)

        return _outcome(bin_file, True, returncode, warning=warning)

    except OSError as exc:
        return _outcome(
            bin_file,
            False,
            error=f"Could not run 7-Zip ({exc}). Check that the executable exists and is not blocked.",
            partial=extract_dir,
        )


def extract_gma_file(gma_file, fastgmad_path):
    gma_file = Path(gma_file)
    addon_dir = None

    try:
        addon_dir = unique_name(Path("Extracted-Addons") / "Addon")
        addon_dir.mkdir(parents=True, exist_ok=True)

        command = [fastgmad_path, "extract"]

        if strict_enabled() and _strict_supported(fastgmad_path):
            command.append("--strict")

        command += ["-file", str(gma_file), "-out", str(addon_dir)]

        result = run(
            command,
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

        summary = _read_fastgmad_summary(result.stdout)

        if summary is None:
            warning = (
                "Checksums were not verified because this fastgmad build "
                "does not report them."
            )
        else:
            warning = _summary_warning(summary)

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


def move_files_to_leftover(files, leftover_dir):
    leftover = Path(leftover_dir)
    leftover.mkdir(parents=True, exist_ok=True)

    moved = 0

    for file in files:
        file = Path(file)

        if not file.exists():
            continue

        dest = leftover / file.name
        dest = unique_name(dest)

        try:
            move(file, dest)
            moved += 1
        except OSError as exc:
            logger.error(
                "Could not move %s. Check that the file is not open and you have permission. Reason: %s",
                file.name,
                exc,
            )

    return moved


def _process_parallel(
    files,
    stage,
    description,
    worker,
    tool_path,
    progress_factory,
    debug_label,
):
    processed = 0
    failures = []
    warnings = []

    with (
        progress_factory(stage, description, len(files)) as advance,
        ThreadPoolExecutor(max_workers=workers) as executor,
    ):
        futures = {executor.submit(worker, file, tool_path): file for file in files}

        try:
            for future in as_completed(futures):
                source = futures[future]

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
                    failures.append(outcome)
                    _log_extraction_failure(outcome)
                    record_failure(
                        outcome["file"],
                        outcome.get("partial"),
                        outcome.get("error") or "Unknown cause.",
                    )
                elif outcome.get("warning"):
                    warnings.append(
                        {"file": Path(source), "message": outcome["warning"]}
                    )

                advance()
        except KeyboardInterrupt:
            executor.shutdown(wait=False, cancel_futures=True)
            raise

    return processed, failures, warnings


def run_addon_extraction(exec_paths, progress_factory=None):
    progress_factory = progress_factory or _null_stage

    missing_tools = [tool for tool in ("7z", "fastgmad") if tool not in exec_paths]
    if missing_tools:
        raise RuntimeError("Missing required tool paths: " + ", ".join(missing_tools))

    start_time = time()

    logger.info("[1/6] Preparing output folder...")
    try:
        Path("Extracted-Addons").mkdir(exist_ok=True)
    except OSError as exc:
        raise RuntimeError(
            f"Cannot write to the current folder ({exc}). "
            "Move this program to a folder you can write to and run it again."
        ) from exc

    logger.info("[2/6] Scanning for .bin files...")
    bin_files = find_files_with_extension(".bin")

    bin_processed = 0
    bin_failures = []
    bin_warnings = []

    if bin_files:
        logger.info("Found %s", plural(len(bin_files), ".bin file"))
        logger.info(
            "[3/6] Extracting .bin files (%s, %d workers)...",
            plural(len(bin_files), "file"),
            workers,
        )
        bin_processed, bin_failures, bin_warnings = _process_parallel(
            bin_files,
            "bin",
            "Extracting .bin files",
            extract_bin_file,
            exec_paths["7z"],
            progress_factory,
            "BIN",
        )
        logger.info(
            "Extracted %d of %s",
            bin_processed - len(bin_failures),
            plural(len(bin_files), ".bin file"),
        )
    else:
        logger.info("Found 0 .bin files, skipping extraction")

    logger.info("[4/6] Fixing missing extensions...")
    renamed_count = add_extension_to_files_without_format()

    if renamed_count:
        logger.info("Fixed %s", plural(renamed_count, "file"))

    logger.info("[5/6] Scanning and extracting .gma files...")
    gma_files = find_files_with_extension(".gma")

    gma_processed = 0
    gma_failures = []
    gma_warnings = []

    if gma_files:
        logger.info("Found %s", plural(len(gma_files), ".gma file"))
        logger.info(
            "Extracting .gma files (%s, %d workers)...",
            plural(len(gma_files), "file"),
            workers,
        )
        gma_processed, gma_failures, gma_warnings = _process_parallel(
            gma_files,
            "gma",
            "Extracting .gma files",
            extract_gma_file,
            exec_paths["fastgmad"],
            progress_factory,
            "GMA",
        )
        logger.info(
            "Extracted %d of %s",
            gma_processed - len(gma_failures),
            plural(len(gma_files), ".gma file"),
        )
    else:
        logger.info("Found 0 .gma files, skipping extraction")

    logger.info("[6/6] Moving processed files and cleaning up...")
    failures = bin_failures + gma_failures
    warnings = bin_warnings + gma_warnings
    failed_sources = {outcome["file"] for outcome in failures}
    succeeded = [file for file in bin_files + gma_files if file not in failed_sources]
    moved_count = move_files_to_leftover(succeeded, Path("Leftover"))
    cleaned_count = remove_empty_directories(".")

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
        "succeeded": bin_processed + gma_processed - len(warnings) - len(failures),
        "warned": len(warnings),
        "failed": len(failures),
        "warnings": warnings,
        "failures": failures,
    }

    logger.info("Addon extraction completed in %s", summary["elapsed"])
    return summary


def main():
    global _warning_confirmed

    if not _warning_confirmed:
        if not ui.confirm_continue("WARNING", ADDON_WARNING_LINES):
            return
        _warning_confirmed = True
    else:
        logger.info("File-in-use warning already acknowledged for this session.")

    exec_paths = ensure_executable_paths()
    summary = run_addon_extraction(exec_paths, ui.stage_progress)
    ui.render_addon_summary(summary)
