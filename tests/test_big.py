"""
Big data test (skipped unless VCS_BIG=1; needs ~6 GB
of temp space and several minutes): a 1 GB file and
50k small files go through commit, push, clone,
status and an incremental commit/push/pull. Peak
memory of every client command must stay small.
Times and peaks are printed for docs/NOTES.TXT.
Run: VCS_BIG=1 python -m unittest tests.test_big
"""
import hashlib
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from srvutil import start_server  # noqa: E402
from clicmd import client  # noqa: E402
from peakrun import run_peak  # noqa: E402

MB = 1 << 20
BIG_MB = int(os.environ.get("VCS_BIG_MB", "1024"))
SMALL = int(os.environ.get("VCS_BIG_FILES", "50000"))
PEAK_LIMIT_MB = 300


def file_sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(MB):
            h.update(chunk)
    return h.hexdigest()


@unittest.skipUnless(os.environ.get("VCS_BIG") == "1",
                     "set VCS_BIG=1")
class Big(unittest.TestCase):
    def run_vcs(self, cwd, *args):
        t = time.time()
        code, out, peak = run_peak(
            [*client(), *args], cwd=cwd,
            env=dict(os.environ, VCS_USER="u"))
        took = time.time() - t
        self.assertEqual(code, 0, out)
        print(f"  {args[0]:8} {took:7.1f} s {peak:5} MB")
        self.assertLess(peak, PEAK_LIMIT_MB, args)
        return out

    def test_big(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            proc, port = start_server(d / "store")
            try:
                self.flow(d, f"http://127.0.0.1:{port}/big")
            finally:
                proc.terminate()
                proc.wait(10)

    def flow(self, d: Path, url: str):
        src = d / "src"
        src.mkdir()
        with open(src / "big.bin", "wb") as f:
            for _ in range(BIG_MB):
                f.write(os.urandom(MB))
        for i in range(SMALL):
            sub = src / f"d{i // 500}"
            sub.mkdir(exist_ok=True)
            (sub / f"f{i}.txt").write_text(f"file {i}\n" * 20)
        print(f"\n{BIG_MB} MB file + {SMALL} files:")
        time.sleep(2.1)  # out of the INDEX racy window
        self.run_vcs(src, "init")
        self.run_vcs(src, "remote", url)
        self.run_vcs(src, "commit", "-m", "big")
        self.run_vcs(src, "push")
        self.run_vcs(d, "clone", url, "dst")
        dst = d / "dst"
        self.assertEqual(file_sha(dst / "big.bin"),
                         file_sha(src / "big.bin"))
        last = Path(f"d{(SMALL - 1) // 500}", f"f{SMALL - 1}.txt")
        self.assertEqual((dst / last).read_text(),
                         (src / last).read_text())
        self.assertIn("clean", self.run_vcs(src, "status"))
        (src / "d0" / "f0.txt").write_text("changed\n")
        self.run_vcs(src, "commit", "-m", "small change")
        out = self.run_vcs(src, "push")
        self.assertIn("Push complete: 3 objects", out)
        out = self.run_vcs(dst, "pull")
        self.assertIn("Fetched 3 objects", out)
        self.assertEqual((dst / "d0" / "f0.txt").read_text(),
                         "changed\n")


if __name__ == "__main__":
    unittest.main()
