"""
'vcs reset --hard' without a commit resets to the
server HEAD (task 99): unrelated histories, a remote
overwritten by a force push, unpushed commits, no
remote, server unreachable.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from srvutil import ROOT, free_port, start_server  # noqa: E402
from clicmd import client  # noqa: E402


class ResetHard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.proc, port = start_server(self.d / "st")
        self.url = f"http://127.0.0.1:{port}/r"

    def tearDown(self):
        self.proc.terminate()
        self.proc.wait()
        self.tmp.cleanup()

    def vcs(self, who: str, *args, code: int = 0) -> str:
        r = subprocess.run(
            [*client(), *args],
            cwd=self.d / who, capture_output=True, text=True,
            env=dict(os.environ, VCS_USER=who))
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, code, out)
        return out

    def head(self, who: str) -> str:
        return (self.d / who / ".myvcs" / "HEAD").read_text()

    def write(self, who: str, name: str, text: str) -> None:
        (self.d / who / name).write_text(text)

    def read(self, who: str, name: str) -> str:
        return (self.d / who / name).read_text()

    def new_copy(self, who: str, url: str = "") -> None:
        (self.d / who).mkdir()
        self.vcs(who, "init")
        self.vcs(who, "remote", url or self.url)

    def commit(self, who: str, name: str, text: str,
               msg: str) -> None:
        self.write(who, name, text)
        self.vcs(who, "commit", "-m", msg)

    def test_unrelated_histories(self):
        """A server import without history (zrdx)."""
        self.new_copy("srv")
        self.commit("srv", "f.txt", "server\n", "import")
        self.vcs("srv", "push")
        self.new_copy("old")
        self.commit("old", "f.txt", "old\n", "old 1")
        self.commit("old", "g.txt", "g\n", "old 2")
        out = self.vcs("old", "pull", code=1)
        self.assertIn("no common commit", out)
        self.assertIn(self.head("srv")[:8], out)
        self.vcs("old", "reset", "--hard")
        self.assertEqual(self.head("old"), self.head("srv"))
        self.assertEqual(self.read("old", "f.txt"), "server\n")
        self.assertFalse((self.d / "old" / "g.txt").exists())
        self.assertIn("Already up to date",
                      self.vcs("old", "pull"))

    def test_force_pushed_remote(self):
        self.new_copy("a")
        self.commit("a", "f.txt", "1\n", "one")
        self.vcs("a", "push")
        self.vcs("a", "clone", self.url, "../b")
        self.commit("b", "f.txt", "2\n", "two")
        self.vcs("b", "push")
        self.commit("a", "f.txt", "3\n", "three")
        self.vcs("a", "push", "--force")
        self.write("b", "f.txt", "dirty\n")
        self.vcs("b", "reset", "--hard")
        self.assertEqual(self.head("b"), self.head("a"))
        self.assertEqual(self.read("b", "f.txt"), "3\n")

    def test_unpushed_commit_dropped(self):
        self.new_copy("a")
        self.commit("a", "f.txt", "1\n", "one")
        self.vcs("a", "push")
        server = self.head("a")
        self.commit("a", "new.txt", "n\n", "local")
        self.vcs("a", "reset", "--hard")
        self.assertEqual(self.head("a"), server)
        self.assertFalse((self.d / "a" / "new.txt").exists())

    def test_no_remote(self):
        (self.d / "solo").mkdir()
        self.vcs("solo", "init")
        self.commit("solo", "f.txt", "1\n", "one")
        head = self.head("solo")
        self.write("solo", "f.txt", "dirty\n")
        self.vcs("solo", "reset", "--hard")
        self.assertEqual(self.head("solo"), head)
        self.assertEqual(self.read("solo", "f.txt"), "1\n")

    def test_server_unreachable(self):
        self.new_copy("a")
        self.commit("a", "f.txt", "1\n", "one")
        head = self.head("a")
        self.vcs("a", "remote",
                 f"http://127.0.0.1:{free_port()}/r")
        self.write("a", "f.txt", "dirty\n")
        out = self.vcs("a", "reset", "--hard", code=1)
        self.assertIn("vcs reset --hard <hash>", out)
        self.assertEqual(self.head("a"), head)
        self.assertEqual(self.read("a", "f.txt"), "dirty\n")
        self.vcs("a", "reset", "--hard", head[:8])
        self.assertEqual(self.read("a", "f.txt"), "1\n")


if __name__ == "__main__":
    unittest.main()
