import hashlib
import http.client
import json
import logging
import os
import platform
import shutil
import stat
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from contextlib import nullcontext
from pathlib import Path
from subprocess import DEVNULL, SubprocessError, run

from . import ui

logger = logging.getLogger("workshop.executables")

TOOL_RELEASE_REPOS = {
    "7z": "Mitra-88/7zip",
    "fastgmad": "Mitra-88/fastgmad",
}

_OS_KEYWORDS = {
    "Windows": ("windows",),
    "Linux": ("linux",),
    "Darwin": ("macos", "darwin"),
}

_API_TIMEOUT = 20
_DOWNLOAD_TIMEOUT = 60
_DOWNLOAD_RETRIES = 3
_RETRY_DELAY = 2
_CHUNK_SIZE = 64 * 1024
_SMOKE_TEST_TIMEOUT = 20


def _get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def _bundled_bin_dir(system):
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass) / "resources" / "bin" / system
    return None


def _executables_for(system):
    return {
        "7z": "7zbridge.exe" if system == "Windows" else "7zbridge",
        "fastgmad": "fastgmad.exe" if system == "Windows" else "fastgmad",
    }


def _sevenzip_library_name(system):
    return "7z.dll" if system == "Windows" else "7z.so"


def _tool_bundle_members(name, system):
    if name == "7z":
        return (
            _executables_for(system)["7z"],
            _sevenzip_library_name(system),
        )
    return (_executables_for(system)[name],)


def _asset_prefix_for(name):
    return "7zbridge-" if name == "7z" else None


def _open_url(url, timeout):
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "WorkshopDecompressor", "Accept": "*/*"},
    )
    return urllib.request.urlopen(request, timeout=timeout)


def _unlink_quiet(path):
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


def _matches_keyword(name, keywords):
    if isinstance(keywords, str):
        keywords = (keywords,)
    lowered = name.lower()
    return any(keyword in lowered for keyword in keywords)


def _fetch_release_asset(repo, system_keyword, asset_prefix=None):
    url = f"https://api.github.com/repos/{repo}/releases/tags/nightly"

    for attempt in range(_DOWNLOAD_RETRIES):
        try:
            with _open_url(url, _API_TIMEOUT) as response:
                release = json.load(response)
            if not isinstance(release, dict):
                logger.warning(
                    "The %s nightly release response had an unexpected format.",
                    repo,
                )
                return None
            break
        except ValueError as exc:
            logger.warning(
                "The %s nightly release response was not valid JSON (%s).",
                repo,
                exc,
            )
            return None
        except urllib.error.HTTPError as exc:
            if exc.code >= 500 and attempt < _DOWNLOAD_RETRIES - 1:
                time.sleep(_RETRY_DELAY)
                continue
            logger.warning(
                "GitHub returned %s for the %s nightly release. Not retrying: "
                "403 usually means the unauthenticated rate limit is used up.",
                exc.code,
                repo,
            )
            return None
        except urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError:
            if attempt < _DOWNLOAD_RETRIES - 1:
                time.sleep(_RETRY_DELAY)
                continue
            logger.warning("Could not reach GitHub for the %s nightly release.", repo)
            return None

    assets = release.get("assets")
    if not isinstance(assets, list):
        logger.warning(
            "The %s nightly release response had an unexpected format.",
            repo,
        )
        return None

    matches = [
        asset
        for asset in assets
        if isinstance(asset, dict)
        and isinstance(asset.get("name"), str)
        and _matches_keyword(asset["name"], system_keyword)
        and (asset_prefix is None or asset["name"].startswith(asset_prefix))
    ]

    if len(matches) != 1:
        keyword_text = (
            system_keyword
            if isinstance(system_keyword, str)
            else "/".join(system_keyword)
        )
        logger.warning(
            "Expected exactly one %s asset on the %s nightly release, found %d.",
            keyword_text,
            repo,
            len(matches),
        )
        return None

    asset = matches[0]
    digest = asset.get("digest") if isinstance(asset.get("digest"), str) else ""
    size = asset.get("size")
    download_url = asset.get("browser_download_url")
    algo, _, expected_hash = digest.partition(":")

    if (
        not isinstance(download_url, str)
        or not download_url
        or algo not in ("sha256", "sha512")
        or not expected_hash
        or isinstance(size, bool)
        or not isinstance(size, int)
        or size <= 0
    ):
        logger.warning(
            "The %s nightly asset has no usable download URL, sha256/sha512 "
            "digest, or size, refusing to download it.",
            repo,
        )
        return None

    return download_url, algo, expected_hash, size


