"""Memory of diff (review, task 155)."""
import ctypes
import os
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixlib  # noqa: E402,F401  (sets VCS_CEILING)
from clicmd import client  # noqa: E402


def peak_mb(proc):
    """The peak working set of a finished process."""
    class Counters(ctypes.Structure):
        _fields_ = [("cb", ctypes.c_uint32),
                    ("faults", ctypes.c_uint32),
                    ("peak", ctypes.c_size_t)] + [
                    (f"f{i}", ctypes.c_size_t)
                    for i in range(7)]
    c = Counters()
    c.cb = ctypes.sizeof(c)
    ok = ctypes.windll.psapi.GetProcessMemoryInfo(
        ctypes.c_void_p(int(proc._handle)), ctypes.byref(c),
        c.cb)
    assert ok
    return c.peak >> 20


@unittest.skipUnless(os.name == "nt", "measures on Windows")
class DiffMemory(unittest.TestCase):
    def test_rewritten_file(self):
        """The search keeps 2000 steps: once 320 MB."""
        rnd = random.Random(1)

        def text():
            return "".join("%030x\n" % rnd.getrandbits(120)
                           for _ in range(3000))
        with tempfile.TemporaryDirectory() as tmp:
            def vcs(*args):
                p = subprocess.Popen(
                    [*client(), *args], cwd=tmp,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW)
                self.assertEqual(p.wait(), 0)
                return p
            vcs("init")
            Path(tmp, "f").write_text(text())
            vcs("commit", "-m", "a")
            Path(tmp, "f").write_text(text())
            self.assertLess(peak_mb(vcs("diff")), 100)


if __name__ == "__main__":
    unittest.main()
