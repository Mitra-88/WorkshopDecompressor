import json
from dataclasses import dataclass
from pathlib import Path

FASTMAD_REPORT_VERSION = 2
SEVENZIP_REPORT_VERSION = 1

_FASTMAD_ENTRY_STATUSES = frozenset({"ok", "bad_name", "write_error"})
_FASTMAD_CRC_STATUSES = frozenset({"match", "mismatch", "unrecorded", "not_checked"})
_SEVENZIP_KINDS = frozenset({"file", "dir", "symlink", "other"})
_SEVENZIP_OPEN_RESULTS = frozenset({"ok", "error"})
_SEVENZIP_ARCHIVE_STATUSES = frozenset({"ok", "warning", "error"})


class ReportError(ValueError):
    pass


@dataclass(frozen=True)
class FastgmadEntry:
    index: int
    path: str
    output: str
    declared_size: int
    written: int
    crc_expected: int | None
    crc_actual: int | None
    crc_status: str
    status: str


@dataclass(frozen=True)
class FastgmadSummary:
    entries: int
    bad_names: int
    crc_checked: int
    crc_mismatch: int


@dataclass(frozen=True)
class FastgmadReport:
    v: int
    tool: str
    entries: tuple[FastgmadEntry, ...]
    summary: FastgmadSummary


@dataclass(frozen=True)
class SevenzipOpenResult:
    result: str
    hresult: int
    error_flags: tuple[str, ...]
    warning_flags: tuple[str, ...]
    message: str | None


@dataclass(frozen=True)
class SevenzipEntry:
    index: int
    path: str
    output: str | None
    kind: str
    declared_size: int | None
    written: int | None
    crc_expected: int | None
    crc_actual: int | None
    op_code: int
    op_result: str
    write_ok: bool
    reason: str | None
    link_target: str | None


@dataclass(frozen=True)
class SevenzipReport:
    v: int
    tool: str
    library_version: str
    archive: str
    open: SevenzipOpenResult
    entries: tuple[SevenzipEntry, ...]
    archive_status: str


def _mapping(value, where):
    if not isinstance(value, dict):
        raise ReportError(f"{where} must be an object")
    return value


def _require(mapping, key, where):
    if key not in mapping:
        raise ReportError(f"{where} is missing {key!r}")
    return mapping[key]


def _string(mapping, key, where, *, allow_none=False, nonempty=False):
    value = _require(mapping, key, where)
    if value is None and allow_none:
        return None
    if not isinstance(value, str):
        raise ReportError(f"{where}.{key} must be a string")
    if nonempty and not value:
        raise ReportError(f"{where}.{key} must not be empty")
    return value


def _integer(mapping, key, where, *, allow_none=False, minimum=None, maximum=None):
    value = _require(mapping, key, where)
    if value is None and allow_none:
        return None
    if type(value) is not int:
        raise ReportError(f"{where}.{key} must be an integer")
    if minimum is not None and value < minimum:
        raise ReportError(f"{where}.{key} must be at least {minimum}")
    if maximum is not None and value > maximum:
        raise ReportError(f"{where}.{key} must be at most {maximum}")
    return value


def _boolean(mapping, key, where):
    value = _require(mapping, key, where)
    if type(value) is not bool:
        raise ReportError(f"{where}.{key} must be a boolean")
    return value


def _string_list(mapping, key, where):
    value = _require(mapping, key, where)
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ReportError(f"{where}.{key} must be a list of strings")
    return tuple(value)


def _choice(value, allowed, where):
    if value not in allowed:
        raise ReportError(f"{where} has unsupported value {value!r}")
    return value


def _read_json(path):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ReportError(f"Could not read report {path}: {exc}") from exc
    except UnicodeError as exc:
        raise ReportError(f"Report {path} is not valid UTF-8: {exc}") from exc
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ReportError(f"Report {path} is not valid JSON: {exc}") from exc


