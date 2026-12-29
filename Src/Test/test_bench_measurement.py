import ctypes
import json
import math
import os
import platform
import shutil
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

TEST_DIR = Path(__file__).resolve().parent
CORE_DIR = TEST_DIR.parent / "Core"
for path in (TEST_DIR, CORE_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

try:
    import bench_measurement
except ImportError:
    bench_measurement = None


def python_argv(code):
    return [sys.executable, "-c", code]


@unittest.skipIf(bench_measurement is None, "bench_measurement.py not available yet")
class MeasurementBasicsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wd-bench-measure-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_success_result_has_contract_keys_and_types(self):
        result = bench_measurement.run_process_tree(
            python_argv("print('hello-measure')"), str(self.tmp)
        )
        expected_keys = {
            "wall_seconds",
            "cpu_seconds",
            "peak_memory_mib",
            "peak_memory_kind",
            "processes_total",
            "processes_active_at_query",
            "returncode",
            "stdout",
            "stderr",
            "timed_out",
            "error",
            "accounting",
        }
        self.assertTrue(expected_keys.issubset(result))
        self.assertIsInstance(result["wall_seconds"], float)
        self.assertGreaterEqual(result["wall_seconds"], 0.0)
        self.assertTrue(math.isfinite(result["wall_seconds"]))
        self.assertEqual(result["returncode"], 0)
        self.assertIn("hello-measure", result["stdout"])
        self.assertEqual(result["stderr"], "")
        self.assertIs(result["timed_out"], False)
        self.assertIsNone(result["error"])
        if platform.system() == "Windows":
            self.assertEqual(result["accounting"], "windows_job_object")
            self.assertEqual(result["peak_memory_kind"], "job_commit")
            self.assertIsInstance(result["peak_memory_mib"], float)
            self.assertGreater(result["peak_memory_mib"], 0.0)
            self.assertIsInstance(result["processes_total"], int)
            self.assertGreaterEqual(result["processes_total"], 1)
            self.assertEqual(result["processes_active_at_query"], 0)
        else:
            self.assertEqual(result["accounting"], "posix_rusage_children")
            self.assertIsNone(result["peak_memory_mib"])
            self.assertIsNone(result["peak_memory_kind"])
            self.assertIsNone(result["processes_total"])
            self.assertIsNone(result["processes_active_at_query"])

    def test_nonzero_exit_returns_result_not_exception(self):
        result = bench_measurement.run_process_tree(
            python_argv(
                "import sys; print('out'); print('err', file=sys.stderr); sys.exit(7)"
            ),
            str(self.tmp),
        )
        self.assertEqual(result["returncode"], 7)
        self.assertIs(result["timed_out"], False)
        self.assertIsNone(result["error"])
        self.assertIn("out", result["stdout"])
        self.assertIn("err", result["stderr"])

    def test_missing_executable_raises_measurement_error(self):
        with self.assertRaises(bench_measurement.MeasurementError):
            bench_measurement.run_process_tree(
                [str(self.tmp / "no-such-binary.exe")], str(self.tmp)
            )

    def test_timeout_returns_error_and_kills_worker(self):
        result = bench_measurement.run_process_tree(
            python_argv(
                "import time; print('started', flush=True); time.sleep(30); print('finished')"
            ),
            str(self.tmp),
            timeout_seconds=2.0,
        )
        self.assertIs(result["timed_out"], True)
        self.assertIsInstance(result["error"], str)
        self.assertTrue(result["error"])
        self.assertNotIn("finished", result["stdout"])
        self.assertIn("started", result["stdout"])

    def test_environment_is_json_safe_and_excludes_absolute_paths(self):
        system = platform.system()
        suffix = ".exe" if system == "Windows" else ""
        bin_dir = TEST_DIR.parent / "Bin" / system
        tool_paths = {
            "seven_zip": str(bin_dir / f"7zz{suffix}"),
            "fastgmad": str(bin_dir / f"fastgmad{suffix}"),
        }
        env = bench_measurement.collect_environment(tool_paths, capacity=8, budget=6)
        json.dumps(env)
        for key in ("os", "python", "cpu", "memory", "storage", "tools"):
            self.assertIn(key, env)
        text = json.dumps(env)
        self.assertNotIn(str(TEST_DIR), text)
        self.assertNotIn(str(Path.home()), text)
        self.assertNotIn(os.environ.get("USERNAME", "\0"), text)
        self.assertNotIn(os.environ.get("USER", "\0"), text)
        self.assertEqual(env["cpu"]["available_cpus"], 8)
        self.assertEqual(env["cpu"]["cpu_budget"], 6)
        self.assertEqual(env["storage"]["reliable"], False)
        for tool in ("seven_zip", "fastgmad"):
            self.assertIn(tool, env["tools"])
            self.assertIn("sha256", env["tools"][tool])
            self.assertRegex(env["tools"][tool]["sha256"], r"^[0-9a-f]{64}$")
            self.assertNotIn(str(bin_dir), json.dumps(env["tools"][tool]))

    def test_jitter_probe_reports_ordered_statistics(self):
        probe = bench_measurement.TimerJitterProbe(interval_ms=2.0)
        probe.start()
        time.sleep(0.1)
        stats = probe.stop()
        for key in (
            "interval_ms",
            "samples",
            "missed",
            "p50_ms",
            "p95_ms",
            "p99_ms",
            "max_ms",
        ):
            self.assertIn(key, stats)
        self.assertEqual(stats["interval_ms"], 2.0)
        self.assertIsInstance(stats["samples"], int)
        self.assertGreaterEqual(stats["samples"], 1)
        self.assertIsInstance(stats["missed"], int)
        self.assertGreaterEqual(stats["missed"], 0)
        self.assertGreaterEqual(stats["p50_ms"], 0.0)
        self.assertLessEqual(stats["p50_ms"], stats["p95_ms"])
        self.assertLessEqual(stats["p95_ms"], stats["p99_ms"])
        self.assertLessEqual(stats["p99_ms"], stats["max_ms"])

    def test_jitter_probe_without_samples_uses_none_not_zero(self):
        probe = bench_measurement.TimerJitterProbe(interval_ms=1000.0)
        probe.start()
        stats = probe.stop()
        self.assertEqual(stats["samples"], 0)
        self.assertEqual(stats["missed"], 0)
        self.assertIsNone(stats["p50_ms"])
        self.assertIsNone(stats["p95_ms"])
        self.assertIsNone(stats["p99_ms"])
        self.assertIsNone(stats["max_ms"])

    def test_jitter_probe_rejects_invalid_intervals_and_double_start(self):
        for value in (0, -1.0, float("nan"), float("inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                bench_measurement.TimerJitterProbe(interval_ms=value)
        probe = bench_measurement.TimerJitterProbe(interval_ms=50.0)
        self.assertEqual(probe.stop()["samples"], 0)
        probe.start()
        try:
            with self.assertRaises(RuntimeError):
                probe.start()
        finally:
            probe.stop()

    def test_wall_is_external_monotonic_perf_counter_not_reported_time(self):
        readings = iter([100.0, 100.25, 100.25, 100.25, 100.25, 100.25, 100.25])
        with mock.patch.object(
            bench_measurement.time, "perf_counter", side_effect=lambda: next(readings)
        ):
            result = bench_measurement.run_process_tree(
                python_argv("print('ok')"), str(self.tmp)
            )
        self.assertEqual(result["wall_seconds"], 0.25)
        self.assertEqual(result["returncode"], 0)

    def test_environment_is_passed_to_child_process(self):
        environment = os.environ.copy()
        environment["WD_BENCH_TEST_VALUE"] = "value with spaces"
        result = bench_measurement.run_process_tree(
            python_argv("import os; print(os.environ['WD_BENCH_TEST_VALUE'])"),
            str(self.tmp),
            env=environment,
        )
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertIn("value with spaces", result["stdout"].strip())

    def test_invalid_arguments_rejected(self):
        with self.assertRaises(bench_measurement.MeasurementError):
            bench_measurement.run_process_tree([], str(self.tmp))
        for timeout in (0, -1.0, float("nan"), float("inf")):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                bench_measurement.run_process_tree(
                    python_argv("pass"), str(self.tmp), timeout_seconds=timeout
                )


@unittest.skipIf(bench_measurement is None, "bench_measurement.py not available yet")
@unittest.skipUnless(os.name != "nt", "POSIX rusage accounting only")
class PosixMeasurementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wd-bench-posix-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_child_and_grandchild_cpu_is_counted(self):
        code = (
            "import subprocess, sys\n"
            "subprocess.run([sys.executable, '-c', "
            "'x = 0\\nfor i in range(400000): x += i'], check=True)\n"
        )
        result = bench_measurement.run_process_tree(python_argv(code), str(self.tmp))
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertEqual(result["accounting"], "posix_rusage_children")
        self.assertIsInstance(result["cpu_seconds"], float)
        self.assertGreater(result["cpu_seconds"], 0.0)
        self.assertIsNone(result["peak_memory_mib"])
        self.assertIsNone(result["processes_total"])


@unittest.skipIf(bench_measurement is None, "bench_measurement.py not available yet")
@unittest.skipUnless(platform.system() == "Windows", "Windows Job Object only")
class WindowsLiveMeasurementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wd-bench-win-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_descendant_cpu_and_process_accounting(self):
        code = (
            "import subprocess, sys\n"
            "subprocess.run([sys.executable, '-c', "
            "'x = 0\\nfor i in range(400000): x += i'], check=True)\n"
        )
        result = bench_measurement.run_process_tree(python_argv(code), str(self.tmp))
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertEqual(result["accounting"], "windows_job_object")
        self.assertIsInstance(result["cpu_seconds"], float)
        self.assertGreater(result["cpu_seconds"], 0.0)
        self.assertIsInstance(result["peak_memory_mib"], float)
        self.assertGreater(result["peak_memory_mib"], 0.0)
        self.assertEqual(result["peak_memory_kind"], "job_commit")
        self.assertIsInstance(result["processes_total"], int)
        self.assertGreaterEqual(result["processes_total"], 2)
        self.assertEqual(result["processes_active_at_query"], 0)

    @staticmethod
    def _pid_alive(pid):
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.GetExitCodeProcess.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_ulong),
        ]
        kernel32.GetExitCodeProcess.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.OpenProcess(0x1000, 0, int(pid))
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == 259
        finally:
            kernel32.CloseHandle(handle)

    def test_timeout_kills_grandchild(self):
        pid_file = self.tmp / "grandchild.pid"
        grand_code = (
            "import os, time; from pathlib import Path; "
            f"Path({str(pid_file)!r}).write_text(str(os.getpid())); time.sleep(30)"
        )
        child_code = (
            "import subprocess, sys, time\n"
            f"grand = {grand_code!r}\n"
            "subprocess.Popen([sys.executable, '-c', grand])\n"
            "time.sleep(30)\n"
        )
        result = bench_measurement.run_process_tree(
            python_argv(child_code), str(self.tmp), timeout_seconds=3.0
        )
        self.assertIs(result["timed_out"], True)
        self.assertIsInstance(result["error"], str)
        self.assertTrue(result["error"])
        self.assertEqual(result["processes_active_at_query"], 0)
        deadline = time.monotonic() + 2.0
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(
            pid_file.exists(), "grandchild did not start and record its PID"
        )
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 2.0
        alive = True
        while time.monotonic() < deadline:
            alive = self._pid_alive(pid)
            if not alive:
                break
            time.sleep(0.02)
        self.assertFalse(alive, f"grandchild pid {pid} survived job timeout")


class _BasicLimit(ctypes.Structure):
    _fields_ = [("LimitFlags", ctypes.c_ulong)]


class _ExtendedLimit(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimit),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _Accounting(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_longlong),
        ("TotalKernelTime", ctypes.c_longlong),
        ("TotalPageFaultCount", ctypes.c_ulong),
        ("TotalProcesses", ctypes.c_ulong),
        ("ActiveProcesses", ctypes.c_ulong),
        ("TotalTerminatedProcesses", ctypes.c_ulong),
    ]


