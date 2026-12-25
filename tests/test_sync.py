"""
Deferred object flush (sync_objects): objects are
written without fsync and flushed together before the
next synced write (HEAD, TARGET, ...) or at exit; one
os.sync() on POSIX, one fsync per object on Windows.
After a run died unflushed, check_unsynced() removes
damaged objects written since .myvcs/UNSYNCED.
Run: python -m unittest discover -s tests
"""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import srvutil  # noqa: E402,F401  (no VCS_PROGRESS)
import vcsrepo  # noqa: E402


def read_obj(sha: str) -> bytes:
    return b"".join(vcsrepo.iter_object(sha))


class Sync(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.tmp.name)
        vcsrepo.OBJECTS_DIR.mkdir(parents=True)
        vcsrepo.sync_objects()  # left by other tests

    def tearDown(self):
        os.chdir(self.cwd)
        self.tmp.cleanup()

    def test_objects_flushed_before_head(self):
        Path("f").write_bytes(b"data")
        log = []
        real = vcsrepo._fsync_path
        with mock.patch.object(vcsrepo, "_fsync_path",
                               side_effect=lambda p: (
                                   log.append(Path(p).name),
                                   real(p))), \
                mock.patch.object(vcsrepo.os, "fsync",
                                  wraps=os.fsync) as fs, \
                mock.patch.object(vcsrepo.os, "sync", None,
                                  create=True):  # Windows
            a = vcsrepo.store_file(Path("f"))
            b = vcsrepo.hash_and_store(b"tree")
            self.assertEqual(log, [])
            self.assertEqual(fs.call_count, 1)  # the marker
            self.assertTrue(vcsrepo.UNSYNCED_FILE.exists())
            vcsrepo.atomic_write_text(vcsrepo.HEAD_FILE, b)
            self.assertEqual(sorted(log), sorted([a, b]))
            self.assertEqual(fs.call_count, 4)  # 2 + HEAD
            self.assertFalse(vcsrepo.UNSYNCED_FILE.exists())
            vcsrepo.atomic_write_text(vcsrepo.HEAD_FILE, a)
            self.assertEqual(fs.call_count, 5)  # flushed once

    def test_posix_one_sync(self):
        for i in range(5):
            vcsrepo.hash_and_store(b"obj %d" % i)
        with mock.patch.object(vcsrepo.os, "sync", create=True) \
                as sync, \
                mock.patch.object(vcsrepo, "_fsync_path") as one:
            vcsrepo.sync_objects()
            vcsrepo.sync_objects()
        sync.assert_called_once_with()
        one.assert_not_called()

    def test_removed_object_skipped(self):
        sha = vcsrepo.hash_and_store(b"gone")
        vcsrepo.obj_path(sha).unlink()
        with mock.patch.object(vcsrepo.os, "sync", None,
                               create=True):
            vcsrepo.sync_objects()  # no error

    def test_flushed_at_exit(self):
        """Real flush path of this OS (threads cannot
        start at exit): no error, marker removed."""
        code = ("import vcsrepo; vcsrepo.hash_and_store(b'x'); "
                "print('end')")
        r = subprocess.run(
            [sys.executable, "-c", code], capture_output=True,
            text=True, env=dict(os.environ, PYTHONPATH=str(ROOT)),
            check=True)
        self.assertEqual(r.stdout.split(), ["end"])
        self.assertEqual(r.stderr, "")
        self.assertFalse(vcsrepo.UNSYNCED_FILE.exists())

    def crash(self, data: bytes) -> str:
        """A run that stores an object and dies before
        sync_objects(); returns the object's hash."""
        code = ("import os, vcsrepo; "
                f"print(vcsrepo.hash_and_store({data!r}), flush=True); "
                "os._exit(1)")
        r = subprocess.run(
            [sys.executable, "-c", code], capture_output=True,
            text=True, env=dict(os.environ, PYTHONPATH=str(ROOT)))
        self.assertTrue(vcsrepo.UNSYNCED_FILE.exists())
        return r.stdout.strip()

    def test_crash_garbage_removed(self):
        old = vcsrepo.hash_and_store(b"before the crash")
        vcsrepo.sync_objects()
        os.utime(vcsrepo.obj_path(old), ns=(0, 0))
        good = self.crash(b"good")
        bad = self.crash(b"bad")
        vcsrepo.obj_path(bad).write_bytes(b"\0" * 64)  # lost data
        self.assertEqual(vcsrepo.check_unsynced(), 1)
        self.assertFalse(vcsrepo.UNSYNCED_FILE.exists())
        self.assertFalse(vcsrepo.object_exists(bad))
        self.assertEqual(read_obj(good), b"good")
        self.assertEqual(read_obj(old),
                         b"before the crash")
        self.assertEqual(vcsrepo.hash_and_store(b"bad"), bad)
        self.assertEqual(read_obj(bad), b"bad")

    def test_no_marker_no_check(self):
        sha = vcsrepo.hash_and_store(b"x")
        vcsrepo.sync_objects()
        vcsrepo.obj_path(sha).write_bytes(b"junk")
        self.assertEqual(vcsrepo.check_unsynced(), 0)
        self.assertTrue(vcsrepo.object_exists(sha))



class Concurrency(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.tmp.name)
        vcsrepo.OBJECTS_DIR.mkdir(parents=True)

    def tearDown(self):
        os.chdir(self.cwd)
        self.tmp.cleanup()

    def test_second_command_refused(self):
        holder = subprocess.Popen(
            [sys.executable, "-c",
             "import time, vcsrepo; vcsrepo.lock_repo(); "
             "print('locked', flush=True); time.sleep(30)"],
            stdout=subprocess.PIPE, text=True,
            env=dict(os.environ, PYTHONPATH=str(ROOT)))
        try:
            self.assertEqual(holder.stdout.readline().strip(),
                             "locked")
            r = subprocess.run([sys.executable,
                                str(ROOT / "vcs-cli.py"), "status"],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 1)
            self.assertIn("another vcs command", r.stdout)
        finally:
            holder.kill()  # a crash frees the lock too
            holder.wait()
            holder.stdout.close()
        r = subprocess.run([sys.executable,
                            str(ROOT / "vcs-cli.py"), "status"],
                           capture_output=True, text=True)
        self.assertNotIn("another vcs command", r.stdout)

    def test_parallel_stops_on_error(self):
        done = []

        def work(i):
            if i == 3:
                raise ValueError("boom")
            time.sleep(0.01)
            done.append(i)
        with self.assertRaises(ValueError):
            vcsrepo.parallel(work, range(500))
        self.assertLess(len(done), 100)


if __name__ == "__main__":
    unittest.main()