def _download_verified(
    url, algo, expected_hash, expected_size, temp_path, progress_factory=None
):
    progress_factory = progress_factory or (
        lambda description, total: nullcontext(lambda step: None)
    )
    temp_path = Path(temp_path)

    for attempt in range(_DOWNLOAD_RETRIES):
        hasher = hashlib.new(algo)
        received = 0

        local_error = None
        http_error = None
        network_error = False
        try:
            with open(temp_path, "wb") as out_file:
                try:
                    with (
                        _open_url(url, _DOWNLOAD_TIMEOUT) as response,
                        progress_factory(Path(url).name, expected_size) as advance,
                    ):
                        while chunk := response.read(_CHUNK_SIZE):
                            hasher.update(chunk)
                            received += len(chunk)
                            try:
                                out_file.write(chunk)
                            except OSError as exc:
                                local_error = exc
                                break
                            advance(len(chunk))
                except urllib.error.HTTPError as exc:
                    http_error = exc
                except (
                    urllib.error.URLError,
                    http.client.HTTPException,
                    TimeoutError,
                    OSError,
                ):
                    network_error = True
        except OSError as exc:
            local_error = exc

        if http_error is not None:
            _unlink_quiet(temp_path)
            if http_error.code >= 500 and attempt < _DOWNLOAD_RETRIES - 1:
                time.sleep(_RETRY_DELAY)
                continue
            logger.warning(
                "Could not download the tool bundle (HTTP %s).", http_error.code
            )
            return False
        if network_error:
            _unlink_quiet(temp_path)
            if attempt < _DOWNLOAD_RETRIES - 1:
                time.sleep(_RETRY_DELAY)
                continue
            logger.warning("Could not download the tool bundle from GitHub.")
            return False
        if local_error is not None:
            _unlink_quiet(temp_path)
            logger.warning(
                "Could not write the downloaded tool to %s (%s).",
                temp_path,
                local_error,
            )
            return False

        if received != expected_size or hasher.hexdigest() != expected_hash:
            _unlink_quiet(temp_path)
            if attempt < _DOWNLOAD_RETRIES - 1:
                time.sleep(_RETRY_DELAY)
                continue
            logger.warning(
                "The download did not match the published checksum and size "
                "(got %d bytes), it was deleted.",
                received,
            )
            return False

        return True

    return False


def _extract_tool(archive_path, member_name, dest_path):
    try:
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{dest_path.name}.", suffix=".part", dir=dest_path.parent
        )
    except OSError:
        return None
    try:
        os.close(fd)
    except OSError:
        _unlink_quiet(temp_name)
        return None

    temp_path = Path(temp_name)
    try:
        if zipfile.is_zipfile(archive_path):
            with zipfile.ZipFile(archive_path) as bundle:
                match = next(
                    (
                        info
                        for info in bundle.infolist()
                        if not info.is_dir() and Path(info.filename).name == member_name
                    ),
                    None,
                )

                if match is None:
                    return False

                with bundle.open(match) as src, open(temp_path, "wb") as out:
                    shutil.copyfileobj(src, out)
        elif tarfile.is_tarfile(archive_path):
            with tarfile.open(archive_path) as bundle:
                match = next(
                    (
                        member
                        for member in bundle.getmembers()
                        if member.isfile() and Path(member.name).name == member_name
                    ),
                    None,
                )

                if match is None:
                    return False

                with bundle.extractfile(match) as src, open(temp_path, "wb") as out:
                    shutil.copyfileobj(src, out)
        else:
            return None

        for attempt in range(5):
            try:
                os.replace(temp_path, dest_path)
                return True
            except OSError:
                if attempt == 4:
                    raise
                time.sleep(0.05)
        return False
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not extract %s from %s: %s", member_name, archive_path, exc)
        return None
    finally:
        _unlink_quiet(temp_path)


