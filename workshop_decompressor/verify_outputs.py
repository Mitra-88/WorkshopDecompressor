import os
import platform
import zlib
from dataclasses import dataclass, field
from pathlib import Path

_SUPPORTED_SEVENZIP_KINDS = frozenset({"file", "dir", "symlink"})


def _check_cancelled():
    from .utils import _check_cancelled as check_cancelled

    check_cancelled()


@dataclass(frozen=True)
class Problem:
    code: str
    entry: int | None
    message: str


@dataclass
class VerificationResult:
    failures: list[Problem] = field(default_factory=list)
    warnings: list[Problem] = field(default_factory=list)


@dataclass(frozen=True)
class _Expected:
    index: int | None
    output: str
    kind: str
    size: int | None
    crc_expected: int | None = None
    crc_actual: int | None = None
    crc_status: str | None = None
    link_target: str | None = None


def crc32_file(path):
    digest = 0
    with open(path, "rb") as handle:
        while chunk := handle.read(1024 * 1024):
            _check_cancelled()
            digest = zlib.crc32(chunk, digest)
    return digest & 0xFFFFFFFF


def _relative_key(relative):
    return os.path.normcase(relative)


def _validate_relative_path(value):
    if not isinstance(value, str) or not value:
        return None
    if "\x00" in value:
        return None
    if platform.system() == "Windows":
        if "\\" in value:
            return None
        if len(value) >= 2 and value[1] == ":" and value[0].isalpha():
            return None
    if value.startswith("/"):
        return None
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return value


def _is_link_entry(entry):
    try:
        if entry.is_symlink():
            return True
        is_junction = getattr(entry, "is_junction", None)
        return bool(is_junction and is_junction())
    except OSError:
        return False


def _walk_actual(root):
    actual = {}
    pending = [(root, "")]
    while pending:
        _check_cancelled()
        directory, prefix = pending.pop()
        entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        for entry in entries:
            _check_cancelled()
            relative = f"{prefix}/{entry.name}" if prefix else entry.name
            path = Path(entry.path)
            if _is_link_entry(entry):
                kind = "symlink"
            else:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        kind = "dir"
                    elif entry.is_file(follow_symlinks=False):
                        kind = "file"
                    else:
                        kind = "other"
                except OSError:
                    kind = "other"
            actual[_relative_key(relative)] = (relative, kind, path)
            if kind == "dir":
                pending.append((path, relative))
    return actual


def _symlink_is_safe(output_root, parent, target):
    if not target or "\x00" in target:
        return False
    windows = platform.system() == "Windows"
    if target.startswith("/") or (windows and target.startswith("\\")):
        return False
    target_path = Path(target)
    if target_path.is_absolute() or (windows and target_path.drive):
        return False
    try:
        resolved = (parent / target_path).resolve(strict=False)
        return resolved.is_relative_to(output_root.resolve(strict=False))
    except OSError, ValueError:
        return False


def _check_gma_crc(item, disk_crc, result):
    if item.crc_expected is not None:
        if disk_crc != item.crc_expected:
            if item.crc_status == "mismatch" and (
                item.crc_actual is None or item.crc_actual == disk_crc
            ):
                result.warnings.append(
                    Problem(
                        "crc_mismatch",
                        item.index,
                        f"{item.output} does not match its stored checksum",
                    )
                )
            else:
                result.failures.append(
                    Problem(
                        "verification_mismatch",
                        item.index,
                        f"{item.output} does not match the expected checksum",
                    )
                )
        elif item.crc_status == "mismatch":
            result.failures.append(
                Problem(
                    "verification_mismatch",
                    item.index,
                    f"{item.output} matches the expected checksum but the report says mismatch",
                )
            )
    if item.crc_actual is not None and disk_crc != item.crc_actual:
        result.failures.append(
            Problem(
                "verification_mismatch",
                item.index,
                f"{item.output} does not match the checksum recorded while writing",
            )
        )


def _check_archive_crc(item, disk_crc, result):
    if item.crc_expected is not None and disk_crc != item.crc_expected:
        result.failures.append(
            Problem(
                "crc_mismatch",
                item.index,
                f"{item.output} does not match its stored checksum",
            )
        )
    if item.crc_actual is not None and disk_crc != item.crc_actual:
        result.failures.append(
            Problem(
                "verification_mismatch",
                item.index,
                f"{item.output} does not match the checksum recorded while writing",
            )
        )


