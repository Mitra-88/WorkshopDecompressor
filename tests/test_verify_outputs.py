import os
import tempfile
import unittest
import zlib
from pathlib import Path

from workshop_decompressor.extraction_report import (
    FastgmadEntry,
    FastgmadReport,
    FastgmadSummary,
    SevenzipEntry,
    SevenzipOpenResult,
    SevenzipReport,
)
from workshop_decompressor.gma_index import GmaFile, GmaManifest
from workshop_decompressor.verify_outputs import (
    audit_archive_output,
    audit_gma_output,
    crc32_file,
)


def crc(data):
    return zlib.crc32(data) & 0xFFFFFFFF


class Tree:
    def __init__(self, test):
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def write(self, relative, data):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def mkdir(self, relative):
        path = self.root / relative
        path.mkdir(parents=True, exist_ok=True)
        return path


def fastgmad_entry(
    index, path, output, size, crc_expected, crc_actual, crc_status, status="ok"
):
    return FastgmadEntry(
        index=index,
        path=path,
        output=output,
        declared_size=size,
        written=size,
        crc_expected=crc_expected,
        crc_actual=crc_actual,
        crc_status=crc_status,
        status=status,
    )


def fastgmad_report(entries, summary=None):
    if summary is None:
        summary = FastgmadSummary(
            entries=len(entries),
            bad_names=sum(1 for e in entries if e.status == "bad_name"),
            crc_checked=sum(1 for e in entries if e.crc_expected is not None),
            crc_mismatch=sum(1 for e in entries if e.crc_status == "mismatch"),
        )
    return FastgmadReport(v=2, tool="fastgmad", entries=tuple(entries), summary=summary)


def archive_entry(
    index,
    path,
    output,
    kind="file",
    size=None,
    crc_expected=None,
    crc_actual=None,
    op_result="ok",
    op_code=0,
    write_ok=True,
    link_target=None,
    reason="",
):
    return SevenzipEntry(
        index=index,
        path=path,
        output=output,
        kind=kind,
        declared_size=size,
        written=size,
        crc_expected=crc_expected,
        crc_actual=crc_actual,
        op_code=op_code,
        op_result=op_result,
        write_ok=write_ok,
        reason=reason,
        link_target=link_target,
    )


def archive_report(
    entries,
    *,
    open_result="ok",
    error_flags=(),
    warning_flags=(),
    archive_status="ok",
):
    return SevenzipReport(
        v=1,
        tool="7zbridge",
        library_version="26.07",
        archive="example.zip",
        open=SevenzipOpenResult(
            result=open_result,
            hresult=0 if open_result == "ok" else -1,
            error_flags=tuple(error_flags),
            warning_flags=tuple(warning_flags),
            message="",
        ),
        entries=tuple(entries),
        archive_status=archive_status,
    )


def codes(result):
    return [problem.code for problem in result.failures], [
        problem.code for problem in result.warnings
    ]


class Crc32Tests(unittest.TestCase):
    def test_crc32_file_matches_zlib(self):
        tree = Tree(self)
        data = b"hello world" * 10000
        path = tree.write("a.bin", data)
        self.assertEqual(crc32_file(path), crc(data))