def load_fastgmad_report(path):
    data = _mapping(_read_json(path), "report")
    version = _integer(data, "v", "report")
    if version != FASTMAD_REPORT_VERSION:
        raise ReportError(f"Unsupported fastgmad report version {version}")
    tool = _string(data, "tool", "report")
    if tool != "fastgmad":
        raise ReportError(f"Unexpected report tool {tool!r}")
    raw_entries = _require(data, "entries", "report")
    if not isinstance(raw_entries, list):
        raise ReportError("report.entries must be a list")
    entries = []
    for position, raw in enumerate(raw_entries):
        where = f"report.entries[{position}]"
        entry = _mapping(raw, where)
        entries.append(
            FastgmadEntry(
                index=_integer(entry, "index", where, minimum=0),
                path=_string(entry, "path", where),
                output=_string(entry, "output", where),
                declared_size=_integer(entry, "declared_size", where, minimum=0),
                written=_integer(entry, "written", where, minimum=0),
                crc_expected=_integer(
                    entry,
                    "crc_expected",
                    where,
                    allow_none=True,
                    minimum=0,
                    maximum=0xFFFFFFFF,
                ),
                crc_actual=_integer(
                    entry,
                    "crc_actual",
                    where,
                    allow_none=True,
                    minimum=0,
                    maximum=0xFFFFFFFF,
                ),
                crc_status=_choice(
                    _string(entry, "crc_status", where),
                    _FASTMAD_CRC_STATUSES,
                    f"{where}.crc_status",
                ),
                status=_choice(
                    _string(entry, "status", where),
                    _FASTMAD_ENTRY_STATUSES,
                    f"{where}.status",
                ),
            )
        )
    raw_summary = _mapping(_require(data, "summary", "report"), "report.summary")
    summary = FastgmadSummary(
        entries=_integer(raw_summary, "entries", "report.summary", minimum=0),
        bad_names=_integer(raw_summary, "bad_names", "report.summary", minimum=0),
        crc_checked=_integer(raw_summary, "crc_checked", "report.summary", minimum=0),
        crc_mismatch=_integer(raw_summary, "crc_mismatch", "report.summary", minimum=0),
    )
    return FastgmadReport(v=version, tool=tool, entries=tuple(entries), summary=summary)


def _load_sevenzip_open(raw):
    where = "report.open"
    data = _mapping(raw, where)
    return SevenzipOpenResult(
        result=_choice(
            _string(data, "result", where), _SEVENZIP_OPEN_RESULTS, f"{where}.result"
        ),
        hresult=_integer(data, "hresult", where),
        error_flags=_string_list(data, "error_flags", where),
        warning_flags=_string_list(data, "warning_flags", where),
        message=_string(data, "message", where, allow_none=True),
    )


def _load_sevenzip_entry(raw, position):
    where = f"report.entries[{position}]"
    entry = _mapping(raw, where)
    return SevenzipEntry(
        index=_integer(entry, "index", where, minimum=0),
        path=_string(entry, "path", where),
        output=_string(entry, "output", where, allow_none=True),
        kind=_choice(_string(entry, "kind", where), _SEVENZIP_KINDS, f"{where}.kind"),
        declared_size=_integer(
            entry, "declared_size", where, allow_none=True, minimum=0
        ),
        written=_integer(entry, "written", where, allow_none=True, minimum=0),
        crc_expected=_integer(
            entry, "crc_expected", where, allow_none=True, minimum=0, maximum=0xFFFFFFFF
        ),
        crc_actual=_integer(
            entry, "crc_actual", where, allow_none=True, minimum=0, maximum=0xFFFFFFFF
        ),
        op_code=_integer(entry, "op_code", where),
        op_result=_string(entry, "op_result", where, nonempty=True),
        write_ok=_boolean(entry, "write_ok", where),
        reason=_string(entry, "reason", where, allow_none=True),
        link_target=_string(entry, "link_target", where, allow_none=True),
    )


def load_7zbridge_report(path):
    data = _mapping(_read_json(path), "report")
    version = _integer(data, "v", "report")
    if version != SEVENZIP_REPORT_VERSION:
        raise ReportError(f"Unsupported 7zbridge report version {version}")
    tool = _string(data, "tool", "report")
    if tool != "7zbridge":
        raise ReportError(f"Unexpected report tool {tool!r}")
    raw_entries = _require(data, "entries", "report")
    if not isinstance(raw_entries, list):
        raise ReportError("report.entries must be a list")
    return SevenzipReport(
        v=version,
        tool=tool,
        library_version=_string(data, "library_version", "report", nonempty=True),
        archive=_string(data, "archive", "report"),
        open=_load_sevenzip_open(_require(data, "open", "report")),
        entries=tuple(
            _load_sevenzip_entry(raw, position)
            for position, raw in enumerate(raw_entries)
        ),
        archive_status=_choice(
            _string(data, "archive_status", "report"),
            _SEVENZIP_ARCHIVE_STATUSES,
            "report.archive_status",
        ),
    )
