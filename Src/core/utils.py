import logging
import platform
import struct
import sys
import tarfile
import threading
import zlib
from datetime import datetime
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from os import process_cpu_count, rmdir, scandir
from pathlib import Path
from shutil import move
from subprocess import DEVNULL, PIPE, SubprocessError, run

logger = logging.getLogger("workshop.utils")

excluded_directories = frozenset(
    {"Bin", "Leftover", "_internal", "Extracted-Addons", "Failed-Extracts"}
)

strict_mode = False

_unique_name_lock = threading.Lock()
_reserved_paths = set()


def strict_enabled():
    return strict_mode


def _git_commit():
    if getattr(sys, "frozen", False):
        try:
            commit_file = Path(getattr(sys, "_MEIPASS", ".")) / "build_commit.txt"
            return commit_file.read_text(encoding="utf-8").strip() or "release"
        except OSError:
            return "release"
    try:
        result = run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
            cwd=Path(__file__).resolve().parents[2],
        )
        return result.stdout.strip() or "dev"
    except OSError, SubprocessError:
        return "dev"


def _build_time():
    if getattr(sys, "frozen", False):
        try:
            return datetime.fromtimestamp(Path(sys.executable).stat().st_mtime)
        except OSError:
            pass
    return datetime.now()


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
        "7-Zip N/A"
    )


APP_VERSION = "2.9.0"
app_version = f"v{APP_VERSION} ({_git_commit()})"
build_date = _build_time().strftime("%Y-%m-%d (%A, %B %d)")
python_version = platform.python_version()
tool_versions = _tool_versions()