class GmaAuditTests(unittest.TestCase):
    def setUp(self):
        self.tree = Tree(self)
        self.root = self.tree.root
        self.data = b"hello"
        self.tree.write("models/a.mdl", self.data)
        self.manifest = GmaManifest(
            version=3,
            entries=(GmaFile(path="models/a.mdl", size=5, crc=crc(self.data)),),
        )

    def _report(self, **overrides):
        values = {
            "index": 0,
            "path": "models/a.mdl",
            "output": "models/a.mdl",
            "size": 5,
            "crc_expected": crc(self.data),
            "crc_actual": crc(self.data),
            "crc_status": "match",
        }
        values.update(overrides)
        return fastgmad_report([fastgmad_entry(**values)])

    def test_matching_output_is_clean_and_allows_addon_json(self):
        self.tree.write("addon.json", b"{}")

        result = audit_gma_output(self._report(), self.manifest, self.root)

        self.assertEqual(codes(result), ([], []))

    def test_missing_output_fails(self):
        (self.root / "models" / "a.mdl").unlink()

        result = audit_gma_output(self._report(), self.manifest, self.root)

        self.assertIn("missing_output", [p.code for p in result.failures])

    def test_unexpected_file_fails(self):
        self.tree.write("extra.txt", b"x")

        result = audit_gma_output(self._report(), self.manifest, self.root)

        self.assertIn("unexpected_output", [p.code for p in result.failures])

    def test_wrong_size_fails(self):
        self.tree.write("models/a.mdl", b"other data")

        result = audit_gma_output(self._report(), self.manifest, self.root)

        self.assertIn("size_mismatch", [p.code for p in result.failures])

    def test_crc_mismatch_reported_by_engine_is_a_warning(self):
        bad = b"HELLO"
        self.tree.write("models/a.mdl", bad)
        report = self._report(
            crc_actual=crc(bad),
            crc_status="mismatch",
        )

        result = audit_gma_output(report, self.manifest, self.root)

        failures, warnings = codes(result)
        self.assertEqual(failures, [])
        self.assertIn("crc_mismatch", warnings)

    def test_disk_crc_mismatch_with_matching_report_is_a_failure(self):
        bad = b"HELLO"
        self.tree.write("models/a.mdl", bad)
        report = self._report(
            crc_actual=crc(self.data),
            crc_status="match",
        )

        result = audit_gma_output(report, self.manifest, self.root)

        self.assertIn("verification_mismatch", [p.code for p in result.failures])
        self.assertNotIn("crc_mismatch", [p.code for p in result.warnings])

    def test_unrecorded_crc_is_accepted_without_checksum_claim(self):
        data = b"HELLO"
        self.tree.write("models/a.mdl", data)
        manifest = GmaManifest(
            version=3, entries=(GmaFile(path="models/a.mdl", size=5, crc=0),)
        )
        report = fastgmad_report(
            [
                fastgmad_entry(
                    0, "models/a.mdl", "models/a.mdl", 5, None, None, "unrecorded"
                )
            ]
        )

        result = audit_gma_output(report, manifest, self.root)

        self.assertEqual(codes(result), ([], []))

    def test_bad_name_is_a_warning_and_reads_redirected_output(self):
        tmp = Tree(self)
        tmp.write("badnames/0.unk", b"hello")
        manifest = GmaManifest(
            version=3, entries=(GmaFile(path="../bad", size=5, crc=0),)
        )
        report = fastgmad_report(
            [
                fastgmad_entry(
                    0,
                    "../bad",
                    "badnames/0.unk",
                    5,
                    None,
                    None,
                    "unrecorded",
                    status="bad_name",
                )
            ]
        )

        result = audit_gma_output(report, manifest, tmp.root)

        self.assertEqual([p.code for p in result.failures], [])
        self.assertEqual([p.code for p in result.warnings], ["bad_name"])

    def test_unsafe_output_path_is_rejected(self):
        report = fastgmad_report(
            [
                fastgmad_entry(
                    0,
                    "models/a.mdl",
                    "../escape",
                    5,
                    crc(self.data),
                    crc(self.data),
                    "match",
                )
            ]
        )

        result = audit_gma_output(report, self.manifest, self.root)

        self.assertIn("invalid_output_path", [p.code for p in result.failures])

    def test_manifest_and_summary_mismatches_fail(self):
        report = self._report()
        report = FastgmadReport(
            v=report.v,
            tool=report.tool,
            entries=report.entries,
            summary=FastgmadSummary(
                entries=99, bad_names=0, crc_checked=1, crc_mismatch=0
            ),
        )
        result = audit_gma_output(report, self.manifest, self.root)
        self.assertIn("report_inconsistent", [p.code for p in result.failures])

        report = fastgmad_report(
            [
                fastgmad_entry(
                    0,
                    "wrong/path.mdl",
                    "models/a.mdl",
                    5,
                    crc(self.data),
                    crc(self.data),
                    "match",
                )
            ]
        )
        result = audit_gma_output(report, self.manifest, self.root)
        self.assertIn("manifest_mismatch", [p.code for p in result.failures])

    def test_write_error_entry_fails(self):
        report = fastgmad_report(
            [
                fastgmad_entry(
                    0,
                    "models/a.mdl",
                    "models/a.mdl",
                    5,
                    crc(self.data),
                    None,
                    "not_checked",
                    "write_error",
                )
            ]
        )
        result = audit_gma_output(report, self.manifest, self.root)
        self.assertIn("write_error", [p.code for p in result.failures])


