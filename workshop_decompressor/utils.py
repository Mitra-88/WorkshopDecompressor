import logging
import os
import platform
import stat
import struct
import sys
import tarfile
import tempfile
import threading
import unicodedata
import zlib
from collections import deque
from datetime import datetime
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from os import process_cpu_count, rmdir, scandir
from pathlib import Path
from shutil import move
from subprocess import (
    DEVNULL,
    PIPE,
    CompletedProcess,
    Popen,
    SubprocessError,
    TimeoutExpired,
)
from time import sleep
from typing import NamedTuple

logger = logging.getLogger("workshop.utils")


class OperationCancelled(RuntimeError):
    pass


def _check_cancelled():
    if _cancel_event.is_set():
        raise OperationCancelled("Operation cancelled")


excluded_directories = frozenset(
    {"Bin", "Leftover", "_internal", "Extracted-Addons", "Failed-Extracts"}
)

strict_mode = False

_unique_name_lock = threading.Lock()
_reserved_paths = set()
_active_processes = set()
_active_processes_lock = threading.Lock()
_cancel_event = threading.Event()


def strict_enabled():
    return strict_mode


def env_flag(name):
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _path_key(path):
    key = os.path.normcase(os.path.abspath(path))
    if platform.system() == "Darwin":
        key = unicodedata.normalize("NFD", key).casefold()
    return key


def _path_is_within(path, root_keys):
    key = _path_key(path)
    return any(
        key == root or key.startswith(root.rstrip(os.sep) + os.sep)
        for root in root_keys
    )


def _directory_name_key(name):
    if platform.system() == "Windows":
        return name.rstrip(". ").casefold()
    if platform.system() == "Darwin":
        return name.casefold()
    return name


def is_excluded_directory(name, excluded=excluded_directories):
    return _directory_name_key(name) in {_directory_name_key(item) for item in excluded}


def run_tracked(
    command,
    *,
    stdin=None,
    stdout=None,
    stderr=None,
    text=False,
    errors=None,
    check=False,
    timeout=None,
    capture_output=False,
    **kwargs,
):
    if capture_output:
        if stdout is not None or stderr is not None:
            raise ValueError(
                "stdout and stderr arguments may not be used with capture_output."
            )
        stdout = PIPE
        stderr = PIPE

    if _cancel_event.is_set():
        raise OSError("Operation cancelled")
    process = Popen(
        command,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        text=text,
        errors=errors,
        **kwargs,
    )
    with _active_processes_lock:
        _active_processes.add(process)
        cancelled = _cancel_event.is_set()

    try:
        try:
            if cancelled:
                raise OSError("Operation cancelled")
            out, err = process.communicate(timeout=timeout)
        except TimeoutExpired:
            process.kill()
            out, err = process.communicate()
            raise
        except BaseException:
            if process.poll() is None:
                try:
                    process.terminate()
                except OSError:
                    pass
                try:
                    process.communicate(timeout=1)
                except OSError, TimeoutExpired:
                    process.kill()
            raise
    finally:
        with _active_processes_lock:
            _active_processes.discard(process)

    completed = CompletedProcess(process.args, process.returncode, out, err)
    if check:
        completed.check_returncode()
    return completed


def reset_cancel():
    _cancel_event.clear()


def reset_unique_names():
    with _unique_name_lock:
        _reserved_paths.clear()


def cancel_running_processes():
    with _active_processes_lock:
        _cancel_event.set()
        processes = list(_active_processes)
    for process in processes:
        if process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
    for process in processes:
        if process.poll() is not None:
            continue
        try:
            process.wait(timeout=1)
        except TimeoutExpired:
            try:
                process.kill()
            except OSError:
                pass
        except OSError:
            try:
                process.kill()
            except OSError:
                pass


def _git_commit():
    if getattr(sys, "frozen", False):
        try:
            commit_file = Path(getattr(sys, "_MEIPASS", ".")) / "build_commit.txt"
            return commit_file.read_text(encoding="utf-8").strip() or "release"
        except OSError, ValueError:
            return "release"
    try:
        result = run_tracked(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
            cwd=Path(__file__).resolve().parents[1],
        )
        return result.stdout.strip() or "dev"
    except OSError, SubprocessError:
        return "dev"


def _build_date():
    if getattr(sys, "frozen", False):
        try:
            value = (Path(getattr(sys, "_MEIPASS", ".")) / "build_date.txt").read_text(
                encoding="utf-8"
            )
            return value.strip() or "unknown"
        except OSError, ValueError:
            return "unknown"
    return datetime.now().strftime("%Y-%m-%d (%A, %B %d)")


def _package_version(name):
    try:
        return package_version(name)
    except PackageNotFoundError:
        return "N/A"


def _tool_versions():
    if getattr(sys, "frozen", False):
        try:
            bundled_file = Path(getattr(sys, "_MEIPASS", ".")) / "build_tools.txt"
            bundled = bundled_file.read_text(encoding="utf-8").strip()
        except OSError, ValueError:
            bundled = ""
        if bundled:
            return ", ".join(bundled.splitlines())
    return (
        f"PyInstaller {_package_version('pyinstaller')}, "
        f"Rich {_package_version('rich')}, "
        "7-Zip N/A, Fastgmad N/A"
    )


APP_VERSION = "3.0.0"
app_version = f"v{APP_VERSION} ({_git_commit()})"
build_date = _build_date()
python_version = platform.python_version()
tool_versions = _tool_versions()


