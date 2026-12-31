from dataclasses import dataclass
from pathlib import Path

MAX_HEADER_STRING = 8 * 1024 * 1024
MAX_ENTRY_NAME = 64 * 1024
MAX_ENTRIES = 1_000_000
GMA_VERSIONS = range(1, 4)


class GmaIndexError(ValueError):
    pass


@dataclass(frozen=True)
class GmaFile:
    path: str
    size: int
    crc: int


@dataclass(frozen=True)
class GmaManifest:
    version: int
    entries: tuple[GmaFile, ...]


def _read_exact(handle, count, what):
    data = handle.read(count)
    if len(data) != count:
        raise GmaIndexError(f"GMA is truncated while {what}")
    return data


def _skip(handle, count, what):
    _read_exact(handle, count, what)


def _read_u32(handle, what):
    return int.from_bytes(_read_exact(handle, 4, what), "little")


def _read_u64(handle, what):
    return int.from_bytes(_read_exact(handle, 8, what), "little")


def _read_nul(handle, limit, what):
    data = bytearray()
    while True:
        chunk = handle.read(1)
        if not chunk:
            raise GmaIndexError(f"GMA is truncated while {what}")
        if chunk == b"\x00":
            return bytes(data)
        data += chunk
        if len(data) > limit:
            raise GmaIndexError(f"GMA {what} is too long")


def read_gma_manifest(path):
    path = Path(path)
    try:
        with open(path, "rb") as handle:
            if handle.read(4) != b"GMAD":
                raise GmaIndexError("GMA has bad magic bytes")
            version = _read_exact(handle, 1, "reading the version")[0]
            if version not in GMA_VERSIONS:
                raise GmaIndexError(f"Unsupported GMA version {version}")
            _skip(handle, 16, "reading the header identifiers")
            if version > 1:
                while _read_nul(handle, MAX_HEADER_STRING, "required content"):
                    pass
            _read_nul(handle, MAX_HEADER_STRING, "addon title")
            _read_nul(handle, MAX_HEADER_STRING, "addon description")
            _read_nul(handle, MAX_HEADER_STRING, "addon author")
            _skip(handle, 4, "reading the addon version")

            entries = []
            total_size = 0
            while True:
                file_id = _read_u32(handle, "reading the file index")
                if file_id == 0:
                    break
                if len(entries) >= MAX_ENTRIES:
                    raise GmaIndexError("GMA file index has too many entries")
                raw_name = _read_nul(handle, MAX_ENTRY_NAME, "reading an entry name")
                size = _read_u64(handle, "reading an entry size")
                crc = _read_u32(handle, "reading an entry checksum")
                entries.append(
                    GmaFile(
                        path=raw_name.decode("utf-8", errors="replace"),
                        size=size,
                        crc=crc,
                    )
                )
                total_size += size

            data_start = handle.tell()
            file_size = path.stat().st_size
            if data_start + total_size > file_size:
                raise GmaIndexError(
                    "GMA payload is truncated: index declares more data than the file contains"
                )
            return GmaManifest(version=version, entries=tuple(entries))
    except OSError as exc:
        raise GmaIndexError(f"Could not read GMA file {path}: {exc}") from exc