def _infer_tool_name(exe_path):
    name = Path(exe_path).name.lower()
    if "fastgmad" in name:
        return "fastgmad"
    if "7z" in name:
        return "7z"
    return None


def _fastgmad_protocol(exe_path):
    try:
        result = run(
            [str(exe_path), "--protocol"],
            stdin=DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_SMOKE_TEST_TIMEOUT,
            check=False,
        )
    except SubprocessError:
        return None, "it did not finish starting up"
    except OSError:
        return None, "it could not be started"

    if result.returncode != 0:
        return None, f"it stopped right away with exit code {result.returncode}"
    try:
        protocol = json.loads(result.stdout)
    except ValueError:
        return None, "it did not return a valid protocol handshake"
    if (
        not isinstance(protocol, dict)
        or type(protocol.get("v")) is not int
        or protocol.get("v") != 1
        or type(protocol.get("report_v")) is not int
        or protocol.get("report_v") != 2
        or not isinstance(protocol.get("version"), str)
    ):
        return None, "it did not report the required extraction report protocol"
    return protocol, None


def _sevenzip_protocol(exe_path):
    path = Path(exe_path)
    command = [str(path), "--protocol"]
    library = path.parent / _sevenzip_library_name(platform.system())
    if library.is_file():
        command += ["--library", str(library)]
    try:
        result = run(
            command,
            stdin=DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_SMOKE_TEST_TIMEOUT,
            check=False,
        )
    except SubprocessError:
        return None, "it did not finish starting up"
    except OSError:
        return None, "it could not be started"
    if result.returncode != 0:
        return None, f"it stopped right away with exit code {result.returncode}"
    try:
        protocol = json.loads(result.stdout)
    except ValueError:
        return None, "it did not return a valid protocol handshake"
    if (
        not isinstance(protocol, dict)
        or type(protocol.get("v")) is not int
        or protocol.get("v") != 1
        or type(protocol.get("report_v")) is not int
        or protocol.get("report_v") != 1
        or not isinstance(protocol.get("library_version"), str)
    ):
        return None, "it did not report the required 7-Zip bridge protocol"
    return protocol, None


def _startup_failure(exe_path, tool_name=None):
    tool_name = tool_name or _infer_tool_name(exe_path)
    if tool_name == "fastgmad":
        _protocol, failure = _fastgmad_protocol(exe_path)
        return failure
    if tool_name == "7z":
        _protocol, failure = _sevenzip_protocol(exe_path)
        return failure

    command = [str(exe_path)]

    try:
        result = run(
            command,
            stdin=DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_SMOKE_TEST_TIMEOUT,
            check=False,
        )
    except SubprocessError:
        return "it did not finish starting up"
    except OSError:
        return "it could not be started"

    output = f"{result.stdout}\n{result.stderr}".lower()

    if result.returncode == 0 and output.strip():
        return None
    if result.returncode != 0:
        return f"it stopped right away with exit code {result.returncode}"
    return "it produced no output"


_CPU_FAILURE_PREFIX = "it stopped right away with exit code "


def _is_cpu_failure_reason(reason):
    if not reason or not reason.startswith(_CPU_FAILURE_PREFIX):
        return False
    try:
        code = int(reason[len(_CPU_FAILURE_PREFIX) :])
    except ValueError:
        return False
    return code < 0 or (code & 0xFFFFFFFF) >= 0xC0000000


def _is_transient_startup_failure(reason):
    return reason == "it did not finish starting up"


