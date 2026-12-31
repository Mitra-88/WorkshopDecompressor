import tempfile
import unittest
from pathlib import Path

from workshop_decompressor.gma_index import GmaIndexError, read_gma_manifest


def build_gma(
    version=3,
    entries=(),
    *,
    title=b"Title",
    author=b"Author",
    addon_json=b"{}",
    required=(b"required",),
    payload=b"",
    truncate_payload=0,
):
    data = bytearray(b"GMAD" + bytes([version]))
    data += b"\x00" * 16
    if version > 1:
        for item in required:
            data += item + b"\x00"
        data += b"\x00"
    data += title + b"\x00" + addon_json + b"\x00" + author + b"\x00"
    data += (1).to_bytes(4, "little")
    for number, (name, size, crc) in enumerate(entries, 1):
        data += number.to_bytes(4, "little")
        data += name.encode("utf-8") + b"\x00"
        data += size.to_bytes(8, "little")
        data += crc.to_bytes(4, "little")
    data += (0).to_bytes(4, "little")
    data += payload[: len(payload) - truncate_payload if truncate_payload else None]
    return bytes(data)


class GmaIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def _write(self, data, name="test.gma"):
        path = self.base / name
        path.write_bytes(data)
        return path

    def test_reads_v3_manifest(self):
        path = self._write(
            build_gma(
                entries=[
                    ("models/a.mdl", 5, 123),
                    ("materials/b.vmt", 0, 0),
                ],
                payload=b"12345",
            )
        )

        manifest = read_gma_manifest(path)

        self.assertEqual(manifest.version, 3)
        self.assertEqual(len(manifest.entries), 2)
        first, second = manifest.entries
        self.assertEqual(first.path, "models/a.mdl")
        self.assertEqual(first.size, 5)
        self.assertEqual(first.crc, 123)
        self.assertEqual(second.path, "materials/b.vmt")
        self.assertEqual(second.size, 0)
        self.assertEqual(second.crc, 0)

    def test_reads_v1_without_required_content_section(self):
        path = self._write(
            build_gma(version=1, entries=[("a.txt", 1, 7)], payload=b"x")
        )

        manifest = read_gma_manifest(path)

        self.assertEqual(manifest.version, 1)
        self.assertEqual(
            [(e.path, e.size, e.crc) for e in manifest.entries], [("a.txt", 1, 7)]
        )

    def test_reads_v2_with_empty_required_content_list(self):
        path = self._write(build_gma(version=2, required=(), entries=[]))

        manifest = read_gma_manifest(path)

        self.assertEqual(manifest.version, 2)
        self.assertEqual(manifest.entries, ())

    def test_rejects_bad_magic_and_version(self):
        cases = [
            b"NOPE" + b"\x00" * 40,
            build_gma(version=0),
            build_gma(version=4),
        ]
        for index, data in enumerate(cases):
            with self.subTest(index=index), self.assertRaises(GmaIndexError):
                read_gma_manifest(self._write(data, f"bad{index}.gma"))

    def test_rejects_truncated_header_and_payload(self):
        full = build_gma(entries=[("a.txt", 5, 1)], payload=b"12345")
        cases = [
            full[:3],
            full[:10],
            full[:-5],
        ]
        for index, data in enumerate(cases):
            with self.subTest(index=index), self.assertRaises(GmaIndexError):
                read_gma_manifest(self._write(data, f"trunc{index}.gma"))

    def test_rejects_unterminated_name(self):
        data = b"GMAD" + bytes([3]) + b"\x00" * 16 + b"title\x00{}\x00author\x00"
        data += (1).to_bytes(4, "little") + (1).to_bytes(4, "little") + b"unterminated"
        with self.assertRaises(GmaIndexError):
            read_gma_manifest(self._write(data, "unterminated.gma"))

    def test_missing_file_is_a_gma_error(self):
        with self.assertRaises(GmaIndexError):
            read_gma_manifest(self.base / "missing.gma")


if __name__ == "__main__":
    unittest.main()
