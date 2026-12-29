"""Many small files: threads must not slow each other down."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixlib  # noqa: E402,F401  (sets VCS_CEILING)
from srvutil import start_server  # noqa: E402

BIN = Path(__file__).resolve().parent.parent / "bin"
VCS = os.environ.get("VCS_BIN") or str(
    BIN / ("win64/vcs.exe" if os.name == "nt" else "linux64/vcs"))


class Many(unittest.TestCase):
    def vcs(self, cwd, *args):
        r = subprocess.run([VCS, *args], cwd=cwd, capture_output=True,
                           env=dict(os.environ, VCS_USER="a"),
                           creationflags=getattr(
                               subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_clone_500_files(self):
        """Parallel renames in one folder took 15 s (task 154)."""
        with tempfile.TemporaryDirectory() as t:
            top = Path(t)
            proc, port = start_server(top / "st")
            try:
                url = f"http://127.0.0.1:{port}/a"
                work = top / "a"
                work.mkdir()
                for i in range(500):
                    (work / f"f{i}.txt").write_bytes(os.urandom(1024))
                self.vcs(work, "init")
                self.vcs(work, "remote", url)
                self.vcs(work, "commit", "-m", "x")
                self.vcs(work, "push")
                start = time.monotonic()
                self.vcs(top, "clone", url, "b")
                spent = time.monotonic() - start
                self.assertEqual(
                    {p.name: p.read_bytes() for p in work.glob("*.txt")},
                    {p.name: p.read_bytes()
                     for p in (top / "b").glob("*.txt")})
                self.assertLess(spent, 8)
            finally:
                proc.kill()
                proc.wait()


if __name__ == "__main__":
    unittest.main()