MULTITHREADED_ARCHIVE_SUFFIXES = (".7z", ".xz", ".tar.xz")
LIMITED_ARCHIVE_SUFFIXES = (".bz2", ".tar.bz2")
LIMITED_ARCHIVE_THREADS = 2
ERROR_INSUFFICIENT_BUFFER = 122


def _windows_affinity_cpus():
    if platform.system() != "Windows":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.GetProcessGroupAffinity.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.USHORT),
            ctypes.POINTER(wintypes.USHORT),
        ]
        kernel32.GetProcessGroupAffinity.restype = wintypes.BOOL
        kernel32.GetProcessAffinityMask.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.POINTER(ctypes.c_size_t),
        ]
        kernel32.GetProcessAffinityMask.restype = wintypes.BOOL
        kernel32.GetActiveProcessorCount.argtypes = [wintypes.WORD]
        kernel32.GetActiveProcessorCount.restype = wintypes.DWORD

        current = kernel32.GetCurrentProcess()
        group_count = wintypes.USHORT(1)
        group_array = (wintypes.USHORT * 1)()
        groups = []
        ok = kernel32.GetProcessGroupAffinity(
            current, ctypes.byref(group_count), group_array
        )
        if ok:
            groups = [group_array[index] for index in range(group_count.value)]
        elif (
            ctypes.get_last_error() == ERROR_INSUFFICIENT_BUFFER
            and group_count.value > 1
        ):
            group_array = (wintypes.USHORT * group_count.value)()
            ok = kernel32.GetProcessGroupAffinity(
                current, ctypes.byref(group_count), group_array
            )
            if ok:
                groups = [group_array[index] for index in range(group_count.value)]

        process_mask = ctypes.c_size_t(0)
        system_mask = ctypes.c_size_t(0)
        mask_ok = bool(
            kernel32.GetProcessAffinityMask(
                current, ctypes.byref(process_mask), ctypes.byref(system_mask)
            )
        )

        if len(groups) == 1:
            if mask_ok and process_mask.value:
                return process_mask.value.bit_count()
            active = kernel32.GetActiveProcessorCount(groups[0])
            return active or None
        if len(groups) > 1:
            total = 0
            for group in groups:
                active = kernel32.GetActiveProcessorCount(group)
                if not active:
                    return None
                total += active
            return total or None
        if mask_ok and process_mask.value:
            return process_mask.value.bit_count()
        return None
    except AttributeError, OSError:
        return None


def available_cpus(cores=None):
    if cores is not None:
        return max(1, cores)
    detected = process_cpu_count() or 2
    affinity = _windows_affinity_cpus()
    if affinity is not None:
        detected = min(detected, affinity)
    return max(1, detected)


def cpu_budget(cores=None):
    return max(1, available_cpus(cores) - 2)


def archive_thread_cap(archive_path):
    name = Path(archive_path).name.lower()
    if name.endswith(MULTITHREADED_ARCHIVE_SUFFIXES):
        return None
    if name.endswith(LIMITED_ARCHIVE_SUFFIXES):
        return LIMITED_ARCHIVE_THREADS
    return 1


def archive_uses_threads(archive_path):
    return archive_thread_cap(archive_path) != 1


class StagePlan(NamedTuple):
    batches: list
    plain: list
    workers: int


