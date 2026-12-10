"""Read-only telemetry for the environment in which EdgePulse runs."""

from collections import deque
import ctypes
from ctypes import wintypes
from pathlib import Path
import platform
import shutil
from threading import Event, Lock, Thread

from .diagnosis import timestamp


def linux_counters(proc=Path("/proc")):
    with (proc / "stat").open(encoding="ascii") as stream:
        cpu = [int(value) for value in stream.readline().split()[1:9]]
    if len(cpu) != 8:
        raise ValueError("Incomplete CPU counters")
    memory = {}
    for line in (proc / "meminfo").read_text(encoding="ascii").splitlines():
        key, value = line.split(":", 1)
        if key in ("MemTotal", "MemAvailable"):
            memory[key] = int(value.split()[0]) * 1024
    return sum(cpu), cpu[3] + cpu[4], memory["MemTotal"], memory["MemAvailable"]


class MemoryStatus(ctypes.Structure):
    _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD)] + [
        (name, ctypes.c_ulonglong) for name in (
            "total_phys", "avail_phys", "total_page", "avail_page",
            "total_virtual", "avail_virtual", "avail_extended_virtual",
        )
    ]


def windows_counters():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    idle, system, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
    kernel.GetSystemTimes.argtypes = [ctypes.POINTER(wintypes.FILETIME)] * 3
    kernel.GetSystemTimes.restype = wintypes.BOOL
    kernel.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(MemoryStatus)]
    kernel.GlobalMemoryStatusEx.restype = wintypes.BOOL
    memory = MemoryStatus()
    memory.length = ctypes.sizeof(memory)
    if not kernel.GetSystemTimes(ctypes.byref(idle), ctypes.byref(system), ctypes.byref(user)):
        raise ctypes.WinError(ctypes.get_last_error())
    if not kernel.GlobalMemoryStatusEx(ctypes.byref(memory)):
        raise ctypes.WinError(ctypes.get_last_error())

    def ticks(filetime):
        return (filetime.dwHighDateTime << 32) + filetime.dwLowDateTime

    return ticks(system) + ticks(user), ticks(idle), memory.total_phys, memory.avail_phys


def cpu_percent(previous, total, idle):
    if previous is None:
        return None
    delta_total, delta_idle = total - previous[0], idle - previous[1]
    if not 0 <= delta_idle <= delta_total or delta_total == 0:
        return None
    return round(100 * (delta_total - delta_idle) / delta_total, 1)


class HostMonitor:
    def __init__(self, disk_path, interval=2, history_size=60, observe=None):
        self.disk_path = disk_path
        self.interval = interval
        self.system = platform.system()
        self.history = deque(maxlen=history_size)
        self.observe = observe
        self.previous = None
        self.lock = Lock()
        self.stop_event = Event()
        self.thread = Thread(name="edgepulse-telemetry", target=self.work)

    def start(self):
        self.sample()
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.thread.join()

    def work(self):
        while not self.stop_event.wait(self.interval):
            self.sample()

    def sample(self):
        probe = {"Linux": linux_counters, "Windows": windows_counters}.get(self.system)
        record = {"at": timestamp(), "cpu_pct": None, "memory_pct": None,
                  "memory_total_bytes": None, "memory_available_bytes": None, "disk_pct": None,
                  "errors": []}
        try:
            if probe is None:
                raise OSError("Unsupported platform")
            total, idle, memory_total, memory_available = probe()
            record.update(
                cpu_pct=cpu_percent(self.previous, total, idle),
                memory_total_bytes=memory_total,
                memory_available_bytes=memory_available,
                memory_pct=round(100 * (memory_total - memory_available) / memory_total, 1),
            )
            self.previous = (total, idle)
        except (OSError, ValueError, KeyError, ZeroDivisionError):
            record["errors"].append("cpu_memory_unavailable")
            self.previous = None
        try:
            disk = shutil.disk_usage(self.disk_path)
            record["disk_pct"] = round(100 * disk.used / disk.total, 1)
        except (OSError, ZeroDivisionError):
            record["errors"].append("disk_unavailable")
        with self.lock:
            self.history.append(record)
        if self.observe:
            self.observe(record)

    def snapshot(self):
        with self.lock:
            samples = list(self.history)
        return {"platform": self.system, "scope": "runtime-environment",
                "interval_seconds": self.interval, "samples": samples}
