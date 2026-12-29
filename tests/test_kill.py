"""Commands killed at random moments (review, task 155)."""
import os
import random
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixlib  # noqa: E402,F401  (sets VCS_CEILING)
from clicmd import client  # noqa: E402
from srvutil import start_server  # noqa: E402

SECONDS = float(os.environ.get("VCS_KILL_SECONDS", "10"))
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class Kill(unittest.TestCase):
    def vcs(self, cwd, *args, kill=None):
        """Output of a command; None if it was killed."""
        p = subprocess.Popen([*client(), *args], cwd=cwd,
                             stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT,
                             creationflags=NOWIN)
        try:
            out = p.communicate(timeout=kill)[0]
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
            return None
        if kill is None:
            self.assertEqual(p.returncode, 0, (args, out))
        return out.decode()

    def step(self, cwd, *args):
        self.vcs(cwd, *args, kill=self.rnd.uniform(.02, .25))
        self.assertIn("fsck: OK", self.vcs(cwd, "fsck"))
        self.vcs(cwd, *args)

    def test_random_kills(self):
        """Each command, repeated, ends as if never killed."""
        seed = random.randrange(1 << 30)
        self.rnd = random.Random(seed)
        with tempfile.TemporaryDirectory() as tmp, \
                self.subTest(seed=seed):
            base = Path(tmp)
            srv, port = start_server(base / "store")
            try:
                self.rounds(base,
                            f"http://127.0.0.1:{port}/r")
            finally:
                srv.kill()
                srv.wait()

    def rounds(self, base, url):
        a, b = base / "a", base / "b"
        a.mkdir()
        self.vcs(a, "init")
        (a / "s").write_text("s")
        self.vcs(a, "commit", "-m", "start")
        self.vcs(a, "remote", url)
        self.vcs(a, "push")
        self.vcs(base, "clone", url, str(b))
        end = time.monotonic() + SECONDS
        n = 0
        while time.monotonic() < end:
            n += 1
            for _ in range(self.rnd.choice([1, 40, 150])):
                (a / f"f{self.rnd.randrange(300)}").write_bytes(
                    self.rnd.randbytes(
                        self.rnd.choice([10, 3000, 60000])))
            self.step(a, "commit", "-m", f"round {n}.")
            self.step(a, "push")
            self.step(b, "pull")
            if n % 3 == 0:
                self.step(a, "gc")
            log = self.vcs(b, "log", "--oneline")
            self.assertIn("start", log)
            self.assertIn(f"round {n}.", log)
            self.assertEqual(self.files(a), self.files(b))

    @staticmethod
    def files(root):
        return {p.name: p.read_bytes() for p in root.iterdir()
                if p.is_file()}


if __name__ == "__main__":
    unittest.main()
