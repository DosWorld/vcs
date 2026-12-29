"""
Objects a dead run may have left damaged are removed by
the next command (.myvcs/UNSYNCED); a second command in
a working copy is refused.
Run: python -m unittest discover -s tests
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))

import srvutil  # noqa: E402,F401  (no VCS_PROGRESS)
import fixlib  # noqa: E402
from clicmd import client  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, self.cwd)
        fixlib.OBJECTS_DIR.mkdir(parents=True)

    def vcs(self, *args):
        return subprocess.run(
            [*client(), *args], capture_output=True, text=True,
            timeout=60, env=dict(os.environ, VCS_USER="t"))


class Sync(Base):
    def test_marker_removed_after_commit(self):
        Path("f").write_bytes(b"data")
        r = self.vcs("commit", "-m", "1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(fixlib.UNSYNCED_FILE.exists())

    def test_crash_garbage_removed(self):
        old = fixlib.put_object(b"before the crash")
        fixlib.obj_path(old).write_bytes(b"old junk")
        os.utime(fixlib.obj_path(old), ns=(0, 0))
        fixlib.UNSYNCED_FILE.write_bytes(b"")
        good = fixlib.put_object(b"good")
        bad = fixlib.put_object(b"bad")
        fixlib.obj_path(bad).write_bytes(b"\0" * 64)  # lost
        r = self.vcs("status")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(fixlib.UNSYNCED_FILE.exists())
        self.assertFalse(fixlib.obj_path(bad).exists())
        self.assertEqual(fixlib.read_object(good), b"good")
        self.assertTrue(fixlib.obj_path(old).exists())

    def test_no_marker_no_check(self):
        sha = fixlib.put_object(b"x")
        fixlib.obj_path(sha).write_bytes(b"junk")
        self.assertEqual(self.vcs("status").returncode, 0)
        self.assertTrue(fixlib.obj_path(sha).exists())


class Concurrency(Base):
    def test_second_command_refused(self):
        holder = subprocess.Popen(
            [sys.executable, "-c",
             "import sys, time; sys.path.insert(0, sys.argv[1]); "
             "import fixlib; print(fixlib.lock_repo(), "
             "flush=True); time.sleep(30)", str(TESTS)],
            stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(),
                             "True")
            r = self.vcs("status")
            self.assertEqual(r.returncode, 1)
            self.assertIn("another vcs command", r.stdout)
        finally:
            holder.kill()  # a crash frees the lock too
            holder.wait()
            holder.stdout.close()
        r = self.vcs("status")
        self.assertNotIn("another vcs command", r.stdout)


if __name__ == "__main__":
    unittest.main()
