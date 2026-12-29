"""Process-tree measurement and environment metadata for concurrency benchmarks.

Standard library only. Windows measures a Job Object created with the job-list
process attribute. Linux and macOS use the RUSAGE_CHILDREN delta, which covers
waited children and their waited descendants. Metrics that cannot be measured
reliably are None, never zero.
"""

import ctypes
import hashlib
import math
import os
import platform
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "MeasurementError",
    "TimerJitterProbe",
    "collect_environment",
    "run_process_tree",
]

DEFAULT_TIMEOUT_SECONDS = 900.0
JITTER_INTERVAL_MS = 5.0
WINDOWS = os.name == "nt"
_BUNDLED_TOOL_ROOT = (
    Path(__file__).resolve().parents[1] / "resources" / "bin"
).resolve()

# Windows constants, from WinNT.h, WinBase.h and ProcessThreadsApi.h.
_JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_ERROR_INSUFFICIENT_BUFFER = 122
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_STARTF_USESTDHANDLES = 0x00000100
_PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
_PROC_THREAD_ATTRIBUTE_JOB_LIST = 0x0002000D
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 0x00000102
_WAIT_FAILED = 0xFFFFFFFF
_INFINITE = 0xFFFFFFFF
_DRAIN_SECONDS = 2.0
_DRAIN_POLL_SECONDS = 0.01
_WINDOWS_API = None


class MeasurementError(RuntimeError):
    """Raised when process-tree measurement setup or accounting fails."""


def _percentile(ordered, percent):
    rank = max(1, math.ceil(len(ordered) * percent / 100))
    return ordered[rank - 1]


class TimerJitterProbe:
    def __init__(self, interval_ms=JITTER_INTERVAL_MS):
        interval = float(interval_ms)
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError("interval_ms must be a positive finite number")
        self.interval_ms = interval
        self._samples = []
        self._missed = 0
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if self._thread is not None:
            raise RuntimeError("jitter probe already started")
        self._samples = []
        self._missed = 0
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="bench-jitter-probe", daemon=True
        )
        self._thread.start()
        return self

    def _run(self):
        period_ns = max(1, round(self.interval_ms * 1_000_000))
        origin = time.perf_counter_ns()
        index = 1
        while not self._stop.is_set():
            target = origin + index * period_ns
            remaining = (target - time.perf_counter_ns()) / 1e9
            if remaining > 0:
                time.sleep(remaining)
            if self._stop.is_set():
                return
            wake = time.perf_counter_ns()
            self._samples.append((wake - target) / 1e6)
            next_index = (wake - origin) // period_ns + 1
            if next_index > index:
                self._missed += next_index - index - 1
                index = next_index
            else:
                index += 1

    def stop(self):
        if self._thread is None:
            return self._summary()
        self._stop.set()
        self._thread.join(timeout=self.interval_ms / 1000 + 1.0)
        if self._thread.is_alive():
            raise MeasurementError("timer jitter probe did not stop")
        self._thread = None
        return self._summary()

    def _summary(self):
        samples = list(self._samples)
        result = {
            "interval_ms": self.interval_ms,
            "samples": len(samples),
            "missed": self._missed,
            "p50_ms": None,
            "p95_ms": None,
            "p99_ms": None,
            "max_ms": None,
        }
        if samples:
            ordered = sorted(samples)
            result["p50_ms"] = _percentile(ordered, 50)
            result["p95_ms"] = _percentile(ordered, 95)
            result["p99_ms"] = _percentile(ordered, 99)
            result["max_ms"] = ordered[-1]
        return result


def run_process_tree(argv, cwd, *, env=None, timeout_seconds=DEFAULT_TIMEOUT_SECONDS):
    args = [os.fspath(arg) for arg in argv]
    if not args:
        raise MeasurementError("argv must not be empty")
    if timeout_seconds is not None:
        timeout_seconds = float(timeout_seconds)
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be a positive finite number or None")
    if env is not None:
        env = {os.fspath(key): os.fspath(value) for key, value in env.items()}
    cwd = None if cwd is None else os.fspath(cwd)
    if WINDOWS:
        return _run_windows(args, cwd, env, timeout_seconds)
    return _run_posix(args, cwd, env, timeout_seconds)