class ArchiveAuditTests(unittest.TestCase):
    def setUp(self):
        self.tree = Tree(self)
        self.root = self.tree.root
        self.data = b"hello"
        self.tree.write("a.txt", self.data)

    def _entry(self, **overrides):
        values = {
            "index": 0,
            "path": "a.txt",
            "output": "a.txt",
            "kind": "file",
            "size": 5,
            "crc_expected": crc(self.data),
            "crc_actual": crc(self.data),
            "op_result": "ok",
        }
        values.update(overrides)
        return archive_entry(**values)

    def test_matching_output_is_clean(self):
        result = audit_archive_output(archive_report([self._entry()]), self.root)
        self.assertEqual(codes(result), ([], []))

    def test_missing_and_unexpected_outputs_fail(self):
        (self.root / "a.txt").unlink()
        result = audit_archive_output(archive_report([self._entry()]), self.root)
        self.assertIn("missing_output", [p.code for p in result.failures])

        self.tree.write("a.txt", self.data)
        self.tree.write("extra", b"x")
        result = audit_archive_output(archive_report([self._entry()]), self.root)
        self.assertIn("unexpected_output", [p.code for p in result.failures])

    def test_wrong_size_and_crc_fail(self):
        self.tree.write("a.txt", b"HELLO")
        result = audit_archive_output(
            archive_report([self._entry(crc_actual=crc(b"HELLO"))]), self.root
        )
        self.assertIn("crc_mismatch", [p.code for p in result.failures])

        result = audit_archive_output(
            archive_report(
                [
                    self._entry(
                        size=6,
                        crc_expected=crc(b"hello!"),
                        crc_actual=crc(b"HELLO!"),
                    )
                ]
            ),
            self.root,
        )
        self.assertIn("size_mismatch", [p.code for p in result.failures])

    def test_data_after_end_policy(self):
        report = archive_report([self._entry(op_result="data_after_end", op_code=6)])
        result = audit_archive_output(report, self.root)
        self.assertIn("data_after_end", [p.code for p in result.failures])

    def test_fatal_operation_results_fail(self):
        for op_result, op_code in (
            ("crc_error", 3),
            ("data_error", 2),
            ("unsupported_method", 1),
            ("unexpected_end", 5),
            ("mystery", 99),
        ):
            with self.subTest(op_result=op_result):
                report = archive_report(
                    [self._entry(op_result=op_result, op_code=op_code)]
                )
                result = audit_archive_output(report, self.root)
                if op_result == "unexpected_end":
                    self.assertIn("unexpected_end", [p.code for p in result.warnings])
                else:
                    self.assertIn(
                        f"operation_{op_result}", [p.code for p in result.failures]
                    )

    def test_write_failure_and_open_failures(self):
        report = archive_report([self._entry(write_ok=False)])
        result = audit_archive_output(report, self.root)
        self.assertIn("write_error", [p.code for p in result.failures])

        report = archive_report([self._entry()], open_result="error")
        result = audit_archive_output(report, self.root)
        self.assertIn("open_error", [p.code for p in result.failures])

        report = archive_report([self._entry()], error_flags=["headers_error"])
        result = audit_archive_output(report, self.root)
        self.assertIn("open_error_flags", [p.code for p in result.failures])

        report = archive_report([self._entry()], error_flags=["unexpected_end"])
        result = audit_archive_output(report, self.root)
        self.assertEqual([p.code for p in result.failures], [])
        self.assertIn("unexpected_end", [p.code for p in result.warnings])

        report = archive_report([self._entry()], warning_flags=["data_after_end"])
        result = audit_archive_output(report, self.root)
        self.assertEqual([p.code for p in result.failures], [])
        self.assertIn("open_warning_flags", [p.code for p in result.warnings])

        report = archive_report([self._entry()], archive_status="error")
        result = audit_archive_output(report, self.root)
        self.assertIn("archive_error", [p.code for p in result.failures])

    def test_directory_and_symlink_entries(self):
        self.tree.mkdir("dir")
        report = archive_report(
            [
                self._entry(),
                self._entry(
                    index=1,
                    path="dir",
                    output="dir",
                    kind="dir",
                    size=None,
                    crc_expected=None,
                    crc_actual=None,
                ),
            ]
        )
        result = audit_archive_output(report, self.root)
        self.assertEqual(codes(result), ([], []))
        (self.root / "dir").rmdir()

        link = self.root / "link"
        bad_link = self.root / "badlink"
        try:
            os.symlink("a.txt", link)
        except OSError, NotImplementedError:
            self.skipTest("symlinks are not available on this platform")
        report = archive_report(
            [
                self._entry(),
                self._entry(
                    index=1,
                    path="link",
                    output="link",
                    kind="symlink",
                    size=None,
                    crc_expected=None,
                    crc_actual=None,
                    link_target="a.txt",
                ),
            ]
        )
        result = audit_archive_output(report, self.root)
        self.assertEqual(codes(result), ([], []))

        try:
            os.symlink("../outside", bad_link)
        except OSError, NotImplementedError:
            self.skipTest("symlinks are not available on this platform")
        report = archive_report(
            [
                self._entry(),
                self._entry(
                    index=1,
                    path="badlink",
                    output="badlink",
                    kind="symlink",
                    size=None,
                    crc_expected=None,
                    crc_actual=None,
                    link_target="../outside",
                ),
            ]
        )
        result = audit_archive_output(report, self.root)
        self.assertIn("unsafe_symlink", [p.code for p in result.failures])

    def test_unsafe_output_path_is_rejected(self):
        report = archive_report([self._entry(output="../escape")])
        result = audit_archive_output(report, self.root)
        self.assertIn("invalid_output_path", [p.code for p in result.failures])

    def test_empty_archive_accepts_empty_output_directory(self):
        empty = Tree(self)
        result = audit_archive_output(archive_report([]), empty.root)
        self.assertEqual(codes(result), ([], []))

    def test_missing_output_root_fails(self):
        result = audit_archive_output(
            archive_report([self._entry()]), self.root / "missing"
        )
        self.assertIn("missing_output_root", [p.code for p in result.failures])


if __name__ == "__main__":
    unittest.main()
