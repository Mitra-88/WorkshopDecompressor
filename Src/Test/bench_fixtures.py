"""Deterministic fixtures, cache manifests and output validation for benchmarks.

Fixtures are compiled from frozen recipes. Payload bytes come from SHAKE256
streams, GMA entries carry real CRC32 values, tar/gzip/GMA metadata is fixed,
and 7zz-built containers use fixed staging mtimes and relative member names.
Archive container bytes are scoped to the exact 7zz toolchain.
"""

import copy
import gzip
import hashlib
import io
import json
import lzma
import os
import platform
import random
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import zlib
from collections import Counter, defaultdict
from functools import cache
from pathlib import Path

SCHEMA_VERSION = 1
RECIPE_VERSION = 1

TEST_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TEST_DIR.parent.parent

QUICK_WORKLOADS = (
    "archive_single_7z",
    "mix_4_0_2",
    "mix_0_2_6",
    "mix_1_1_8",
)

FULL_WORKLOADS = (
    "volume",
    "fastgmad_single",
    "fastgmad_multi",
    "archive_single_7z",
    "archive_multi_7z",
    "archive_standalone_xz",
    "archive_standalone_bz2",
    "archive_single_thread",
    "archive_mixed",
    "mix_4_0_2",
    "mix_0_2_6",
    "mix_0_4_10",
    "mix_2_2_10",
    "mix_4_2_6",
    "mix_4_4_4",
    "mix_1_1_8",
)

_ADDON_WORKLOADS = frozenset(("volume", "fastgmad_single", "fastgmad_multi"))

_MIXES = {
    "archive_multi_7z": (4, 0, 0),
    "archive_mixed": (4, 0, 10),
    "mix_4_0_2": (4, 0, 2),
    "mix_0_2_6": (0, 2, 6),
    "mix_0_4_10": (0, 4, 10),
    "mix_2_2_10": (2, 2, 10),
    "mix_4_2_6": (4, 2, 6),
    "mix_4_4_4": (4, 4, 4),
    "mix_1_1_8": (1, 1, 8),
}

VOLUME_TOTAL_GMAS = 60
VOLUME_TOTAL_BINS = 15
VOLUME_MIN_SIZE = 400 * 1024
VOLUME_MAX_SIZE = 60 * 1024 * 1024
VOLUME_SEED = 20260924
VOLUME_FILL_BYTES = 64 * 1024
GMA_BLOCK_BYTES = 1024 * 1024
SINGLE_INSTANCES = 8
SINGLE_BYTES = 512 * GMA_BLOCK_BYTES
MULTI_INSTANCES = 4
MULTI_ENTRIES = 4096
MULTI_ENTRY_BYTES = 256 * 1024
PLAIN_BYTES = 64 * 1024 * 1024
SEMIRAND_BYTES = 128 * 1024 * 1024
FIXED_MTIME = 946684800
LEGACY_BIN_TRAILER = b"WD-TRAILING-DATA"

_ZERO_CHUNK = b"\x00" * GMA_BLOCK_BYTES
_CHUNK = 1024 * 1024
_TRANSLATE_4BIT = bytes((value & 0x0F) | 0x40 for value in range(256))
_EMPTY_DESCRIPTION = b"{}"
_VOLUME_TITLE = b"Volume Test Addon"
_VOLUME_AUTHOR = b"tester"
_BENCH_TITLE = b"Bench Addon"
_BENCH_AUTHOR = b"author"

_ARTIFACT_RECIPES = {
    "volume_gmas": {"recipe": "gma.volume", "tool": "python"},
    "legacy_bins": {"recipe": "lzma.legacy_bin", "tool": "python"},
    "gma_single_big": {"recipe": "gma.single_big", "tool": "python"},
    "gma_multi_big": {"recipe": "gma.multi_big", "tool": "python"},
    "archive_wide_7z": {"recipe": "archive.7z.lzma2_128m", "tool": "seven_zip"},
    "archive_standalone_xz": {"recipe": "archive.xz.lzma2_128m", "tool": "seven_zip"},
    "archive_standalone_bz2": {"recipe": "archive.bz2.128m", "tool": "seven_zip"},
    "archive_plain_tar_gz": {"recipe": "archive.tar_gz.64m", "tool": "python"},
}

_KNOWN_ARTIFACT_META = {}
_KNOWN_FIXTURE_MANIFESTS = {}
_FALLBACK_META = {}


class FixtureError(RuntimeError):
    """Raised when fixture generation, caching or validation cannot proceed."""


# ---------------------------------------------------------------------------
# Hashing and deterministic payload primitives


def _canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _hash_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _zeros_crc32(size):
    crc = 0
    remaining = size
    while remaining > 0:
        count = min(remaining, len(_ZERO_CHUNK))
        chunk = _ZERO_CHUNK if count == len(_ZERO_CHUNK) else _ZERO_CHUNK[:count]
        crc = zlib.crc32(chunk, crc)
        remaining -= count
    return crc & 0xFFFFFFFF


def _zeros_sha256(size):
    digest = hashlib.sha256()
    remaining = size
    while remaining > 0:
        count = min(remaining, len(_ZERO_CHUNK))
        chunk = _ZERO_CHUNK if count == len(_ZERO_CHUNK) else _ZERO_CHUNK[:count]
        digest.update(chunk)
        remaining -= count
    return digest.hexdigest()


def _volume_sizes_tuple():
    rng = random.Random(VOLUME_SEED)
    total = VOLUME_TOTAL_GMAS + VOLUME_TOTAL_BINS
    return tuple(
        int(VOLUME_MIN_SIZE + (VOLUME_MAX_SIZE - VOLUME_MIN_SIZE) * rng.random() ** 4)
        for _ in range(total)
    )


_VOLUME_SIZES = _volume_sizes_tuple()


def volume_sizes():
    """Return the 60 GMA sizes followed by the 15 legacy inner sizes."""
    return list(_VOLUME_SIZES)


def _volume_fill_seed(index):
    return f"wd-fixture|volume|gma|{index:03d}|v1".encode()


def _volume_fill(index, size):
    count = min(size, VOLUME_FILL_BYTES)
    if count <= 0:
        return b""
    return hashlib.shake_256(_volume_fill_seed(index)).digest(count)


def _semirand_bytes():
    raw = hashlib.shake_256(b"wd-fixture|semirand|v1").digest(SEMIRAND_BYTES)
    return raw.translate(_TRANSLATE_4BIT)


@cache
def _semirand_sha256():
    return hashlib.sha256(_semirand_bytes()).hexdigest()


def _plain_bytes():
    return hashlib.shake_256(b"wd-fixture|plain64|v1").digest(PLAIN_BYTES)


@cache
def _plain_sha256():
    return hashlib.sha256(_plain_bytes()).hexdigest()


@cache
def _gma_block():
    return hashlib.shake_256(b"wd-fixture|gma-block|v1").digest(GMA_BLOCK_BYTES)


# ---------------------------------------------------------------------------
# GMA construction


def gma_header(title, author, entries, description=_EMPTY_DESCRIPTION):
    """Build a GMA v3 header for (name, size, crc) entries."""
    header = bytearray(
        b"GMAD"
        + bytes([3])
        + (0).to_bytes(8, "little")
        + (0).to_bytes(8, "little")
        + b"\x00"
    )
    header += title + b"\x00" + description + b"\x00" + author + b"\x00"
    header += (1).to_bytes(4, "little")
    for number, (name, size, crc) in enumerate(entries, 1):
        header += number.to_bytes(4, "little")
        header += name.encode("utf-8") + b"\x00"
        header += size.to_bytes(8, "little")
        header += (crc & 0xFFFFFFFF).to_bytes(4, "little")
    header += (0).to_bytes(4, "little")
    return bytes(header)


def _write_single_entry_gma(path, title, author, entry_name, size, fill):
    remaining = size - len(fill)
    if fill:
        crc = _crc32_fill_and_zeros(fill, remaining)
    else:
        crc = _zeros_crc32(remaining)
    header = gma_header(title, author, [(entry_name, size, crc)])
    file_digest = hashlib.sha256()
    payload_digest = hashlib.sha256()
    with open(path, "wb") as handle:
        handle.write(header)
        file_digest.update(header)
        if fill:
            handle.write(fill)
            file_digest.update(fill)
            payload_digest.update(fill)
        remaining = size - len(fill)
        while remaining > 0:
            count = min(remaining, len(_ZERO_CHUNK))
            chunk = _ZERO_CHUNK if count == len(_ZERO_CHUNK) else _ZERO_CHUNK[:count]
            handle.write(chunk)
            file_digest.update(chunk)
            payload_digest.update(chunk)
            remaining -= count
    return file_digest.hexdigest(), crc, payload_digest.hexdigest()


def _crc32_fill_and_zeros(fill, zero_bytes):
    crc = zlib.crc32(fill)
    remaining = zero_bytes
    while remaining > 0:
        count = min(remaining, len(_ZERO_CHUNK))
        chunk = _ZERO_CHUNK if count == len(_ZERO_CHUNK) else _ZERO_CHUNK[:count]
        crc = zlib.crc32(chunk, crc)
        remaining -= count
    return crc & 0xFFFFFFFF


def write_filled_gma_file(path, entry_name, size, seed):
    """Write a deterministic single-entry GMA (SHAKE256 fill then zeros)."""
    path = Path(path)
    fill = hashlib.shake_256(seed).digest(min(size, VOLUME_FILL_BYTES))
    file_sha, _crc, _payload_sha = _write_single_entry_gma(
        path, _VOLUME_TITLE, _VOLUME_AUTHOR, entry_name, size, fill
    )
    return file_sha


def write_volume_gma(path, index, size):
    """Write volume_NNN.gma for one canonical volume index."""
    path = Path(path)
    fill = _volume_fill(index, size)
    file_sha, _crc, _payload_sha = _write_single_entry_gma(
        path,
        _VOLUME_TITLE,
        _VOLUME_AUTHOR,
        f"build/data_{index}.bin",
        size,
        fill,
    )
    return file_sha


def write_legacy_bin(path, index, inner_size):
    """Write legacy_NNN.bin (LZMA-alone GMA plus trailing data)."""
    payload = _legacy_bin_payload(index, inner_size)
    Path(path).write_bytes(payload)
    return hashlib.sha256(payload).hexdigest()


