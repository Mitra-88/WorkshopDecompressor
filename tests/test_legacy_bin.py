import lzma
import tempfile
import unittest
from pathlib import Path

from workshop_decompressor.legacy_bin import (
    LegacyBinError,
    extract_legacy_bin,
)

TEST_DIR = Path(__file__).resolve().parent
FIXTURE = TEST_DIR / "fixtures" / "Legacy-Addon.bin"


class LegacyBinTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def _extract(self, data):
        source = self.base / "addon.bin"
        source.write_bytes(data)
        destination = self.base / "out.gma"
        result = extract_legacy_bin(source, destination)
        return result, destination

    def test_fixture_extracts_with_known_size_and_trailing_bytes(self):
        result, destination = self._extract(FIXTURE.read_bytes())

        self.assertEqual(result.declared_size, 50226)
        self.assertEqual(result.written_size, 50226)
        self.assertEqual(result.trailing_bytes, 8)
        self.assertEqual(destination.stat().st_size, 50226)
        self.assertEqual(destination.read_bytes()[:4], b"GMAD")

    def test_arbitrary_trailing_data_is_counted_not_rejected(self):
        gma = b"GMAD" + b"payload"
        payload = lzma.compress(gma, format=lzma.FORMAT_ALONE) + b"TRAILING!"
        result, destination = self._extract(payload)

        self.assertEqual(result.trailing_bytes, 9)
        self.assertEqual(destination.read_bytes(), gma)

    def test_truncated_stream_fails(self):
        with self.assertRaises(LegacyBinError):
            self._extract(FIXTURE.read_bytes()[:-100])

    def test_corrupt_stream_fails(self):
        data = bytearray(FIXTURE.read_bytes())
        data[100] ^= 0xFF
        with self.assertRaises(LegacyBinError):
            self._extract(bytes(data))

    def test_too_short_input_fails(self):
        with self.assertRaises(LegacyBinError):
            self._extract(b"short")

    def test_non_gma_payload_fails(self):
        payload = lzma.compress(b"not a gma", format=lzma.FORMAT_ALONE)
        with self.assertRaises(LegacyBinError):
            self._extract(payload)

    def test_declared_size_mismatch_fails(self):
        data = bytearray(FIXTURE.read_bytes())
        declared = int.from_bytes(data[5:13], "little")
        data[5:13] = (declared + 1).to_bytes(8, "little")
        with self.assertRaises(LegacyBinError):
            self._extract(bytes(data))


if __name__ == "__main__":
    unittest.main()
