"""
Untracked files as in git (task 114): checkout, undo,
reset --hard and pull keep files that are not in HEAD;
one in the way of a target file stops checkout, undo
and pull (nothing changed) and is overwritten by -f
and reset --hard; a rebase --continue does not sweep
it into the replayed commit. A tag or a 4+ char hash
prefix names a commit (task 120).
Run: python -m unittest discover -s tests
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from srvutil import start_server  # noqa: E402

CLI = str(ROOT / "vcs-cli.py")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.w = self.root / "w"
        self.w.mkdir()
        self.vcs("init")
        self.write("a.txt", "a1")
        self.c1 = self.commit("one")
        self.write("b.txt", "b")
        self.c2 = self.commit("two")

    def vcs(self, *args, cwd=None, ok=True):
        r = subprocess.run(
            [sys.executable, CLI, *args], cwd=cwd or self.w,
            capture_output=True, text=True, timeout=60,
            env=dict(os.environ, VCS_USER="alice"))
        out = r.stdout + r.stderr
        self.assertNotIn("Traceback", out)
        if ok:
            self.assertEqual(r.returncode, 0, out)
        return r

    def write(self, name, text, cwd=None):
        (cwd or self.w).joinpath(name).write_text(text)

    def read(self, name, cwd=None):
        return (cwd or self.w).joinpath(name).read_text()

    def commit(self, msg, cwd=None):
        self.vcs("commit", "-m", msg, cwd=cwd)
        return self.head(cwd)

    def head(self, cwd=None):
        return (cwd or self.w).joinpath(
            ".myvcs", "HEAD").read_text().strip()


class Untracked(Base):
    def test_kept_by_checkout_undo_reset(self):
        self.write("mine.txt", "work")
        self.vcs("checkout", self.c1[:8])
        self.vcs("checkout", self.c2[:8])
        self.vcs("undo")
        self.vcs("reset", "--hard", self.c2[:8])
        self.assertEqual(self.read("mine.txt"), "work")

    def test_in_the_way(self):
        self.vcs("checkout", self.c1[:8])
        self.write("b.txt", "mine")  # untracked at c1
        r = self.vcs("checkout", self.c2[:8], ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("untracked files would be overwritten",
                      r.stdout)
        self.assertIn("b.txt", r.stdout)
        self.assertEqual(self.read("b.txt"), "mine")
        self.assertEqual(self.head(), self.c1)
        self.vcs("checkout", "-f", self.c2[:8])
        self.assertEqual(self.read("b.txt"), "b")
        self.vcs("checkout", self.c1[:8])
        self.write("b.txt", "mine")
        self.vcs("reset", "--hard", self.c2[:8])
        self.assertEqual(self.read("b.txt"), "b")

    def test_same_content_is_not_in_the_way(self):
        self.vcs("checkout", self.c1[:8])
        self.write("b.txt", "b")
        self.vcs("checkout", self.c2[:8])
        self.assertEqual(self.head(), self.c2)


class Refs(Base):
    """Task 120: a tag name or a 4+ char hash prefix."""

    def test_tag_and_prefix(self):
        self.vcs("tag", "v1", self.c1[:8])
        self.vcs("checkout", "v1")
        self.assertEqual(self.head(), self.c1)
        self.assertIn(self.c2, self.vcs("show", self.c2[:4]).stdout)
        r = self.vcs("show", self.c2[:3], ok=False)
        self.assertEqual(r.returncode, 1)
        self.vcs("reset", "--hard", "v1")
        self.assertEqual(self.head(), self.c1)
        r = self.vcs("checkout", "../HEAD", ok=False)
        self.assertEqual(r.returncode, 1)


class Pull(Base):
    def setUp(self):
        super().setUp()
        self.proc, port = start_server(self.root / "st")
        self.addCleanup(self.proc.wait)
        self.addCleanup(self.proc.terminate)
        url = f"http://127.0.0.1:{port}/r"
        self.vcs("remote", url)
        self.vcs("push")
        self.v = self.root / "v"
        self.vcs("clone", url, str(self.v), cwd=self.root)

    def test_pull_keeps_and_refuses(self):
        self.write("mine.txt", "work", cwd=self.v)
        self.write("c.txt", "c")
        self.commit("three")
        self.vcs("push")
        self.vcs("pull", cwd=self.v)  # untracked: no block
        self.assertEqual(self.read("mine.txt", self.v), "work")
        self.assertEqual(self.read("c.txt", self.v), "c")
        self.write("d.txt", "d")
        self.commit("four")
        self.vcs("push")
        self.write("d.txt", "mine", cwd=self.v)
        r = self.vcs("pull", cwd=self.v, ok=False)
        self.assertIn("d.txt", r.stdout)
        self.assertEqual(self.read("d.txt", self.v), "mine")
        self.write("a.txt", "edited", cwd=self.v)
        r = self.vcs("pull", cwd=self.v, ok=False)
        self.assertIn("uncommitted changes", r.stdout)
        self.assertNotIn("-f", r.stdout)

    def test_continue_does_not_sweep(self):
        self.write("a.txt", "server side")
        self.commit("server")
        self.vcs("push")
        self.write("a.txt", "local side", cwd=self.v)
        self.commit("local", cwd=self.v)
        r = self.vcs("pull", cwd=self.v, ok=False)
        self.assertIn("Conflict", r.stdout)
        self.write("a.txt", "resolved", cwd=self.v)
        self.write("junk.txt", "not for the commit", cwd=self.v)
        self.vcs("pull", "--continue", cwd=self.v)
        show = self.vcs("show", self.head(self.v)[:8],
                        cwd=self.v).stdout
        self.assertIn("a.txt", show)
        self.assertNotIn("junk.txt", show)
        self.assertEqual(self.read("junk.txt", self.v),
                         "not for the commit")
        self.assertEqual(self.read("a.txt", self.v), "resolved")


if __name__ == "__main__":
    unittest.main()
