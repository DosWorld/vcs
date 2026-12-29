"""What a killed checkout leaves behind (review, 155)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixlib  # noqa: E402,F401  (sets VCS_CEILING)
from clicmd import client  # noqa: E402


class Head(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.w = Path(tmp.name)
        self.vcs("init")
        (self.w / "f").write_text("1")
        self.vcs("commit", "-m", "one")
        self.head = self.w / ".myvcs/HEAD"
        self.old = self.head.read_text()
        (self.w / "f").write_text("2")

    def vcs(self, *args, rc=0):
        r = subprocess.run(
            [*client(), *args], cwd=self.w,
            capture_output=True, text=True,
            creationflags=getattr(
                subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
        return r.stdout

    def test_restored(self):
        """ReplaceFileW, killed half way, leaves no HEAD."""
        meta = self.w / ".myvcs"
        meta.joinpath("HEAD~RF1a.TMP").write_text("0" * 64)
        os.utime(meta / "HEAD~RF1a.TMP", (1, 1))
        self.head.rename(meta / "HEAD~RF2b.TMP")
        self.vcs("commit", "-m", "two")
        log = self.vcs("log", "--oneline")
        self.assertIn("one", log)
        self.assertIn("two", log)

    def test_no_new_history(self):
        """No HEAD but objects: once a second first commit."""
        self.head.unlink()
        for cmd in (("commit", "-m", "two"), ("status",),
                    ("log",), ("gc",)):
            with self.subTest(cmd=cmd):
                self.assertIn(".myvcs/HEAD is missing",
                              self.vcs(*cmd, rc=1))
        self.assertFalse(self.head.exists())
        self.head.write_text(self.old)
        self.vcs("commit", "-m", "two")
        self.assertIn("one", self.vcs("log", "--oneline"))

    def test_unreadable(self):
        """A HEAD that cannot be read is not an empty one."""
        self.head.unlink()
        self.head.mkdir()
        self.vcs("commit", "-m", "two", rc=1)


class Leftovers(unittest.TestCase):
    def test_copies_removed(self):
        """Copies of tracked files go, other files stay."""
        with tempfile.TemporaryDirectory() as tmp:
            w = Path(tmp)

            def vcs(*args):
                r = subprocess.run(
                    [*client(), *args], cwd=w,
                    capture_output=True, text=True,
                    creationflags=getattr(
                        subprocess, "CREATE_NO_WINDOW", 0))
                self.assertEqual(r.returncode, 0,
                                 r.stdout + r.stderr)
                return r.stdout
            vcs("init")
            (w / "a/b").mkdir(parents=True)
            for name in ("f", "a/b/g.txt", "a/h"):
                (w / name).write_text(name)
            vcs("commit", "-m", "x")
            head = (w / ".myvcs/HEAD").read_text().strip()
            obj = w / ".myvcs/objects" / head[:2] / head
            commit = json.loads(zlib.decompress(
                obj.read_bytes()))
            gone = [".f.12.3.tmp", "a/b/.g.txt.99.100.tmp",
                    "a/.h.1.1.tmp", "f~RF2f5a.TMP",
                    "a/b/g.txt~RF1.TMP"]
            stay = [".f.tmp", ".f.12.tmp", ".zz.12.3.tmp",
                    "f.12.3.tmp", "a/.f.1.1.tmp",
                    "zz~RF1.TMP"]
            for name in gone + stay:
                (w / name).write_text("part")
            (w / "a/h").unlink()
            (w / ".myvcs/TARGET").write_text(json.dumps(
                {"tree": commit["tree"], "head": head}))
            self.assertIn("Finishing an interrupted checkout",
                          vcs("commit", "-m", "y"))
            self.assertEqual((w / "a/h").read_text(), "a/h")
            left = sorted(p.relative_to(w).as_posix()
                          for p in w.rglob("*")
                          if p.suffix.lower() == ".tmp")
            self.assertEqual(left, sorted(stay))


if __name__ == "__main__":
    unittest.main()