def write_volume_fixture_files(dest):
    """Write the canonical volume fixtures into dest and return expectations."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    total_bytes = 0
    expected_sizes = {}
    for index in range(VOLUME_TOTAL_GMAS):
        size = _VOLUME_SIZES[index]
        path = dest / f"volume_{index:03d}.gma"
        write_volume_gma(path, index, size)
        total_bytes += path.stat().st_size
        expected_sizes[f"data_{index}.bin"] = size
    for index in range(VOLUME_TOTAL_BINS):
        inner_size = _VOLUME_SIZES[VOLUME_TOTAL_GMAS + index]
        path = dest / f"legacy_{index:03d}.bin"
        write_legacy_bin(path, index, inner_size)
        total_bytes += path.stat().st_size
        expected_sizes[f"legacy_{index}.bin"] = inner_size
    return {"total_bytes": total_bytes, "expected_sizes": expected_sizes}


def build_legacy_gma_bytes(entry_name, entry_size):
    """Return a complete zero-payload GMA with a real CRC32 value."""
    crc = _zeros_crc32(entry_size)
    header = gma_header(_VOLUME_TITLE, _VOLUME_AUTHOR, [(entry_name, entry_size, crc)])
    chunks = [header]
    remaining = entry_size
    while remaining > 0:
        count = min(remaining, len(_ZERO_CHUNK))
        chunks.append(_ZERO_CHUNK if count == len(_ZERO_CHUNK) else _ZERO_CHUNK[:count])
        remaining -= count
    return b"".join(chunks)


@cache
def _volume_data_info(index):
    size = _VOLUME_SIZES[index]
    fill = _volume_fill(index, size)
    digest = hashlib.sha256()
    digest.update(fill)
    remaining = size - len(fill)
    while remaining > 0:
        count = min(remaining, len(_ZERO_CHUNK))
        chunk = _ZERO_CHUNK if count == len(_ZERO_CHUNK) else _ZERO_CHUNK[:count]
        digest.update(chunk)
        remaining -= count
    return size, digest.hexdigest()


@cache
def _legacy_inner_meta(index):
    size = _VOLUME_SIZES[VOLUME_TOTAL_GMAS + index]
    entry_name = f"build/legacy_{index}.bin"
    crc = _zeros_crc32(size)
    header = gma_header(_VOLUME_TITLE, _VOLUME_AUTHOR, [(entry_name, size, crc)])
    inner_digest = hashlib.sha256()
    inner_digest.update(header)
    remaining = size
    while remaining > 0:
        count = min(remaining, len(_ZERO_CHUNK))
        chunk = _ZERO_CHUNK if count == len(_ZERO_CHUNK) else _ZERO_CHUNK[:count]
        inner_digest.update(chunk)
        remaining -= count
    return {
        "entry_name": entry_name,
        "size": size,
        "crc": crc,
        "payload_sha256": _zeros_sha256(size),
        "inner_bytes": len(header) + size,
        "inner_sha256": inner_digest.hexdigest(),
    }


def _legacy_inner_gma_files():
    return [
        {
            "name": f"legacy_{index:03d}.gma",
            "bytes": _legacy_inner_meta(index)["inner_bytes"],
            "sha256": _legacy_inner_meta(index)["inner_sha256"],
        }
        for index in range(VOLUME_TOTAL_BINS)
    ]


def _legacy_bin_payload(index, inner_size=None):
    meta = _legacy_inner_meta(index)
    size = meta["size"] if inner_size is None else int(inner_size)
    crc = meta["crc"] if size == meta["size"] else _zeros_crc32(size)
    header = gma_header(
        _VOLUME_TITLE,
        _VOLUME_AUTHOR,
        [(meta["entry_name"], size, crc)],
    )
    compressor = lzma.LZMACompressor(format=lzma.FORMAT_ALONE, preset=1)
    output = bytearray(compressor.compress(header))
    remaining = size
    while remaining > 0:
        count = min(remaining, len(_ZERO_CHUNK))
        chunk = _ZERO_CHUNK if count == len(_ZERO_CHUNK) else _ZERO_CHUNK[:count]
        output += compressor.compress(chunk)
        remaining -= count
    output += compressor.flush()
    output += LEGACY_BIN_TRAILER
    return bytes(output)


@cache
def _single_member_info():
    block = _gma_block()
    digest = hashlib.sha256()
    for _ in range(SINGLE_BYTES // GMA_BLOCK_BYTES):
        digest.update(block)
    return {
        "name": "build/single.bin",
        "bytes": SINGLE_BYTES,
        "sha256": digest.hexdigest(),
    }


@cache
def _multi_member_sha256():
    return hashlib.sha256(_gma_block()[:MULTI_ENTRY_BYTES]).hexdigest()


# ---------------------------------------------------------------------------
# Artifact recipes, builders and expected metadata


def _artifact_file_names(artifact_id):
    if artifact_id == "volume_gmas":
        return tuple(f"volume_{index:03d}.gma" for index in range(VOLUME_TOTAL_GMAS))
    if artifact_id == "legacy_bins":
        return tuple(f"legacy_{index:03d}.bin" for index in range(VOLUME_TOTAL_BINS))
    if artifact_id == "gma_single_big":
        return ("single_big.gma",)
    if artifact_id == "gma_multi_big":
        return ("multi_big.gma",)
    if artifact_id == "archive_wide_7z":
        return ("wide.7z",)
    if artifact_id == "archive_standalone_xz":
        return ("heavy.xz",)
    if artifact_id == "archive_standalone_bz2":
        return ("heavy.bz2",)
    if artifact_id == "archive_plain_tar_gz":
        return ("plain.tar.gz",)
    raise FixtureError(f"unknown fixture artifact: {artifact_id}")


@cache
def _artifact_members(artifact_id):
    if artifact_id == "volume_gmas":
        members = []
        for index in range(VOLUME_TOTAL_GMAS):
            size, sha256 = _volume_data_info(index)
            members.append(
                {"name": f"build/data_{index}.bin", "bytes": size, "sha256": sha256}
            )
        return tuple(tuple(sorted(item.items())) for item in members)
    if artifact_id == "legacy_bins":
        members = []
        for index in range(VOLUME_TOTAL_BINS):
            meta = _legacy_inner_meta(index)
            members.append(
                {
                    "name": meta["entry_name"],
                    "bytes": meta["size"],
                    "sha256": meta["payload_sha256"],
                }
            )
        return tuple(tuple(sorted(item.items())) for item in members)
    if artifact_id == "gma_single_big":
        return (tuple(sorted(_single_member_info().items())),)
    if artifact_id == "gma_multi_big":
        sha256 = _multi_member_sha256()
        return tuple(
            (
                ("bytes", MULTI_ENTRY_BYTES),
                ("name", f"build/f_{index:04d}.bin"),
                ("sha256", sha256),
            )
            for index in range(MULTI_ENTRIES)
        )
    if artifact_id in (
        "archive_wide_7z",
        "archive_standalone_xz",
        "archive_standalone_bz2",
    ):
        return (
            (
                ("bytes", SEMIRAND_BYTES),
                ("name", "payload.bin"),
                ("sha256", _semirand_sha256()),
            ),
        )
    if artifact_id == "archive_plain_tar_gz":
        return (
            (
                ("bytes", PLAIN_BYTES),
                ("name", "data.bin"),
                ("sha256", _plain_sha256()),
            ),
        )
    raise FixtureError(f"unknown fixture artifact: {artifact_id}")


def _members_as_list(artifact_id):
    return [dict(items) for items in _artifact_members(artifact_id)]


def _artifact_spec(artifact_id):
    if artifact_id not in _ARTIFACT_RECIPES:
        raise FixtureError(f"unknown fixture artifact: {artifact_id}")
    recipe = _ARTIFACT_RECIPES[artifact_id]
    return {
        "id": artifact_id,
        "recipe": recipe["recipe"],
        "tool": recipe["tool"],
        "file_names": _artifact_file_names(artifact_id),
    }


@cache
def _artifact_expected_file_bytes(artifact_id):
    if artifact_id == "volume_gmas":
        sizes = {}
        for index in range(VOLUME_TOTAL_GMAS):
            size = _VOLUME_SIZES[index]
            header = gma_header(
                _VOLUME_TITLE, _VOLUME_AUTHOR, [(f"build/data_{index}.bin", size, 0)]
            )
            sizes[f"volume_{index:03d}.gma"] = len(header) + size
        return sizes
    if artifact_id == "gma_single_big":
        header = gma_header(
            _BENCH_TITLE, _BENCH_AUTHOR, [("build/single.bin", SINGLE_BYTES, 0)]
        )
        return {"single_big.gma": len(header) + SINGLE_BYTES}
    if artifact_id == "gma_multi_big":
        entries = [
            (f"build/f_{index:04d}.bin", MULTI_ENTRY_BYTES, 0)
            for index in range(MULTI_ENTRIES)
        ]
        header = gma_header(_BENCH_TITLE, _BENCH_AUTHOR, entries)
        return {"multi_big.gma": len(header) + MULTI_ENTRIES * MULTI_ENTRY_BYTES}
    return {}


def _artifact_estimated_bytes(artifact_id):
    names = _artifact_file_names(artifact_id)
    if artifact_id == "volume_gmas":
        return sum(_artifact_expected_file_bytes(artifact_id).values())
    if artifact_id == "legacy_bins":
        return len(names) * 64 * 1024
    if artifact_id in ("gma_single_big", "gma_multi_big"):
        return sum(_artifact_expected_file_bytes(artifact_id).values())
    if artifact_id == "archive_plain_tar_gz":
        return PLAIN_BYTES + 1024 * 1024
    return SEMIRAND_BYTES


def _artifact_file_estimates(artifact_id):
    names = _artifact_file_names(artifact_id)
    if artifact_id == "volume_gmas":
        return dict(_artifact_expected_file_bytes(artifact_id))
    if artifact_id == "legacy_bins":
        return {name: 64 * 1024 for name in names}
    if artifact_id in ("gma_single_big", "gma_multi_big"):
        return dict(_artifact_expected_file_bytes(artifact_id))
    if artifact_id == "archive_plain_tar_gz":
        return {names[0]: PLAIN_BYTES + 1024 * 1024}
    return {names[0]: SEMIRAND_BYTES}


def _artifact_entry(artifact_id, files, toolchain_key, **extra):
    recipe = _ARTIFACT_RECIPES[artifact_id]
    entry = {
        "id": artifact_id,
        "recipe": recipe["recipe"],
        "recipe_version": RECIPE_VERSION,
        "toolchain_key": toolchain_key,
        "files": files,
        "members": _members_as_list(artifact_id),
    }
    entry.update(extra)
    return entry


def _build_volume_gmas(dest, _seven_info):
    files = []
    for index in range(VOLUME_TOTAL_GMAS):
        name = f"volume_{index:03d}.gma"
        size = _VOLUME_SIZES[index]
        path = Path(dest) / name
        file_sha = write_volume_gma(path, index, size)
        files.append({"name": name, "bytes": path.stat().st_size, "sha256": file_sha})
    return _artifact_entry("volume_gmas", files, _python_toolchain_key())


def _build_legacy_bins(dest, _seven_info):
    files = []
    for index in range(VOLUME_TOTAL_BINS):
        name = f"legacy_{index:03d}.bin"
        path = Path(dest) / name
        payload = _legacy_bin_payload(index)
        path.write_bytes(payload)
        files.append(
            {
                "name": name,
                "bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
            }
        )
    return _artifact_entry(
        "legacy_bins",
        files,
        _python_toolchain_key(),
        inner_gma_files=_legacy_inner_gma_files(),
    )


def _build_gma_single(dest, _seven_info):
    block = _gma_block()
    member = _single_member_info()
    crc = 0
    for _ in range(SINGLE_BYTES // GMA_BLOCK_BYTES):
        crc = zlib.crc32(block, crc)
    header = gma_header(
        _BENCH_TITLE, _BENCH_AUTHOR, [(member["name"], SINGLE_BYTES, crc)]
    )
    path = Path(dest) / "single_big.gma"
    file_digest = hashlib.sha256()
    blocks = SINGLE_BYTES // GMA_BLOCK_BYTES
    with open(path, "wb") as handle:
        handle.write(header)
        file_digest.update(header)
        for _ in range(blocks):
            handle.write(block)
            file_digest.update(block)
    files = [
        {
            "name": path.name,
            "bytes": path.stat().st_size,
            "sha256": file_digest.hexdigest(),
        }
    ]
    return _artifact_entry("gma_single_big", files, _python_toolchain_key())


def _build_gma_multi(dest, _seven_info):
    block = _gma_block()
    piece = block[:MULTI_ENTRY_BYTES]
    crc = zlib.crc32(piece) & 0xFFFFFFFF
    entries = [
        (f"build/f_{index:04d}.bin", MULTI_ENTRY_BYTES, crc)
        for index in range(MULTI_ENTRIES)
    ]
    header = gma_header(_BENCH_TITLE, _BENCH_AUTHOR, entries)
    path = Path(dest) / "multi_big.gma"
    file_digest = hashlib.sha256()
    with open(path, "wb") as handle:
        handle.write(header)
        file_digest.update(header)
        for _ in range(MULTI_ENTRIES):
            handle.write(piece)
            file_digest.update(piece)
    files = [
        {
            "name": path.name,
            "bytes": path.stat().st_size,
            "sha256": file_digest.hexdigest(),
        }
    ]
    return _artifact_entry("gma_multi_big", files, _python_toolchain_key())


_SEVEN_ZIP_FLAGS = {
    "archive_wide_7z": (
        "wide.7z",
        ["-t7z", "-m0=lzma2", "-mx=1", "-mmt=4", "-mtc=off", "-mta=off", "-mtm=off"],
    ),
    "archive_standalone_xz": ("heavy.xz", ["-txz", "-mmt=4", "-mx=1"]),
    "archive_standalone_bz2": ("heavy.bz2", ["-tbzip2", "-mmt=4", "-mx=1"]),
}


def _last_line(text):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:200] if lines else ""


def _build_seven_zip_artifact(artifact_id, dest, seven_info):
    final_name, flags = _SEVEN_ZIP_FLAGS[artifact_id]
    dest = Path(dest)
    work = Path(tempfile.mkdtemp(prefix=f"work-{artifact_id}-", dir=dest.parent))
    try:
        source = work / "payload.bin"
        source.write_bytes(_semirand_bytes())
        os.utime(source, (FIXED_MTIME, FIXED_MTIME))
        command = [seven_info["path"], "a", *flags, final_name, "payload.bin"]
        result = subprocess.run(
            command,
            cwd=work,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )
        produced = work / final_name
        if result.returncode != 0 or not produced.is_file():
            raise FixtureError(
                f"7zz failed to build {final_name} (exit {result.returncode}): "
                f"{_last_line(result.stderr)}"
            )
        target = dest / final_name
        shutil.move(str(produced), str(target))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    files = [
        {
            "name": final_name,
            "bytes": target.stat().st_size,
            "sha256": _hash_file(target),
        }
    ]
    return _artifact_entry(artifact_id, files, seven_info["toolchain_key"])


def _build_plain_tar_gz(dest, _seven_info):
    target = Path(dest) / "plain.tar.gz"
    payload = _plain_bytes()
    member = tarfile.TarInfo("data.bin")
    member.size = len(payload)
    member.mtime = FIXED_MTIME
    member.mode = 0o644
    member.uid = 0
    member.gid = 0
    member.uname = ""
    member.gname = ""
    member.type = tarfile.REGTYPE
    with (
        open(target, "wb") as raw,
        gzip.GzipFile(
            filename="", mode="wb", fileobj=raw, compresslevel=1, mtime=0
        ) as gz,
        tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT) as tar,
    ):
        tar.addfile(member, io.BytesIO(payload))
    files = [
        {
            "name": target.name,
            "bytes": target.stat().st_size,
            "sha256": _hash_file(target),
        }
    ]
    return _artifact_entry("archive_plain_tar_gz", files, _python_toolchain_key())


_BUILDERS = {
    "volume_gmas": _build_volume_gmas,
    "legacy_bins": _build_legacy_bins,
    "gma_single_big": _build_gma_single,
    "gma_multi_big": _build_gma_multi,
    "archive_wide_7z": lambda dest, seven: _build_seven_zip_artifact(
        "archive_wide_7z", dest, seven
    ),
    "archive_standalone_xz": lambda dest, seven: _build_seven_zip_artifact(
        "archive_standalone_xz", dest, seven
    ),
    "archive_standalone_bz2": lambda dest, seven: _build_seven_zip_artifact(
        "archive_standalone_bz2", dest, seven
    ),
    "archive_plain_tar_gz": _build_plain_tar_gz,
}


# ---------------------------------------------------------------------------
# Tool paths and toolchain identity


def _python_toolchain_key():
    return f"python:{platform.python_implementation()}:{platform.python_version()}"


def _tool_path(tool_paths, name):
    if not isinstance(tool_paths, dict):
        return None
    keys = ("seven_zip", "7z") if name == "seven_zip" else (name,)
    for key in keys:
        value = tool_paths.get(key)
        if value:
            return str(value)
    return None


def _default_tool_paths():
    system = platform.system()
    suffix = ".exe" if system == "Windows" else ""
    base = TEST_DIR.parent / "Bin" / system
    return {
        "seven_zip": str(base / f"7zz{suffix}"),
        "fastgmad": str(base / f"fastgmad{suffix}"),
    }


def _seven_zip_info(tool_paths):
    raw = _tool_path(tool_paths, "seven_zip")
    if not raw:
        raise FixtureError("seven_zip tool path is required for archive fixture work")
    path = Path(raw)
    if not path.is_file():
        raise FixtureError(f"seven_zip tool not found: {path.name}")
    digest = _hash_file(path)
    return {"path": str(path), "sha256": digest, "toolchain_key": f"7zz:{digest}"}


def _toolchain_key_for(spec, seven_info):
    if spec["tool"] == "python":
        return _python_toolchain_key()
    if seven_info is None:
        raise FixtureError("seven_zip toolchain metadata is required")
    return seven_info["toolchain_key"]


# ---------------------------------------------------------------------------
# Workload catalogue


def _validate_workload_id(workload_id):
    if not isinstance(workload_id, str) or workload_id not in FULL_WORKLOADS:
        raise ValueError(f"unknown workload: {workload_id!r}")


def _validate_workload_ids(workload_ids):
    if isinstance(workload_ids, str):
        return resolve_workloads(cases=workload_ids)
    if workload_ids is None:
        raise ValueError("workload_ids must not be empty")
    values = list(workload_ids)
    if not values:
        raise ValueError("workload_ids must not be empty")
    seen = set()
    for workload_id in values:
        _validate_workload_id(workload_id)
        if workload_id in seen:
            raise ValueError(f"duplicate workload: {workload_id}")
        seen.add(workload_id)
    return values


def resolve_workloads(profile=None, cases=None):
    """Resolve a profile or explicit comma-separated workload list."""
    if profile is not None and cases is not None:
        raise ValueError("use either profile or cases, not both")
    if profile is not None:
        if profile == "quick":
            return list(QUICK_WORKLOADS)
        if profile == "full":
            return list(FULL_WORKLOADS)
        raise ValueError(f"unknown profile: {profile!r}")
    if cases is None:
        return list(FULL_WORKLOADS)
    if not isinstance(cases, str) or not cases or not cases.strip():
        raise ValueError("cases must be a non-empty comma-separated workload list")
    if cases != cases.strip():
        raise ValueError("cases must not have leading or trailing whitespace")
    parts = cases.split(",")
    selected = []
    seen = set()
    for part in parts:
        if not part or part != part.strip():
            raise ValueError(f"invalid workload id in cases: {part!r}")
        if part not in FULL_WORKLOADS:
            raise ValueError(f"unknown workload: {part!r}")
        if part in seen:
            raise ValueError(f"duplicate workload: {part!r}")
        seen.add(part)
        selected.append(part)
    return selected


def _workload_mode(workload_id):
    return "addons" if workload_id in _ADDON_WORKLOADS else "archives"


def _archive_counts(workload_id):
    if workload_id == "archive_single_7z":
        return {
            "wide_7z": 1,
            "narrow_bz2": 0,
            "plain_tar_gz": 0,
            "standalone_xz": 0,
            "archive_count": 1,
        }
    if workload_id == "archive_standalone_xz":
        return {
            "wide_7z": 0,
            "narrow_bz2": 0,
            "plain_tar_gz": 0,
            "standalone_xz": 1,
            "archive_count": 1,
        }
    if workload_id == "archive_standalone_bz2":
        return {
            "wide_7z": 0,
            "narrow_bz2": 1,
            "plain_tar_gz": 0,
            "standalone_xz": 0,
            "archive_count": 1,
        }
    if workload_id == "archive_single_thread":
        return {
            "wide_7z": 0,
            "narrow_bz2": 0,
            "plain_tar_gz": 10,
            "standalone_xz": 0,
            "archive_count": 10,
        }
    if workload_id in _MIXES:
        wide, narrow, plain = _MIXES[workload_id]
        return {
            "wide_7z": wide,
            "narrow_bz2": narrow,
            "plain_tar_gz": plain,
            "standalone_xz": 0,
            "archive_count": wide + narrow + plain,
        }
    raise ValueError(f"unknown workload: {workload_id!r}")


def _workload_artifact_ids(workload_id):
    if workload_id == "volume":
        return ("volume_gmas", "legacy_bins")
    if workload_id == "fastgmad_single":
        return ("gma_single_big",)
    if workload_id == "fastgmad_multi":
        return ("gma_multi_big",)
    if workload_id == "archive_single_7z":
        return ("archive_wide_7z",)
    if workload_id == "archive_standalone_xz":
        return ("archive_standalone_xz",)
    if workload_id == "archive_standalone_bz2":
        return ("archive_standalone_bz2",)
    if workload_id == "archive_single_thread":
        return ("archive_plain_tar_gz",)
    if workload_id in _MIXES:
        wide, narrow, plain = _MIXES[workload_id]
        artifacts = []
        if wide:
            artifacts.append("archive_wide_7z")
        if narrow:
            artifacts.append("archive_standalone_bz2")
        if plain:
            artifacts.append("archive_plain_tar_gz")
        return tuple(artifacts)
    raise ValueError(f"unknown workload: {workload_id!r}")


def _workload_input_specs(workload_id):
    specs = []
    if workload_id == "volume":
        for index in range(VOLUME_TOTAL_GMAS):
            name = f"volume_{index:03d}.gma"
            specs.append({"name": name, "artifact": "volume_gmas", "file": name})
        for index in range(VOLUME_TOTAL_BINS):
            name = f"legacy_{index:03d}.bin"
            specs.append({"name": name, "artifact": "legacy_bins", "file": name})
        return specs
    if workload_id == "fastgmad_single":
        for index in range(SINGLE_INSTANCES):
            specs.append(
                {
                    "name": f"single_{index}.gma",
                    "artifact": "gma_single_big",
                    "file": "single_big.gma",
                }
            )
        return specs
    if workload_id == "fastgmad_multi":
        for index in range(MULTI_INSTANCES):
            specs.append(
                {
                    "name": f"multi_{index}.gma",
                    "artifact": "gma_multi_big",
                    "file": "multi_big.gma",
                }
            )
        return specs
    if workload_id == "archive_single_7z":
        return [{"name": "heavy.7z", "artifact": "archive_wide_7z", "file": "wide.7z"}]
    if workload_id == "archive_standalone_xz":
        return [
            {
                "name": "heavy.xz",
                "artifact": "archive_standalone_xz",
                "file": "heavy.xz",
            }
        ]
    if workload_id == "archive_standalone_bz2":
        return [
            {
                "name": "heavy.bz2",
                "artifact": "archive_standalone_bz2",
                "file": "heavy.bz2",
            }
        ]
    if workload_id == "archive_single_thread":
        return [
            {
                "name": f"plain_{index:02d}.tar.gz",
                "artifact": "archive_plain_tar_gz",
                "file": "plain.tar.gz",
            }
            for index in range(10)
        ]
    if workload_id in _MIXES:
        wide, narrow, plain = _MIXES[workload_id]
        for index in range(wide):
            specs.append(
                {
                    "name": f"wide_{index:02d}.7z",
                    "artifact": "archive_wide_7z",
                    "file": "wide.7z",
                }
            )
        for index in range(narrow):
            specs.append(
                {
                    "name": f"narrow_{index:02d}.bz2",
                    "artifact": "archive_standalone_bz2",
                    "file": "heavy.bz2",
                }
            )
        for index in range(plain):
            specs.append(
                {
                    "name": f"plain_{index:02d}.tar.gz",
                    "artifact": "archive_plain_tar_gz",
                    "file": "plain.tar.gz",
                }
            )
        return specs
    raise ValueError(f"unknown workload: {workload_id!r}")


def _definition_parts(workload_id):
    mode = _workload_mode(workload_id)
    profiles = ["quick", "full"] if workload_id in QUICK_WORKLOADS else ["full"]
    if workload_id == "volume":
        parameters = {
            "gma_count": VOLUME_TOTAL_GMAS,
            "legacy_bin_count": VOLUME_TOTAL_BINS,
            "min_size": VOLUME_MIN_SIZE,
            "max_size": VOLUME_MAX_SIZE,
            "size_seed": VOLUME_SEED,
            "fill_bytes": VOLUME_FILL_BYTES,
            "trailer": LEGACY_BIN_TRAILER.decode("ascii"),
            "gma_version": 3,
            "crc32_entries": True,
        }
        expected = {
            "gma_found": 75,
            "gma_processed": 75,
            "bin_found": 15,
            "bin_processed": 15,
            "renamed": 15,
            "moved": 90,
            "directories_cleaned": 15,
            "failed": 0,
            "succeeded_with_summary_v1": 75,
            "warnings_with_summary_v1": {"legacy_bin": 15},
            "warnings_without_summary_v1": {
                "legacy_bin": 15,
                "gma_checksum_unverified": 75,
            },
            "addon_directories": 75,
            "output_files": 75,
            "extracted_bytes": sum(_VOLUME_SIZES),
        }
    elif workload_id == "fastgmad_single":
        parameters = {
            "instance_count": SINGLE_INSTANCES,
            "entry_count": 1,
            "entry_bytes": SINGLE_BYTES,
            "block_bytes": GMA_BLOCK_BYTES,
            "gma_version": 3,
            "crc32_entries": True,
        }
        expected = {
            "gma_found": 8,
            "gma_processed": 8,
            "bin_found": 0,
            "bin_processed": 0,
            "renamed": 0,
            "moved": 8,
            "directories_cleaned": 0,
            "failed": 0,
            "succeeded_with_summary_v1": 8,
            "warnings_with_summary_v1": {},
            "warnings_without_summary_v1": {"gma_checksum_unverified": 8},
            "addon_directories": 8,
            "output_files": 8,
            "extracted_bytes": 8 * SINGLE_BYTES,
        }
    elif workload_id == "fastgmad_multi":
        parameters = {
            "instance_count": 4,
            "entry_count": MULTI_ENTRIES,
            "entry_bytes": MULTI_ENTRY_BYTES,
            "block_bytes": GMA_BLOCK_BYTES,
            "gma_version": 3,
            "crc32_entries": True,
        }
        expected = {
            "gma_found": 4,
            "gma_processed": 4,
            "bin_found": 0,
            "bin_processed": 0,
            "renamed": 0,
            "moved": 4,
            "directories_cleaned": 0,
            "failed": 0,
            "succeeded_with_summary_v1": 4,
            "warnings_with_summary_v1": {},
            "warnings_without_summary_v1": {"gma_checksum_unverified": 4},
            "addon_directories": 4,
            "output_files": 4 * MULTI_ENTRIES,
            "extracted_bytes": 4 * MULTI_ENTRIES * MULTI_ENTRY_BYTES,
        }
    else:
        counts = _archive_counts(workload_id)
        total = counts["archive_count"]
        extracted = (
            counts["wide_7z"] * SEMIRAND_BYTES
            + counts["narrow_bz2"] * SEMIRAND_BYTES
            + counts["plain_tar_gz"] * PLAIN_BYTES
            + counts["standalone_xz"] * SEMIRAND_BYTES
        )
        parameters = {
            "wide_7z": counts["wide_7z"],
            "narrow_bz2": counts["narrow_bz2"],
            "plain_tar_gz": counts["plain_tar_gz"],
            "standalone_xz": counts["standalone_xz"],
            "archive_count": total,
            "wide_member_bytes": SEMIRAND_BYTES,
            "narrow_member_bytes": SEMIRAND_BYTES,
            "plain_member_bytes": PLAIN_BYTES,
            "wide_compression": "lzma2",
            "narrow_compression": "bzip2",
            "plain_compression": "gzip",
        }
        expected = {
            "found": total,
            "processed": total,
            "succeeded": total,
            "warned": 0,
            "failed": 0,
            "directories_cleaned": 0,
            "warnings_with_summary_v1": {},
            "warnings_without_summary_v1": {},
            "output_files": total,
            "extracted_bytes": extracted,
            "intermediate_tar_allowed": False,
        }
    return {
        "workload": workload_id,
        "mode": mode,
        "profiles": profiles,
        "parameters": parameters,
        "expected": expected,
    }


def workload_definition(workload_id):
    """Return the stable, JSON-safe definition of one workload."""
    _validate_workload_id(workload_id)
    parts = _definition_parts(workload_id)
    digest_payload = {
        "schema_version": SCHEMA_VERSION,
        "recipe_version": RECIPE_VERSION,
        **parts,
    }
    return {"definition_sha256": _sha256_text(_canonical_json(digest_payload)), **parts}


def _archive_output_layout(workload_id):
    layout = {}
    for spec in _workload_input_specs(workload_id):
        name = spec["name"]
        if name.endswith(".7z"):
            dirname = name[:-3]
            layout[dirname] = {"payload.bin": (SEMIRAND_BYTES, _semirand_sha256())}
        elif name.endswith(".xz"):
            dirname = name[:-3]
            layout[dirname] = {dirname: (SEMIRAND_BYTES, _semirand_sha256())}
        elif name.endswith(".bz2"):
            dirname = name[:-4]
            layout[dirname] = {dirname: (SEMIRAND_BYTES, _semirand_sha256())}
        elif name.endswith(".tar.gz"):
            dirname = name[:-7]
            layout[dirname] = {"data.bin": (PLAIN_BYTES, _plain_sha256())}
        else:
            raise FixtureError(f"unexpected fixture input name: {name}")
    return layout


@cache
def _addon_contract(workload_id):
    entries = Counter()
    if workload_id == "volume":
        for index in range(VOLUME_TOTAL_GMAS):
            size, sha256 = _volume_data_info(index)
            entries[(f"build/data_{index}.bin", size, sha256)] += 1
        for index in range(VOLUME_TOTAL_BINS):
            meta = _legacy_inner_meta(index)
            entries[(meta["entry_name"], meta["size"], meta["payload_sha256"])] += 1
        addon_dirs = VOLUME_TOTAL_GMAS + VOLUME_TOTAL_BINS
        titles = frozenset(("Volume Test Addon",))
    elif workload_id == "fastgmad_single":
        member = _single_member_info()
        entries[(member["name"], member["bytes"], member["sha256"])] = SINGLE_INSTANCES
        addon_dirs = SINGLE_INSTANCES
        titles = frozenset(("Bench Addon",))
    elif workload_id == "fastgmad_multi":
        sha256 = _multi_member_sha256()
        for index in range(MULTI_ENTRIES):
            entries[(f"build/f_{index:04d}.bin", MULTI_ENTRY_BYTES, sha256)] = (
                MULTI_INSTANCES
            )
        addon_dirs = MULTI_INSTANCES
        titles = frozenset(("Bench Addon",))
    else:
        raise ValueError(f"not an addon workload: {workload_id!r}")
    return {
        "entries": entries,
        "addon_dirs": addon_dirs,
        "titles": titles,
        "payload_files": sum(entries.values()),
        "payload_bytes": sum(key[1] * count for key, count in entries.items()),
    }


def _workload_estimates(workload_id):
    specs = _workload_input_specs(workload_id)
    estimates = {}
    for artifact_id in _workload_artifact_ids(workload_id):
        estimates[artifact_id] = _artifact_file_estimates(artifact_id)
    input_bytes = sum(estimates[spec["artifact"]][spec["file"]] for spec in specs)
    if workload_id == "volume":
        output_files = 75
        output_bytes = sum(_VOLUME_SIZES)
        scratch_bytes = sum(
            _legacy_inner_meta(index)["inner_bytes"]
            for index in range(VOLUME_TOTAL_BINS)
        )
    elif workload_id == "fastgmad_single":
        output_files = SINGLE_INSTANCES
        output_bytes = SINGLE_INSTANCES * SINGLE_BYTES
        scratch_bytes = 0
    elif workload_id == "fastgmad_multi":
        output_files = MULTI_INSTANCES * MULTI_ENTRIES
        output_bytes = MULTI_INSTANCES * MULTI_ENTRIES * MULTI_ENTRY_BYTES
        scratch_bytes = 0
    else:
        layout = _archive_output_layout(workload_id)
        counts = _archive_counts(workload_id)
        output_files = sum(len(members) for members in layout.values())
        output_bytes = sum(
            size for members in layout.values() for size, _sha256 in members.values()
        )
        scratch_bytes = counts["plain_tar_gz"] * PLAIN_BYTES
    peak = input_bytes + output_bytes + scratch_bytes
    return {
        "input_files": len(specs),
        "input_bytes": input_bytes,
        "output_files": output_files,
        "output_bytes": output_bytes,
        "scratch_bytes": scratch_bytes,
        "peak_workspace_bytes": peak,
    }


def compile_plan(workload_ids):
    """Return the preflight plan for a validated workload list."""
    ids = _validate_workload_ids(workload_ids)
    required = sorted(
        {artifact for workload in ids for artifact in _workload_artifact_ids(workload)}
    )
    artifacts = []
    estimated_total = 0
    for artifact_id in required:
        spec = _artifact_spec(artifact_id)
        estimated = _artifact_estimated_bytes(artifact_id)
        estimated_total += estimated
        artifacts.append(
            {
                "id": artifact_id,
                "recipe": spec["recipe"],
                "tool": spec["tool"],
                "file_count": len(spec["file_names"]),
                "estimated_bytes": estimated,
            }
        )
    per_workload = {workload: _workload_estimates(workload) for workload in ids}
    peak_workspace = max(item["peak_workspace_bytes"] for item in per_workload.values())
    return {
        "schema_version": SCHEMA_VERSION,
        "recipe_version": RECIPE_VERSION,
        "workloads": ids,
        "artifacts": artifacts,
        "artifact_names": required,
        "estimated_artifact_bytes": estimated_total,
        "per_workload": per_workload,
        "peak_workspace_bytes": peak_workspace,
        "peak_disk_bytes": estimated_total + peak_workspace,
    }


# ---------------------------------------------------------------------------
# Tool capabilities


def _summary_v1_from_stdout(stdout):
    try:
        summary = json.loads(stdout)
    except ValueError:
        return None
    if not isinstance(summary, dict) or summary.get("v") != 1:
        return None
    for field in ("entries", "bad_names", "crc_checked", "crc_mismatch"):
        value = summary.get(field)
        if type(value) is not int:
            return None
    return summary


def collect_tool_capabilities(tool_paths):
    """Probe fastgmad capabilities using temp files outside the repository."""
    fastgmad = _tool_path(tool_paths, "fastgmad")
    capabilities = {"fastgmad_summary_v1": False, "strict_supported": False}
    if not fastgmad:
        return capabilities
    fast_path = Path(fastgmad)
    if not fast_path.is_file():
        return capabilities
    try:
        help_result = subprocess.run(
            [str(fast_path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=60,
        )
        capabilities["strict_supported"] = "--strict" in (help_result.stderr or "")
    except OSError, subprocess.SubprocessError:
        return capabilities
    tmp = Path(tempfile.mkdtemp(prefix="wd-fm-probe-", dir=tempfile.gettempdir()))
    try:
        payload = b"probe\n"
        crc = zlib.crc32(payload) & 0xFFFFFFFF
        header = gma_header(
            _BENCH_TITLE, _BENCH_AUTHOR, [("probe.txt", len(payload), crc)]
        )
        gma_path = tmp / "probe.gma"
        gma_path.write_bytes(header + payload)
        out_dir = tmp / "out"
        result = subprocess.run(
            [
                str(fast_path),
                "extract",
                "-max-io-threads",
                "1",
                "-file",
                str(gma_path),
                "-out",
                str(out_dir),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=60,
        )
        summary = _summary_v1_from_stdout(result.stdout or "")
        capabilities["fastgmad_summary_v1"] = (
            summary is not None and result.returncode == 0
        )
    except OSError, subprocess.SubprocessError:
        capabilities["fastgmad_summary_v1"] = False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return capabilities


# ---------------------------------------------------------------------------
# Fixture cache, manifests and population


def _is_inside(path, parent):
    try:
        return Path(path).resolve().is_relative_to(Path(parent).resolve())
    except OSError:
        return False


def _reject_repo_path(path, label):
    if _is_inside(path, PROJECT_ROOT):
        raise FixtureError(f"{label} must be outside the repository")


def _normalize_members(members):
    if not isinstance(members, list):
        return None
    normalized = []
    for item in members:
        if not isinstance(item, dict):
            return None
        normalized.append(
            {
                "name": item.get("name"),
                "bytes": item.get("bytes"),
                "sha256": item.get("sha256"),
            }
        )
    return normalized


def _validate_artifact_entry(artifact_id, entry, artifact_dir, toolchain_key):
    spec = _artifact_spec(artifact_id)
    if not isinstance(entry, dict):
        return False, "missing_entry"
    if entry.get("recipe") != spec["recipe"]:
        return False, "recipe_mismatch"
    if entry.get("recipe_version") != RECIPE_VERSION:
        return False, "recipe_version_mismatch"
    if entry.get("toolchain_key") != toolchain_key:
        return False, "toolchain_mismatch"
    files = entry.get("files")
    expected_names = list(spec["file_names"])
    if not isinstance(files, list) or len(files) != len(expected_names):
        return False, "file_list_mismatch"
    if [
        item.get("name") if isinstance(item, dict) else None for item in files
    ] != expected_names:
        return False, "file_list_mismatch"
    expected_members = _members_as_list(artifact_id)
    if _normalize_members(entry.get("members")) != expected_members:
        return False, "members_mismatch"
    if (
        artifact_id == "legacy_bins"
        and entry.get("inner_gma_files") != _legacy_inner_gma_files()
    ):
        return False, "inner_gma_mismatch"
    expected_bytes = _artifact_expected_file_bytes(artifact_id)
    artifact_dir = Path(artifact_dir)
    for record in files:
        name = record["name"]
        expected_size = expected_bytes.get(name)
        size = record.get("bytes")
        sha256 = record.get("sha256")
        if type(size) is not int or size <= 0 or not isinstance(sha256, str):
            return False, "file_record_invalid"
        if expected_size is not None and size != expected_size:
            return False, "file_size_mismatch"
        path = artifact_dir / name
        if not path.is_file():
            return False, "missing_file"
        if path.stat().st_size != size:
            return False, "file_size_mismatch"
        if _hash_file(path) != sha256:
            return False, "file_hash_mismatch"
    return True, None


def _manifest_path(cache_dir):
    return Path(cache_dir) / "manifest.json"


def _load_manifest_entries(cache_dir):
    path = _manifest_path(cache_dir)
    if not path.is_file():
        return {}
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    if not isinstance(document, dict):
        return {}
    if document.get("schema_version") != SCHEMA_VERSION:
        return {}
    if document.get("recipe_version") != RECIPE_VERSION:
        return {}
    artifacts = document.get("artifacts")
    return artifacts if isinstance(artifacts, dict) else {}


def _write_manifest_atomic(cache_dir, entries):
    document = {
        "schema_version": SCHEMA_VERSION,
        "recipe_version": RECIPE_VERSION,
        "artifacts": entries,
    }
    text = json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    descriptor, temp_name = tempfile.mkstemp(
        prefix=".manifest-", suffix=".tmp", dir=str(cache_dir)
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, _manifest_path(cache_dir))
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _artifact_dir(cache_dir, artifact_id):
    return Path(cache_dir) / "artifacts" / artifact_id


def _build_and_publish_artifact(artifact_id, cache_dir, seven_info):
    spec = _artifact_spec(artifact_id)
    toolchain_key = _toolchain_key_for(spec, seven_info)
    cache_dir = Path(cache_dir)
    artifacts_root = cache_dir / "artifacts"
    artifacts_root.mkdir(parents=True, exist_ok=True)
    staging = Path(
        tempfile.mkdtemp(prefix=f".staging-{artifact_id}-", dir=str(cache_dir))
    )
    final = artifacts_root / artifact_id
    trash = None
    try:
        entry = _BUILDERS[artifact_id](staging, seven_info)
        ok, why = _validate_artifact_entry(artifact_id, entry, staging, toolchain_key)
        if not ok:
            raise FixtureError(f"built fixture {artifact_id} failed validation ({why})")
        if final.exists():
            trash = cache_dir / f".trash-{artifact_id}-{os.getpid()}-{time.time_ns()}"
            final.rename(trash)
        try:
            os.replace(staging, final)
        except Exception:
            if trash is not None and not final.exists():
                try:
                    trash.rename(final)
                except OSError:
                    pass
            raise
        staging = None
        if trash is not None:
            shutil.rmtree(trash, ignore_errors=True)
        return entry
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)


def ensure_fixtures(cache_dir, workload_ids, tool_paths):
    """Validate or rebuild the required fixture artifacts in cache_dir."""
    ids = _validate_workload_ids(workload_ids)
    cache = Path(cache_dir)
    _reject_repo_path(cache, "cache_dir")
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "artifacts").mkdir(exist_ok=True)
    required = sorted(
        {artifact for workload in ids for artifact in _workload_artifact_ids(workload)}
    )
    needs_seven_zip = any(
        _artifact_spec(artifact_id)["tool"] == "seven_zip" for artifact_id in required
    )
    seven_info = _seven_zip_info(tool_paths) if needs_seven_zip else None
    entries = dict(_load_manifest_entries(cache))
    statuses = {}
    validated = {}
    for artifact_id in required:
        spec = _artifact_spec(artifact_id)
        toolchain_key = _toolchain_key_for(spec, seven_info)
        existing = entries.get(artifact_id)
        entry = None
        if existing is not None:
            ok, _why = _validate_artifact_entry(
                artifact_id, existing, _artifact_dir(cache, artifact_id), toolchain_key
            )
            if ok:
                entry = existing
                statuses[artifact_id] = "reused"
        if entry is None:
            status = "regenerated" if existing is not None else "generated"
            entry = _build_and_publish_artifact(artifact_id, cache, seven_info)
            entries[artifact_id] = entry
            statuses[artifact_id] = status
        validated[artifact_id] = entry
    entries = {
        artifact_id: entry
        for artifact_id, entry in entries.items()
        if _artifact_dir(cache, artifact_id).is_dir()
    }
    _write_manifest_atomic(cache, entries)
    _KNOWN_ARTIFACT_META.update(validated)
    return {
        "cache_dir": str(cache),
        "schema_version": SCHEMA_VERSION,
        "recipe_version": RECIPE_VERSION,
        "required_artifacts": required,
        "artifact_status": statuses,
        "artifacts": copy.deepcopy(validated),
    }


def _build_fixture_manifest(workload_id, entries):
    artifact_ids = _workload_artifact_ids(workload_id)
    for artifact_id in artifact_ids:
        entry = entries.get(artifact_id)
        if not isinstance(entry, dict):
            raise FixtureError(
                f"fixture artifact missing from cache manifest: {artifact_id}"
            )
        if entry.get("recipe_version") != RECIPE_VERSION:
            raise FixtureError(f"fixture recipe version mismatch for {artifact_id}")
    records = {}
    toolchain_keys = set()
    members = []
    seen_members = set()
    for artifact_id in sorted(artifact_ids):
        entry = entries[artifact_id]
        toolchain_keys.add(entry.get("toolchain_key", ""))
        records[artifact_id] = {
            item["name"]: item
            for item in entry.get("files", [])
            if isinstance(item, dict)
        }
        for member in _normalize_members(entry.get("members")) or []:
            key = (member["name"], member["bytes"], member["sha256"])
            if key not in seen_members:
                seen_members.add(key)
                members.append(
                    {
                        "name": member["name"],
                        "bytes": member["bytes"],
                        "sha256": member["sha256"],
                    }
                )
    members.sort(key=lambda item: (item["name"], item["bytes"], item["sha256"]))
    files = []
    for spec in _workload_input_specs(workload_id):
        record = records[spec["artifact"]].get(spec["file"])
        if record is None:
            raise FixtureError(
                f"fixture file missing from cache manifest: {spec['artifact']}/{spec['file']}"
            )
        files.append(
            {
                "name": spec["name"],
                "count": 1,
                "bytes": record["bytes"],
                "sha256": record["sha256"],
            }
        )
    files.sort(key=lambda item: item["name"])
    toolchain_key = "+".join(sorted(key for key in toolchain_keys if key))
    tree_sha256 = _sha256_text(
        _canonical_json(
            {
                "artifact_names": sorted(artifact_ids),
                "files": files,
                "members": members,
                "toolchain_key": toolchain_key,
            }
        )
    )
    definition = workload_definition(workload_id)
    return {
        "schema_version": SCHEMA_VERSION,
        "recipe_version": RECIPE_VERSION,
        "workload": workload_id,
        "definition_sha256": definition["definition_sha256"],
        "tree_sha256": tree_sha256,
        "total_bytes": sum(item["bytes"] for item in files),
        "artifact_names": sorted(artifact_ids),
        "files": files,
        "members": members,
        "toolchain_key": toolchain_key,
    }


def fixture_manifest(workload_id, cache_dir, tool_paths=None):
    """Build the workload fixture manifest from the cache manifest."""
    _validate_workload_id(workload_id)
    entries = _load_manifest_entries(Path(cache_dir))
    manifest = _build_fixture_manifest(workload_id, entries)
    if tool_paths is not None:
        seven_info = None
        if any(
            _artifact_spec(artifact_id)["tool"] == "seven_zip"
            for artifact_id in _workload_artifact_ids(workload_id)
        ):
            seven_info = _seven_zip_info(tool_paths)
        for artifact_id in _workload_artifact_ids(workload_id):
            expected_key = _toolchain_key_for(_artifact_spec(artifact_id), seven_info)
            if entries[artifact_id].get("toolchain_key") != expected_key:
                raise FixtureError(f"fixture toolchain mismatch for {artifact_id}")
    return manifest


def _copy_verified(source, destination, expected_bytes, expected_sha256, label):
    digest = hashlib.sha256()
    written = 0
    try:
        with open(source, "rb") as reader, open(destination, "wb") as writer:
            while True:
                chunk = reader.read(_CHUNK)
                if not chunk:
                    break
                writer.write(chunk)
                digest.update(chunk)
                written += len(chunk)
        if written != expected_bytes or digest.hexdigest() != expected_sha256:
            raise FixtureError(f"cached fixture checksum mismatch for {label}")
    except OSError as exc:
        try:
            Path(destination).unlink()
        except OSError:
            pass
        raise FixtureError(f"could not copy cached fixture {label}: {exc}") from exc
    except BaseException:
        try:
            Path(destination).unlink()
        except OSError:
            pass
        raise


def populate_workload(workload_id, cache_dir, run_dir, tool_paths):
    """Validate cached fixtures and copy fresh inputs into run_dir/data."""
    _validate_workload_id(workload_id)
    cache = Path(cache_dir)
    run = Path(run_dir)
    _reject_repo_path(cache, "cache_dir")
    _reject_repo_path(run, "run_dir")
    if _is_inside(run, cache):
        raise FixtureError("run_dir must be outside cache_dir")
    entries = _load_manifest_entries(cache)
    artifact_ids = _workload_artifact_ids(workload_id)
    needs_seven_zip = any(
        _artifact_spec(artifact_id)["tool"] == "seven_zip"
        for artifact_id in artifact_ids
    )
    seven_info = _seven_zip_info(tool_paths) if needs_seven_zip else None
    validated = {}
    for artifact_id in artifact_ids:
        entry = entries.get(artifact_id)
        if entry is None:
            raise FixtureError(
                f"fixture artifact missing from cache: {artifact_id}; run ensure_fixtures"
            )
        toolchain_key = _toolchain_key_for(_artifact_spec(artifact_id), seven_info)
        ok, why = _validate_artifact_entry(
            artifact_id, entry, _artifact_dir(cache, artifact_id), toolchain_key
        )
        if not ok:
            raise FixtureError(
                f"cached fixture {artifact_id} failed validation ({why}); run ensure_fixtures"
            )
        validated[artifact_id] = entry
    work = run / "data"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    file_records = {
        artifact_id: {item["name"]: item for item in entry["files"]}
        for artifact_id, entry in validated.items()
    }
    for spec in _workload_input_specs(workload_id):
        record = file_records[spec["artifact"]][spec["file"]]
        source = _artifact_dir(cache, spec["artifact"]) / spec["file"]
        destination = work / spec["name"]
        _copy_verified(
            source,
            destination,
            record["bytes"],
            record["sha256"],
            f"{spec['artifact']}/{spec['file']}",
        )
    manifest = _build_fixture_manifest(workload_id, entries)
    _KNOWN_ARTIFACT_META.update(validated)
    _KNOWN_FIXTURE_MANIFESTS[workload_id] = copy.deepcopy(manifest)
    return {"cwd": str(work), "fixture_manifest": copy.deepcopy(manifest)}


# ---------------------------------------------------------------------------
# Output validation


def _summary_v1(tool_capabilities):
    if not isinstance(tool_capabilities, dict):
        return True
    if "fastgmad_summary_v1" not in tool_capabilities:
        return True
    return bool(tool_capabilities["fastgmad_summary_v1"])


def _expected_warning_counts(workload_id, summary_v1):
    if workload_id == "volume":
        counts = {"legacy_bin": VOLUME_TOTAL_BINS}
        if not summary_v1:
            counts["gma_checksum_unverified"] = VOLUME_TOTAL_GMAS + VOLUME_TOTAL_BINS
        return counts
    if workload_id == "fastgmad_single":
        return {} if summary_v1 else {"gma_checksum_unverified": SINGLE_INSTANCES}
    if workload_id == "fastgmad_multi":
        return {} if summary_v1 else {"gma_checksum_unverified": MULTI_INSTANCES}
    return {}


def _expected_warning_files(workload_id, summary_v1):
    files = []
    if workload_id == "volume":
        for index in range(VOLUME_TOTAL_BINS):
            files.append(("legacy_bin", f"legacy_{index:03d}.bin"))
        if not summary_v1:
            for index in range(VOLUME_TOTAL_GMAS):
                files.append(("gma_checksum_unverified", f"volume_{index:03d}.gma"))
            for index in range(VOLUME_TOTAL_BINS):
                files.append(("gma_checksum_unverified", f"legacy_{index:03d}.gma"))
    elif workload_id == "fastgmad_single" and not summary_v1:
        for index in range(SINGLE_INSTANCES):
            files.append(("gma_checksum_unverified", f"single_{index}.gma"))
    elif workload_id == "fastgmad_multi" and not summary_v1:
        for index in range(MULTI_INSTANCES):
            files.append(("gma_checksum_unverified", f"multi_{index}.gma"))
    return files


def _expected_summary(workload_id, summary_v1):
    warnings = _expected_warning_counts(workload_id, summary_v1)
    total_warnings = sum(warnings.values())
    if workload_id == "volume":
        result = {
            "bin_found": 15,
            "gma_found": 75,
            "bin_processed": 15,
            "gma_processed": 75,
            "renamed": 15,
            "moved": 90,
            "directories_cleaned": 15,
            "failed": 0,
        }
        result["warned"] = total_warnings
        result["succeeded"] = 90 - total_warnings
        return result
    if workload_id == "fastgmad_single":
        result = {
            "bin_found": 0,
            "gma_found": 8,
            "bin_processed": 0,
            "gma_processed": 8,
            "renamed": 0,
            "moved": 8,
            "directories_cleaned": 0,
            "failed": 0,
        }
        result["warned"] = total_warnings
        result["succeeded"] = 8 - total_warnings
        return result
    if workload_id == "fastgmad_multi":
        result = {
            "bin_found": 0,
            "gma_found": 4,
            "bin_processed": 0,
            "gma_processed": 4,
            "renamed": 0,
            "moved": 4,
            "directories_cleaned": 0,
            "failed": 0,
        }
        result["warned"] = total_warnings
        result["succeeded"] = 4 - total_warnings
        return result
    total = _archive_counts(workload_id)["archive_count"]
    return {
        "found": total,
        "processed": total,
        "succeeded": total - total_warnings,
        "warned": total_warnings,
        "failed": 0,
        "directories_cleaned": 0,
    }


def _basename(value):
    text = str(value if value is not None else "").replace("\\", "/")
    return text.rsplit("/", 1)[-1]


def _warning_kind(message):
    text = str(message or "").lower()
    if (
        "legacy .bin addons" in text
        or "there are some data after the end of the payload data" in text
    ):
        return "legacy_bin"
    if "checksums were not verified" in text:
        return "gma_checksum_unverified"
    if "did not match" in text and "checksum" in text:
        return "gma_checksum_mismatch"
    return "other"


def _observations_from_warnings(worker_result):
    warnings = (
        worker_result.get("warnings") if isinstance(worker_result, dict) else None
    )
    if not isinstance(warnings, list):
        warnings = []
    counts = {}
    pairs = []
    for item in warnings:
        if isinstance(item, dict):
            file_name = _basename(item.get("file", ""))
            message = item.get("message", "")
        else:
            file_name = ""
            message = str(item)
        kind = _warning_kind(message)
        counts[kind] = counts.get(kind, 0) + 1
        pairs.append((kind, file_name))
    return counts, pairs, warnings


_STATUS_PRIORITY = (
    "failed",
    "missing_output",
    "corrupted_output",
    "unexpected_output",
    "wrong_count",
    "wrong_warning",
)


class _Problems:
    def __init__(self):
        self.codes = []
        self.details = []
        self.hints = set()
        self._detail_limit = 80

    def add(self, hint, code, detail=None):
        self.hints.add(hint)
        if code not in self.codes:
            self.codes.append(code)
        if detail is not None and len(self.details) < self._detail_limit:
            self.details.append(str(detail))

    def status(self, expected_warning_total):
        for hint in _STATUS_PRIORITY:
            if hint in self.hints:
                return hint
        return "ok_with_expected_warnings" if expected_warning_total else "ok"


def _check_warnings(
    expected_counts, expected_files, observed_counts, observed_pairs, worker, problems
):
    if observed_counts != expected_counts:
        if not expected_counts:
            problems.add(
                "wrong_warning", "unexpected_warnings", f"observed={observed_counts}"
            )
        elif not observed_counts:
            problems.add(
                "wrong_warning",
                "missing_expected_warnings",
                f"expected={expected_counts}",
            )
        else:
            problems.add(
                "wrong_warning",
                "warning_counts_mismatch",
                f"expected={expected_counts} observed={observed_counts}",
            )
    if sorted(observed_pairs) != sorted(expected_files):
        problems.add(
            "wrong_warning",
            "warning_files_mismatch",
            f"expected_files={len(expected_files)} observed_files={len(observed_pairs)}",
        )
    warned = worker.get("warned") if isinstance(worker, dict) else None
    if type(warned) is int and len(observed_pairs) != warned:
        problems.add(
            "wrong_warning",
            "summary_warnings_length_mismatch",
            f"warned={warned} warnings={len(observed_pairs)}",
        )


def _check_summary(workload_id, worker, expected_warning_total, summary_v1, problems):
    if not isinstance(worker, dict):
        problems.add("failed", "worker_result_invalid")
        return
    if worker.get("error"):
        problems.add("failed", "worker_error")
    if "failures" not in worker:
        problems.add("wrong_count", "summary_failures_missing")
        failures = []
    else:
        failures = worker.get("failures")
        if not isinstance(failures, list):
            problems.add("wrong_count", "summary_failures_invalid")
            failures = []
        elif failures:
            problems.add("failed", "summary_failures_nonempty")
            for item in failures[:5]:
                name = _basename(item.get("file", "")) if isinstance(item, dict) else ""
                problems.add("failed", "summary_failures_nonempty", f"failure:{name}")
    if not isinstance(worker.get("warnings"), list):
        problems.add("wrong_warning", "summary_warnings_missing")
    expected = _expected_summary(workload_id, summary_v1)
    for field, expected_value in expected.items():
        if field not in worker:
            problems.add("wrong_count", f"summary_{field}_missing")
            continue
        value = worker[field]
        if type(value) is not int:
            problems.add("wrong_count", f"summary_{field}_invalid")
            continue
        if field == "failed":
            if value != 0:
                problems.add("failed", "summary_failed_nonzero", f"failed={value}")
        elif field == "warned":
            if value != expected_value:
                problems.add(
                    "wrong_warning",
                    "summary_warned_mismatch",
                    f"warned expected {expected_value} got {value}",
                )
        elif value != expected_value:
            problems.add(
                "wrong_count",
                f"summary_{field}_mismatch",
                f"{field} expected {expected_value} got {value}",
            )
    failed = worker.get("failed")
    if type(failed) is int and len(failures) != failed:
        problems.add(
            "wrong_count",
            "summary_failures_length_mismatch",
            f"failed={failed} failures={len(failures)}",
        )


def _ensure_known_artifact_meta(artifact_id):
    entry = _KNOWN_ARTIFACT_META.get(artifact_id)
    if entry is not None:
        return entry
    entry = _FALLBACK_META.get(artifact_id)
    if entry is not None:
        return entry
    spec = _artifact_spec(artifact_id)
    seven_info = None
    if spec["tool"] == "seven_zip":
        seven_info = _seven_zip_info(_default_tool_paths())
    temp_dir = Path(tempfile.mkdtemp(prefix="wd-fallback-", dir=tempfile.gettempdir()))
    try:
        entry = _BUILDERS[artifact_id](temp_dir, seven_info)
        toolchain_key = _toolchain_key_for(spec, seven_info)
        ok, why = _validate_artifact_entry(artifact_id, entry, temp_dir, toolchain_key)
        if not ok:
            raise FixtureError(
                f"fallback fixture {artifact_id} failed validation ({why})"
            )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
    _FALLBACK_META[artifact_id] = entry
    return entry


def _expected_input_records(workload_id):
    manifest = _KNOWN_FIXTURE_MANIFESTS.get(workload_id)
    if manifest is not None:
        definition = workload_definition(workload_id)
        if manifest.get("definition_sha256") == definition["definition_sha256"]:
            return {
                item["name"]: (item["bytes"], item["sha256"])
                for item in manifest.get("files", [])
            }
    records = {}
    meta_cache = {}
    for spec in _workload_input_specs(workload_id):
        artifact_id = spec["artifact"]
        if artifact_id not in meta_cache:
            meta_cache[artifact_id] = _ensure_known_artifact_meta(artifact_id)
        record = next(
            (
                item
                for item in meta_cache[artifact_id]["files"]
                if item["name"] == spec["file"]
            ),
            None,
        )
        if record is None:
            raise FixtureError(
                f"missing fixture record for {spec['artifact']}/{spec['file']}"
            )
        records[spec["name"]] = (record["bytes"], record["sha256"])
    return records


def _expected_leftover_files(workload_id):
    records = dict(_expected_input_records(workload_id))
    if workload_id == "volume":
        for item in _legacy_inner_gma_files():
            records[item["name"]] = (item["bytes"], item["sha256"])
    return records


def _validate_leftover(work, expected, problems):
    leftover = work / "Leftover"
    if not leftover.is_dir():
        problems.add("missing_output", "missing_leftover_dir", "Leftover")
        return
    expected_names = set(expected)
    observed_files = {}
    for child in sorted(leftover.iterdir(), key=lambda item: item.name):
        if child.is_dir():
            problems.add(
                "unexpected_output",
                "unexpected_leftover_directory",
                f"Leftover/{child.name}",
            )
            continue
        observed_files[child.name] = child
    missing = sorted(expected_names - set(observed_files))
    extra = sorted(set(observed_files) - expected_names)
    for name in missing:
        problems.add("missing_output", "missing_leftover_file", f"Leftover/{name}")
    for name in extra:
        problems.add(
            "unexpected_output", "unexpected_leftover_file", f"Leftover/{name}"
        )
    for name in sorted(expected_names & set(observed_files)):
        path = observed_files[name]
        expected_bytes, expected_sha256 = expected[name]
        if path.stat().st_size != expected_bytes:
            problems.add(
                "corrupted_output", "leftover_size_mismatch", f"Leftover/{name}"
            )
        elif _hash_file(path) != expected_sha256:
            problems.add(
                "corrupted_output", "leftover_checksum_mismatch", f"Leftover/{name}"
            )


def _validate_root_entries(work, allowed_names, problems):
    for child in sorted(work.iterdir(), key=lambda item: item.name):
        name = child.name
        if name in allowed_names:
            continue
        if name == "Failed-Extracts":
            problems.add("failed", "failed_extracts_present", "Failed-Extracts")
        elif name.startswith("Extracted-Bin") and child.is_dir():
            problems.add("unexpected_output", "intermediate_bin_directory", name)
        elif name.lower().endswith(".tar"):
            problems.add("unexpected_output", "intermediate_tar_present", name)
        else:
            problems.add("unexpected_output", "unexpected_work_entry", name)


def _validate_addon_outputs(workload_id, work, problems):
    contract = _addon_contract(workload_id)
    expected_entries = contract["entries"]
    expected_by_rel = defaultdict(Counter)
    for (rel, size, sha256), count in expected_entries.items():
        expected_by_rel[rel][(size, sha256)] += count
    observed_by_rel = defaultdict(list)
    files_count = 0
    bytes_count = 0
    addons_root = work / "Extracted-Addons"
    if not addons_root.is_dir():
        problems.add(
            "missing_output", "missing_extracted_addons_dir", "Extracted-Addons"
        )
    else:
        addon_pattern = re.compile(r"^Addon(-\d+)?$")
        children = sorted(addons_root.iterdir(), key=lambda item: item.name)
        addon_dirs = []
        for child in children:
            if not child.is_dir():
                problems.add(
                    "unexpected_output",
                    "unexpected_extracted_addons_entry",
                    f"Extracted-Addons/{child.name}",
                )
                continue
            if not addon_pattern.match(child.name):
                problems.add(
                    "unexpected_output",
                    "unexpected_addon_directory",
                    f"Extracted-Addons/{child.name}",
                )
                continue
            addon_dirs.append(child)
        if len(addon_dirs) != contract["addon_dirs"]:
            problems.add(
                "wrong_count",
                "addon_directory_count_mismatch",
                f"addon_dirs expected {contract['addon_dirs']} got {len(addon_dirs)}",
            )
        for addon_dir in addon_dirs:
            addon_json = addon_dir / "addon.json"
            rel_json = f"Extracted-Addons/{addon_dir.name}/addon.json"
            if not addon_json.is_file():
                problems.add("missing_output", "missing_addon_json", rel_json)
            else:
                try:
                    document = json.loads(addon_json.read_text(encoding="utf-8"))
                except OSError, ValueError:
                    problems.add("corrupted_output", "invalid_addon_json", rel_json)
                else:
                    if (
                        not isinstance(document, dict)
                        or document.get("title") not in contract["titles"]
                    ):
                        problems.add(
                            "corrupted_output", "addon_title_mismatch", rel_json
                        )
            for path in sorted(
                (item for item in addon_dir.rglob("*") if item.is_file()),
                key=lambda item: item.relative_to(addon_dir).as_posix(),
            ):
                rel = path.relative_to(addon_dir).as_posix()
                if rel == "addon.json":
                    continue
                size = path.stat().st_size
                digest = _hash_file(path)
                files_count += 1
                bytes_count += size
                observed_by_rel[rel].append((size, digest, addon_dir.name))
    expected_rel_names = set(expected_by_rel)
    observed_rel_names = set(observed_by_rel)
    for rel in sorted(observed_rel_names - expected_rel_names):
        for size, _digest, addon_dir in observed_by_rel[rel]:
            problems.add(
                "unexpected_output",
                "unexpected_output_file",
                f"Extracted-Addons/{addon_dir}/{rel}",
            )
    for rel in sorted(expected_rel_names | observed_rel_names):
        expected_counter = expected_by_rel.get(rel, Counter())
        observed_counter = Counter(
            (size, digest) for size, digest, _d in observed_by_rel.get(rel, [])
        )
        expected_sizes = {size for size, _digest in expected_counter}
        wrong_count = 0
        for (size, digest), count in sorted(observed_counter.items()):
            if (size, digest) in expected_counter:
                extra_count = count - expected_counter[(size, digest)]
                if extra_count > 0:
                    problems.add(
                        "unexpected_output",
                        "unexpected_output_file",
                        f"Extracted-Addons/Addon*/{rel}",
                    )
                continue
            if rel not in expected_by_rel:
                continue
            wrong_count += count
            for _ in range(min(count, 3)):
                if size in expected_sizes:
                    problems.add(
                        "corrupted_output",
                        "output_checksum_mismatch",
                        f"Extracted-Addons/Addon*/{rel}",
                    )
                else:
                    problems.add(
                        "corrupted_output",
                        "output_size_mismatch",
                        f"Extracted-Addons/Addon*/{rel}",
                    )
        uncovered = wrong_count
        for (size, digest), expected_count in sorted(expected_counter.items()):
            matched = min(observed_counter.get((size, digest), 0), expected_count)
            missing_count = expected_count - matched
            if uncovered:
                covered = min(missing_count, uncovered)
                uncovered -= covered
                missing_count -= covered
            if missing_count > 0:
                problems.add(
                    "missing_output",
                    "missing_output_file",
                    f"Extracted-Addons/Addon*/{rel}",
                )
    if files_count != contract["payload_files"]:
        problems.add(
            "wrong_count",
            "output_file_count_mismatch",
            f"output_files expected {contract['payload_files']} got {files_count}",
        )
    _validate_root_entries(work, {"Extracted-Addons", "Leftover"}, problems)
    _validate_leftover(work, _expected_leftover_files(workload_id), problems)
    return files_count, bytes_count


def _validate_archive_outputs(workload_id, work, problems):
    layout = _archive_output_layout(workload_id)
    files_count = 0
    bytes_count = 0
    for child in sorted(work.iterdir(), key=lambda item: item.name):
        name = child.name
        if name == "Leftover":
            continue
        if name == "Failed-Extracts":
            problems.add("failed", "failed_extracts_present", name)
            continue
        if name not in layout:
            if name.lower().endswith(".tar"):
                problems.add("unexpected_output", "intermediate_tar_present", name)
            else:
                problems.add("unexpected_output", "unexpected_work_entry", name)
            continue
        if not child.is_dir():
            problems.add("unexpected_output", "unexpected_output_type", name)
    for dirname, members in sorted(layout.items()):
        dir_path = work / dirname
        if not dir_path.is_dir():
            problems.add("missing_output", "missing_output_directory", dirname)
            continue
        for child in sorted(dir_path.iterdir(), key=lambda item: item.name):
            rel = f"{dirname}/{child.name}"
            if child.is_dir():
                problems.add("unexpected_output", "unexpected_output_directory", rel)
            elif child.name not in members:
                if child.name.lower().endswith(".tar"):
                    problems.add("unexpected_output", "intermediate_tar_present", rel)
                else:
                    problems.add("unexpected_output", "unexpected_output_file", rel)
        for path in sorted(dir_path.rglob("*.tar")):
            if path.is_file():
                problems.add(
                    "unexpected_output",
                    "intermediate_tar_present",
                    f"{dirname}/{path.relative_to(dir_path).as_posix()}",
                )
        for filename, (size, sha256) in sorted(members.items()):
            path = dir_path / filename
            rel = f"{dirname}/{filename}"
            if not path.is_file():
                problems.add("missing_output", "missing_output_file", rel)
                continue
            actual_size = path.stat().st_size
            actual_sha256 = _hash_file(path)
            files_count += 1
            bytes_count += actual_size
            if actual_size != size:
                problems.add("corrupted_output", "output_size_mismatch", rel)
            elif actual_sha256 != sha256:
                problems.add("corrupted_output", "output_checksum_mismatch", rel)
    expected_total = sum(len(members) for members in layout.values())
    if files_count != expected_total:
        problems.add(
            "wrong_count",
            "output_file_count_mismatch",
            f"output_files expected {expected_total} got {files_count}",
        )
    _validate_leftover(work, _expected_input_records(workload_id), problems)
    return files_count, bytes_count


def validate_output(workload_id, run_dir, worker_result, tool_capabilities):
    """Validate extraction outputs in the working directory run_dir."""
    started = time.perf_counter()
    _validate_workload_id(workload_id)
    work = Path(run_dir)
    problems = _Problems()
    worker = worker_result
    summary_v1 = _summary_v1(tool_capabilities)
    expected_warning_counts = _expected_warning_counts(workload_id, summary_v1)
    expected_warning_total = sum(expected_warning_counts.values())
    expected_warning_files = _expected_warning_files(workload_id, summary_v1)
    observed_counts, observed_pairs, _raw_warnings = _observations_from_warnings(worker)
    files_count = 0
    bytes_count = 0
    if not work.is_dir():
        problems.add("missing_output", "missing_work_dir")
    elif _workload_mode(workload_id) == "addons":
        files_count, bytes_count = _validate_addon_outputs(workload_id, work, problems)
    else:
        files_count, bytes_count = _validate_archive_outputs(
            workload_id, work, problems
        )
    _check_warnings(
        expected_warning_counts,
        expected_warning_files,
        observed_counts,
        observed_pairs,
        worker,
        problems,
    )
    _check_summary(workload_id, worker, expected_warning_total, summary_v1, problems)
    return {
        "status": problems.status(expected_warning_total),
        "reasons": sorted(set(problems.codes)),
        "details": sorted(set(problems.details))[:50],
        "files": files_count,
        "bytes": bytes_count,
        "expected_warnings": expected_warning_counts,
        "observed_warnings": observed_counts,
        "seconds": round(time.perf_counter() - started, 6),
    }