def _add_parent_dirs(relative, allowed, expected_by_key, result):
    parts = relative.split("/")
    for count in range(1, len(parts)):
        parent = "/".join(parts[:count])
        key = _relative_key(parent)
        if key in expected_by_key:
            parent_item = expected_by_key[key][1]
            if parent_item.kind != "dir":
                result.failures.append(
                    Problem(
                        "conflicting_output_paths",
                        parent_item.index,
                        f"{parent} is both a file and a parent directory",
                    )
                )
        elif key in allowed:
            if allowed[key][1] != "dir":
                result.failures.append(
                    Problem(
                        "conflicting_output_paths",
                        None,
                        f"{parent} is both a file and a parent directory",
                    )
                )
        else:
            allowed[key] = (parent, "dir")


def _audit_tree(
    expected,
    output_dir,
    generated,
    result,
    *,
    allow_duplicates,
    crc_check,
):
    output_root = Path(output_dir)
    if not output_root.is_dir():
        result.failures.append(
            Problem(
                "missing_output_root",
                None,
                f"Output folder does not exist: {output_root}",
            )
        )
        return

    expected_by_key = {}
    for item in expected:
        _check_cancelled()
        relative = _validate_relative_path(item.output)
        if relative is None:
            result.failures.append(
                Problem(
                    "invalid_output_path",
                    item.index,
                    f"Unsafe output path: {item.output!r}",
                )
            )
            continue
        key = _relative_key(relative)
        if key in expected_by_key and not allow_duplicates:
            result.failures.append(
                Problem(
                    "duplicate_output_path",
                    item.index,
                    f"Output path is listed more than once: {relative}",
                )
            )
        expected_by_key[key] = (relative, item)

    allowed = {
        key: (relative, item.kind) for key, (relative, item) in expected_by_key.items()
    }
    for relative, item in list(expected_by_key.values()):
        _add_parent_dirs(relative, allowed, expected_by_key, result)

    for generated_path in generated:
        _check_cancelled()
        relative = _validate_relative_path(generated_path)
        if relative is None:
            result.failures.append(
                Problem(
                    "invalid_output_path",
                    None,
                    f"Unsafe generated path: {generated_path!r}",
                )
            )
            continue
        key = _relative_key(relative)
        if key not in expected_by_key and key not in allowed:
            allowed[key] = (relative, "file")
        elif key in expected_by_key and expected_by_key[key][1].kind == "dir":
            result.failures.append(
                Problem(
                    "conflicting_output_paths",
                    expected_by_key[key][1].index,
                    f"{relative} is both a generated file and a directory",
                )
            )
        _add_parent_dirs(relative, allowed, expected_by_key, result)

    try:
        actual = _walk_actual(output_root)
    except OSError as exc:
        result.failures.append(
            Problem("output_scan_failed", None, f"Could not scan output: {exc}")
        )
        return

    for key, (relative, kind, _path) in actual.items():
        _check_cancelled()
        if key not in allowed:
            result.failures.append(
                Problem(
                    "unexpected_output",
                    None,
                    f"Unexpected output: {relative}",
                )
            )
            continue
        expected_kind = allowed[key][1]
        if kind != expected_kind:
            item = expected_by_key.get(key)
            result.failures.append(
                Problem(
                    "type_mismatch",
                    item[1].index if item else None,
                    f"{relative} is a {kind}, expected {expected_kind}",
                )
            )

    for key, (relative, item) in expected_by_key.items():
        _check_cancelled()
        found = actual.get(key)
        if found is None:
            result.failures.append(
                Problem("missing_output", item.index, f"Missing output: {relative}")
            )
            continue
        _actual_relative, actual_kind, path = found
        if actual_kind != item.kind:
            continue
        if item.kind == "file":
            if item.size is not None:
                try:
                    actual_size = path.lstat().st_size
                except OSError as exc:
                    result.failures.append(
                        Problem(
                            "unreadable_output",
                            item.index,
                            f"Could not inspect {relative}: {exc}",
                        )
                    )
                    continue
                if actual_size != item.size:
                    result.failures.append(
                        Problem(
                            "size_mismatch",
                            item.index,
                            f"{relative} is {actual_size} bytes, expected {item.size}",
                        )
                    )
            if item.crc_expected is not None or item.crc_actual is not None:
                try:
                    disk_crc = crc32_file(path)
                except OSError as exc:
                    result.failures.append(
                        Problem(
                            "unreadable_output",
                            item.index,
                            f"Could not read {relative}: {exc}",
                        )
                    )
                    continue
                crc_check(item, disk_crc, result)
        elif item.kind == "symlink":
            try:
                target = os.readlink(path)
            except OSError as exc:
                result.failures.append(
                    Problem(
                        "unreadable_output",
                        item.index,
                        f"Could not read symlink {relative}: {exc}",
                    )
                )
                continue
            if item.link_target is None:
                result.failures.append(
                    Problem(
                        "symlink_target_mismatch",
                        item.index,
                        f"{relative} has no reported symlink target",
                    )
                )
            elif target != item.link_target:
                result.failures.append(
                    Problem(
                        "symlink_target_mismatch",
                        item.index,
                        f"{relative} points to {target!r}, expected {item.link_target!r}",
                    )
                )
            if not _symlink_is_safe(output_root, path.parent, target):
                result.failures.append(
                    Problem(
                        "unsafe_symlink",
                        item.index,
                        f"{relative} points outside the output folder: {target!r}",
                    )
                )


