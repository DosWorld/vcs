"""
Test helper: run a program and measure its peak memory.
"""
import os
import subprocess
import sys
import threading
import time


def _peak_nt(handle) -> int:
    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD),
                    ("faults", wintypes.DWORD),
                    ("peak", ctypes.c_size_t)] + \
            [(f"x{i}", ctypes.c_size_t) for i in range(7)]
    c = Counters()
    c.cb = ctypes.sizeof(c)
    get = ctypes.windll.psapi.GetProcessMemoryInfo
    get.argtypes = [wintypes.HANDLE,
                    ctypes.POINTER(Counters), wintypes.DWORD]
    assert get(int(handle), ctypes.byref(c), c.cb)
    return c.peak >> 20


def _peak_linux(proc) -> int:
    """VmHWM until the end. ru_maxrss would count what the
    calling Python held before the exec."""
    peak = 0
    while proc.poll() is None:
        try:
            with open(f"/proc/{proc.pid}/status") as f:
                for line in f:
                    if line.startswith("VmHWM"):
                        peak = max(peak, int(line.split()[1]))
        except OSError:
            pass
        time.sleep(0.005)
    return peak >> 10


def run_peak(cmd: list, **options) -> tuple:
    """(exit code, stdout + stderr, peak MB) of cmd."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,
                            text=True, **options)
    if sys.platform.startswith("linux"):
        out = []
        reader = threading.Thread(
            target=lambda: out.append(proc.stdout.read()))
        reader.start()
        peak = _peak_linux(proc)
        reader.join()
        proc.stdout.close()
        return proc.returncode, out[0], peak
    out = proc.stdout.read()
    proc.stdout.close()
    if os.name == "nt":
        proc.wait()
        return proc.returncode, out, _peak_nt(proc._handle)
    _, status, used = os.wait4(proc.pid, 0)
    proc.returncode = os.waitstatus_to_exitcode(status)
    kb = used.ru_maxrss
    mb = kb >> 20 if sys.platform == "darwin" else kb >> 10
    return proc.returncode, out, mb