class _StartupInfo(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("hStdInput", ctypes.c_void_p),
        ("hStdOutput", ctypes.c_void_p),
        ("hStdError", ctypes.c_void_p),
    ]


class _StartupInfoEx(ctypes.Structure):
    _fields_ = [("StartupInfo", _StartupInfo), ("lpAttributeList", ctypes.c_void_p)]


class _ProcessInfo(ctypes.Structure):
    _fields_ = [
        ("hProcess", ctypes.c_void_p),
        ("hThread", ctypes.c_void_p),
        ("dwProcessId", ctypes.c_ulong),
        ("dwThreadId", ctypes.c_ulong),
    ]


class FakeKernel32:
    def __init__(self):
        self.calls = []
        self.closed = []
        self.last_error = 0
        self.fail = set()
        self.job_handle = 100
        self.process_handle = 200
        self.thread_handle = 201
        self.exit_code = 0
        self.wait_results = [0]
        self.accounting = [
            {
                "TotalUserTime": 10_000_000,
                "TotalKernelTime": 20_000_000,
                "TotalProcesses": 3,
                "ActiveProcesses": 0,
                "TotalTerminatedProcesses": 0,
            }
        ]
        self.accounting_index = 0
        self.peak_job_memory = 50 * 1024 * 1024
        self.attribute_updates = []
        self.attribute_sizes = []
        self.deleted_attribute_lists = 0
        self.set_limit_flags = None
        self.created_flags = None
        self.attribute_list_live_at_create = None
        self.jobs_terminated = []

    def CreateJobObjectW(self, attributes, name):
        self.calls.append(("CreateJobObjectW",))
        if "CreateJobObjectW" in self.fail:
            self.last_error = 5
            return 0
        return self.job_handle

    def SetInformationJobObject(self, job, info_class, pointer, size):
        self.calls.append(("SetInformationJobObject", job, info_class))
        if "SetInformationJobObject" in self.fail:
            self.last_error = 87
            return 0
        self.set_limit_flags = pointer._obj.BasicLimitInformation.LimitFlags
        return 1

    def InitializeProcThreadAttributeList(self, pointer, count, flags, size_pointer):
        self.calls.append(("InitializeProcThreadAttributeList", pointer is None))
        if "InitializeProcThreadAttributeList" in self.fail:
            self.last_error = 87
            return 0
        if pointer is None:
            size_pointer._obj.value = 64
        return 1

    def UpdateProcThreadAttribute(
        self, pointer, flags, attr, value, size, reserved, out
    ):
        self.calls.append(("UpdateProcThreadAttribute", attr))
        if "UpdateProcThreadAttribute" in self.fail:
            self.last_error = 87
            return 0
        self.attribute_updates.append(attr)
        self.attribute_sizes.append(size)
        return 1

    def DeleteProcThreadAttributeList(self, pointer):
        self.calls.append(("DeleteProcThreadAttributeList",))
        self.deleted_attribute_lists += 1

    def CreateProcessW(
        self, app, command, pa, ta, inherit, flags, env, cwd, startup_ptr, pi_ptr
    ):
        self.calls.append(("CreateProcessW", flags, inherit))
        if "CreateProcessW" in self.fail:
            self.last_error = 2
            return 0
        self.created_flags = flags
        self.attribute_list_live_at_create = bool(startup_ptr._obj.lpAttributeList)
        pi_ptr._obj.hProcess = self.process_handle
        pi_ptr._obj.hThread = self.thread_handle
        pi_ptr._obj.dwProcessId = 10
        pi_ptr._obj.dwThreadId = 11
        return 1

    def WaitForSingleObject(self, handle, milliseconds):
        self.calls.append(("WaitForSingleObject", handle, milliseconds))
        if handle == self.process_handle and self.wait_results:
            return self.wait_results.pop(0)
        return 0

    def GetExitCodeProcess(self, handle, pointer):
        self.calls.append(("GetExitCodeProcess", handle))
        if "GetExitCodeProcess" in self.fail:
            self.last_error = 6
            return 0
        pointer._obj.value = self.exit_code
        return 1

    def TerminateJobObject(self, job, code):
        self.calls.append(("TerminateJobObject", job, code))
        self.jobs_terminated.append((job, code))
        return 1

    def TerminateProcess(self, handle, code):
        self.calls.append(("TerminateProcess", handle, code))
        return 1

    def QueryInformationJobObject(self, job, info_class, pointer, size, returned):
        self.calls.append(("QueryInformationJobObject", job, info_class))
        if (
            f"Query{info_class}" in self.fail
            or "QueryInformationJobObject" in self.fail
        ):
            self.last_error = 5
            return 0
        if info_class == 1:
            entry = self.accounting[
                min(self.accounting_index, len(self.accounting) - 1)
            ]
            self.accounting_index += 1
            for key, value in entry.items():
                setattr(pointer._obj, key, value)
        elif info_class == 9:
            pointer._obj.PeakJobMemoryUsed = self.peak_job_memory
        return 1

    def CloseHandle(self, handle):
        self.calls.append(("CloseHandle", handle))
        self.closed.append(handle)
        return 1