def extraction_workers(max_workers, cores=None):
    available = cores if cores is not None else (process_cpu_count() or 2)
    return min(max_workers, max(1, available - 2), max(1, available * 3 // 4))


def _sevenzip_pass(seven_zip_path, archive_path, output_dir):
    result = run(
        [str(seven_zip_path), "x", str(archive_path), f"-o{output_dir}", "-y"],
        stdin=DEVNULL,
        stdout=DEVNULL,
        stderr=PIPE,
        text=True,
        errors="replace",
        check=False,
    )
    message = result.stderr.strip() or f"exited with code {result.returncode}"
    return result.returncode, message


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


def _tar_is_complete(tar_path, output_dir):
    try:
        total = Path(tar_path).stat().st_size
    except OSError:
        return False

    output_root = Path(output_dir).resolve()
    offset = 0

    with open(tar_path, "rb") as tar:
        while offset < total:
            if total - offset < 512:
                tar.seek(offset)
                return not tar.read().strip(b"\x00")

            tar.seek(offset)
            header = tar.read(512)

            if header == b"\x00" * 512:
                return True

            try:
                entry = tarfile.TarInfo.frombuf(header, "utf-8", "surrogateescape")
            except tarfile.HeaderError:
                return False

            offset += 512
            data_end = offset + entry.size

            if entry.size < 0 or data_end > total:
                return False

            if entry.isfile():
                try:
                    extracted = (Path(output_dir) / entry.name).resolve()
                    inside = extracted.is_relative_to(output_root)
                except OSError:
                    return False

                # shortcut: names 7-Zip rewrites are compared by their tar name,
                # a sanitized good archive fails closed; scan output dirs instead
                # only if reports show legitimate archives being rejected.
                if not inside:
                    return False

                try:
                    if (
                        not extracted.is_file()
                        or extracted.stat().st_size != entry.size
                    ):
                        return False
                except OSError:
                    return False

            next_offset = offset + -(-entry.size // 512) * 512

            if next_offset > total:
                tar.seek(data_end)
                return not tar.read().strip(b"\x00")

            offset = next_offset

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
_ZIP_CHUNK = 64 * 1024


def _zip_entry_data(archive, start, method, csize, usize, crc):
    archive.seek(start)

    if method == 0:
        digest = 0
        remaining = csize

        while remaining:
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


def _zip_streamed_deflate(archive, start):
    archive.seek(start)
    decompressor = zlib.decompressobj(-15)
    digest = 0
    produced = 0
    consumed = 0

    while not decompressor.eof:
        chunk = archive.read(_ZIP_CHUNK)
        if not chunk:
            return "cut", 0
        consumed += len(chunk)
        try:
            output = decompressor.decompress(chunk)
        except zlib.error:
            return "bad", 0
        digest = zlib.crc32(output, digest)
        produced += len(output)

    consumed -= len(decompressor.unused_data)
    archive.seek(start + consumed)
    head = archive.read(4)
    body = archive.read(12) if head == _ZIP_DESCRIPTOR else head + archive.read(8)

    if len(body) < 12:
        return "cut", 0

    crc, csize, usize = struct.unpack("<III", body)

    if csize == 0xFFFFFFFF or usize == 0xFFFFFFFF:
        return None, 0

    if digest != crc or produced != usize:
        return "bad", 0

    return "ok", start + consumed + (16 if head == _ZIP_DESCRIPTOR else 12)


def _zip_verdict(zip_path, output_dir):
    try:
        total = Path(zip_path).stat().st_size
        with open(zip_path, "rb") as archive:
            return _zip_scan(archive, total, Path(output_dir).resolve())
    except OSError:
        return None


def _zip_scan(archive, total, output_root):
    offset = 0

    while offset < total:
        archive.seek(offset)
        signature = archive.read(4)

        if signature in (_ZIP_CENTRAL, _ZIP_END):
            return "ok", None

        if signature != _ZIP_LOCAL:
            if offset == 0:
                return None
            if signature and (
                _ZIP_CENTRAL.startswith(signature) or _ZIP_END.startswith(signature)
            ):
                return "ok", None
            return (
                "damaged",
                "The archive is damaged: its file list could not be read.",
            )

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

        data_start = offset + 30 + name_length + extra_length

        if flags & 0x08:
            if method != 8 or csize or usize or crc:
                return None

            state, next_offset = _zip_streamed_deflate(archive, data_start)

            if state is None:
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

        if usize and not name.endswith("/"):
            try:
                extracted = (Path(output_root) / name).resolve()
                inside = extracted.is_relative_to(output_root)
            except OSError:
                return None

            if not inside:
                return None

            try:
                complete = extracted.is_file() and extracted.stat().st_size == usize
            except OSError:
                complete = False

            if not complete:
                return (
                    "damaged",
                    f'The archive is damaged: "{name}" was not extracted completely.',
                )

        offset = next_offset

    return "ok", None


def _zip_warning_kind(messages):
    lowered = messages.lower()

    if "crc" in lowered:
        return "checksum"
    if "unexpected end" in lowered or "end of archive" in lowered:
        return "truncated"
    return "verified"


def run_sevenzip_extraction(seven_zip_path, archive_path, output_dir):
    output_dir = Path(output_dir)
    archive_path = Path(archive_path)

    returncode, message = _sevenzip_pass(seven_zip_path, archive_path, output_dir)
    inner_tar = _single_inner_tar(output_dir)
    inner_code = inner_message = None

    if inner_tar is not None:
        inner_code, inner_message = _sevenzip_pass(
            seven_zip_path, inner_tar, output_dir
        )

    codes = [returncode] + ([inner_code] if inner_code is not None else [])
    messages = " ".join(part for part in (message, inner_message) if part)

    if inner_tar is not None:
        if not _tar_is_complete(inner_tar, output_dir):
            return False, None, codes[-1], _tar_failure_reason("inner")

        extracted = any(entry != inner_tar for entry in output_dir.iterdir())

        if extracted:
            inner_tar.unlink()
    elif archive_path.name.lower().endswith(".tar"):
        if not _tar_is_complete(archive_path, output_dir):
            return False, None, returncode, _tar_failure_reason("tar")

        extracted = any(output_dir.iterdir())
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
                return False, None, returncode, reason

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

        extracted = any(output_dir.iterdir())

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


def unique_name(file_path):
    with _unique_name_lock:
        p = Path(file_path)
        counter = 0
        while True:
            candidate = (
                p if counter == 0 else p.with_name(f"{p.stem}-{counter}{p.suffix}")
            )
            cand_str = str(candidate.absolute())

            if not candidate.exists() and cand_str not in _reserved_paths:
                _reserved_paths.add(cand_str)
                return candidate

            counter += 1


def record_failure(source, partial, reason):
    source = Path(source)
    failed_dir = source.parent / "Failed-Extracts"

    try:
        failed_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("Could not create %s: %s", failed_dir, exc)
        return

    if source.exists():
        try:
            move(str(source), str(unique_name(failed_dir / source.name)))
        except OSError as exc:
            logger.warning("Could not move %s to %s: %s", source, failed_dir, exc)

    partials = partial if isinstance(partial, (list, tuple)) else [partial]

    for path in partials:
        if not path:
            continue

        path = Path(path)

        try:
            empty = path.is_dir() and not any(path.iterdir())
        except OSError:
            empty = False

        if not path.exists() or empty:
            continue

        try:
            move(str(path), str(unique_name(failed_dir / path.name)))
        except OSError as exc:
            logger.warning("Could not move %s to %s: %s", path, failed_dir, exc)

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    try:
        with (failed_dir / "extraction-errors.log").open(
            "a", encoding="utf-8"
        ) as log_file:
            log_file.write(f"[{timestamp}]\nFile: {source.name}\nReason: {reason}\n\n")
    except OSError as exc:
        logger.warning("Could not write the failure log in %s: %s", failed_dir, exc)


def remove_empty_directories(directory, excluded=excluded_directories):
    dir_path = Path(directory)
    if dir_path.name in excluded:
        return 0

    deleted = 0
    try:
        with scandir(dir_path) as entries:
            children = list(entries)
    except PermissionError, FileNotFoundError:
        return 0

    for entry in children:
        if entry.is_dir() and entry.name not in excluded:
            deleted += remove_empty_directories(entry.path, excluded)

    try:
        with scandir(dir_path) as entries:
            if any(True for _ in entries):
                return deleted
    except PermissionError, FileNotFoundError:
        return deleted

    try:
        rmdir(dir_path)
        return deleted + 1
    except OSError:
        return deleted
