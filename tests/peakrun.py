"""
Test helper: run a Python script and print its peak
memory (MB) to stderr at exit as "[peak MB: N]".
Usage: python peakrun.py script.py [args...]
"""
import atexit
import os
import runpy
import sys


def peak_mb() -> int:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD),
                        ("faults", wintypes.DWORD),
                        ("peak", ctypes.c_size_t)] + \
                [(f"x{i}", ctypes.c_size_t) for i in range(7)]
        c = Counters()
        c.cb = ctypes.sizeof(c)
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        get = ctypes.windll.psapi.GetProcessMemoryInfo
        get.argtypes = [wintypes.HANDLE,
                        ctypes.POINTER(Counters), wintypes.DWORD]
        get(k32.GetCurrentProcess(), ctypes.byref(c), c.cb)
        return c.peak >> 20
    import resource
    kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return kb >> 10 if sys.platform != "darwin" else kb >> 20


atexit.register(lambda: sys.stderr.write(
    f"[peak MB: {peak_mb()}]\n"))
script = sys.argv[1]
sys.argv = sys.argv[1:]
sys.path.insert(0, os.path.dirname(os.path.abspath(script)))
runpy.run_path(script, run_name="__main__")
