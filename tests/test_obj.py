"""
Tests of streamed client objects: store_file(),
iter_object(), checkout_object() and materialize()
safety (bounded memory, no partial writes).
Run: python -m unittest discover -s tests
"""
import hashlib
import contextlib
import os
import sys
import tempfile
import tracemalloc
import unittest
import zlib
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import vcsrepo  # noqa: E402


MB = 1 << 20


def read_obj(sha: str) -> bytes:
    return b"".join(vcsrepo.iter_object(sha))


class Objects(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.tmp.name)
        vcsrepo.OBJECTS_DIR.mkdir(parents=True)

    def tearDown(self):
        os.chdir(self.cwd)
        self.tmp.cleanup()

    def temps(self):
        return list(Path(".").rglob("*.tmp"))

    def peak_mb(self, func):
        tracemalloc.start()
        try:
            func()
            return tracemalloc.get_traced_memory()[1] / MB
        finally:
            tracemalloc.stop()

    def test_round_trip_bounded_memory(self):
        """64 MB of zeros (ratio ~1000:1) both ways in a
        few MB of memory."""
        with open("big", "wb") as f:
            for _ in range(64):
                f.write(bytes(MB))
        f.close()
        want = vcsrepo.file_sha(Path("big"))
        out = {}
        peak = self.peak_mb(lambda: out.setdefault(
            "sha", vcsrepo.store_file(Path("big"))))
        self.assertEqual(out["sha"], want)
        self.assertLess(peak, 8)
        peak = self.peak_mb(lambda: vcsrepo.checkout_object(
            want, Path("copy")))
        self.assertLess(peak, 8)
        self.assertEqual(vcsrepo.file_sha(Path("copy")), want)
        self.assertEqual(self.temps(), [])

    def test_store_matches_hash_and_store(self):
        data = os.urandom(3 * MB + 17)
        Path("f").write_bytes(data)
        sha = vcsrepo.store_file(Path("f"))
        self.assertEqual(sha, hashlib.sha256(data).hexdigest())
        self.assertEqual(read_obj(sha), data)
        mtime = vcsrepo.obj_path(sha).stat().st_mtime_ns
        self.assertEqual(vcsrepo.store_file(Path("f")), sha)
        self.assertEqual(
            vcsrepo.obj_path(sha).stat().st_mtime_ns, mtime)
        Path("e").write_bytes(b"")
        self.assertEqual(read_obj(
            vcsrepo.store_file(Path("e"))), b"")

    def test_corrupt_object_keeps_file(self):
        sha = vcsrepo.hash_and_store(b"good data")
        vcsrepo.obj_path(sha).write_bytes(
            zlib.compress(b"evil data"))
        Path("t").write_bytes(b"old")
        with self.assertRaises(vcsrepo.CorruptObject):
            vcsrepo.checkout_object(sha, Path("t"))
        vcsrepo.obj_path(sha).write_bytes(b"not zlib")
        with self.assertRaises(vcsrepo.CorruptObject):
            vcsrepo.checkout_object(sha, Path("t"))
        self.assertEqual(Path("t").read_bytes(), b"old")
        self.assertEqual(self.temps(), [])

    def test_materialize_corrupt_exits(self):
        sha = vcsrepo.hash_and_store(b"new")
        vcsrepo.obj_path(sha).write_bytes(
            zlib.compress(b"bad"))
        Path("a").write_bytes(b"old")
        with self.assertRaises(SystemExit):
            vcsrepo.materialize({"a": sha})
        self.assertEqual(Path("a").read_bytes(), b"old")

    def test_materialize_missing_changes_nothing(self):
        Path("keep").write_bytes(b"1")
        with self.assertRaises(SystemExit):
            vcsrepo.materialize({"x": "0" * 64})
        self.assertEqual(Path("keep").read_bytes(), b"1")

    def test_fsync_policy(self):
        """Objects reach the disk before HEAD does: one
        os.sync() on POSIX, an fsync per object where there
        is none (Windows); the UNSYNCED marker and HEAD are
        fsynced; working files and INDEX (rebuildable) are
        not synced."""
        Path("f").write_bytes(b"data")
        vcsrepo.sync_objects()  # no marker left by others
        flush_all = hasattr(os, "sync")
        with mock.patch.object(vcsrepo.os, "fsync") as fs, \
                (mock.patch.object(vcsrepo.os, "sync")
                 if flush_all else contextlib.nullcontext()) as sy:

            def calls():
                return fs.call_count, sy.call_count if sy else 0
            sha = vcsrepo.store_file(Path("f"))
            vcsrepo.hash_and_store(b"tree")
            self.assertEqual(fs.call_count, 1)  # the marker
            vcsrepo.atomic_write_text(vcsrepo.HEAD_FILE, sha)
            synced = calls()
            self.assertEqual(synced, (2, 1) if flush_all
                             else (4, 0))
            vcsrepo.checkout_object(sha, Path("g"))
            vcsrepo.scan_workspace()
            self.assertEqual(calls(), synced)

    def test_migrate_flat_layout(self):
        sha = vcsrepo.hash_and_store(b"old layout")
        flat = vcsrepo.OBJECTS_DIR / sha
        vcsrepo.obj_path(sha).replace(flat)
        self.assertFalse(vcsrepo.object_exists(sha))
        self.assertEqual(vcsrepo.migrate_objects(), 1)
        self.assertEqual(read_obj(sha), b"old layout")
        self.assertEqual(vcsrepo.local_objects(), {sha})
        self.assertEqual(vcsrepo.migrate_objects(), 0)
        self.assertFalse(vcsrepo.object_exists("../HEAD"))


    def test_big_blob_not_read_as_commit(self):
        """A commit prefix or remote HEAD naming a huge blob
        must not load it whole."""
        with open("big", "wb") as f:
            for _ in range(40):
                f.write(bytes(MB))
        sha = vcsrepo.store_file(Path("big"))
        with mock.patch.object(vcsrepo, "META_MAX", MB):
            peak = self.peak_mb(lambda: (
                self.assertIsNone(vcsrepo.load_commit(sha)),
                self.assertFalse(vcsrepo.is_commit_obj(sha)),
                self.assertIsNone(vcsrepo.load_tree(sha))))
        self.assertLess(peak, 8)

    def test_damaged_commit_rejected(self):
        sha = vcsrepo.store_commit({"tree": "", "message": "m"})
        path = vcsrepo.obj_path(sha)
        path.write_bytes(zlib.compress(b'{"tree": "", "message": "x"}'))
        self.assertIsNone(vcsrepo.load_commit(sha))


if __name__ == "__main__":
    unittest.main()
