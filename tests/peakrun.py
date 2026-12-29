"""
Test helper: run a program and measure its peak memory.
"""
import os
import subprocess
import sys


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


def run_peak(cmd: list, **options) -> tuple:
    """(exit code, stdout + stderr, peak MB) of cmd."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,
                            text=True, **options)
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
