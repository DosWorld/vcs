"""
Tests of the materialize() journal .myvcs/TARGET:
an interrupted checkout is finished by the next
command; failed checks change nothing.
Run: python -m unittest discover -s tests
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import srvutil  # noqa: E402,F401  (no VCS_PROGRESS)
import vcsrepo  # noqa: E402
from wcutil import commit_of, track  # noqa: E402

CLI = str(ROOT / "vcs-cli.py")


class Target(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.tmp.name)
        vcsrepo.OBJECTS_DIR.mkdir(parents=True)
        self.tree = {f"f{i}": vcsrepo.hash_and_store(
            f"data {i}".encode()) for i in range(4)}
        self.head = vcsrepo.store_commit({
            "tree": vcsrepo.store_tree(self.tree),
            "parent": "", "author": "t",
            "timestamp": "", "message": "m"})

    def tearDown(self):
        os.chdir(self.cwd)
        self.tmp.cleanup()

    def files(self):
        return sorted(p.name for p in Path(".").iterdir()
                      if p.is_file())

    def test_interrupted_then_finished_by_cli(self):
        Path("old").write_bytes(b"to delete")
        before = track()
        real = vcsrepo.checkout_object
        calls = []

        def flaky(sha, target):
            calls.append(sha)
            if len(calls) == 2:
                raise KeyboardInterrupt
            real(sha, target)
        with mock.patch.object(vcsrepo, "checkout_object",
                               flaky):
            with self.assertRaises(KeyboardInterrupt):
                vcsrepo.materialize(self.tree, self.head)
        self.assertTrue(vcsrepo.TARGET_FILE.exists())
        self.assertEqual(vcsrepo.get_head(), before)
        out = subprocess.run(
            [sys.executable, CLI, "status"],
            capture_output=True, text=True).stdout
        self.assertIn("Finishing an interrupted checkout", out)
        self.assertIn("clean", out)
        self.assertFalse(vcsrepo.TARGET_FILE.exists())
        self.assertEqual(vcsrepo.get_head(), self.head)
        self.assertEqual(self.files(), sorted(self.tree))

    def test_blocked_dir_changes_nothing(self):
        Path("f0").mkdir()
        Path("f0/x.log").write_bytes(b"ignored")
        Path("old").write_bytes(b"keep")
        with self.assertRaises(SystemExit):
            vcsrepo.materialize(self.tree, self.head)
        self.assertEqual(self.files(), ["old"])
        self.assertFalse(vcsrepo.TARGET_FILE.exists())
        self.assertEqual(vcsrepo.get_head(), "")

    def test_dir_of_tracked_files_becomes_file(self):
        Path("f0").mkdir()
        Path("f0/x").write_bytes(b"tracked, deleted")
        track()
        vcsrepo.materialize(self.tree, self.head)
        self.assertEqual(self.files(), sorted(self.tree))

    def test_conflict_bytes_journaled(self):
        tree = {**self.tree, "c": b"<<<<<<< x\n"}
        vcsrepo.materialize(tree, self.head)
        self.assertEqual(Path("c").read_bytes(), b"<<<<<<< x\n")
        self.assertFalse(vcsrepo.TARGET_FILE.exists())

    def test_broken_journal_dropped(self):
        vcsrepo.TARGET_FILE.write_text(json.dumps({"x": 1}))
        vcsrepo.resume_materialize()
        self.assertFalse(vcsrepo.TARGET_FILE.exists())
        self.assertEqual(self.files(), [])

    def test_ignore_matcher(self):
        Path(".myvcsignore").write_text("secret[0-9].txt\n")
        ign = vcsrepo.ignore_matcher()
        for name in ("node_modules", "x.pyc", "secret1.txt"):
            self.assertTrue(ign(name), name)
        for name in ("x.py", "secretA.txt", "pyc"):
            self.assertFalse(ign(name), name)
        self.assertEqual(ign("X.LOG"), os.name == "nt")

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
        self.assertEqual(sorted(vcsrepo.scan_workspace()),
                         [".myvcsignore", "other/docs/out/b",
                          "src/x.c", "sub/top.txt"])

    def test_cleanup_only_parents_of_deleted(self):
        first = {"a/b/f": self.tree["f0"], "g": self.tree["f1"]}
        vcsrepo.materialize(first, commit_of(first))
        Path("empty_mine").mkdir()
        vcsrepo.materialize({"g": self.tree["f1"]},
                            current=vcsrepo.scan_workspace())
        self.assertFalse(Path("a").exists())
        self.assertTrue(Path("empty_mine").is_dir())


    def interrupt(self):
        real = vcsrepo.checkout_object
        calls = []

        def flaky(sha, target):
            calls.append(sha)
            if len(calls) == 2:
                raise KeyboardInterrupt
            real(sha, target)
        with mock.patch.object(vcsrepo, "checkout_object",
                               flaky), \
                mock.patch.object(vcsrepo, "WORKERS", 1):
            with self.assertRaises(KeyboardInterrupt):
                vcsrepo.materialize(self.tree, self.head)

    def cli(self, *args):
        return subprocess.run([sys.executable, CLI, *args],
                              capture_output=True, text=True)

    def test_changes_after_crash_kept(self):
        self.interrupt()
        Path("mine.txt").write_bytes(b"new work")
        Path("f3").write_bytes(b"edited by the user")
        r = self.cli("status")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("mine.txt", r.stdout)  # untracked
        self.assertIn("f3", r.stdout)
        self.assertEqual(Path("f3").read_bytes(),
                         b"edited by the user")
        self.assertTrue(vcsrepo.TARGET_FILE.exists())
        self.assertEqual(self.cli("reset", "--soft").returncode, 0)
        self.assertFalse(vcsrepo.TARGET_FILE.exists())
        self.assertTrue(Path("mine.txt").exists())

    def test_locked_file(self):
        real = vcsrepo.checkout_object

        def locked(sha, target):
            if Path(target).name == "f2":
                raise PermissionError(13, "in use by Excel")
            real(sha, target)
        with mock.patch.object(vcsrepo, "checkout_object",
                               locked), \
                mock.patch("sys.stdout") as out:
            with self.assertRaises(SystemExit):
                vcsrepo.materialize(self.tree, self.head)
        text = "".join(c.args[0] for c in out.write.call_args_list)
        self.assertIn("cannot change 'f2': in use by Excel", text)
        self.assertTrue(vcsrepo.TARGET_FILE.exists())
        self.assertEqual(vcsrepo.get_head(), "")
        r = self.cli("status")  # the file is free again
        self.assertIn("Finishing an interrupted checkout", r.stdout)
        self.assertEqual(vcsrepo.get_head(), self.head)


    def test_tracked_ignored_stays_tracked(self):
        Path("gen").mkdir()
        Path("gen/x").write_bytes(b"tracked")
        Path("gen/sub").mkdir()
        Path("gen/sub/z").write_bytes(b"tracked deep")
        Path("y.log").write_bytes(b"tracked log")  # *.log
        tree = {**vcsrepo.snapshot_tree(),
                "y.log": vcsrepo.hash_and_store(b"tracked log")}
        vcsrepo.atomic_write_text(vcsrepo.HEAD_FILE,
                                  vcsrepo.store_commit({
                                      "tree": vcsrepo.store_tree(tree),
                                      "parent": "", "author": "t",
                                      "timestamp": "",
                                      "message": "m"}))
        Path(".myvcsignore").write_text("gen\n")
        Path("gen/new").write_bytes(b"untracked, ignored")
        Path("gen/sub/new").write_bytes(b"untracked, ignored")
        Path("gen/other").mkdir()
        Path("gen/other/f").write_bytes(b"untracked, ignored")
        Path("z.log").write_bytes(b"untracked, ignored")
        Path("gen/x").write_bytes(b"edited")
        scan = vcsrepo.scan_workspace()
        self.assertIn("gen/x", scan)
        self.assertIn("y.log", scan)
        self.assertIn("gen/sub/z", scan)
        self.assertNotEqual(scan["gen/x"], tree["gen/x"])
        for rel in ("gen/new", "gen/sub/new", "gen/other/f",
                    "z.log"):
            self.assertNotIn(rel, scan)


    def test_unreadable_dir_stops_scan(self):
        Path("locked").mkdir()
        Path("locked/f").write_bytes(b"x")
        real = os.scandir

        def deny(path="."):
            if os.path.basename(str(path)) == "locked":
                raise PermissionError(13, "Access is denied",
                                      str(path))
            return real(path)
        with mock.patch("os.scandir", deny), \
                mock.patch("sys.stdout") as out:
            with self.assertRaises(SystemExit):
                vcsrepo.scan_workspace()
        text = "".join(c.args[0] for c in out.write.call_args_list)
        self.assertIn("cannot read directory", text)
        self.assertIn("locked", text)


if __name__ == "__main__":
    unittest.main()