def _recover_missing_tools(missing, bin_dir, progress_factory=None):
    system = platform.system()
    system_keyword = _OS_KEYWORDS.get(system)

    if system_keyword is None:
        logger.warning("Unsupported platform %r for tool download.", system)
        return {}

    try:
        bin_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("Cannot create %s (%s), skipping tool download.", bin_dir, exc)
        return {}

    recovered = {}

    for name in missing:
        repo = TOOL_RELEASE_REPOS.get(name)

        if repo is None:
            continue

        logger.info("Looking up %s on the %s nightly release...", name, repo)
        asset = _fetch_release_asset(repo, system_keyword, _asset_prefix_for(name))

        if asset is None:
            continue

        url, algo, expected_hash, expected_size = asset
        try:
            fd, temp_name = tempfile.mkstemp(prefix=f".{name}-download-", dir=bin_dir)
            os.close(fd)
        except OSError as exc:
            logger.warning("Cannot create a temporary download file (%s).", exc)
            continue
        temp_archive = Path(temp_name)
        members = _tool_bundle_members(name, system)
        extracted_paths = []

        try:
            logger.info("Downloading %s...", Path(url).name)

            if not _download_verified(
                url,
                algo,
                expected_hash,
                expected_size,
                temp_archive,
                progress_factory,
            ):
                continue

            logger.info("Checksum verified, extracting the tool...")
            extract_failed = False
            for filename in members:
                destination = bin_dir / filename
                extracted = _extract_tool(temp_archive, filename, destination)
                if extracted is False:
                    logger.warning(
                        "The %s nightly bundle did not contain %s.", repo, filename
                    )
                    extract_failed = True
                    break
                if extracted is None:
                    logger.warning(
                        "Could not extract %s from the %s nightly bundle.",
                        filename,
                        repo,
                    )
                    extract_failed = True
                    break
                extracted_paths.append(destination)
            if extract_failed:
                for path in extracted_paths:
                    _unlink_quiet(path)
                continue
        finally:
            _unlink_quiet(temp_archive)

        tool_path = bin_dir / members[0]
        filename = members[0]

        try:
            os.chmod(tool_path, tool_path.stat().st_mode | stat.S_IEXEC)
        except OSError:
            pass

        logger.info("Checking that %s runs on this CPU...", filename)
        failure = _startup_failure(tool_path, name)

        if failure:
            if _is_transient_startup_failure(failure):
                logger.warning(
                    "%s was downloaded but the startup check did not complete (%s). "
                    "The file was kept for the next run.",
                    filename,
                    failure,
                )
                continue
            removal_error = None
            for path in extracted_paths:
                try:
                    path.unlink(missing_ok=True)
                except OSError as exc:
                    if removal_error is None:
                        removal_error = exc
            if _is_cpu_failure_reason(failure):
                if removal_error is None:
                    logger.warning(
                        "%s was downloaded but would not run on this CPU and was removed. "
                        "It may need a newer processor (AVX2). Use the manual path option instead.",
                        filename,
                    )
                else:
                    logger.warning(
                        "%s was downloaded but would not run on this CPU and could not be removed (%s). "
                        "It may need a newer processor (AVX2). Use the manual path option instead.",
                        filename,
                        removal_error,
                    )
            elif removal_error is None:
                logger.warning(
                    "%s was downloaded but failed its startup check (%s) and was removed. "
                    "Use the manual path option instead.",
                    filename,
                    failure,
                )
            else:
                logger.warning(
                    "%s was downloaded but failed its startup check (%s) and could not be removed (%s). "
                    "Use the manual path option instead.",
                    filename,
                    failure,
                    removal_error,
                )
            continue

        recovered[name] = str(tool_path)
        logger.info("Installed %s successfully.", filename)

    return recovered


def prepare_executables(exec_paths):
    system = platform.system()
    if system not in ("Linux", "Darwin"):
        return

    for name, executable_path in exec_paths.items():
        try:
            path = Path(executable_path)
            os.chmod(path, path.stat().st_mode | stat.S_IEXEC)
        except OSError as exc:
            logger.warning(
                "Could not mark %s as executable. If it fails to run, check permissions. Reason: %s",
                name,
                exc,
            )

        if system == "Darwin":
            try:
                run(
                    ["xattr", "-d", "com.apple.quarantine", str(path)],
                    stdout=DEVNULL,
                    stderr=DEVNULL,
                    check=False,
                )
            except OSError as exc:
                logger.warning(
                    "Could not clear the macOS quarantine flag on %s. If macOS refuses to open it, right-click it and choose Open. Reason: %s",
                    name,
                    exc,
                )


