"""
Pull after server 'gc N' rewrote history: local
commits are matched to the rewritten ones by content
(tree, author, timestamp, message), only newer local
commits are replayed.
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
from clicmd import client  # noqa: E402


class PullAfterGc(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.server, port = start_server(self.d / "store")
        self.url = f"http://127.0.0.1:{port}/r"

    def tearDown(self):
        self.server.terminate()
        self.server.wait(10)
        self.tmp.cleanup()

    def vcs(self, who, *args, code=0):
        r = subprocess.run(
            [*client(), *args],
            cwd=self.d / who if args[0] != "clone" else self.d,
            capture_output=True, text=True,
            env=dict(os.environ, VCS_USER=who))
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        return r.stdout

    def commit(self, who, name, text):
        path = self.d / who / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        self.vcs(who, "commit", "-m", f"{who} {name}")

    def pair(self):
        """alice and bob share one commit."""
        (self.d / "alice").mkdir()
        self.vcs("alice", "init")
        self.vcs("alice", "remote", self.url)
        self.commit("alice", "x.txt", "base\n")
        self.vcs("alice", "push")
        self.vcs("bob", "clone", self.url, "bob")

    def test_gc_then_pull(self):
        (self.d / "alice").mkdir()
        self.vcs("alice", "init")
        self.vcs("alice", "remote", self.url)
        for i in range(3):
            self.commit("alice", "a.txt", f"v{i}")
        self.vcs("alice", "push")
        self.vcs("bob", "clone", self.url, "bob")
        self.vcs("carol", "clone", self.url, "carol")
        self.vcs("alice", "gc", "2")
        self.commit("bob", "b.txt", "bob's work")
        out = self.vcs("bob", "pull")
        self.assertIn("Rebasing 1 local commit(s)", out)
        self.vcs("bob", "push")
        log = self.vcs("bob", "log", "--oneline")
        self.assertEqual(len(log.splitlines()), 3, log)
        out = self.vcs("carol", "pull")
        self.assertIn("rewritten", out)
        self.assertEqual((self.d / "carol" / "b.txt").read_text(),
                         "bob's work")
        self.assertIn("clean", self.vcs("carol", "status"))



class RebaseSafety(PullAfterGc):
    def conflict(self):
        """bob's pull stops on a conflict in x.txt; bob's
        commit also adds new.txt."""
        self.pair()
        self.commit("alice", "x.txt", "alice\n")
        self.vcs("alice", "push")
        (self.d / "bob" / "new.txt").write_text("bob new")
        self.commit("bob", "x.txt", "bob\n")
        out = self.vcs("bob", "pull", code=1)
        self.assertIn("Conflict", out)

    def test_file_dir_clash(self):
        self.pair()
        self.commit("alice", "a/b.txt", "dir")
        self.vcs("alice", "push")
        self.commit("bob", "a", "file")
        out = self.vcs("bob", "pull", code=1)
        self.assertIn("a~conflict", out)
        bob = self.d / "bob"
        self.assertEqual((bob / "a" / "b.txt").read_text(), "dir")
        self.assertEqual((bob / "a~conflict").read_text(), "file")
        self.vcs("bob", "status")  # not locked up
        self.vcs("bob", "pull", "--continue")
        self.vcs("bob", "push")

    def test_commands_refused_in_conflict(self):
        self.conflict()
        for args in (("clean", "-f"), ("reset", "--hard"),
                     ("checkout", "-f", "x")):
            out = self.vcs("bob", *args, code=1)
            self.assertIn("rebase in progress", out)
        self.assertTrue((self.d / "bob" / "new.txt").exists())
        (self.d / "bob" / "x.txt").write_text("both\n")
        self.vcs("bob", "pull", "--continue")
        show = self.vcs("bob", "show", self.head("bob"))
        self.assertIn("new.txt", show)

    def test_interrupted_conflict_checkout(self):
        self.conflict()
        rebase = json.loads((self.d / "bob/.myvcs/REBASE")
                            .read_text())
        # as if the conflict checkout never ran:
        (self.d / "bob/.myvcs/HEAD").write_text(rebase["orig"])
        out = self.vcs("bob", "pull", "--continue", code=1)
        self.assertIn("did not finish", out)
        self.vcs("bob", "pull", "--abort")
        self.assertEqual(self.head("bob"), rebase["orig"])

    @unittest.skipUnless(os.name == "nt", "case-insensitive")
    def test_case_clash_aborts(self):
        self.pair()
        self.commit("alice", "Read.me", "a")
        self.vcs("alice", "push")
        self.commit("bob", "read.me", "b")
        before = self.head("bob")
        out = self.vcs("bob", "pull", code=1)
        self.assertIn("letter case", out)
        self.assertEqual(self.head("bob"), before)
        self.assertFalse((self.d / "bob/.myvcs/REBASE").exists())
        self.assertIn("clean", self.vcs("bob", "status"))

    def head(self, who):
        return (self.d / who / ".myvcs/HEAD").read_text().strip()


if __name__ == "__main__":
    unittest.main()