def audit_gma_output(report, manifest, output_dir):
    result = VerificationResult()
    entries = report.entries

    if len(entries) != len(manifest.entries):
        result.failures.append(
            Problem(
                "report_inconsistent",
                None,
                f"Report has {len(entries)} entries, manifest has {len(manifest.entries)}",
            )
        )
    indexes = [entry.index for entry in entries]
    if sorted(indexes) != list(range(len(entries))):
        result.failures.append(
            Problem(
                "report_inconsistent",
                None,
                "Entry indexes are not unique and sequential",
            )
        )
    summary = report.summary
    counts = {
        "entries": len(entries),
        "bad_names": sum(1 for entry in entries if entry.status == "bad_name"),
        "crc_checked": sum(1 for entry in entries if entry.crc_expected is not None),
        "crc_mismatch": sum(1 for entry in entries if entry.crc_status == "mismatch"),
    }
    for field_name, expected_count in counts.items():
        actual_count = getattr(summary, field_name)
        if actual_count != expected_count:
            result.failures.append(
                Problem(
                    "report_inconsistent",
                    None,
                    f"Summary {field_name} is {actual_count}, entries say {expected_count}",
                )
            )

    expected_items = []
    for entry in entries:
        if entry.index < len(manifest.entries):
            manifest_entry = manifest.entries[entry.index]
            manifest_crc = manifest_entry.crc or None
            if (
                entry.path != manifest_entry.path
                or entry.declared_size != manifest_entry.size
                or entry.crc_expected != manifest_crc
            ):
                result.failures.append(
                    Problem(
                        "manifest_mismatch",
                        entry.index,
                        "Report entry does not match the GMA index",
                    )
                )
        if entry.status == "write_error":
            result.failures.append(
                Problem(
                    "write_error",
                    entry.index,
                    f"Could not write {entry.path}",
                )
            )
            continue
        if entry.status == "bad_name":
            result.warnings.append(
                Problem(
                    "bad_name",
                    entry.index,
                    f"Entry {entry.path!r} was redirected to {entry.output}",
                )
            )
        if entry.written != entry.declared_size:
            result.failures.append(
                Problem(
                    "report_inconsistent",
                    entry.index,
                    f"Entry {entry.path!r} wrote {entry.written} of {entry.declared_size} bytes",
                )
            )
        if entry.crc_expected is None:
            if entry.crc_status not in ("unrecorded", "not_checked"):
                result.failures.append(
                    Problem(
                        "report_inconsistent",
                        entry.index,
                        "Entry has no stored checksum but reports a checked status",
                    )
                )
        elif entry.crc_status not in ("match", "mismatch"):
            result.failures.append(
                Problem(
                    "report_inconsistent",
                    entry.index,
                    "Entry has a stored checksum but reports it was not checked",
                )
            )
        if entry.crc_status == "match" and entry.crc_actual != entry.crc_expected:
            result.failures.append(
                Problem(
                    "report_inconsistent",
                    entry.index,
                    "Entry reports a matching checksum with a different actual value",
                )
            )
        expected_items.append(
            _Expected(
                index=entry.index,
                output=entry.output,
                kind="file",
                size=entry.declared_size,
                crc_expected=entry.crc_expected,
                crc_actual=entry.crc_actual,
                crc_status=entry.crc_status,
            )
        )

    _audit_tree(
        expected_items,
        output_dir,
        ("addon.json",),
        result,
        allow_duplicates=False,
        crc_check=_check_gma_crc,
    )
    return result