def plan_extraction(files, max_workers, budget, thread_cap=None):
    files = list(files)
    if not files:
        return StagePlan([], [], 0)
    if thread_cap is None:
        workers = min(max_workers, budget, len(files))
        return StagePlan([], files, max(1, workers))

    wide = deque()
    narrow = deque()
    plain = deque()
    for file in files:
        cap = thread_cap(file)
        if cap is None:
            wide.append(file)
        elif cap > 1:
            narrow.append(file)
        else:
            plain.append(file)

    batches = []
    while narrow:
        count = min(len(narrow), max_workers, budget)
        threads = max(1, min(LIMITED_ARCHIVE_THREADS, budget // count))
        items = [(narrow.popleft(), threads) for _ in range(count)]
        used = count * threads
        while wide and len(items) < max_workers and budget - used >= 2:
            items.append((wide.popleft(), 2))
            used += 2
        while plain and len(items) < max_workers and budget - used > 0:
            items.append((plain.popleft(), 1))
            used += 1
        batches.append(items)

    while wide:
        if plain and len(wide) >= 2 and budget >= 2 and max_workers >= 2:
            count = 2
            reserve = min(2, max(0, budget - count))
            each = max(1, (budget - reserve) // count)
            items = [(wide.popleft(), each) for _ in range(count)]
            used = count * each
            while plain and len(items) < max_workers and budget - used > 0:
                items.append((plain.popleft(), 1))
                used += 1
            batches.append(items)
        elif plain and len(wide) == 1:
            reserve = min(2, max(0, budget - 1))
            each = max(1, budget - reserve)
            items = [(wide.popleft(), each)]
            used = each
            while plain and len(items) < max_workers and budget - used > 0:
                items.append((plain.popleft(), 1))
                used += 1
            batches.append(items)
        else:
            count = min(len(wide), max_workers, budget)
            chunk = [wide.popleft() for _ in range(count)]
            share, extra = divmod(budget, count)
            batches.append(
                [
                    (file, share + (1 if index < extra else 0))
                    for index, file in enumerate(chunk)
                ]
            )

    remaining_plain = list(plain)
    plain_workers = (
        min(max_workers, budget, len(remaining_plain)) if remaining_plain else 0
    )
    return StagePlan(batches, remaining_plain, plain_workers)


def log_extraction_plan(logger, label, plan, capacity, budget):
    if not logger.isEnabledFor(logging.DEBUG):
        return
    logger.debug(
        "%s: %d usable CPUs, budget %d, %d batches, "
        "%d queued single-thread files with up to %d workers",
        label,
        capacity,
        budget,
        len(plan.batches),
        len(plan.plain),
        plan.workers,
    )
    for index, batch in enumerate(plan.batches, 1):
        allocation = ", ".join(
            f"{Path(file).name} ({threads} threads)" for file, threads in batch
        )
        logger.debug(
            "%s batch %d (workers=%d): %s", label, index, len(batch), allocation
        )
    if plan.plain:
        logger.debug(
            "%s single-thread pool (workers=%d, 1 thread each): %s",
            label,
            plan.workers,
            ", ".join(Path(file).name for file in plan.plain),
        )


def _sevenzip_pass(seven_zip_path, archive_path, output_dir, threads=1):
    archive_path = Path(archive_path).resolve()
    output_dir = Path(output_dir).resolve()
    result = run_tracked(
        [
            str(seven_zip_path),
            "x",
            str(archive_path),
            f"-o{output_dir}",
            "-y",
            f"-mmt{threads}",
        ],
        stdin=DEVNULL,
        stdout=DEVNULL,
        stderr=PIPE,
        text=True,
        errors="replace",
        check=False,
    )
    return result.returncode, result.stderr.strip()


def _single_inner_tar(output_dir):
    entries = list(output_dir.iterdir())
    if (
        len(entries) == 1
        and entries[0].is_file()
        and entries[0].name.lower().endswith(".tar")
    ):
        return entries[0]
    return None


LEGACY_BIN_TRAILING_DATA = "There are some data after the end of the payload data"
_SEVENZIP_SECTION_HEADERS = frozenset({"ERRORS:", "WARNINGS:"})


def _legacy_only(returncode, message):
    if returncode != 2 or not message:
        return False

    lines = [
        line.strip()
        for line in message.splitlines()
        if line.strip() and line.strip() not in _SEVENZIP_SECTION_HEADERS
    ]

    return bool(lines) and all(LEGACY_BIN_TRAILING_DATA in line for line in lines)


def _is_fatal(returncode, message):
    if returncode == 0:
        return False
    if not message:
        return True
    if returncode == 1:
        return False
    return not _legacy_only(returncode, message)


def _is_cut_warning(message):
    lowered = message.lower()
    return "unexpected end of archive" in lowered or "unexpected end of data" in lowered


def _is_archive_failure(returncode, message):
    return _is_fatal(returncode, message) and not _is_cut_warning(message)


def _tar_has_end_marker(tar_path, end_offset):
    try:
        total = Path(tar_path).stat().st_size
        if end_offset % 512 or total - end_offset < 1024:
            return False
        with open(tar_path, "rb") as tar:
            tar.seek(end_offset)
            return tar.read(1024) == b"\x00" * 1024
    except OSError:
        return False


def _tar_link_is_safe(output_root, base, target):
    if not target or target.startswith(("/", "\\")):
        return False
    try:
        target_path = Path(target)
        if target_path.is_absolute() or target_path.drive:
            return False
        return (base / target_path).resolve().is_relative_to(output_root)
    except OSError:
        return False


_WINDOWS_INVALID_NAME_CHARS = frozenset('<>:"\\|?*')
_WINDOWS_RESERVED_STEMS = frozenset({"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"})


def _windows_7zip_sanitizes_name(name):
    if platform.system() != "Windows":
        return False
    for component in name.replace("\\", "/").split("/"):
        if any(ord(ch) < 32 or ch in _WINDOWS_INVALID_NAME_CHARS for ch in component):
            return True
        if component.endswith((".", " ")):
            return True
        base = component.split(".", 1)[0].rstrip(" ").upper()
        if base in _WINDOWS_RESERVED_STEMS:
            return True
        if base[:3] in {"COM", "LPT"} and base[3:] in set("123456789¹²³"):
            return True
    return False


def _path_is_symlink(path):
    try:
        return path.is_symlink() or path.is_junction()
    except OSError:
        return False


def _tar_member_path(output_root, name):
    candidate = Path(name)
    if candidate.is_absolute() or candidate.drive or name.startswith(("/", "\\")):
        return None
    try:
        extracted = Path(os.path.normpath(os.path.join(output_root, name)))
    except OSError, ValueError:
        return None
    return extracted if extracted.is_relative_to(output_root) else None


def _tar_has_members(tar_path):
    try:
        with tarfile.open(tar_path, "r:") as archive:
            while (member := archive.next()) is not None:
                _check_cancelled()
                if Path(member.name).parts:
                    return True
            return False
    except OSError, tarfile.TarError, EOFError, ValueError, IndexError:
        return True


def _tar_is_complete(tar_path, output_dir):
    _check_cancelled()
    output_root = Path(output_dir).resolve()
    members = []
    try:
        with tarfile.open(tar_path, "r:") as archive:
            while (member := archive.next()) is not None:
                _check_cancelled()
                members.append(member)
            end_offset = archive.offset
    except OSError, tarfile.TarError, EOFError, ValueError, IndexError:
        return False
    if not _tar_has_end_marker(tar_path, end_offset):
        return False

    resolved = []
    last_occurrence = {}
    for member in members:
        _check_cancelled()
        if not member.name:
            return False
        extracted = _tar_member_path(output_root, member.name)
        if extracted is None:
            return False
        if extracted != output_root:
            try:
                if not extracted.parent.resolve().is_relative_to(output_root):
                    return False
            except OSError:
                return False
        resolved.append(extracted)
        last_occurrence[_path_key(extracted)] = member

    for member, extracted in zip(members, resolved):
        _check_cancelled()
        key = _path_key(extracted)
        is_last = last_occurrence[key] is member
        sanitized = _windows_7zip_sanitizes_name(member.name)
        if member.issym():
            try:
                base = extracted.parent.resolve()
            except OSError:
                return False
            if not _tar_link_is_safe(output_root, base, member.linkname):
                return False
            if sanitized or not is_last:
                continue
            try:
                if not extracted.is_symlink():
                    return False
                if not _tar_link_is_safe(output_root, base, os.readlink(extracted)):
                    return False
            except OSError:
                return False
        elif member.islnk():
            target = _tar_member_path(output_root, member.linkname)
            if target is None:
                return False
            if not _tar_link_is_safe(output_root, output_root, member.linkname):
                return False
            if sanitized or not is_last:
                continue
            try:
                if not target.exists() or not extracted.exists():
                    return False
            except OSError:
                return False
        elif not is_last or sanitized:
            continue
        elif member.isfile():
            try:
                if (
                    not extracted.is_file()
                    or extracted.is_symlink()
                    or extracted.stat().st_size != member.size
                ):
                    return False
            except OSError:
                return False
        elif member.isdir():
            try:
                if not extracted.is_dir() or extracted.is_symlink():
                    return False
            except OSError:
                return False

    return True


def _tar_failure_reason(where):
    if where == "inner":
        return "The archive is damaged or incomplete: the tar file inside it is missing data."
    return "The tar file is damaged or incomplete: some file data is missing."


def sevenzip_warning_text(kind, message):
    if kind is None:
        return None
    if kind == "legacy":
        return (
            f"7-Zip reported: {message}. This is normal for legacy .bin addons, "
            "the files were extracted successfully."
        )
    if kind == "warning":
        return (
            f"7-Zip reported: {message}. The files were extracted, "
            "but some items may be incomplete."
        )
    if kind == "truncated":
        return (
            "The archive was cut off at the end, "
            "but every file was extracted completely."
        )
    if kind == "verified":
        return f"7-Zip reported: {message}. Every file was extracted completely."
    if kind == "checksum":
        return (
            "A checksum in the archive did not match, but every file was "
            "extracted completely. Check the files before use."
        )
    return message


def _last_message_line(message):
    lines = [line.strip() for line in message.splitlines() if line.strip()]

    if not lines:
        return "the file is damaged or is not a supported archive"

    return lines[-1].removeprefix("ERROR: ").strip()


_ZIP_LOCAL = b"PK\x03\x04"
_ZIP_CENTRAL = b"PK\x01\x02"
_ZIP_END = b"PK\x05\x06"
_ZIP_DESCRIPTOR = b"PK\x07\x08"
_ZIP64_END = b"PK\x06\x06"
_ZIP64_LOCATOR = b"PK\x06\x07"
_ZIP_CHUNK = 64 * 1024


def _zip_entry_data(archive, start, method, csize, usize, crc):
    archive.seek(start)

    if method == 0:
        digest = 0
        remaining = csize

        while remaining:
            _check_cancelled()
            chunk = archive.read(min(_ZIP_CHUNK, remaining))
            if not chunk:
                return "cut", 0
            digest = zlib.crc32(chunk, digest)
            remaining -= len(chunk)

        return ("ok" if digest == crc and csize == usize else "bad"), csize

    decompressor = zlib.decompressobj(-15)
    digest = 0
    produced = 0
    remaining = csize

    while remaining:
        _check_cancelled()
        chunk = archive.read(min(_ZIP_CHUNK, remaining))
        if not chunk:
            return "cut", 0
        remaining -= len(chunk)
        try:
            output = decompressor.decompress(chunk)
        except zlib.error:
            return "bad", 0
        digest = zlib.crc32(output, digest)
        produced += len(output)

    try:
        output = decompressor.flush()
    except zlib.error:
        return "bad", 0

    digest = zlib.crc32(output, digest)
    produced += len(output)

    if not decompressor.eof:
        return "cut", 0

    return ("ok" if digest == crc and produced == usize else "bad"), produced


def _zip_descriptor_match(data, digest, consumed, produced, *, zip64, with_signature):
    offset = 4 if with_signature else 0
    if with_signature and data[:4] != _ZIP_DESCRIPTOR:
        return None
    fmt = "<IQQ" if zip64 else "<III"
    size = struct.calcsize(fmt)
    if len(data) < offset + size:
        return None
    crc, csize, usize = struct.unpack_from(fmt, data, offset)
    if crc == digest and csize == consumed and usize == produced:
        return offset + size
    return None


def _zip_streamed_deflate(archive, start):
    archive.seek(start)
    decompressor = zlib.decompressobj(-15)
    digest = 0
    produced = 0
    consumed = 0

    while not decompressor.eof:
        _check_cancelled()
        chunk = archive.read(_ZIP_CHUNK)
        if not chunk:
            return "cut", 0, 0
        consumed += len(chunk)
        try:
            output = decompressor.decompress(chunk)
        except zlib.error:
            return "bad", 0, 0
        digest = zlib.crc32(output, digest)
        produced += len(output)

    consumed -= len(decompressor.unused_data)
    archive.seek(start + consumed)
    data = archive.read(24)
    if len(data) < 12:
        return "cut", 0, 0

    for with_signature, zip64 in (
        (False, False),
        (True, False),
        (False, True),
        (True, True),
    ):
        size = _zip_descriptor_match(
            data,
            digest,
            consumed,
            produced,
            zip64=zip64,
            with_signature=with_signature,
        )
        if size is not None:
            return "ok", start + consumed + size, produced

    return "bad", 0, 0


def _zip_streamed_stored(archive, total, start):
    archive.seek(start)
    read_pos = start
    pending = b""
    data_hash = 0
    saw_signature = False

    while read_pos < total:
        _check_cancelled()
        base = read_pos - len(pending)
        archive.seek(read_pos)
        chunk = archive.read(min(_ZIP_CHUNK, total - read_pos))
        if not chunk:
            break
        buffer = pending + chunk
        prefix_hash = data_hash
        prefix_pos = 0
        search_from = 0
        while True:
            index = buffer.find(_ZIP_DESCRIPTOR, search_from)
            if index < 0:
                break
            saw_signature = True
            if index > prefix_pos:
                prefix_hash = zlib.crc32(buffer[prefix_pos:index], prefix_hash)
                prefix_pos = index
            candidate_hash = prefix_hash
            candidate = base + index
            data_len = candidate - start
            descriptor_offset = index + 4
            if descriptor_offset + 20 <= len(buffer):
                descriptor = buffer[descriptor_offset : descriptor_offset + 20]
            else:
                archive.seek(candidate + 4)
                descriptor = archive.read(20)
            for zip64, size in ((False, 12), (True, 20)):
                if len(descriptor) < size:
                    continue
                fmt = "<IQQ" if zip64 else "<III"
                crc, csize, usize = struct.unpack_from(fmt, descriptor)
                if crc == candidate_hash and csize == data_len and usize == data_len:
                    return "ok", candidate + 4 + size, data_len
            search_from = index + 1

        read_pos += len(chunk)
        if len(buffer) > 3:
            safe_len = len(buffer) - 3
            data_hash = zlib.crc32(buffer[:safe_len], data_hash)
            pending = buffer[safe_len:]
        else:
            pending = buffer

    if saw_signature:
        return "bad", 0, 0
    return "fallback", 0, 0


def _zip_verdict(zip_path, output_dir):
    _check_cancelled()
    try:
        total = Path(zip_path).stat().st_size
        with open(zip_path, "rb") as archive:
            return _zip_scan(archive, total, Path(output_dir).resolve())
    except OSError:
        return None


def _zip_unicode_path(extra, name_bytes):
    offset = 0
    while offset + 4 <= len(extra):
        header_id, size = struct.unpack_from("<HH", extra, offset)
        data = extra[offset + 4 : offset + 4 + size]
        if len(data) != size:
            return None
        if header_id == 0x7075 and len(data) >= 5 and data[0] == 1:
            crc = struct.unpack_from("<I", data, 1)[0]
            if crc == zlib.crc32(name_bytes) & 0xFFFFFFFF:
                try:
                    return data[5:].decode("utf-8")
                except UnicodeDecodeError:
                    return None
        offset += 4 + size
    return None


def _zip_central_result(archive, total, offset, local_count):
    central_start = offset
    entries = 0

    while offset < total:
        _check_cancelled()
        archive.seek(offset)
        signature = archive.read(4)

        if signature in (_ZIP64_END, _ZIP64_LOCATOR):
            return None

        if signature == _ZIP_END:
            if total - offset < 22:
                return "The archive is damaged: its file list could not be read."
            archive.seek(offset)
            raw = archive.read(22)
            (
                _signature,
                disk,
                cd_disk,
                entries_disk,
                entries_total,
                cd_size,
                cd_offset,
                comment_len,
            ) = struct.unpack("<4sHHHHIIH", raw)
            if (
                entries_total == 0xFFFF
                or entries_disk == 0xFFFF
                or cd_size == 0xFFFFFFFF
                or cd_offset == 0xFFFFFFFF
            ):
                return None
            if disk or cd_disk or entries_disk != entries_total:
                return "The archive is damaged: its file list could not be read."
            if entries_total != local_count or entries != local_count:
                return "The archive is damaged: its file list could not be read."
            if cd_size != offset - central_start or cd_offset != central_start:
                return "The archive is damaged: its file list could not be read."
            if total < offset + 22 + comment_len:
                return "The archive is damaged: its file list could not be read."
            return True

        if signature != _ZIP_CENTRAL:
            return "The archive is damaged: its file list could not be read."
        if total - offset < 46:
            return "The archive is damaged: its file list could not be read."
        archive.seek(offset)
        header = archive.read(46)
        if len(header) < 46:
            return "The archive is damaged: its file list could not be read."
        (
            _signature,
            _version_made,
            _version_needed,
            _flags,
            _method,
            _time,
            _date,
            _crc,
            csize,
            usize,
            name_len,
            extra_len,
            comment_len,
            disk_start,
            _internal_attrs,
            _external_attrs,
            local_offset,
        ) = struct.unpack("<4s6H3I5H2I", header)
        if csize == 0xFFFFFFFF or usize == 0xFFFFFFFF or local_offset == 0xFFFFFFFF:
            return None
        if disk_start == 0xFFFF:
            return None
        if name_len == 0:
            return "The archive is damaged: its file list could not be read."
        next_offset = offset + 46 + name_len + extra_len + comment_len
        if next_offset > total:
            return "The archive is damaged: its file list could not be read."
        entries += 1
        offset = next_offset

    return "The archive is damaged: its file list could not be read."


def _zip_scan(archive, total, output_root):
    if total == 0:
        return "damaged", "The archive is damaged: its file list could not be read."
    offset = 0
    local_count = 0
    outputs = {}

    def _finish():
        for name, usize, extracted in outputs.values():
            _check_cancelled()
            try:
                metadata = extracted.lstat()
            except OSError:
                complete = False
            else:
                if stat.S_ISLNK(metadata.st_mode):
                    complete = metadata.st_size == usize
                    if complete:
                        try:
                            target = os.readlink(extracted)
                            complete = _tar_link_is_safe(
                                output_root, extracted.parent.resolve(), target
                            )
                        except OSError:
                            complete = False
                else:
                    complete = (
                        stat.S_ISREG(metadata.st_mode) and metadata.st_size == usize
                    )
            if not complete:
                return (
                    "damaged",
                    f'The archive is damaged: "{name}" was not extracted completely.',
                )
        return "ok", None

    while offset < total:
        _check_cancelled()
        archive.seek(offset)
        signature = archive.read(4)

        if signature == _ZIP_CENTRAL or signature == _ZIP_END:
            result = _zip_central_result(archive, total, offset, local_count)
            if result is None:
                return None
            if result is not True:
                return "damaged", result
            return _finish()

        if signature != _ZIP_LOCAL:
            if not signature:
                return (
                    "damaged",
                    "The archive is damaged: its file list could not be read.",
                )
            if offset == 0:
                return None
            if _ZIP_CENTRAL.startswith(signature) or _ZIP_END.startswith(signature):
                return (
                    "damaged",
                    "The archive is damaged: its file list could not be read.",
                )
            return None

        local_count += 1
        header = signature + archive.read(26)

        if len(header) < 30:
            return "damaged", "The archive is damaged: a file header is cut off."

        try:
            (
                _signature,
                _version,
                flags,
                method,
                _mtime,
                _mdate,
                crc,
                csize,
                usize,
                name_length,
                extra_length,
            ) = struct.unpack("<4sHHHHHIIIHH", header)
        except struct.error:
            return None

        if flags & 0x01 or method not in (0, 8):
            return None

        if csize == 0xFFFFFFFF or usize == 0xFFFFFFFF:
            return None

        name_bytes = archive.read(name_length)
        extra = archive.read(extra_length)

        if len(name_bytes) != name_length or len(extra) != extra_length:
            return "damaged", "The archive is damaged: a file header is cut off."

        try:
            name = name_bytes.decode("utf-8" if flags & 0x800 else "cp437")
        except UnicodeDecodeError:
            return None
        if not flags & 0x800:
            unicode_name = _zip_unicode_path(extra, name_bytes)
            if unicode_name is not None:
                name = unicode_name

        data_start = offset + 30 + name_length + extra_length

        if flags & 0x08:
            if method not in (0, 8) or csize or usize or crc:
                return None

            if method == 0:
                state, next_offset, usize = _zip_streamed_stored(
                    archive, total, data_start
                )
            else:
                state, next_offset, usize = _zip_streamed_deflate(archive, data_start)

            if state is None or state == "fallback":
                return None
            if state == "cut":
                return "damaged", f'The archive is damaged: "{name}" is cut off.'
            if state == "bad":
                return (
                    "damaged",
                    f'The archive is damaged: "{name}" did not match its checksum.',
                )
        else:
            if data_start + csize > total:
                return "damaged", f'The archive is damaged: "{name}" is cut off.'

            state, _produced = _zip_entry_data(
                archive, data_start, method, csize, usize, crc
            )

            if state == "cut":
                return "damaged", f'The archive is damaged: "{name}" is cut off.'
            if state == "bad":
                return (
                    "damaged",
                    f'The archive is damaged: "{name}" did not match its checksum.',
                )

            next_offset = data_start + csize

        if not name.endswith("/") and not _windows_7zip_sanitizes_name(name):
            try:
                candidate = Path(output_root) / name
                extracted = candidate.parent.resolve() / candidate.name
                inside = extracted.is_relative_to(output_root)
            except OSError:
                return None

            if not inside:
                return None

            outputs[_path_key(extracted)] = (name, usize, extracted)

        offset = next_offset

    if offset == 0:
        return "damaged", "The archive is damaged: its file list could not be read."
    return _finish()


def _zip_warning_kind(messages):
    lowered = messages.lower()

    if "crc" in lowered:
        return "checksum"
    if "unexpected end" in lowered or "end of archive" in lowered:
        return "truncated"
    return "verified"


def _extract_compound_tar(
    seven_zip_path, archive_path, output_dir, returncode, message, inner_tar
):
    with tempfile.TemporaryDirectory(prefix="wd-inner-tar-") as temp_dir:
        staged_tar = Path(temp_dir) / inner_tar.name
        move(inner_tar, staged_tar)
        inner_code, inner_message = _sevenzip_pass(
            seven_zip_path, staged_tar, output_dir
        )
        _check_cancelled()
        codes = [returncode, inner_code]
        messages = " ".join(part for part in (message, inner_message) if part)

        if not _tar_is_complete(staged_tar, output_dir):
            return False, None, codes[-1], _tar_failure_reason("inner")
        if _is_archive_failure(inner_code, inner_message):
            return (
                False,
                None,
                inner_code,
                f"7-Zip could not extract the inner tar. Details: {_last_message_line(inner_message)}",
            )
        if _is_archive_failure(returncode, message):
            return (
                False,
                None,
                returncode,
                f"7-Zip could not extract it. Details: {_last_message_line(message)}",
            )

        extracted = any(output_dir.iterdir())
        empty_tar = not _tar_has_members(staged_tar)
        if extracted or empty_tar:
            staged_tar.unlink(missing_ok=True)
        if empty_tar:
            extracted = True
        if not extracted:
            return False, None, codes[-1], "nothing was extracted"
        if any(codes):
            if all(code <= 1 for code in codes):
                kind = "warning"
            elif _legacy_only(returncode, message):
                kind = "legacy"
            else:
                kind = "checksum" if "crc" in messages.lower() else "truncated"
            return True, kind, next(code for code in codes if code), messages
        return True, None, 0, messages


def run_sevenzip_extraction(seven_zip_path, archive_path, output_dir, threads=1):
    _check_cancelled()
    output_dir = Path(output_dir)
    archive_path = Path(archive_path)
    compound_tar = archive_path.name.lower().endswith(
        (".tar.gz", ".tar.xz", ".tar.bz2")
    )

    returncode, message = _sevenzip_pass(
        seven_zip_path, archive_path, output_dir, threads
    )
    _check_cancelled()
    inner_tar = _single_inner_tar(output_dir) if compound_tar else None
    if inner_tar is not None:
        return _extract_compound_tar(
            seven_zip_path, archive_path, output_dir, returncode, message, inner_tar
        )

    codes = [returncode]
    messages = message

    if archive_path.name.lower().endswith(".tar"):
        if not _tar_is_complete(archive_path, output_dir):
            return False, None, returncode, _tar_failure_reason("tar")
        if _is_archive_failure(returncode, message):
            return (
                False,
                None,
                returncode,
                f"7-Zip could not extract it. Details: {_last_message_line(message)}",
            )

        extracted = any(output_dir.iterdir()) or not _tar_has_members(archive_path)
    elif archive_path.name.lower().endswith(".zip"):
        zip_result = _zip_verdict(archive_path, output_dir)

        if zip_result is None:
            if _is_fatal(returncode, message):
                return (
                    False,
                    None,
                    returncode,
                    f"7-Zip could not extract it. Details: {_last_message_line(message)}",
                )

            extracted = any(output_dir.iterdir())
        else:
            state, reason = zip_result

            if state == "damaged":
                if (
                    _is_archive_failure(returncode, message)
                    and "symbolic link" in message.lower()
                ):
                    return (
                        False,
                        None,
                        returncode,
                        f"7-Zip could not extract it. Details: {_last_message_line(message)}",
                    )
                return False, None, returncode, reason
            if _is_archive_failure(returncode, message):
                return (
                    False,
                    None,
                    returncode,
                    f"7-Zip could not extract it. Details: {_last_message_line(message)}",
                )

            if not any(codes):
                return True, None, 0, messages

            kind = _zip_warning_kind(messages)
            return True, kind, next(code for code in codes if code), messages
    else:
        if _is_fatal(returncode, message):
            return (
                False,
                None,
                returncode,
                f"7-Zip could not extract it. Details: {_last_message_line(message)}",
            )

        extracted = any(output_dir.iterdir()) or returncode == 0

    if not extracted:
        return False, None, codes[-1], "nothing was extracted"

    if any(codes):
        if all(code <= 1 for code in codes):
            kind = "warning"
        elif _legacy_only(returncode, message):
            kind = "legacy"
        else:
            kind = "checksum" if "crc" in messages.lower() else "truncated"
        return True, kind, next(code for code in codes if code), messages

    return True, None, 0, messages


def format_time(seconds):
    h, seconds = divmod(seconds, 3600)
    m, s = divmod(seconds, 60)

    parts = []
    if h:
        parts.append(f"{h:.0f}h")
    if m:
        parts.append(f"{m:.0f}m")
    if s or not parts:
        parts.append(f"{s:.3f}s")

    return " ".join(parts)


def plural(count, word, plural_word=None):
    if count == 1:
        return f"{count} {word}"

    return f"{count} {plural_word or word + 's'}"


def normalize_architecture(arch: str) -> str:
    mapping = {
        "x86_64": "64-Bit",
        "amd64": "AMD64",
        "arm64": "ARM64",
        "aarch64": "ARM64",
    }
    return mapping.get(arch.lower(), arch)


def join_parts(*parts: str | None) -> str:
    return " ".join(part for part in parts if part)


def get_windows_feature_update() -> str | None:
    if platform.system() != "Windows":
        return None

    try:
        import winreg

        key_path = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path) as key:
            display_version, _ = winreg.QueryValueEx(key, "DisplayVersion")
            return display_version
    except OSError:
        return None


def get_system_info() -> str:
    system = platform.system()
    arch = normalize_architecture(platform.machine())

    if system == "Windows":
        build = platform.version().split(".")[-1]
        return join_parts(
            system,
            platform.release(),
            get_windows_feature_update(),
            platform.win32_edition(),
            f"(Build {build})",
            arch,
        )

    if system == "Linux":
        try:
            os_release = platform.freedesktop_os_release()
            if "PRETTY_NAME" in os_release:
                return join_parts(os_release["PRETTY_NAME"], arch)
            name = os_release.get("NAME", "Linux")
            version = os_release.get("VERSION") or os_release.get("VERSION_ID") or ""
            return join_parts(name, version, arch)
        except AttributeError, OSError:
            return join_parts(system, platform.release(), arch)

    if system == "Darwin":
        mac_version, *_ = platform.mac_ver()
        if mac_version:
            return join_parts("macOS", mac_version, arch)
        return join_parts("macOS", f"(Darwin {platform.release()})", arch)

    return join_parts(system, platform.release(), arch)


_UNIQUE_NAME_SUFFIXES = (
    ".tar.gz",
    ".tar.xz",
    ".tar.bz2",
    ".zip",
    ".rar",
    ".7z",
    ".tar",
    ".xz",
    ".bz2",
    ".gma",
    ".bin",
)


def _unique_name_candidate(path, counter):
    if counter == 0:
        return path
    name = path.name
    lowered = name.lower()
    for suffix in _UNIQUE_NAME_SUFFIXES:
        if lowered.endswith(suffix):
            stem = name[: -len(suffix)]
            extension = name[-len(suffix) :]
            return path.with_name(f"{stem}-{counter}{extension}")
    return path.with_name(f"{name}-{counter}")


def unique_name(file_path):
    with _unique_name_lock:
        p = Path(file_path)
        counter = 0
        while True:
            candidate = _unique_name_candidate(p, counter)
            cand_key = _path_key(candidate)

            if not os.path.lexists(candidate) and cand_key not in _reserved_paths:
                _reserved_paths.add(cand_key)
                return candidate

            counter += 1


def prepare_writable_folder(folder):
    folder = Path(folder)
    try:
        folder.mkdir(exist_ok=True)
        probe = folder / f".write-test-{os.getpid()}-{threading.get_ident()}"
        probe.touch()
    except OSError as exc:
        raise RuntimeError(
            f"Cannot write to the current folder ({exc}). "
            "Move this program to a folder you can write to and run it again."
        ) from exc
    for attempt in range(5):
        try:
            probe.unlink(missing_ok=True)
            break
        except OSError:
            if attempt == 4:
                logger.warning("Could not remove write-test file %s", probe)
            else:
                sleep(0.02)


def record_failure(source, partial, reason):
    source = Path(source)
    failed_dir = source.parent / "Failed-Extracts"
    errors = []
    quarantined = False
    log_name = "extraction-errors.log"

    try:
        failed_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        error = f"Could not create {failed_dir}: {exc}"
        logger.warning(error)
        return {"quarantined": False, "errors": [error]}

    def quarantine(path, preferred_name):
        nonlocal quarantined
        if not os.path.lexists(path):
            return
        try:
            empty = path.is_dir() and not any(path.iterdir())
        except OSError:
            empty = False
        if empty:
            try:
                path.rmdir()
            except OSError as exc:
                error = f"Could not remove empty partial directory {path}: {exc}"
                logger.warning(error)
                errors.append(error)
            return
        name = (
            f"{log_name}.files"
            if _directory_name_key(preferred_name) == _directory_name_key(log_name)
            else preferred_name
        )
        try:
            move(str(path), str(unique_name(failed_dir / name)))
            quarantined = True
        except OSError as exc:
            error = f"Could not move {path} to {failed_dir}: {exc}"
            logger.warning(error)
            errors.append(error)

    quarantine(source, source.name)

    partials = partial if isinstance(partial, (list, tuple)) else [partial]
    for path in partials:
        if not path:
            continue
        quarantine(Path(path), Path(path).name)

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with (failed_dir / log_name).open(
            "a", encoding="utf-8", errors="backslashreplace"
        ) as log_file:
            log_file.write(f"[{timestamp}]\nFile: {source.name}\nReason: {reason}\n\n")
    except OSError as exc:
        error = f"Could not write the failure log in {failed_dir}: {exc}"
        logger.warning(error)
        errors.append(error)

    return {"quarantined": quarantined, "errors": errors}


def existing_empty_directories(directory, excluded=excluded_directories):
    preserved = set()

    def _walk(path):
        try:
            with scandir(path) as entries:
                children = list(entries)
        except OSError:
            return False
        empty_tree = True
        for entry in children:
            try:
                if entry.is_symlink() or entry.is_junction():
                    empty_tree = False
                elif entry.is_dir(follow_symlinks=False):
                    if is_excluded_directory(entry.name, excluded) or not _walk(
                        entry.path
                    ):
                        empty_tree = False
                else:
                    empty_tree = False
            except OSError:
                empty_tree = False
        if empty_tree:
            preserved.add(_path_key(path))
        return empty_tree

    root = Path(directory)
    _walk(root)
    preserved.discard(_path_key(root))
    return preserved


def remove_empty_directories(directory, excluded=excluded_directories, preserve=None):
    preserve = preserve or set()
    dir_path = Path(directory)
    if is_excluded_directory(dir_path.name, excluded):
        return 0
    if dir_path.is_symlink() or dir_path.is_junction():
        return 0
    if _path_key(dir_path) in preserve:
        return 0

    def _clear_children(path):
        deleted = 0
        try:
            with scandir(path) as entries:
                children = list(entries)
        except OSError:
            return 0
        for entry in children:
            try:
                if entry.is_symlink() or entry.is_junction():
                    continue
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            if is_excluded_directory(entry.name, excluded):
                continue
            child = Path(entry.path)
            if _path_key(child) in preserve:
                continue
            deleted += _clear_directory(child)
        return deleted

    def _clear_directory(path):
        deleted = _clear_children(path)
        try:
            with scandir(path) as entries:
                if any(True for _ in entries):
                    return deleted
        except OSError:
            return deleted
        try:
            rmdir(path)
            return deleted + 1
        except OSError:
            return deleted

    return _clear_children(dir_path)