def make_fake_windows_api(kernel32):
    return types.SimpleNamespace(
        kernel32=kernel32,
        HANDLE=ctypes.c_void_p,
        DWORD=ctypes.c_ulong,
        BOOL=ctypes.c_int,
        LPWSTR=ctypes.c_wchar_p,
        EXTENDED_LIMIT=_ExtendedLimit,
        ACCOUNTING=_Accounting,
        STARTUPINFOEXW=_StartupInfoEx,
        PROCESS_INFORMATION=_ProcessInfo,
    )


def fake_windows_last_error(kernel32):
    return mock.patch.object(
        bench_measurement.ctypes,
        "get_last_error",
        side_effect=lambda: kernel32.last_error,
        create=True,
    )


@unittest.skipIf(bench_measurement is None, "bench_measurement.py not available yet")
class WindowsJobApiTests(unittest.TestCase):
    def api(self, kernel32=None):
        kernel32 = kernel32 or FakeKernel32()
        return kernel32, make_fake_windows_api(kernel32)

    def run_windows(self, api, argv=None, timeout=10.0, env=None):
        kernel32 = api.kernel32
        fake_msvcrt = types.SimpleNamespace(get_osfhandle=lambda fd: 9000 + fd)
        with (
            mock.patch.object(bench_measurement, "_windows_api", return_value=api),
            mock.patch.dict(sys.modules, {"msvcrt": fake_msvcrt}),
            mock.patch.object(
                bench_measurement.os, "set_handle_inheritable", create=True
            ) as set_inheritable,
            fake_windows_last_error(kernel32),
        ):
            try:
                result = bench_measurement._run_windows(
                    argv or ["python", "-c", "pass"], None, env, timeout
                )
            finally:
                self.inheritable_calls = set_inheritable.call_args_list
        return result

    def test_create_job_sets_kill_on_close_and_checks_errors(self):
        kernel32, api = self.api()
        job = bench_measurement._create_job(api)
        self.assertEqual(job, 100)
        self.assertEqual(
            kernel32.set_limit_flags,
            bench_measurement._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
        )
        self.assertIn(("SetInformationJobObject", 100, 9), kernel32.calls)

        kernel32, api = self.api()
        kernel32.fail.add("CreateJobObjectW")
        with (
            fake_windows_last_error(kernel32),
            self.assertRaises(bench_measurement.MeasurementError) as ctx,
        ):
            bench_measurement._create_job(api)
        self.assertIn("WinError 5", str(ctx.exception))
        self.assertNotIn(("SetInformationJobObject", 100, 9), kernel32.calls)

        kernel32, api = self.api()
        kernel32.fail.add("SetInformationJobObject")
        with (
            fake_windows_last_error(kernel32),
            self.assertRaises(bench_measurement.MeasurementError) as ctx,
        ):
            bench_measurement._create_job(api)
        self.assertIn("WinError 87", str(ctx.exception))
        self.assertIn(100, kernel32.closed)

    def test_attribute_list_orders_job_then_handle_and_cleans_on_failure(self):
        kernel32, api = self.api()
        handles = [10, 11, 12]
        _buffer, pointer, _jobs, _handles = bench_measurement._build_attribute_list(
            api, 100, handles
        )
        self.assertTrue(pointer)
        self.assertEqual(
            kernel32.attribute_updates,
            [
                bench_measurement._PROC_THREAD_ATTRIBUTE_JOB_LIST,
                bench_measurement._PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
            ],
        )
        self.assertEqual(kernel32.deleted_attribute_lists, 0)

        kernel32, api = self.api()
        kernel32.fail.add("UpdateProcThreadAttribute")
        with (
            fake_windows_last_error(kernel32),
            self.assertRaises(bench_measurement.MeasurementError),
        ):
            bench_measurement._build_attribute_list(api, 100, handles)
        self.assertEqual(kernel32.deleted_attribute_lists, 1)

    def test_query_job_failure_is_never_zero_filled(self):
        kernel32, api = self.api()
        kernel32.fail.add("Query1")
        with (
            fake_windows_last_error(kernel32),
            self.assertRaises(bench_measurement.MeasurementError),
        ):
            bench_measurement._query_job(api, 100)
        self.assertNotIn(("QueryInformationJobObject", 100, 9), kernel32.calls)

        kernel32, api = self.api()
        kernel32.fail.add("Query9")
        with (
            fake_windows_last_error(kernel32),
            self.assertRaises(bench_measurement.MeasurementError),
        ):
            bench_measurement._query_job(api, 100)

        kernel32, api = self.api()
        accounting, extended = bench_measurement._query_job(api, 100)
        self.assertEqual(accounting.TotalUserTime, 10_000_000)
        self.assertEqual(extended.PeakJobMemoryUsed, 50 * 1024 * 1024)

    def test_wait_for_accounting_drains_active_processes_and_times_out(self):
        kernel32, api = self.api()
        kernel32.accounting = [
            {
                "TotalUserTime": 1,
                "TotalKernelTime": 2,
                "TotalProcesses": 2,
                "ActiveProcesses": 1,
                "TotalTerminatedProcesses": 0,
            },
            {
                "TotalUserTime": 1,
                "TotalKernelTime": 2,
                "TotalProcesses": 2,
                "ActiveProcesses": 0,
                "TotalTerminatedProcesses": 0,
            },
        ]
        with mock.patch.object(bench_measurement.time, "sleep") as sleep:
            accounting, _extended = bench_measurement._wait_for_job_accounting(api, 100)
        self.assertEqual(accounting.ActiveProcesses, 0)
        self.assertEqual(kernel32.accounting_index, 2)
        sleep.assert_called_once()

        kernel32, api = self.api()
        kernel32.accounting = [
            {
                "TotalUserTime": 1,
                "TotalKernelTime": 2,
                "TotalProcesses": 2,
                "ActiveProcesses": 3,
                "TotalTerminatedProcesses": 0,
            }
        ]
        with (
            mock.patch.object(bench_measurement, "_DRAIN_SECONDS", 0.0),
            mock.patch.object(bench_measurement, "_DRAIN_POLL_SECONDS", 0.0),
            mock.patch.object(bench_measurement.time, "sleep"),
            self.assertRaises(bench_measurement.MeasurementError) as ctx,
        ):
            bench_measurement._wait_for_job_accounting(api, 100)
        self.assertIn("3 active process", str(ctx.exception))
        self.assertIn((100, 1), kernel32.jobs_terminated)

    def test_full_windows_run_success_call_order_and_accounting(self):
        kernel32, api = self.api()
        result = self.run_windows(api, timeout=2.5)
        self.assertEqual(result["returncode"], 0)
        self.assertAlmostEqual(result["cpu_seconds"], 3.0)
        self.assertAlmostEqual(result["peak_memory_mib"], 50.0)
        self.assertEqual(result["peak_memory_kind"], "job_commit")
        self.assertEqual(result["processes_total"], 3)
        self.assertEqual(result["processes_active_at_query"], 0)
        self.assertEqual(result["accounting"], "windows_job_object")
        self.assertIs(result["timed_out"], False)
        self.assertIsNone(result["error"])
        self.assertGreaterEqual(result["wall_seconds"], 0.0)
        names = [call[0] for call in kernel32.calls]
        self.assertLess(names.index("CreateJobObjectW"), names.index("CreateProcessW"))
        self.assertLess(
            names.index("SetInformationJobObject"), names.index("CreateProcessW")
        )
        self.assertLess(
            names.index("UpdateProcThreadAttribute"), names.index("CreateProcessW")
        )
        self.assertLess(
            names.index("WaitForSingleObject"), names.index("GetExitCodeProcess")
        )
        self.assertLess(
            names.index("GetExitCodeProcess"), names.index("QueryInformationJobObject")
        )
        self.assertTrue(kernel32.attribute_list_live_at_create)
        self.assertEqual(
            kernel32.created_flags & bench_measurement._EXTENDED_STARTUPINFO_PRESENT,
            bench_measurement._EXTENDED_STARTUPINFO_PRESENT,
        )
        self.assertEqual(
            kernel32.attribute_updates,
            [
                bench_measurement._PROC_THREAD_ATTRIBUTE_JOB_LIST,
                bench_measurement._PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
            ],
        )
        self.assertIn(100, kernel32.closed)
        self.assertIn(200, kernel32.closed)
        self.assertIn(201, kernel32.closed)
        self.assertEqual(kernel32.deleted_attribute_lists, 1)
        self.assertEqual(kernel32.jobs_terminated, [])

    def test_full_windows_run_creation_failure_cleans_job_and_attributes(self):
        kernel32, api = self.api()
        kernel32.fail.add("CreateProcessW")
        with self.assertRaises(bench_measurement.MeasurementError) as ctx:
            self.run_windows(api)
        self.assertIn("CreateProcessW failed", str(ctx.exception))
        self.assertIn(100, kernel32.closed)
        self.assertEqual(kernel32.deleted_attribute_lists, 1)
        self.assertNotIn(200, kernel32.closed)
        self.assertEqual(kernel32.accounting_index, 0)

    def test_full_windows_run_timeout_terminates_job_before_second_wait(self):
        kernel32, api = self.api()
        kernel32.wait_results = [bench_measurement._WAIT_TIMEOUT, 0]
        kernel32.exit_code = 1
        result = self.run_windows(api, timeout=0.5)
        self.assertIs(result["timed_out"], True)
        self.assertIn("timed out", result["error"])
        self.assertEqual(result["returncode"], 1)
        self.assertEqual(kernel32.jobs_terminated, [(100, 1)])
        names = [call[0] for call in kernel32.calls]
        termination = names.index("TerminateJobObject")
        waits = [
            index for index, name in enumerate(names) if name == "WaitForSingleObject"
        ]
        self.assertEqual(len(waits), 2)
        self.assertLess(termination, waits[1])
        self.assertIn(100, kernel32.closed)
        self.assertEqual(kernel32.deleted_attribute_lists, 1)

    def test_full_windows_run_get_exit_failure_cleans_handles(self):
        kernel32, api = self.api()
        kernel32.fail.add("GetExitCodeProcess")
        with self.assertRaises(bench_measurement.MeasurementError):
            self.run_windows(api)
        self.assertIn(100, kernel32.closed)
        self.assertIn(200, kernel32.closed)
        self.assertIn(201, kernel32.closed)
        self.assertEqual(kernel32.deleted_attribute_lists, 1)

    def test_full_windows_run_active_job_failure_cleans_everything(self):
        kernel32, api = self.api()
        kernel32.accounting = [
            {
                "TotalUserTime": 1,
                "TotalKernelTime": 2,
                "TotalProcesses": 2,
                "ActiveProcesses": 1,
                "TotalTerminatedProcesses": 0,
            }
        ]
        with (
            mock.patch.object(bench_measurement, "_DRAIN_SECONDS", 0.0),
            mock.patch.object(bench_measurement, "_DRAIN_POLL_SECONDS", 0.0),
            fake_windows_last_error(kernel32),
            self.assertRaises(bench_measurement.MeasurementError),
        ):
            self.run_windows(api)
        self.assertIn(100, kernel32.closed)
        self.assertIn(200, kernel32.closed)
        self.assertIn(201, kernel32.closed)
        self.assertEqual(kernel32.deleted_attribute_lists, 1)
        self.assertEqual(kernel32.jobs_terminated, [(100, 1)])


if __name__ == "__main__":
    unittest.main()