def audit_archive_output(report, output_dir, *, generated=()):
    result = VerificationResult()
    open_result = report.open
    if open_result.result != "ok":
        result.failures.append(
            Problem(
                "open_error",
                None,
                open_result.message or "The archive could not be opened",
            )
        )
    severe_flags = [
        flag for flag in open_result.error_flags if flag != "unexpected_end"
    ]
    if severe_flags:
        result.failures.append(
            Problem(
                "open_error_flags",
                None,
                "Archive open errors: " + ", ".join(severe_flags),
            )
        )
    if "unexpected_end" in open_result.error_flags:
        result.warnings.append(
            Problem(
                "unexpected_end",
                None,
                "Archive headers ended unexpectedly",
            )
        )
    if open_result.warning_flags:
        result.warnings.append(
            Problem(
                "open_warning_flags",
                None,
                "Archive open warnings: " + ", ".join(open_result.warning_flags),
            )
        )
    if report.archive_status == "error":
        result.failures.append(
            Problem("archive_error", None, "Archive extraction reported an error")
        )
    elif report.archive_status == "warning":
        result.warnings.append(
            Problem("archive_warning", None, "Archive extraction reported a warning")
        )

    expected_items = []
    for entry in report.entries:
        if not entry.write_ok:
            result.failures.append(
                Problem(
                    "write_error",
                    entry.index,
                    entry.reason or f"Could not write {entry.path}",
                )
            )
        if entry.op_result == "data_after_end":
            result.failures.append(
                Problem(
                    "data_after_end",
                    entry.index,
                    entry.reason
                    or f"{entry.path} has data after the end of the payload",
                )
            )
        elif entry.op_result == "unexpected_end":
            result.warnings.append(
                Problem(
                    "unexpected_end",
                    entry.index,
                    entry.reason or f"{entry.path} ended unexpectedly",
                )
            )
        elif entry.op_result != "ok":
            result.failures.append(
                Problem(
                    f"operation_{entry.op_result}",
                    entry.index,
                    entry.reason or f"{entry.path} failed with {entry.op_result}",
                )
            )

        if entry.kind not in _SUPPORTED_SEVENZIP_KINDS:
            result.failures.append(
                Problem(
                    "unsupported_entry",
                    entry.index,
                    f"Unsupported entry type {entry.kind!r} for {entry.path}",
                )
            )
            continue
        if entry.output is None:
            result.failures.append(
                Problem(
                    "missing_output",
                    entry.index,
                    f"Entry {entry.path} has no output path",
                )
            )
            continue
        if entry.kind == "file":
            if (
                entry.declared_size is not None
                and entry.written is not None
                and entry.declared_size != entry.written
            ):
                result.failures.append(
                    Problem(
                        "report_inconsistent",
                        entry.index,
                        f"Entry {entry.path} wrote {entry.written} of {entry.declared_size} bytes",
                    )
                )
            size = (
                entry.declared_size
                if entry.declared_size is not None
                else entry.written
            )
        else:
            size = None
        expected_items.append(
            _Expected(
                index=entry.index,
                output=entry.output,
                kind=entry.kind,
                size=size,
                crc_expected=entry.crc_expected,
                crc_actual=entry.crc_actual,
                link_target=entry.link_target,
            )
        )

    _audit_tree(
        expected_items,
        output_dir,
        tuple(generated),
        result,
        allow_duplicates=True,
        crc_check=_check_archive_crc,
    )
    return result
