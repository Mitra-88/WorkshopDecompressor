import json
import tempfile
import unittest
from pathlib import Path

from workshop_decompressor.extraction_report import (
    ReportError,
    load_7zbridge_report,
    load_fastgmad_report,
)


class FastgmadReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def _write(self, payload):
        path = self.base / "report.json"
        if isinstance(payload, str):
            path.write_text(payload, encoding="utf-8")
        else:
            path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _valid(self):
        return {
            "v": 2,
            "tool": "fastgmad",
            "entries": [
                {
                    "index": 0,
                    "path": "models/a.mdl",
                    "output": "models/a.mdl",
                    "declared_size": 3,
                    "written": 3,
                    "crc_expected": 305419896,
                    "crc_actual": 305419896,
                    "crc_status": "match",
                    "status": "ok",
                },
                {
                    "index": 1,
                    "path": "../bad",
                    "output": "badnames/0.unk",
                    "declared_size": 0,
                    "written": 0,
                    "crc_expected": None,
                    "crc_actual": None,
                    "crc_status": "unrecorded",
                    "status": "bad_name",
                },
            ],
            "summary": {
                "entries": 2,
                "bad_names": 1,
                "crc_checked": 1,
                "crc_mismatch": 0,
            },
        }

    def test_loads_valid_fastgmad_report(self):
        report = load_fastgmad_report(self._write(self._valid()))

        self.assertEqual(report.v, 2)
        self.assertEqual(report.tool, "fastgmad")
        self.assertEqual(len(report.entries), 2)
        first, second = report.entries
        self.assertEqual(first.output, "models/a.mdl")
        self.assertEqual(first.crc_expected, 305419896)
        self.assertEqual(first.crc_status, "match")
        self.assertIsNone(second.crc_expected)
        self.assertEqual(second.status, "bad_name")
        self.assertEqual(report.summary.entries, 2)
        self.assertEqual(report.summary.bad_names, 1)

    def test_only_tool_field_is_checked_and_wrong_version_rejected(self):
        payload = self._valid()
        payload["v"] = 1
        with self.assertRaises(ReportError):
            load_fastgmad_report(self._write(payload))

        payload = self._valid()
        payload["tool"] = "other"
        with self.assertRaises(ReportError):
            load_fastgmad_report(self._write(payload))

    def test_rejects_malformed_json_missing_fields_and_wrong_types(self):
        cases = [
            "not json",
            "[]",
            {**self._valid(), "entries": None},
            {**self._valid(), "summary": None},
        ]
        broken = self._valid()
        broken["entries"][0]["declared_size"] = True
        cases.append(broken)
        broken = self._valid()
        broken["entries"][0]["crc_status"] = "unknown"
        cases.append(broken)
        broken = self._valid()
        broken["entries"][0]["status"] = "unknown"
        cases.append(broken)
        broken = self._valid()
        del broken["summary"]["crc_checked"]
        cases.append(broken)

        for payload in cases:
            with self.subTest(payload=payload), self.assertRaises(ReportError):
                load_fastgmad_report(self._write(payload))

    def test_missing_report_file_raises_report_error(self):
        with self.assertRaises(ReportError):
            load_fastgmad_report(self.base / "missing.json")


class SevenzipReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def _write(self, payload):
        path = self.base / "report.json"
        if isinstance(payload, str):
            path.write_text(payload, encoding="utf-8")
        else:
            path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _valid(self):
        return {
            "v": 1,
            "tool": "7zbridge",
            "library_version": "26.07",
            "archive": "example.zip",
            "open": {
                "result": "ok",
                "hresult": 0,
                "error_flags": [],
                "warning_flags": ["data_after_end"],
                "message": "",
            },
            "entries": [
                {
                    "index": 0,
                    "path": "a.txt",
                    "output": "a.txt",
                    "kind": "file",
                    "declared_size": 5,
                    "written": 5,
                    "crc_expected": 305419896,
                    "crc_actual": 305419896,
                    "op_code": 0,
                    "op_result": "ok",
                    "write_ok": True,
                    "reason": "",
                    "link_target": None,
                },
                {
                    "index": 1,
                    "path": "dir",
                    "output": "dir",
                    "kind": "dir",
                    "declared_size": None,
                    "written": None,
                    "crc_expected": None,
                    "crc_actual": None,
                    "op_code": 0,
                    "op_result": "ok",
                    "write_ok": True,
                    "reason": "",
                    "link_target": None,
                },
                {
                    "index": 2,
                    "path": "link",
                    "output": "link",
                    "kind": "symlink",
                    "declared_size": 5,
                    "written": 5,
                    "crc_expected": None,
                    "crc_actual": None,
                    "op_code": 0,
                    "op_result": "ok",
                    "write_ok": True,
                    "reason": "",
                    "link_target": "a.txt",
                },
            ],
            "archive_status": "warning",
        }

    def test_loads_valid_7zbridge_report(self):
        report = load_7zbridge_report(self._write(self._valid()))

        self.assertEqual(report.v, 1)
        self.assertEqual(report.library_version, "26.07")
        self.assertEqual(report.open.warning_flags, ("data_after_end",))
        self.assertEqual(report.archive_status, "warning")
        self.assertEqual(len(report.entries), 3)
        file_entry, dir_entry, link_entry = report.entries
        self.assertEqual(file_entry.kind, "file")
        self.assertEqual(file_entry.crc_actual, 305419896)
        self.assertEqual(dir_entry.kind, "dir")
        self.assertIsNone(dir_entry.declared_size)
        self.assertEqual(link_entry.kind, "symlink")
        self.assertEqual(link_entry.link_target, "a.txt")

    def test_rejects_bad_values(self):
        cases = []
        payload = self._valid()
        payload["v"] = 2
        cases.append(payload)
        payload = self._valid()
        payload["tool"] = "7zz"
        cases.append(payload)
        payload = self._valid()
        payload["entries"][0]["kind"] = "device"
        cases.append(payload)
        payload = self._valid()
        payload["entries"][0]["write_ok"] = 1
        cases.append(payload)
        payload = self._valid()
        payload["entries"][0]["op_result"] = ""
        cases.append(payload)
        payload = self._valid()
        payload["archive_status"] = "failed"
        cases.append(payload)
        payload = self._valid()
        payload["open"]["warning_flags"] = "data_after_end"
        cases.append(payload)

        for payload in cases:
            with self.subTest(payload=payload), self.assertRaises(ReportError):
                load_7zbridge_report(self._write(payload))


if __name__ == "__main__":
    unittest.main()
