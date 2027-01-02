import lzma
from dataclasses import dataclass
from pathlib import Path

from .utils import _check_cancelled

_UNKNOWN_SIZE = 0xFFFFFFFFFFFFFFFF
_HEADER_SIZE = 13
_CHUNK_SIZE = 1024 * 1024


class LegacyBinError(RuntimeError):
    pass


@dataclass(frozen=True)
class LegacyBinResult:
    declared_size: int | None
    written_size: int
    trailing_bytes: int


def extract_legacy_bin(source, destination):
    source = Path(source)
    destination = Path(destination)
    source_size = source.stat().st_size
    with open(source, "rb") as src, open(destination, "wb") as dst:
        header = src.read(_HEADER_SIZE)
        if len(header) != _HEADER_SIZE:
            raise LegacyBinError("The .bin file is not a complete LZMA stream.")
        raw_size = int.from_bytes(header[5:13], "little")
        declared_size = None if raw_size == _UNKNOWN_SIZE else raw_size
        decompressor = lzma.LZMADecompressor(format=lzma.FORMAT_ALONE)
        written = 0
        prefix = bytearray()
        pending = header
        try:
            while True:
                _check_cancelled()
                if pending:
                    data = pending
                    pending = b""
                elif not decompressor.needs_input:
                    data = b""
                else:
                    data = src.read(_CHUNK_SIZE)
                    if not data:
                        break
                output = decompressor.decompress(data, max_length=_CHUNK_SIZE)
                if output:
                    if len(prefix) < 4:
                        prefix.extend(output[: 4 - len(prefix)])
                    dst.write(output)
                    written += len(output)
                if decompressor.eof:
                    break
        except lzma.LZMAError as exc:
            raise LegacyBinError(
                f"The .bin file is not a valid LZMA stream: {exc}"
            ) from exc
        if not decompressor.eof:
            raise LegacyBinError("The .bin file is truncated.")
        trailing = len(decompressor.unused_data) + (source_size - src.tell())
    if declared_size is not None and written != declared_size:
        raise LegacyBinError(
            f"The .bin file declared {declared_size} bytes but produced {written}."
        )
    if bytes(prefix) != b"GMAD":
        raise LegacyBinError("The decompressed .bin file is not a GMA addon.")
    return LegacyBinResult(
        declared_size=declared_size,
        written_size=written,
        trailing_bytes=trailing,
    )
