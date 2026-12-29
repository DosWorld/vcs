"""
The checkout journal .myvcs/TARGET: an interrupted
checkout is finished by the next command, failed checks
change nothing. Also what a scan takes and ignores.
Run: python -m unittest discover -s tests
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import srvutil  # noqa: E402,F401  (no VCS_PROGRESS)
import fixlib  # noqa: E402
from fixlib import TARGET_FILE, commit_of, put_object  # noqa
from clicmd import client  # noqa: E402

NT = os.name == "nt"


class Target(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, self.cwd)
        fixlib.OBJECTS_DIR.mkdir(parents=True)
        fixlib.HEAD_FILE.write_text("")  # as init does
        self.tree = {f"f{i}": put_object(f"data {i}".encode())
                     for i in range(4)}
        self.head = commit_of(self.tree)

    def files(self):
        return sorted(p.name for p in Path(".").iterdir()
                      if p.is_file())

    def vcs(self, *args, code=0):
        r = subprocess.run(
            [*client(), *args], capture_output=True, text=True,
            timeout=60, env=dict(os.environ, VCS_USER="t"))
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, code, out)
        return r.stdout

    def base(self, files: dict) -> str:
        """Write the files, commit them as HEAD."""
        for name, data in files.items():
            Path(name).parent.mkdir(parents=True, exist_ok=True)
            Path(name).write_bytes(data)
        head = commit_of({n: put_object(d)
                          for n, d in files.items()})
        fixlib.set_head(head)
        return head

    def interrupted(self):
        """As left by a checkout of self.head that died
        after the journal was written."""
        TARGET_FILE.write_text(json.dumps(
            {"tree": fixlib.put_tree(self.tree),
             "head": self.head}))

    def committed(self) -> list:
        """Names in the tree of a new commit."""
        self.vcs("commit", "-m", "x")
        commit = fixlib.load_json(fixlib.get_head())
        return sorted(fixlib.load_json(commit["tree"]))

    def test_interrupted_then_finished_by_cli(self):
        self.base({"old": b"to delete"})
        self.interrupted()
        Path("f0").write_bytes(b"data 0")  # was written
        out = self.vcs("status")
        self.assertIn("Finishing an interrupted checkout", out)
        self.assertIn("clean", out)
        self.assertFalse(TARGET_FILE.exists())
        self.assertEqual(fixlib.get_head(), self.head)
        self.assertEqual(self.files(), sorted(self.tree))

    def test_blocked_dir_changes_nothing(self):
        before = self.base({"old": b"keep"})
        Path("f0").mkdir()
        Path("f0/x.log").write_bytes(b"ignored")
        self.vcs("reset", "--hard", self.head, code=1)
        self.assertEqual(self.files(), ["old"])
        self.assertFalse(TARGET_FILE.exists())
        self.assertEqual(fixlib.get_head(), before)

    def test_dir_of_tracked_files_becomes_file(self):
        self.base({"f0/x": b"tracked, deleted"})
        self.vcs("reset", "--hard", self.head)
        self.assertEqual(self.files(), sorted(self.tree))

    def refused(self, tree: dict, text: str):
        """reset --hard to a commit of tree fails and
        changes nothing."""
        before = self.base({"old": b"keep"})
        out = self.vcs("reset", "--hard", commit_of(tree),
                       code=1)
        self.assertIn(text, out)
        self.assertEqual(self.files(), ["old"])
        self.assertFalse(TARGET_FILE.exists())
        self.assertEqual(fixlib.get_head(), before)

    def test_missing_object_changes_nothing(self):
        self.refused({"a": self.tree["f0"], "b": "0" * 64},
                     "object of 'b' is missing")

    def test_unsafe_path_changes_nothing(self):
        for path in ("../x", "a/../../x", ".myvcs/HEAD",
                     "MYVCS~1/x", "/x"):
            with self.subTest(path):
                self.refused({"a": self.tree["f0"],
                              path: self.tree["f1"]}, "Error")
                Path("old").unlink()

    def test_corrupt_object_keeps_file(self):
        sha = put_object(b"wanted")
        fixlib.obj_path(sha).write_bytes(b"junk")
        before = self.base({"old": b"keep"})
        self.vcs("reset", "--hard", commit_of({"old": sha}),
                 code=1)
        self.assertEqual(Path("old").read_bytes(), b"keep")
        self.assertEqual(fixlib.get_head(), before)

    def test_file_becomes_dir_and_back(self):
        flat = self.base({"d": b"file"})
        deep = commit_of({"d/x": self.tree["f0"]})
        self.vcs("reset", "--hard", deep)
        self.assertEqual(Path("d/x").read_bytes(), b"data 0")
        self.vcs("reset", "--hard", flat)
        self.assertEqual(Path("d").read_bytes(), b"file")

    def test_flat_object_layout_migrated(self):
        head = self.base({"a": b"old layout"})
        for p in list(fixlib.OBJECTS_DIR.rglob("*")):
            if p.is_file():
                p.replace(fixlib.OBJECTS_DIR / p.name)
        self.assertIn("clean", self.vcs("status"))
        self.assertTrue(fixlib.obj_path(head).is_file())

    def test_lost_object_stored_again(self):
        self.base({"a": b"content"})
        os.utime("a", (1e9, 1e9))  # old enough for INDEX
        Path("a2").write_bytes(b"two")
        self.vcs("commit", "-m", "1")
        sha = fixlib.sha_of(b"content")
        fixlib.obj_path(sha).unlink()
        Path("b").write_bytes(b"new")
        self.vcs("commit", "-m", "2")
        self.assertEqual(fixlib.read_object(sha), b"content")

    def test_broken_journal_dropped(self):
        TARGET_FILE.write_text(json.dumps({"x": 1}))
        self.vcs("status")
        self.assertFalse(TARGET_FILE.exists())
        self.assertEqual(self.files(), [])

    def test_ignore_names(self):
        Path(".myvcsignore").write_text("secret[0-9].txt\n")
        Path("node_modules").mkdir()
        for name in ("node_modules/m", "x.pyc", "secret1.txt",
                     "x.py", "secretA.txt", "pyc", "X.LOG"):
            Path(name).write_text(name)
        want = [".myvcsignore", "pyc", "secretA.txt", "x.py"]
        if not NT:  # *.log
            want.append("X.LOG")
        self.assertEqual(self.committed(), sorted(want))

    def test_ignore_paths(self):
        """Task 119: a pattern with '/' is a path from the
        root; without '/' a name anywhere."""
        Path(".myvcsignore").write_text(
            "docs/out\nsrc/*.gen\n/top.txt\nlocal.cfg\n")
        for f in ("docs/out/a", "other/docs/out/b",
                  "src/x.gen", "src/x.c", "top.txt",
                  "sub/top.txt", "sub/local.cfg"):
            Path(f).parent.mkdir(parents=True, exist_ok=True)
            Path(f).write_text(f)
        self.assertEqual(self.committed(),
                         [".myvcsignore", "other/docs/out/b",
                          "src/x.c", "sub/top.txt"])

    def test_cleanup_only_parents_of_deleted(self):
        second = commit_of({"g": self.tree["f1"]})
        self.base({"a/b/f": b"data 0", "g": b"data 1"})
        Path("empty_mine").mkdir()
        self.vcs("reset", "--hard", second)
        self.assertFalse(Path("a").exists())
        self.assertTrue(Path("empty_mine").is_dir())

    def test_changes_after_crash_kept(self):
        self.interrupted()
        Path("f0").write_bytes(b"data 0")
        Path("mine.txt").write_bytes(b"new work")
        Path("f3").write_bytes(b"edited by the user")
        out = self.vcs("status", code=1)
        self.assertNotIn("mine.txt", out)  # untracked
        self.assertIn("f3", out)
        self.assertEqual(Path("f3").read_bytes(),
                         b"edited by the user")
        self.assertTrue(TARGET_FILE.exists())
        self.vcs("reset", "--soft")
        self.assertFalse(TARGET_FILE.exists())
        self.assertTrue(Path("mine.txt").exists())

    @unittest.skipUnless(NT, "an open file can be replaced")
    def test_locked_file(self):
        before = self.base({"f2": b"old"})
        with open("f2", "rb"):
            out = self.vcs("reset", "--hard", self.head, code=1)
        self.assertIn("cannot change 'f2'", out)
        self.assertTrue(TARGET_FILE.exists())
        self.assertEqual(fixlib.get_head(), before)
        out = self.vcs("status")  # the file is free again
        self.assertIn("Finishing an interrupted checkout", out)
        self.assertEqual(fixlib.get_head(), self.head)

    def test_tracked_ignored_stays_tracked(self):
        self.base({"gen/x": b"tracked",
                   "gen/sub/z": b"tracked deep",
                   "y.log": b"tracked log"})  # *.log
        Path(".myvcsignore").write_text("gen\n")
        for name in ("gen/new", "gen/sub/new", "gen/other/f",
                     "z.log"):
            Path(name).parent.mkdir(parents=True, exist_ok=True)
            Path(name).write_bytes(b"untracked, ignored")
        Path("gen/x").write_bytes(b"edited")
        self.assertEqual(self.committed(),
                         [".myvcsignore", "gen/sub/z", "gen/x",
                          "y.log"])

    def deny(self, path: str):
        """Make a folder unreadable until the test ends."""
        if NT:
            user = os.environ["USERNAME"]
            subprocess.run(
                ["icacls", path, "/deny", f"{user}:(RD)"],
                check=True, capture_output=True)
            self.addCleanup(
                subprocess.run,
                ["icacls", str(Path(path).resolve()),
                 "/remove:d", user], capture_output=True)
        else:
            os.chmod(path, 0)
            self.addCleanup(os.chmod, Path(path).resolve(), 0o755)

    @unittest.skipIf(not NT and os.geteuid() == 0, "root")
    def test_unreadable_dir_stops_scan(self):
        Path("locked").mkdir()
        Path("locked/f").write_bytes(b"x")
        self.deny("locked")
        out = self.vcs("status", code=1)
        self.assertIn("cannot read directory", out)
        self.assertIn("locked", out)


if __name__ == "__main__":
    unittest.main()
