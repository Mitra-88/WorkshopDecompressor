import contextlib
import hashlib
import json
import lzma
import platform
import random
import shutil
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

TEST_DIR = Path(__file__).resolve().parent
CORE_DIR = TEST_DIR.parent / "core"
for path in (TEST_DIR, CORE_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

try:
    import bench_fixtures
except ImportError:
    bench_fixtures = None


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
QUICK_WORKLOADS = (
    "archive_single_7z",
    "mix_4_0_2",
    "mix_0_2_6",
    "mix_1_1_8",
)


def bundled_tools():
    system = platform.system()
    suffix = ".exe" if system == "Windows" else ""
    base = TEST_DIR.parent / "Bin" / system
    return {
        "seven_zip": str(base / f"7zz{suffix}"),
        "fastgmad": str(base / f"fastgmad{suffix}"),
    }


@unittest.skipIf(bench_fixtures is None, "bench_fixtures.py not available yet")
class WorkloadSelectionTests(unittest.TestCase):
    def test_constants_match_contract(self):
        self.assertEqual(tuple(bench_fixtures.FULL_WORKLOADS), FULL_WORKLOADS)
        self.assertEqual(tuple(bench_fixtures.QUICK_WORKLOADS), QUICK_WORKLOADS)
        self.assertEqual(bench_fixtures.RECIPE_VERSION, 1)
        self.assertEqual(bench_fixtures.SCHEMA_VERSION, 1)

    def test_default_and_profiles(self):
        self.assertEqual(bench_fixtures.resolve_workloads(), list(FULL_WORKLOADS))
        self.assertEqual(
            bench_fixtures.resolve_workloads(profile="full"), list(FULL_WORKLOADS)
        )
        self.assertEqual(
            bench_fixtures.resolve_workloads(profile="quick"), list(QUICK_WORKLOADS)
        )

    def test_explicit_cases_preserve_order_and_canonicalize(self):
        resolved = bench_fixtures.resolve_workloads(cases="mix_1_1_8,volume,mix_4_0_2")
        self.assertEqual(resolved, ["mix_1_1_8", "volume", "mix_4_0_2"])

    def test_invalid_case_lists_are_rejected(self):
        bad = (
            "",
            "   ",
            "volume,",
            ",volume",
            "volume,,mix_4_0_2",
            "volume, volume",
            "volume,volume",
            "not_a_workload",
            "VOLUME",
        )
        for cases in bad:
            with self.subTest(cases=cases), self.assertRaises(ValueError):
                bench_fixtures.resolve_workloads(cases=cases)

    def test_invalid_profile_or_combination_is_rejected(self):
        with self.assertRaises(ValueError):
            bench_fixtures.resolve_workloads(profile="unknown")
        with self.assertRaises(ValueError):
            bench_fixtures.resolve_workloads(profile="quick", cases="mix_4_0_2")
        for cases in (
            "mix_4_0_2,mix_4_0_2",
            " mix_4_0_2",
            "mix_4_0_2 ",
            "mix_4_0_2,,volume",
        ):
            with self.subTest(cases=cases), self.assertRaises(ValueError):
                bench_fixtures.resolve_workloads(cases=cases)

    def test_mix_workload_definitions_preserve_reported_combinations(self):
        expected = {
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
        for workload, counts in expected.items():
            with self.subTest(workload=workload):
                definition = bench_fixtures.workload_definition(workload)
                text = json.dumps(definition)
                self.assertEqual(definition["mode"], "archives")
                values = []
                for key in sorted(definition["parameters"]):
                    value = definition["parameters"][key]
                    if isinstance(value, int) and not isinstance(value, bool):
                        values.append(value)
                for count in counts:
                    if count:
                        self.assertIn(count, values)
                self.assertIsInstance(text, str)


@unittest.skipIf(bench_fixtures is None, "bench_fixtures.py not available yet")
class WorkloadDefinitionTests(unittest.TestCase):
    def test_every_definition_is_json_safe_and_stable(self):
        for workload in FULL_WORKLOADS:
            with self.subTest(workload=workload):
                first = bench_fixtures.workload_definition(workload)
                second = bench_fixtures.workload_definition(workload)
                self.assertEqual(first, second)
                json.dumps(first)
                self.assertEqual(
                    first["definition_sha256"], second["definition_sha256"]
                )
                self.assertRegex(first["definition_sha256"], r"^[0-9a-f]{64}$")
                for key in (
                    "definition_sha256",
                    "mode",
                    "parameters",
                    "expected",
                    "profiles",
                ):
                    self.assertIn(key, first)
                self.assertIn(first["mode"], ("addons", "archives"))
                self.assertIsInstance(first["parameters"], dict)
                self.assertIsInstance(first["expected"], dict)
                self.assertIsInstance(first["profiles"], list)
                self.assertTrue(first["profiles"])
                self.assertIn(first["mode"], ("addons", "archives"))

    def test_modes_and_profiles_match_contract(self):
        addon_ids = {"volume", "fastgmad_single", "fastgmad_multi"}
        for workload in FULL_WORKLOADS:
            with self.subTest(workload=workload):
                definition = bench_fixtures.workload_definition(workload)
                self.assertEqual(
                    definition["mode"],
                    "addons" if workload in addon_ids else "archives",
                )
                if workload in QUICK_WORKLOADS:
                    self.assertIn("quick", definition["profiles"])
                self.assertIn("full", definition["profiles"])

    def test_definitions_distinguish_different_workloads(self):
        hashes = {
            workload: bench_fixtures.workload_definition(workload)["definition_sha256"]
            for workload in FULL_WORKLOADS
        }
        self.assertEqual(len(set(hashes.values())), len(FULL_WORKLOADS))

    def test_unknown_workload_definition_raises(self):
        with self.assertRaises(ValueError):
            bench_fixtures.workload_definition("missing_workload")


@unittest.skipIf(bench_fixtures is None, "bench_fixtures.py not available yet")
class PlanAndCapabilitiesTests(unittest.TestCase):
    def test_compile_plan_is_json_safe_and_deterministic(self):
        first = bench_fixtures.compile_plan(list(QUICK_WORKLOADS))
        second = bench_fixtures.compile_plan(list(QUICK_WORKLOADS))
        self.assertEqual(first, second)
        json.dumps(first)
        text = json.dumps(first).lower()
        self.assertIn("workspace", text)
        self.assertIn("artifact", text)
        self.assertIn("peak", text)

    def test_compile_plan_contract_fields_and_totals(self):
        plan = bench_fixtures.compile_plan(list(QUICK_WORKLOADS))
        expected_keys = {
            "schema_version",
            "recipe_version",
            "workloads",
            "artifacts",
            "artifact_names",
            "estimated_artifact_bytes",
            "per_workload",
            "peak_workspace_bytes",
            "peak_disk_bytes",
        }
        self.assertTrue(expected_keys.issubset(plan))
        self.assertEqual(plan["workloads"], list(QUICK_WORKLOADS))
        self.assertEqual(plan["schema_version"], bench_fixtures.SCHEMA_VERSION)
        self.assertEqual(plan["recipe_version"], bench_fixtures.RECIPE_VERSION)
        self.assertEqual(
            plan["estimated_artifact_bytes"],
            sum(item["estimated_bytes"] for item in plan["artifacts"]),
        )
        self.assertEqual(
            plan["peak_workspace_bytes"],
            max(item["peak_workspace_bytes"] for item in plan["per_workload"].values()),
        )
        self.assertEqual(
            plan["peak_disk_bytes"],
            plan["estimated_artifact_bytes"] + plan["peak_workspace_bytes"],
        )
        for artifact in plan["artifacts"]:
            for key in ("id", "recipe", "tool", "file_count", "estimated_bytes"):
                self.assertIn(key, artifact)
        for workload, estimate in plan["per_workload"].items():
            self.assertIn(workload, QUICK_WORKLOADS)
            for key in (
                "input_files",
                "input_bytes",
                "output_files",
                "output_bytes",
                "scratch_bytes",
                "peak_workspace_bytes",
            ):
                self.assertIn(key, estimate)
                self.assertIsInstance(estimate[key], int)
                self.assertGreaterEqual(estimate[key], 0)
            self.assertEqual(
                estimate["peak_workspace_bytes"],
                estimate["input_bytes"]
                + estimate["output_bytes"]
                + estimate["scratch_bytes"],
            )

    def test_compile_plan_for_all_workloads_mentions_each(self):
        plan = bench_fixtures.compile_plan(list(FULL_WORKLOADS))
        text = json.dumps(plan)
        for workload in FULL_WORKLOADS:
            self.assertIn(workload, text)

    def test_compile_plan_rejects_invalid_ids(self):
        with self.assertRaises(ValueError):
            bench_fixtures.compile_plan(["unknown"])
        with self.assertRaises(ValueError):
            bench_fixtures.compile_plan([])

    def test_tool_capabilities_probe_does_not_modify_repo(self):
        tools = bundled_tools()
        if (
            not Path(tools["seven_zip"]).exists()
            or not Path(tools["fastgmad"]).exists()
        ):
            self.skipTest("bundled tools not available for this platform")
        before = {
            str(path): (path.stat().st_size, path.stat().st_mtime_ns)
            for path in Path(tools["seven_zip"]).parent.iterdir()
        }
        capabilities = bench_fixtures.collect_tool_capabilities(tools)
        json.dumps(capabilities)
        self.assertIn("fastgmad_summary_v1", capabilities)
        self.assertIn("strict_supported", capabilities)
        self.assertIsInstance(capabilities["fastgmad_summary_v1"], bool)
        self.assertIsInstance(capabilities["strict_supported"], bool)
        after = {
            str(path): (path.stat().st_size, path.stat().st_mtime_ns)
            for path in Path(tools["seven_zip"]).parent.iterdir()
        }
        self.assertEqual(before, after)

    def test_tool_capabilities_report_summary_support_on_supported_platforms(self):
        tools = bundled_tools()
        if not Path(tools["fastgmad"]).exists():
            self.skipTest("bundled fastgmad not available for this platform")
        if platform.system() == "Darwin":
            self.skipTest("Darwin fastgmad is an older build without summary v1")
        capabilities = bench_fixtures.collect_tool_capabilities(tools)
        self.assertIs(capabilities["fastgmad_summary_v1"], True)
        self.assertIs(capabilities["strict_supported"], True)

    def test_tool_capabilities_missing_tool_reports_false(self):
        capabilities = bench_fixtures.collect_tool_capabilities(
            {
                "seven_zip": str(Path(tempfile.gettempdir()) / "missing-7zz"),
                "fastgmad": str(Path(tempfile.gettempdir()) / "missing-fastgmad"),
            }
        )
        self.assertEqual(
            capabilities, {"fastgmad_summary_v1": False, "strict_supported": False}
        )


def _clear_all_caches():
    if bench_fixtures is None:
        return
    for value in vars(bench_fixtures).values():
        cache_clear = getattr(value, "cache_clear", None)
        if callable(cache_clear):
            cache_clear()


def _reset_known_metadata():
    if bench_fixtures is None:
        return
    for name in ("_KNOWN_ARTIFACT_META", "_KNOWN_FIXTURE_MANIFESTS", "_FALLBACK_META"):
        mapping = getattr(bench_fixtures, name, None)
        if isinstance(mapping, dict):
            mapping.clear()


@contextlib.contextmanager
def tiny_recipe():
    if bench_fixtures is None:
        yield
        return
    block_bytes = 4096
    gmas = bench_fixtures.VOLUME_TOTAL_GMAS
    bins = bench_fixtures.VOLUME_TOTAL_BINS
    min_size = 512
    max_size = 2048
    rng = random.Random(bench_fixtures.VOLUME_SEED)
    sizes = tuple(
        int(min_size + (max_size - min_size) * rng.random() ** 4)
        for _ in range(gmas + bins)
    )
    _clear_all_caches()
    _reset_known_metadata()
    try:
        with mock.patch.multiple(
            bench_fixtures,
            VOLUME_MIN_SIZE=min_size,
            VOLUME_MAX_SIZE=max_size,
            VOLUME_FILL_BYTES=256,
            _VOLUME_SIZES=sizes,
            GMA_BLOCK_BYTES=block_bytes,
            _ZERO_CHUNK=b"\x00" * block_bytes,
            SINGLE_BYTES=2 * block_bytes,
            MULTI_ENTRIES=6,
            MULTI_ENTRY_BYTES=1024,
            SEMIRAND_BYTES=4096,
            PLAIN_BYTES=8192,
            VOLUME_SEED=bench_fixtures.VOLUME_SEED,
        ):
            _clear_all_caches()
            yield
    finally:
        _clear_all_caches()
        _reset_known_metadata()


def parse_gma(data):
    assert data[:4] == b"GMAD", "bad GMA magic"
    assert data[4] == 3, "unexpected GMA version"
    offset = 5 + 16

    def read_nul(position):
        end = data.index(b"\x00", position)
        return data[position:end].decode("utf-8"), end + 1

    while True:
        value, offset = read_nul(offset)
        if value == "":
            break
    title, offset = read_nul(offset)
    description, offset = read_nul(offset)
    author, offset = read_nul(offset)
    version = struct.unpack_from("<I", data, offset)[0]
    offset += 4
    entries = []
    while True:
        index = struct.unpack_from("<I", data, offset)[0]
        offset += 4
        if index == 0:
            break
        name, offset = read_nul(offset)
        size = struct.unpack_from("<Q", data, offset)[0]
        offset += 8
        crc = struct.unpack_from("<I", data, offset)[0]
        offset += 4
        entries.append({"index": index, "name": name, "size": size, "crc": crc})
    return {
        "title": title,
        "description": description,
        "author": author,
        "version": version,
        "entries": entries,
        "payload": data[offset:],
    }


@unittest.skipIf(bench_fixtures is None, "bench_fixtures.py not available yet")
class FixtureDeterminismTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wd-fixture-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_volume_fixture_bytes_and_crcs_are_deterministic_and_valid(self):
        with tiny_recipe():
            first = self.tmp / "first"
            second = self.tmp / "second"
            info_first = bench_fixtures.write_volume_fixture_files(first)
            info_second = bench_fixtures.write_volume_fixture_files(second)
            first_names = sorted(path.name for path in first.iterdir())
            second_names = sorted(path.name for path in second.iterdir())
            self.assertEqual(first_names, second_names)
            self.assertEqual(info_first, info_second)
            for name in first_names:
                with self.subTest(name=name):
                    self.assertEqual(
                        hashlib.sha256((first / name).read_bytes()).hexdigest(),
                        hashlib.sha256((second / name).read_bytes()).hexdigest(),
                    )
            sizes = bench_fixtures.volume_sizes()
            self.assertEqual(
                info_first["expected_sizes"],
                {
                    **{
                        f"data_{i}.bin": sizes[i]
                        for i in range(bench_fixtures.VOLUME_TOTAL_GMAS)
                    },
                    **{
                        f"legacy_{i}.bin": sizes[bench_fixtures.VOLUME_TOTAL_GMAS + i]
                        for i in range(bench_fixtures.VOLUME_TOTAL_BINS)
                    },
                },
            )
            for index in range(bench_fixtures.VOLUME_TOTAL_GMAS):
                name = f"volume_{index:03d}.gma"
                parsed = parse_gma((first / name).read_bytes())
                self.assertEqual(len(parsed["entries"]), 1)
                entry = parsed["entries"][0]
                self.assertEqual(entry["name"], f"build/data_{index}.bin")
                self.assertEqual(entry["size"], sizes[index])
                self.assertEqual(len(parsed["payload"]), sizes[index])
                self.assertEqual(
                    entry["crc"], zlib.crc32(parsed["payload"]) & 0xFFFFFFFF
                )
                fill = bench_fixtures._volume_fill(index, sizes[index])
                self.assertEqual(parsed["payload"][: len(fill)], fill)
                self.assertEqual(
                    parsed["payload"][len(fill) :], b"\x00" * (sizes[index] - len(fill))
                )
            for index in range(bench_fixtures.VOLUME_TOTAL_BINS):
                name = f"legacy_{index:03d}.bin"
                raw = (first / name).read_bytes()
                self.assertTrue(raw.endswith(bench_fixtures.LEGACY_BIN_TRAILER))
                decompressor = lzma.LZMADecompressor(format=lzma.FORMAT_ALONE)
                inner = decompressor.decompress(raw)
                parsed = parse_gma(inner)
                self.assertEqual(len(parsed["entries"]), 1)
                entry = parsed["entries"][0]
                expected_size = sizes[bench_fixtures.VOLUME_TOTAL_GMAS + index]
                self.assertEqual(entry["name"], f"build/legacy_{index}.bin")
                self.assertEqual(entry["size"], expected_size)
                self.assertEqual(len(parsed["payload"]), expected_size)
                self.assertEqual(
                    entry["crc"], zlib.crc32(parsed["payload"]) & 0xFFFFFFFF
                )

    def test_gma_artifact_builders_are_deterministic_with_verified_crcs(self):
        with tiny_recipe():
            for artifact_id, entry_name, entry_count in (
                ("gma_single_big", "build/single.bin", 1),
                ("gma_multi_big", "build/f_0000.bin", bench_fixtures.MULTI_ENTRIES),
            ):
                with self.subTest(artifact_id=artifact_id):
                    dir_a = self.tmp / f"{artifact_id}-a"
                    dir_b = self.tmp / f"{artifact_id}-b"
                    dir_a.mkdir()
                    dir_b.mkdir()
                    entry_a = bench_fixtures._BUILDERS[artifact_id](dir_a, None)
                    entry_b = bench_fixtures._BUILDERS[artifact_id](dir_b, None)
                    self.assertEqual(entry_a, entry_b)
                    ok, why = bench_fixtures._validate_artifact_entry(
                        artifact_id, entry_a, dir_a, entry_a["toolchain_key"]
                    )
                    self.assertTrue(ok, why)
                    record = entry_a["files"][0]
                    bytes_a = (dir_a / record["name"]).read_bytes()
                    bytes_b = (dir_b / record["name"]).read_bytes()
                    self.assertEqual(bytes_a, bytes_b)
                    self.assertEqual(
                        hashlib.sha256(bytes_a).hexdigest(), record["sha256"]
                    )
                    parsed = parse_gma(bytes_a)
                    self.assertEqual(len(parsed["entries"]), entry_count)
                    self.assertEqual(parsed["entries"][0]["name"], entry_name)
                    self.assertEqual(
                        len(parsed["payload"]),
                        sum(item["size"] for item in parsed["entries"]),
                    )
                    offset = 0
                    for item in parsed["entries"]:
                        piece = parsed["payload"][offset : offset + item["size"]]
                        offset += item["size"]
                        self.assertEqual(item["crc"], zlib.crc32(piece) & 0xFFFFFFFF)
                    member = entry_a["members"][0]
                    if entry_count == 1:
                        self.assertEqual(
                            hashlib.sha256(parsed["payload"]).hexdigest(),
                            member["sha256"],
                        )
                    else:
                        piece = parsed["payload"][: parsed["entries"][0]["size"]]
                        self.assertEqual(
                            hashlib.sha256(piece).hexdigest(), member["sha256"]
                        )

    def test_archive_artifacts_are_deterministic_and_extractable(self):
        tools = bundled_tools()
        if not Path(tools["seven_zip"]).is_file():
            self.skipTest("bundled 7zz unavailable for this platform")
        with tiny_recipe():
            seven_info = bench_fixtures._seven_zip_info(tools)
            for artifact_id in (
                "archive_wide_7z",
                "archive_standalone_xz",
                "archive_standalone_bz2",
                "archive_plain_tar_gz",
            ):
                with self.subTest(artifact_id=artifact_id):
                    dir_a = self.tmp / f"{artifact_id}-a"
                    dir_b = self.tmp / f"{artifact_id}-b"
                    dir_a.mkdir()
                    dir_b.mkdir()
                    entry_a = bench_fixtures._BUILDERS[artifact_id](dir_a, seven_info)
                    entry_b = bench_fixtures._BUILDERS[artifact_id](dir_b, seven_info)
                    self.assertEqual(entry_a, entry_b)
                    ok, why = bench_fixtures._validate_artifact_entry(
                        artifact_id, entry_a, dir_a, entry_a["toolchain_key"]
                    )
                    self.assertTrue(ok, why)
                    record = entry_a["files"][0]
                    bytes_a = (dir_a / record["name"]).read_bytes()
                    bytes_b = (dir_b / record["name"]).read_bytes()
                    self.assertEqual(bytes_a, bytes_b)
                    self.assertEqual(
                        hashlib.sha256(bytes_a).hexdigest(), record["sha256"]
                    )
                    if artifact_id == "archive_plain_tar_gz":
                        self.assertEqual(bytes_a[4:8], b"\x00\x00\x00\x00")
                        import io
                        import tarfile

                        with tarfile.open(
                            fileobj=io.BytesIO(bytes_a), mode="r:gz"
                        ) as archive:
                            member = archive.getmember("data.bin")
                            self.assertEqual(member.mtime, bench_fixtures.FIXED_MTIME)
                            self.assertEqual(member.uid, 0)
                            self.assertEqual(member.gid, 0)
                            payload = archive.extractfile(member).read()
                        self.assertEqual(
                            hashlib.sha256(payload).hexdigest(),
                            bench_fixtures._plain_sha256(),
                        )
                    else:
                        out_dir = self.tmp / f"{artifact_id}-out"
                        import subprocess

                        result = subprocess.run(
                            [
                                tools["seven_zip"],
                                "x",
                                str(dir_a / record["name"]),
                                f"-o{out_dir}",
                                "-y",
                            ],
                            stdin=subprocess.DEVNULL,
                            capture_output=True,
                            text=True,
                            errors="replace",
                            check=False,
                        )
                        self.assertEqual(result.returncode, 0, result.stderr)
                        extracted = [
                            path for path in out_dir.rglob("*") if path.is_file()
                        ]
                        self.assertEqual(len(extracted), 1)
                        self.assertEqual(
                            hashlib.sha256(extracted[0].read_bytes()).hexdigest(),
                            bench_fixtures._semirand_sha256(),
                        )


@unittest.skipIf(bench_fixtures is None, "bench_fixtures.py not available yet")
class FixtureCacheAndManifestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wd-fixture-cache-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.tools = bundled_tools()
        if (
            not Path(self.tools["seven_zip"]).is_file()
            or not Path(self.tools["fastgmad"]).is_file()
        ):
            self.skipTest("bundled tools unavailable for this platform")

    def _has_staging_leftovers(self, cache):
        names = [path.name for path in cache.iterdir()]
        return [
            name
            for name in names
            if name.startswith((".staging-", ".trash-", ".manifest-"))
        ]

    def test_ensure_fixtures_publishes_manifest_and_reuses_valid_cache(self):
        with tiny_recipe():
            cache = self.tmp / "cache"
            result = bench_fixtures.ensure_fixtures(cache, ["mix_4_0_2"], self.tools)
            self.assertEqual(
                result["artifact_status"],
                {"archive_wide_7z": "generated", "archive_plain_tar_gz": "generated"},
            )
            manifest_path = cache / "manifest.json"
            self.assertTrue(manifest_path.is_file())
            document = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(document["schema_version"], bench_fixtures.SCHEMA_VERSION)
            self.assertEqual(document["recipe_version"], bench_fixtures.RECIPE_VERSION)
            self.assertEqual(
                set(document["artifacts"]), {"archive_wide_7z", "archive_plain_tar_gz"}
            )
            self.assertEqual(self._has_staging_leftovers(cache), [])
            for artifact_id in document["artifacts"]:
                self.assertTrue((cache / "artifacts" / artifact_id).is_dir())
            manifest_bytes = manifest_path.read_bytes()
            reused = bench_fixtures.ensure_fixtures(cache, ["mix_4_0_2"], self.tools)
            self.assertEqual(
                reused["artifact_status"],
                {"archive_wide_7z": "reused", "archive_plain_tar_gz": "reused"},
            )
            self.assertEqual(manifest_path.read_bytes(), manifest_bytes)
            self.assertEqual(self._has_staging_leftovers(cache), [])

            manifest = bench_fixtures.fixture_manifest("mix_4_0_2", cache, self.tools)
            for key in (
                "definition_sha256",
                "tree_sha256",
                "total_bytes",
                "artifact_names",
                "files",
                "members",
                "toolchain_key",
            ):
                self.assertIn(key, manifest)
            self.assertRegex(manifest["tree_sha256"], r"^[0-9a-f]{64}$")
            self.assertEqual(
                manifest["artifact_names"], ["archive_plain_tar_gz", "archive_wide_7z"]
            )
            self.assertEqual(
                manifest["definition_sha256"],
                bench_fixtures.workload_definition("mix_4_0_2")["definition_sha256"],
            )
            names = [item["name"] for item in manifest["files"]]
            self.assertEqual(
                names,
                sorted(
                    [f"wide_{i:02d}.7z" for i in range(4)]
                    + [f"plain_{i:02d}.tar.gz" for i in range(2)]
                ),
            )
            self.assertEqual(
                manifest["total_bytes"],
                sum(item["bytes"] for item in manifest["files"]),
            )
            self.assertEqual(len(manifest["members"]), 2)
            self.assertEqual(
                {item["name"] for item in manifest["members"]},
                {"payload.bin", "data.bin"},
            )

    def test_ensure_fixtures_regenerates_corruption_and_manifest_tampering(self):
        with tiny_recipe():
            cache = self.tmp / "cache"
            bench_fixtures.ensure_fixtures(cache, ["fastgmad_multi"], self.tools)
            artifact_file = cache / "artifacts" / "gma_multi_big" / "multi_big.gma"
            clean_bytes = artifact_file.read_bytes()
            manifest_path = cache / "manifest.json"
            clean_manifest = manifest_path.read_bytes()

            tampered = bytearray(clean_bytes)
            tampered[len(tampered) // 2] ^= 0xFF
            artifact_file.write_bytes(bytes(tampered))
            with self.assertRaises(bench_fixtures.FixtureError):
                bench_fixtures.populate_workload(
                    "fastgmad_multi", cache, self.tmp / "run-corrupt", self.tools
                )
            repaired = bench_fixtures.ensure_fixtures(
                cache, ["fastgmad_multi"], self.tools
            )
            self.assertEqual(
                repaired["artifact_status"], {"gma_multi_big": "regenerated"}
            )
            self.assertEqual(artifact_file.read_bytes(), clean_bytes)
            self.assertEqual(manifest_path.read_bytes(), clean_manifest)
            self.assertEqual(self._has_staging_leftovers(cache), [])

            artifact_file.write_bytes(clean_bytes[:100])
            repaired = bench_fixtures.ensure_fixtures(
                cache, ["fastgmad_multi"], self.tools
            )
            self.assertEqual(
                repaired["artifact_status"], {"gma_multi_big": "regenerated"}
            )
            self.assertEqual(artifact_file.read_bytes(), clean_bytes)

            artifact_file.unlink()
            repaired = bench_fixtures.ensure_fixtures(
                cache, ["fastgmad_multi"], self.tools
            )
            self.assertEqual(
                repaired["artifact_status"], {"gma_multi_big": "regenerated"}
            )
            self.assertEqual(artifact_file.read_bytes(), clean_bytes)

            document = json.loads(manifest_path.read_text(encoding="utf-8"))
            document["artifacts"]["gma_multi_big"]["recipe_version"] = 99
            manifest_path.write_text(json.dumps(document), encoding="utf-8")
            repaired = bench_fixtures.ensure_fixtures(
                cache, ["fastgmad_multi"], self.tools
            )
            self.assertEqual(
                repaired["artifact_status"], {"gma_multi_big": "regenerated"}
            )
            self.assertEqual(
                json.loads(manifest_path.read_text(encoding="utf-8")),
                json.loads(clean_manifest),
            )

            manifest_path.write_text("{not json", encoding="utf-8")
            rebuilt = bench_fixtures.ensure_fixtures(
                cache, ["fastgmad_multi"], self.tools
            )
            self.assertEqual(rebuilt["artifact_status"], {"gma_multi_big": "generated"})

            document = json.loads(manifest_path.read_text(encoding="utf-8"))
            document["schema_version"] = 2
            manifest_path.write_text(json.dumps(document), encoding="utf-8")
            rebuilt = bench_fixtures.ensure_fixtures(
                cache, ["fastgmad_multi"], self.tools
            )
            self.assertEqual(rebuilt["artifact_status"], {"gma_multi_big": "generated"})

            document = json.loads(manifest_path.read_text(encoding="utf-8"))
            old_entry = document["artifacts"].pop("gma_multi_big")
            manifest_path.write_text(json.dumps(document), encoding="utf-8")
            with self.assertRaises(bench_fixtures.FixtureError):
                bench_fixtures.populate_workload(
                    "fastgmad_multi", cache, self.tmp / "run-missing-entry", self.tools
                )
            rebuilt = bench_fixtures.ensure_fixtures(
                cache, ["fastgmad_multi"], self.tools
            )
            self.assertEqual(rebuilt["artifact_status"], {"gma_multi_big": "generated"})
            self.assertEqual(rebuilt["artifacts"]["gma_multi_big"], old_entry)

    def test_ensure_fixtures_toolchain_change_forces_rebuild(self):
        with tiny_recipe():
            cache = self.tmp / "cache"
            bench_fixtures.ensure_fixtures(cache, ["archive_single_7z"], self.tools)
            real_info = bench_fixtures._seven_zip_info(self.tools)
            fake_info = dict(real_info)
            fake_info["toolchain_key"] = "7zz:" + "a" * 64
            with mock.patch.object(
                bench_fixtures, "_seven_zip_info", return_value=fake_info
            ):
                rebuilt = bench_fixtures.ensure_fixtures(
                    cache, ["archive_single_7z"], self.tools
                )
                self.assertEqual(
                    rebuilt["artifact_status"], {"archive_wide_7z": "regenerated"}
                )
                with (
                    mock.patch.object(
                        bench_fixtures, "_seven_zip_info", return_value=real_info
                    ),
                    self.assertRaises(bench_fixtures.FixtureError),
                ):
                    bench_fixtures.fixture_manifest(
                        "archive_single_7z", cache, self.tools
                    )

    def test_fixture_build_failure_is_not_published(self):
        with tiny_recipe():
            cache = self.tmp / "cache"
            original = bench_fixtures._BUILDERS["gma_multi_big"]

            def failing_build(dest, _seven):
                (Path(dest) / "multi_big.gma").write_bytes(b"partial")
                raise bench_fixtures.FixtureError("synthetic builder failure")

            with (
                mock.patch.dict(
                    bench_fixtures._BUILDERS, {"gma_multi_big": failing_build}
                ),
                self.assertRaises(bench_fixtures.FixtureError),
            ):
                bench_fixtures.ensure_fixtures(cache, ["fastgmad_multi"], self.tools)
            self.assertFalse((cache / "artifacts" / "gma_multi_big").exists())
            self.assertEqual(self._has_staging_leftovers(cache), [])
            manifest_path = cache / "manifest.json"
            if manifest_path.exists():
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                self.assertNotIn("gma_multi_big", manifest["artifacts"])
            self.assertIs(bench_fixtures._BUILDERS["gma_multi_big"], original)
            fixed = bench_fixtures.ensure_fixtures(
                cache, ["fastgmad_multi"], self.tools
            )
            self.assertEqual(fixed["artifact_status"], {"gma_multi_big": "generated"})

    def test_artifact_publish_failure_restores_previous_artifact(self):
        with tiny_recipe():
            cache = self.tmp / "cache"
            bench_fixtures.ensure_fixtures(cache, ["archive_single_7z"], self.tools)
            artifact_id = "archive_wide_7z"
            artifact_dir = cache / "artifacts" / artifact_id
            self.assertTrue(artifact_dir.is_dir())
            original_files = {
                path.relative_to(artifact_dir): path.read_bytes()
                for path in artifact_dir.rglob("*")
                if path.is_file()
            }
            seven_info = bench_fixtures._seven_zip_info(self.tools)
            real_replace = bench_fixtures.os.replace

            def failing_replace(src, dst):
                if Path(dst) == artifact_dir:
                    raise OSError("replace failed")
                return real_replace(src, dst)

            with (
                mock.patch.object(
                    bench_fixtures.os, "replace", side_effect=failing_replace
                ),
                self.assertRaises(OSError),
            ):
                bench_fixtures._build_and_publish_artifact(
                    artifact_id, cache, seven_info
                )
            self.assertTrue(artifact_dir.exists())
            self.assertEqual(
                {
                    path.relative_to(artifact_dir): path.read_bytes()
                    for path in artifact_dir.rglob("*")
                    if path.is_file()
                },
                original_files,
            )
            self.assertEqual(
                [p.name for p in cache.iterdir() if p.name.startswith(".trash-")],
                [],
            )
            self.assertEqual(
                [path for path in cache.iterdir() if path.name.startswith(".staging-")],
                [],
            )

    def test_manifest_atomic_write_failure_preserves_previous_manifest(self):
        with tiny_recipe():
            cache = self.tmp / "cache"
            bench_fixtures.ensure_fixtures(cache, ["fastgmad_single"], self.tools)
            manifest_path = cache / "manifest.json"
            original = manifest_path.read_bytes()
            with (
                mock.patch.object(
                    bench_fixtures.os, "replace", side_effect=OSError("disk full")
                ),
                self.assertRaises(OSError),
            ):
                bench_fixtures._write_manifest_atomic(cache, {})
            self.assertEqual(manifest_path.read_bytes(), original)
            self.assertEqual(
                [p.name for p in cache.iterdir() if p.name.startswith(".manifest-")], []
            )
            bench_fixtures._write_manifest_atomic(cache, {})
            self.assertEqual(
                json.loads(manifest_path.read_text(encoding="utf-8"))["artifacts"], {}
            )

    def test_populate_workload_copies_fresh_verified_inputs(self):
        with tiny_recipe():
            cache = self.tmp / "cache"
            bench_fixtures.ensure_fixtures(cache, ["fastgmad_single"], self.tools)
            run_dir = self.tmp / "run"
            populated = bench_fixtures.populate_workload(
                "fastgmad_single", cache, run_dir, self.tools
            )
            self.assertEqual(Path(populated["cwd"]), run_dir / "data")
            manifest = populated["fixture_manifest"]
            self.assertEqual(
                [item["name"] for item in manifest["files"]],
                [
                    f"single_{index}.gma"
                    for index in range(bench_fixtures.SINGLE_INSTANCES)
                ],
            )
            work = Path(populated["cwd"])
            for item in manifest["files"]:
                path = work / item["name"]
                self.assertTrue(path.is_file())
                self.assertEqual(path.stat().st_size, item["bytes"])
                self.assertEqual(
                    hashlib.sha256(path.read_bytes()).hexdigest(), item["sha256"]
                )
            (work / "extra.txt").write_text("stale", encoding="utf-8")
            (work / "nested").mkdir()
            (work / "nested" / "junk").write_text("x", encoding="utf-8")
            first = work / "single_0.gma"
            corrupt = bytearray(first.read_bytes())
            corrupt[100] ^= 0xFF
            first.write_bytes(bytes(corrupt))
            repopulated = bench_fixtures.populate_workload(
                "fastgmad_single", cache, run_dir, self.tools
            )
            self.assertFalse((work / "extra.txt").exists())
            self.assertFalse((work / "nested").exists())
            self.assertEqual(repopulated["fixture_manifest"], manifest)
            for item in manifest["files"]:
                path = work / item["name"]
                self.assertEqual(
                    hashlib.sha256(path.read_bytes()).hexdigest(), item["sha256"]
                )

            cached = cache / "artifacts" / "gma_single_big" / "single_big.gma"
            cached_bytes = bytearray(cached.read_bytes())
            cached_bytes[50] ^= 0xFF
            cached.write_bytes(bytes(cached_bytes))
            with self.assertRaises(bench_fixtures.FixtureError):
                bench_fixtures.populate_workload(
                    "fastgmad_single", cache, self.tmp / "run-corrupt-cache", self.tools
                )
            bench_fixtures.ensure_fixtures(cache, ["fastgmad_single"], self.tools)
            bench_fixtures.populate_workload(
                "fastgmad_single", cache, self.tmp / "run-repaired", self.tools
            )

    def test_populate_and_ensure_reject_paths_inside_repo_or_cache(self):
        with tiny_recipe():
            cache = self.tmp / "cache"
            bench_fixtures.ensure_fixtures(cache, ["fastgmad_single"], self.tools)
            with self.assertRaises(bench_fixtures.FixtureError):
                bench_fixtures.populate_workload(
                    "fastgmad_single", cache, cache / "nested", self.tools
                )
            inside_repo = bench_fixtures.PROJECT_ROOT / "_wd_bench_cache_reject_test"
            self.assertFalse(inside_repo.exists())
            with self.assertRaises(bench_fixtures.FixtureError):
                bench_fixtures.ensure_fixtures(
                    inside_repo, ["fastgmad_single"], self.tools
                )
            self.assertFalse(inside_repo.exists())
            with self.assertRaises(bench_fixtures.FixtureError):
                bench_fixtures.populate_workload(
                    "fastgmad_single", cache, inside_repo, self.tools
                )
            self.assertFalse(inside_repo.exists())
            with self.assertRaises(bench_fixtures.FixtureError):
                bench_fixtures.populate_workload(
                    "fastgmad_single", inside_repo, self.tmp / "run", self.tools
                )
            with self.assertRaises(bench_fixtures.FixtureError):
                bench_fixtures.populate_workload(
                    "fastgmad_single",
                    self.tmp / "empty-cache",
                    self.tmp / "run",
                    self.tools,
                )
            with self.assertRaises(bench_fixtures.FixtureError):
                bench_fixtures.fixture_manifest(
                    "fastgmad_single", self.tmp / "empty-cache"
                )

    def test_invalid_ids_fail_before_any_cache_work(self):
        with tiny_recipe():
            cache = self.tmp / "never-created"
            for ids in ([], ["unknown"], ["fastgmad_single", "fastgmad_single"]):
                with self.subTest(ids=ids):
                    with self.assertRaises(ValueError):
                        bench_fixtures.ensure_fixtures(cache, ids, self.tools)
                    self.assertFalse(cache.exists())


if __name__ == "__main__":
    unittest.main()