def _windows_api():
    global _WINDOWS_API
    if _WINDOWS_API is not None:
        return _WINDOWS_API

    from ctypes import wintypes

    HANDLE = wintypes.HANDLE
    DWORD = wintypes.DWORD
    BOOL = wintypes.BOOL

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            (name, ctypes.c_ulonglong)
            for name in (
                "ReadOperationCount",
                "WriteOperationCount",
                "OtherOperationCount",
                "ReadTransferCount",
                "WriteTransferCount",
                "OtherTransferCount",
            )
        ]

    class BASIC_LIMIT(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", DWORD),
            ("SchedulingClass", DWORD),
        ]

    class EXTENDED_LIMIT(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BASIC_LIMIT),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class ACCOUNTING(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", ctypes.c_longlong),
            ("TotalKernelTime", ctypes.c_longlong),
            ("ThisPeriodTotalUserTime", ctypes.c_longlong),
            ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
            ("TotalPageFaultCount", DWORD),
            ("TotalProcesses", DWORD),
            ("ActiveProcesses", DWORD),
            ("TotalTerminatedProcesses", DWORD),
        ]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", HANDLE),
            ("hThread", HANDLE),
            ("dwProcessId", DWORD),
            ("dwThreadId", DWORD),
        ]

    class STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", DWORD),
            ("lpReserved", ctypes.c_void_p),
            ("lpDesktop", ctypes.c_void_p),
            ("lpTitle", ctypes.c_void_p),
            ("dwX", DWORD),
            ("dwY", DWORD),
            ("dwXSize", DWORD),
            ("dwYSize", DWORD),
            ("dwXCountChars", DWORD),
            ("dwYCountChars", DWORD),
            ("dwFillAttribute", DWORD),
            ("dwFlags", DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.c_void_p),
            ("hStdInput", HANDLE),
            ("hStdOutput", HANDLE),
            ("hStdError", HANDLE),
        ]

    class STARTUPINFOEXW(ctypes.Structure):
        _fields_ = [
            ("StartupInfo", STARTUPINFOW),
            ("lpAttributeList", ctypes.c_void_p),
        ]

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", DWORD),
            ("dwMemoryLoad", DWORD),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = HANDLE
    kernel32.SetInformationJobObject.argtypes = [
        HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        DWORD,
    ]
    kernel32.SetInformationJobObject.restype = BOOL
    kernel32.QueryInformationJobObject.argtypes = [
        HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        DWORD,
        ctypes.POINTER(DWORD),
    ]
    kernel32.QueryInformationJobObject.restype = BOOL
    kernel32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        BOOL,
        DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(STARTUPINFOEXW),
        ctypes.POINTER(PROCESS_INFORMATION),
    ]
    kernel32.CreateProcessW.restype = BOOL
    kernel32.WaitForSingleObject.argtypes = [HANDLE, DWORD]
    kernel32.WaitForSingleObject.restype = DWORD
    kernel32.GetExitCodeProcess.argtypes = [HANDLE, ctypes.POINTER(DWORD)]
    kernel32.GetExitCodeProcess.restype = BOOL
    kernel32.TerminateJobObject.argtypes = [HANDLE, wintypes.UINT]
    kernel32.TerminateJobObject.restype = BOOL
    kernel32.TerminateProcess.argtypes = [HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = BOOL
    kernel32.CloseHandle.argtypes = [HANDLE]
    kernel32.CloseHandle.restype = BOOL
    kernel32.InitializeProcThreadAttributeList.argtypes = [
        ctypes.c_void_p,
        DWORD,
        DWORD,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    kernel32.InitializeProcThreadAttributeList.restype = BOOL
    kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    kernel32.DeleteProcThreadAttributeList.restype = None
    kernel32.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p,
        DWORD,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    kernel32.UpdateProcThreadAttribute.restype = BOOL
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = HANDLE
    kernel32.GetProcessGroupAffinity.argtypes = [
        HANDLE,
        ctypes.POINTER(wintypes.USHORT),
        ctypes.POINTER(wintypes.USHORT),
    ]
    kernel32.GetProcessGroupAffinity.restype = BOOL
    kernel32.GetProcessAffinityMask.argtypes = [
        HANDLE,
        ctypes.POINTER(ctypes.c_size_t),
        ctypes.POINTER(ctypes.c_size_t),
    ]
    kernel32.GetProcessAffinityMask.restype = BOOL
    kernel32.GetActiveProcessorCount.argtypes = [wintypes.WORD]
    kernel32.GetActiveProcessorCount.restype = DWORD
    kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(MEMORYSTATUSEX)]
    kernel32.GlobalMemoryStatusEx.restype = BOOL
    kernel32.GetLogicalProcessorInformationEx.argtypes = [
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.POINTER(DWORD),
    ]
    kernel32.GetLogicalProcessorInformationEx.restype = BOOL

    _WINDOWS_API = types.SimpleNamespace(
        kernel32=kernel32,
        HANDLE=HANDLE,
        DWORD=DWORD,
        BOOL=BOOL,
        USHORT=wintypes.USHORT,
        LPWSTR=wintypes.LPWSTR,
        IO_COUNTERS=IO_COUNTERS,
        BASIC_LIMIT=BASIC_LIMIT,
        EXTENDED_LIMIT=EXTENDED_LIMIT,
        ACCOUNTING=ACCOUNTING,
        PROCESS_INFORMATION=PROCESS_INFORMATION,
        STARTUPINFOW=STARTUPINFOW,
        STARTUPINFOEXW=STARTUPINFOEXW,
        MEMORYSTATUSEX=MEMORYSTATUSEX,
    )
    return _WINDOWS_API


def _win_error(prefix, code):
    format_error = getattr(ctypes, "FormatError", None)
    if not code:
        message = "unknown error"
    elif format_error is not None:
        message = format_error(code).strip()
    else:
        message = f"Windows error {code}"
    return MeasurementError(f"{prefix} (WinError {code}): {message}")


def _create_job(api):
    kernel32 = api.kernel32
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        raise _win_error("CreateJobObjectW failed", ctypes.get_last_error())
    limits = api.EXTENDED_LIMIT()
    limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not kernel32.SetInformationJobObject(
        job,
        _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
        ctypes.byref(limits),
        ctypes.sizeof(limits),
    ):
        code = ctypes.get_last_error()
        kernel32.CloseHandle(job)
        raise _win_error("SetInformationJobObject failed", code)
    return job


def _build_attribute_list(api, job, standard_handles):
    kernel32 = api.kernel32
    size = ctypes.c_size_t(0)
    initialized = kernel32.InitializeProcThreadAttributeList(
        None, 2, 0, ctypes.byref(size)
    )
    if not initialized:
        code = ctypes.get_last_error()
        if code != _ERROR_INSUFFICIENT_BUFFER or not size.value:
            raise _win_error(
                "InitializeProcThreadAttributeList size query failed", code
            )
    elif not size.value:
        raise MeasurementError("InitializeProcThreadAttributeList returned no size")
    attribute_buffer = ctypes.create_string_buffer(size.value)
    attribute_pointer = ctypes.cast(attribute_buffer, ctypes.c_void_p)
    if not kernel32.InitializeProcThreadAttributeList(
        attribute_pointer, 2, 0, ctypes.byref(size)
    ):
        raise _win_error(
            "InitializeProcThreadAttributeList failed", ctypes.get_last_error()
        )
    job_array = (api.HANDLE * 1)(job)
    handle_array = (api.HANDLE * len(standard_handles))(*standard_handles)
    try:
        if not kernel32.UpdateProcThreadAttribute(
            attribute_pointer,
            0,
            _PROC_THREAD_ATTRIBUTE_JOB_LIST,
            ctypes.cast(job_array, ctypes.c_void_p),
            ctypes.sizeof(job_array),
            None,
            None,
        ):
            raise _win_error(
                "UpdateProcThreadAttribute(job list) failed", ctypes.get_last_error()
            )
        if not kernel32.UpdateProcThreadAttribute(
            attribute_pointer,
            0,
            _PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
            ctypes.cast(handle_array, ctypes.c_void_p),
            ctypes.sizeof(handle_array),
            None,
            None,
        ):
            raise _win_error(
                "UpdateProcThreadAttribute(handle list) failed",
                ctypes.get_last_error(),
            )
    except BaseException:
        kernel32.DeleteProcThreadAttributeList(attribute_pointer)
        raise
    return attribute_buffer, attribute_pointer, job_array, handle_array


def _windows_environment(env):
    if env is None:
        return None, 0
    entries = []
    for key, value in env.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise MeasurementError("environment keys and values must be strings")
        if not key or "=" in key or "\0" in key or "\0" in value:
            raise MeasurementError("environment contains an invalid name or value")
        entries.append(f"{key}={value}")
    entries.sort(key=str.upper)
    block = "\0".join(entries) + "\0\0"
    return ctypes.create_unicode_buffer(block, len(block)), _CREATE_UNICODE_ENVIRONMENT


def _query_job(api, job):
    kernel32 = api.kernel32
    accounting = api.ACCOUNTING()
    returned = api.DWORD(0)
    if not kernel32.QueryInformationJobObject(
        job,
        _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
        ctypes.byref(accounting),
        ctypes.sizeof(accounting),
        ctypes.byref(returned),
    ):
        raise _win_error(
            "QueryInformationJobObject(basic accounting) failed",
            ctypes.get_last_error(),
        )
    extended = api.EXTENDED_LIMIT()
    if not kernel32.QueryInformationJobObject(
        job,
        _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
        ctypes.byref(extended),
        ctypes.sizeof(extended),
        ctypes.byref(returned),
    ):
        raise _win_error(
            "QueryInformationJobObject(extended limits) failed",
            ctypes.get_last_error(),
        )
    return accounting, extended


def _wait_for_job_accounting(api, job):
    deadline = time.perf_counter() + _DRAIN_SECONDS
    while True:
        accounting, extended = _query_job(api, job)
        if accounting.ActiveProcesses == 0:
            return accounting, extended
        if time.perf_counter() >= deadline:
            api.kernel32.TerminateJobObject(job, 1)
            raise MeasurementError(
                f"job still had {int(accounting.ActiveProcesses)} active process(es) "
                "after worker exit"
            )
        time.sleep(_DRAIN_POLL_SECONDS)


def _read_output(handle):
    try:
        handle.seek(0)
        return handle.read().decode("utf-8", errors="replace")
    except OSError as exc:
        raise MeasurementError("Could not read captured process output") from exc


def _run_windows(args, cwd, env, timeout_seconds):
    api = _windows_api()
    kernel32 = api.kernel32
    job = None
    process_handle = None
    thread_handle = None
    attribute_pointer = None
    files = []
    inheritable_handles = []
    try:
        job = _create_job(api)
        files = [
            tempfile.TemporaryFile(mode="w+b"),  # noqa: SIM115
            tempfile.TemporaryFile(mode="w+b"),  # noqa: SIM115
            tempfile.TemporaryFile(mode="w+b"),  # noqa: SIM115
        ]
        import msvcrt

        standard_handles = [msvcrt.get_osfhandle(handle.fileno()) for handle in files]
        for handle in standard_handles:
            os.set_handle_inheritable(handle, True)
            inheritable_handles.append(handle)
        _attribute_buffer, attribute_pointer, _job_array, _handle_array = (
            _build_attribute_list(api, job, standard_handles)
        )
        startup = api.STARTUPINFOEXW()
        startup.StartupInfo.cb = ctypes.sizeof(api.STARTUPINFOEXW)
        startup.StartupInfo.dwFlags = _STARTF_USESTDHANDLES
        startup.StartupInfo.hStdInput = standard_handles[0]
        startup.StartupInfo.hStdOutput = standard_handles[1]
        startup.StartupInfo.hStdError = standard_handles[2]
        startup.lpAttributeList = attribute_pointer
        command_buffer = ctypes.create_unicode_buffer(subprocess.list2cmdline(args))
        environment_buffer, environment_flag = _windows_environment(env)
        cwd_text = None if cwd is None else os.path.abspath(cwd)
        creation_flags = _EXTENDED_STARTUPINFO_PRESENT | environment_flag
        process_info = api.PROCESS_INFORMATION()
        started = time.perf_counter()
        created = kernel32.CreateProcessW(
            None,
            ctypes.cast(command_buffer, api.LPWSTR),
            None,
            None,
            True,
            creation_flags,
            ctypes.cast(environment_buffer, ctypes.c_void_p)
            if environment_buffer is not None
            else None,
            cwd_text,
            ctypes.byref(startup),
            ctypes.byref(process_info),
        )
        if not created:
            raise _win_error("CreateProcessW failed", ctypes.get_last_error())
        process_handle = process_info.hProcess or None
        thread_handle = process_info.hThread or None
        if thread_handle:
            kernel32.CloseHandle(thread_handle)
            thread_handle = None
        if not process_handle:
            raise MeasurementError("CreateProcessW returned no process handle")

        wait_ms = (
            _INFINITE
            if timeout_seconds is None
            else min(math.ceil(timeout_seconds * 1000), _INFINITE - 1)
        )
        wait_result = kernel32.WaitForSingleObject(process_handle, wait_ms)
        if wait_result == _WAIT_FAILED:
            raise _win_error("WaitForSingleObject failed", ctypes.get_last_error())
        if wait_result not in (_WAIT_OBJECT_0, _WAIT_TIMEOUT):
            raise MeasurementError(f"WaitForSingleObject returned {wait_result}")
        timed_out = wait_result == _WAIT_TIMEOUT
        termination_error = None
        if timed_out:
            if not kernel32.TerminateJobObject(job, 1):
                termination_error = _win_error(
                    "TerminateJobObject failed", ctypes.get_last_error()
                )
                kernel32.TerminateProcess(process_handle, 1)
            second_wait = kernel32.WaitForSingleObject(process_handle, _INFINITE)
            if second_wait == _WAIT_FAILED:
                if termination_error is None:
                    raise _win_error(
                        "WaitForSingleObject after timeout failed",
                        ctypes.get_last_error(),
                    )
                raise termination_error
            if second_wait != _WAIT_OBJECT_0:
                raise MeasurementError("Process did not terminate after timeout")
        wall_seconds = time.perf_counter() - started
        exit_code = api.DWORD(0)
        if not kernel32.GetExitCodeProcess(process_handle, ctypes.byref(exit_code)):
            raise _win_error("GetExitCodeProcess failed", ctypes.get_last_error())
        returncode = int(exit_code.value)
        kernel32.CloseHandle(process_handle)
        process_handle = None
        if termination_error is not None:
            raise termination_error
        accounting, extended = _wait_for_job_accounting(api, job)
        stdout = _read_output(files[1])
        stderr = _read_output(files[2])
        error = f"timed out after {timeout_seconds:g} seconds" if timed_out else None
        return {
            "wall_seconds": wall_seconds,
            "cpu_seconds": (accounting.TotalUserTime + accounting.TotalKernelTime)
            / 10_000_000.0,
            "peak_memory_mib": extended.PeakJobMemoryUsed / 1_048_576.0,
            "peak_memory_kind": "job_commit",
            "processes_total": int(accounting.TotalProcesses),
            "processes_active_at_query": int(accounting.ActiveProcesses),
            "returncode": returncode,
            "stdout": stdout,
            "stderr": stderr,
            "timed_out": timed_out,
            "error": error,
            "accounting": "windows_job_object",
        }
    finally:
        if attribute_pointer is not None:
            kernel32.DeleteProcThreadAttributeList(attribute_pointer)
        if thread_handle:
            kernel32.CloseHandle(thread_handle)
        if process_handle:
            kernel32.CloseHandle(process_handle)
        for handle in inheritable_handles:
            try:
                os.set_handle_inheritable(handle, False)
            except OSError:
                pass
        if job:
            kernel32.CloseHandle(job)
        for handle in files:
            try:
                handle.close()
            except OSError:
                pass


def _kill_posix_group(proc, signal):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def _run_posix(args, cwd, env, timeout_seconds):
    try:
        import resource
        import signal
    except ImportError as exc:
        raise MeasurementError("POSIX resource accounting is unavailable") from exc
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    started = time.perf_counter()
    try:
        proc = subprocess.Popen(
            args,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        raise MeasurementError(f"Could not start process: {exc}") from exc
    timed_out = False
    try:
        try:
            if timeout_seconds is None:
                stdout_bytes, stderr_bytes = proc.communicate()
            else:
                stdout_bytes, stderr_bytes = proc.communicate(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_posix_group(proc, signal)
            try:
                stdout_bytes, stderr_bytes = proc.communicate(timeout=5.0)
            except subprocess.TimeoutExpired as exc:
                proc.kill()
                raise MeasurementError(
                    "process tree did not terminate after timeout"
                ) from exc
        except OSError as exc:
            _kill_posix_group(proc, signal)
            try:
                proc.communicate(timeout=5.0)
            except OSError, subprocess.SubprocessError:
                pass
            raise MeasurementError("Could not collect process output") from exc
    except BaseException:
        if proc.poll() is None:
            _kill_posix_group(proc, signal)
        raise
    wall_seconds = time.perf_counter() - started
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu_seconds = max(
        0.0,
        (after.ru_utime + after.ru_stime) - (before.ru_utime + before.ru_stime),
    )
    error = f"timed out after {timeout_seconds:g} seconds" if timed_out else None
    return {
        "wall_seconds": wall_seconds,
        "cpu_seconds": cpu_seconds,
        "peak_memory_mib": None,
        "peak_memory_kind": None,
        "processes_total": None,
        "processes_active_at_query": None,
        "returncode": proc.returncode,
        "stdout": stdout_bytes.decode("utf-8", errors="replace"),
        "stderr": stderr_bytes.decode("utf-8", errors="replace"),
        "timed_out": timed_out,
        "error": error,
        "accounting": "posix_rusage_children",
    }


def _capture_command(argv, timeout=5.0):
    try:
        completed = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout


def _windows_affinity(api):
    kernel32 = api.kernel32
    try:
        current = kernel32.GetCurrentProcess()
        count = api.USHORT(1)
        groups = (api.USHORT * 1)()
        if not kernel32.GetProcessGroupAffinity(current, ctypes.byref(count), groups):
            code = ctypes.get_last_error()
            if code != _ERROR_INSUFFICIENT_BUFFER or not count.value:
                return None
            groups = (api.USHORT * count.value)()
            if not kernel32.GetProcessGroupAffinity(
                current, ctypes.byref(count), groups
            ):
                return None
        group_list = [int(groups[index]) for index in range(count.value)]
        if len(group_list) == 1:
            process_mask = ctypes.c_size_t(0)
            system_mask = ctypes.c_size_t(0)
            if (
                kernel32.GetProcessAffinityMask(
                    current, ctypes.byref(process_mask), ctypes.byref(system_mask)
                )
                and process_mask.value
            ):
                return {
                    "count": process_mask.value.bit_count(),
                    "source": "windows_process_affinity_mask",
                }
            active = kernel32.GetActiveProcessorCount(group_list[0])
            if active:
                return {"count": int(active), "source": "windows_processor_group"}
            return None
        total = 0
        for group in group_list:
            active = kernel32.GetActiveProcessorCount(group)
            if not active:
                return None
            total += int(active)
        if total:
            return {"count": total, "source": "windows_processor_groups"}
        return None
    except AttributeError, OSError, ValueError:
        return None


def _fallback_affinity():
    process_cpu_count = getattr(os, "process_cpu_count", None)
    if process_cpu_count is not None:
        count = process_cpu_count()
        if count:
            return {"count": int(count), "source": "process_cpu_count"}
    count = os.cpu_count()
    if count:
        return {"count": int(count), "source": "cpu_count"}
    return None


def _posix_affinity():
    sched_getaffinity = getattr(os, "sched_getaffinity", None)
    if sched_getaffinity is not None:
        try:
            count = len(sched_getaffinity(0))
        except OSError:
            count = 0
        if count:
            return {"count": count, "source": "sched_getaffinity"}
    return _fallback_affinity()


def _detect_affinity():
    if WINDOWS:
        try:
            detected = _windows_affinity(_windows_api())
        except AttributeError, OSError, ValueError:
            detected = None
        return detected or _fallback_affinity()
    return _posix_affinity()


def _windows_cpu_model():
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
        ) as key:
            value, _kind = winreg.QueryValueEx(key, "ProcessorNameString")
            model = str(value).strip()
            if model:
                return model
    except OSError:
        pass
    return platform.processor().strip() or None


def _posix_cpu_model():
    if sys.platform.startswith("linux"):
        try:
            with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if line.lower().startswith("model name"):
                        value = line.split(":", 1)[1].strip()
                        if value:
                            return value
        except OSError:
            pass
    elif sys.platform == "darwin":
        output = _capture_command(["sysctl", "-n", "machdep.cpu.brand_string"])
        if output and output.strip():
            return output.strip()
    return platform.processor().strip() or None


def _windows_physical_cores(api):
    kernel32 = api.kernel32
    try:
        length = api.DWORD(0)
        ok = kernel32.GetLogicalProcessorInformationEx(0, None, ctypes.byref(length))
        if not ok:
            code = ctypes.get_last_error()
            if code != _ERROR_INSUFFICIENT_BUFFER or not length.value:
                return None
        elif not length.value:
            return None
        buffer = ctypes.create_string_buffer(length.value)
        if not kernel32.GetLogicalProcessorInformationEx(
            0, ctypes.cast(buffer, ctypes.c_void_p), ctypes.byref(length)
        ):
            return None
        raw = buffer.raw[: length.value]
        offset = 0
        cores = 0
        while offset + 8 <= len(raw):
            relationship, size = struct.unpack_from("<II", raw, offset)
            if size < 8:
                return None
            if relationship == 0:
                cores += 1
            offset += size
        return cores or None
    except AttributeError, OSError, ValueError:
        return None


def _linux_physical_cores():
    cores = set()
    topology = Path("/sys/devices/system/cpu")
    try:
        for cpu_dir in topology.glob("cpu[0-9]*"):
            try:
                core_id = (
                    (cpu_dir / "topology" / "core_id")
                    .read_text(encoding="ascii")
                    .strip()
                )
                package_id = (
                    (cpu_dir / "topology" / "physical_package_id")
                    .read_text(encoding="ascii")
                    .strip()
                )
            except OSError:
                continue
            cores.add((package_id, core_id))
    except OSError:
        pass
    if cores:
        return len(cores)
    try:
        with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as handle:
            physical = None
            core = None
            for line in handle:
                if not line.strip():
                    if physical is not None and core is not None:
                        cores.add((physical, core))
                    physical = None
                    core = None
                elif line.startswith("physical id"):
                    physical = line.split(":", 1)[1].strip()
                elif line.startswith("core id"):
                    core = line.split(":", 1)[1].strip()
            if physical is not None and core is not None:
                cores.add((physical, core))
    except OSError:
        pass
    return len(cores) or None


def _physical_cores():
    if WINDOWS:
        try:
            return _windows_physical_cores(_windows_api())
        except AttributeError, OSError, ValueError:
            return None
    if sys.platform.startswith("linux"):
        return _linux_physical_cores()
    if sys.platform == "darwin":
        output = _capture_command(["sysctl", "-n", "hw.physicalcpu"])
        if output:
            try:
                value = int(output.strip())
            except ValueError:
                value = 0
            if value > 0:
                return value
    return None


def _memory_bytes():
    if WINDOWS:
        try:
            api = _windows_api()
            status = api.MEMORYSTATUSEX()
            status.dwLength = ctypes.sizeof(api.MEMORYSTATUSEX)
            if api.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                total = int(status.ullTotalPhys)
                if total > 0:
                    return total
        except AttributeError, OSError, ValueError:
            pass
        return None
    try:
        page_size = os.sysconf("SC_PAGE_SIZE")
        pages = os.sysconf("SC_PHYS_PAGES")
        if page_size > 0 and pages > 0:
            return int(page_size * pages)
    except AttributeError, ValueError, OSError:
        pass
    if sys.platform.startswith("linux"):
        try:
            with open("/proc/meminfo", encoding="ascii", errors="replace") as handle:
                for line in handle:
                    if line.startswith("MemTotal:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            return int(parts[1]) * 1024
        except OSError, ValueError:
            pass
    if sys.platform == "darwin":
        output = _capture_command(["sysctl", "-n", "hw.memsize"])
        if output:
            try:
                value = int(output.strip())
            except ValueError:
                value = 0
            if value > 0:
                return value
    return None


def _sha256_file(path):
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _tool_origin(path, exists):
    if not exists:
        return "missing"
    try:
        resolved = path.resolve()
    except OSError:
        return "external"
    try:
        if resolved.is_relative_to(_BUNDLED_TOOL_ROOT):
            return "bundled"
    except ValueError:
        pass
    return "external"


def _seven_zip_version(path):
    try:
        completed = subprocess.run(
            [str(path), "i"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15.0,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return None
    output = completed.stdout or completed.stderr
    for line in output.splitlines():
        line = line.strip()
        if line:
            return line.split(" : ")[0].strip() or None
    return None


def _collect_tool(name, tool_path):
    if not tool_path:
        return {"version": None, "sha256": None, "origin": "missing"}
    path = Path(os.fspath(tool_path))
    try:
        exists = path.is_file()
    except OSError:
        exists = False
    origin = _tool_origin(path, exists)
    sha256 = _sha256_file(path) if exists else None
    if name == "seven_zip" and exists:
        version = _seven_zip_version(path)
    else:
        # fastgmad exposes no version flag or version banner.
        version = None
    return {"version": version, "sha256": sha256, "origin": origin}


def collect_environment(tool_paths, *, capacity=None, budget=None):
    affinity = _detect_affinity()
    if capacity is not None:
        available_cpus = int(capacity)
    elif affinity is not None:
        available_cpus = affinity["count"]
    else:
        available_cpus = None
    if affinity is None:
        if available_cpus is not None:
            affinity = {
                "count": available_cpus,
                "source": "provided" if capacity is not None else "unavailable",
            }
        else:
            affinity = {"count": None, "source": "unavailable"}
    if budget is not None:
        cpu_budget = int(budget)
    elif available_cpus is not None:
        cpu_budget = max(1, available_cpus - 2)
    else:
        cpu_budget = None

    uname = platform.uname()
    build = None
    if WINDOWS:
        try:
            build = str(sys.getwindowsversion().build)
        except AttributeError:
            build = None
    if WINDOWS:
        cpu_model = _windows_cpu_model()
    else:
        cpu_model = _posix_cpu_model()
    tools = {}
    for name in ("seven_zip", "fastgmad"):
        path = (tool_paths or {}).get(name)
        tools[name] = _collect_tool(name, path)
    return {
        "os": {
            "system": uname.system,
            "release": uname.release,
            "version": uname.version,
            "build": build,
            "machine": uname.machine,
        },
        "python": {
            "implementation": platform.python_implementation(),
            "version": platform.python_version(),
        },
        "cpu": {
            "model": cpu_model,
            "physical_cores": _physical_cores(),
            "logical_cpus": os.cpu_count(),
            "available_cpus": available_cpus,
            "cpu_budget": cpu_budget,
            "affinity": affinity,
        },
        "memory": {"total_bytes": _memory_bytes()},
        "storage": {
            "reliable": False,
            "kind": None,
            "filesystem": None,
            "total_bytes": None,
        },
        "tools": tools,
    }