def _display_path(path):
    try:
        return path.relative_to(_get_base_dir()).as_posix()
    except ValueError:
        return path.as_posix()


def locate_executables(names=None):
    system = platform.system()
    bin_dir = _get_base_dir() / "resources" / "bin" / system
    bundled_bin_dir = _bundled_bin_dir(system)

    found = {}
    missing = []
    rows = []
    executables = _executables_for(system)
    if names is not None:
        executables = {
            name: filename for name, filename in executables.items() if name in names
        }

    def has_bundle(name, executable_path):
        if not executable_path.is_file():
            return False
        if name == "7z":
            library = executable_path.parent / _sevenzip_library_name(system)
            return library.is_file()
        return True

    for name, filename in executables.items():
        expected_path = bin_dir / filename
        full_path = expected_path
        exists = has_bundle(name, full_path)

        if not exists and bundled_bin_dir is not None:
            bundled_path = bundled_bin_dir / filename
            if has_bundle(name, bundled_path):
                full_path = bundled_path
                exists = True

        rows.append(
            {
                "name": name,
                "path": _display_path(expected_path),
                "found": exists,
            }
        )

        if exists:
            found[name] = str(full_path)
        else:
            missing.append(name)

    return found, missing, rows, bin_dir


def _unusable_on_this_cpu(found):
    reasons = {}

    for name, path in found.items():
        reason = _startup_failure(path, name)

        if reason is not None:
            reasons[name] = reason

    return reasons


def ensure_executable_paths(names=None):
    found, missing, rows, bin_dir = locate_executables(names=names)

    ui.render_rule("Tool Setup")
    ui.render_tool_status(rows)

    if missing:
        ui.render_missing_tools_panel(missing)
        ui.render_directory_status(bin_dir)
        ui.render_spacer()

        if ui.confirm_continue(
            "Download tools",
            (
                "The missing tools can be downloaded from the project's nightly releases:",
                f"Missing: {', '.join(missing)}",
            ),
        ):
            downloaded = _recover_missing_tools(missing, bin_dir, ui.download_progress)

            if downloaded:
                found.update(downloaded)
                missing = [name for name in missing if name not in downloaded]

    prepare_executables(found)

    unusable = _unusable_on_this_cpu(found)

    if unusable:
        system = platform.system()
        bundled_dir = _bundled_bin_dir(system)
        filenames = _executables_for(system)
        fallbacks = {}
        candidates = {}
        if bundled_dir is not None:
            for name, reason in list(unusable.items()):
                filename = filenames.get(name)
                if filename is None:
                    continue
                bundled_path = bundled_dir / filename
                if not bundled_path.is_file():
                    continue
                current_path = found.get(name)
                if (
                    current_path is not None
                    and Path(current_path).resolve() == bundled_path.resolve()
                ):
                    continue
                candidates[name] = str(bundled_path)
        prepare_executables(candidates)
        for name, bundled_path in candidates.items():
            if _startup_failure(bundled_path, name) is None:
                fallbacks[name] = bundled_path
        if fallbacks:
            found.update(fallbacks)
            for name in fallbacks:
                unusable.pop(name, None)

    if unusable:
        cpu_issues = {
            name: reason
            for name, reason in unusable.items()
            if _is_cpu_failure_reason(reason)
        }
        startup_issues = {
            name: reason
            for name, reason in unusable.items()
            if not _is_cpu_failure_reason(reason)
        }
        if cpu_issues:
            ui.render_cpu_requirement_panel(cpu_issues)
        if startup_issues:
            ui.render_tool_failure_panel(startup_issues)
        missing = missing + [name for name in unusable if name not in missing]
        found = {name: path for name, path in found.items() if name not in unusable}

    if missing:

        def _validate_prompted_path(name, path):
            prepare_executables({name: path})
            return _startup_failure(path, name)

        found.update(
            ui.prompt_absolute_paths(missing, validator=_validate_prompted_path)
        )
        prepare_executables(found)
    else:
        ui.render_spacer()
        ui.render_message(
            "Success! All required tools were found automatically.",
            "success",
        )
        ui.render_spacer()

    return found
