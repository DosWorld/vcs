"""
History index cache (tasks 107, 108): memory LRU and
the "<repo>.zip.idx" file with the commit count. A restart reads the file
without a walk; a lost, damaged or stale file is
rebuilt or updated; a rewritten history is walked in
full. Also task 106 through repo_index: after a push
only the new commits are walked.
Run: python -m unittest discover -s tests
"""
import hashlib
import json
import sys
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import vcshidx  # noqa: E402
import vcshist  # noqa: E402
import vcsstore  # noqa: E402


class Repo:
    def __init__(self):
        self.objs, self.head = {}, ""

    def put(self, data: bytes) -> str:
        sha = hashlib.sha256(data).hexdigest()
        self.objs[sha] = zlib.compress(data)
        return sha

    def commit(self, files: dict, msg: str) -> str:
        tree = self.put(json.dumps(
            {p: self.put(d) for p, d in files.items()},
            sort_keys=True).encode())
        self.head = self.put(json.dumps(
            {"tree": tree, "parent": self.head, "author": "u",
             "timestamp": msg, "message": msg}).encode())
        return self.head


class Cache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.zip = Path(self.tmp.name) / "r.zip"
        self.r = Repo()
        for i in range(5):
            self.r.commit({"a": f"{i}".encode(),
                           "b": f"{i // 2}".encode()}, f"m{i}")
        self.write()
        self.calls = []
        real = vcshidx.build_index

        def spy(get, head, base="", base_index=None, count=0):
            self.calls.append(base)
            return real(get, head, base, base_index, count)
        vcshidx.build_index = spy
        self.addCleanup(setattr, vcshidx, "build_index", real)
        vcshidx._CACHE.clear()

    def tearDown(self):
        vcshidx._CACHE.clear()
        self.tmp.cleanup()

    def write(self):
        vcsstore.rewrite(self.zip, self.r.objs.items(),
                         self.r.head)

    def index(self):
        with zipfile.ZipFile(self.zip) as zf:
            return vcshidx.repo_index(self.zip, zf, self.r.head)

    def count(self):
        with zipfile.ZipFile(self.zip) as zf:
            return vcshidx.repo_count(self.zip, zf, self.r.head)

    def full(self):
        return vcshist.history_index(self.r.objs.get,
                                     self.r.head)

    def restart(self):
        vcshidx._CACHE.clear()
        self.calls.clear()

    def test_restart_reads_the_file(self):
        first = self.index()
        self.assertEqual(self.calls, [""])
        self.assertTrue(vcshidx.idx_path(self.zip).exists())
        self.restart()
        self.assertEqual(self.index(), first)
        self.assertEqual(self.calls, [])  # no walk

    def test_lost_or_damaged_file_is_rebuilt(self):
        self.index()
        f = vcshidx.idx_path(self.zip)
        top = vcshidx.MAGIC + json.dumps(
            {"head": self.r.head, "count": 5}).encode() + b"\n"
        bad_ref = zlib.compress(json.dumps(
            {"commits": [], "paths": {"a": [0]}}).encode())
        for damage in (None, b"junk", top, top + b"junk",
                       top + zlib.compress(b"[1]"), top + bad_ref,
                       f.read_bytes()[:-5],
                       top.replace(b"5", b"-5") + bad_ref):
            if damage is None:
                f.unlink()
            else:
                f.write_bytes(damage)
            self.restart()
            self.assertEqual(self.index(), self.full())
            self.assertEqual(self.calls, [""], damage)
            self.assertEqual(vcshidx.load(self.zip)[0],
                             self.r.head)

    def test_after_push(self):
        """Memory or a stale file: only new commits."""
        self.index()
        old = self.r.head
        self.r.commit({"a": b"new", "b": b"2"}, "m5")
        self.write()
        self.calls.clear()
        self.assertEqual(self.index(), self.full())
        self.assertEqual(self.calls, [old])
        self.r.commit({"a": b"newer", "b": b"2"}, "m6")
        self.write()
        vcshidx.save(self.zip, old, *vcshist.build_index(
            self.r.objs.get, old))  # a stale file
        self.restart()
        self.assertEqual(self.index(), self.full())
        self.assertEqual(self.calls, [old])
        self.assertEqual(self.count(), 7)

    def test_rewritten_history_full_walk(self):
        self.index()
        self.r = Repo()
        self.r.commit({"x": b"1"}, "other")
        self.write()
        self.restart()
        self.assertEqual(self.index(), self.full())
        self.assertEqual(self.index()["x"][0]["message"],
                         "other")
        self.assertEqual(self.count(), 1)

    def test_memory_lru(self):
        data = self.zip.read_bytes()
        for i in range(vcshidx.REPO_CACHE_MAX + 12):
            z = self.zip.with_name(f"r{i}.zip")
            z.write_bytes(data)
            with zipfile.ZipFile(z) as zf:
                vcshidx.repo_index(z, zf, self.r.head)
        self.assertEqual(len(vcshidx._CACHE),
                         vcshidx.REPO_CACHE_MAX)

    def test_encode_decode(self):
        index = self.full()
        self.assertEqual(vcshidx.decode(vcshidx.encode(
            self.r.head, index, 5)), (self.r.head, index, 5))

    def test_count(self):
        """Task 108: the count equals a history walk, also
        with an empty commit (no path changed), and is
        read from the file header alone."""
        self.r.commit({"a": b"4", "b": b"2"}, "empty")
        self.write()
        walked = sum(1 for _ in vcshist.history(
            self.r.objs.get, self.r.head))
        self.assertEqual(self.count(), walked)
        self.assertEqual(walked, 6)
        self.restart()
        self.assertEqual(vcshidx.count_of(self.zip, self.r.head),
                         6)
        self.assertIsNone(vcshidx.count_of(self.zip, "0" * 64))
        self.assertEqual(self.calls, [])

    def test_old_format_rebuilt(self):
        """A task 107 file (no header) is not valid."""
        vcshidx.idx_path(self.zip).write_bytes(zlib.compress(
            json.dumps({"head": self.r.head, "commits": [],
                        "paths": {}}).encode()))
        self.assertIsNone(vcshidx.count_of(self.zip, self.r.head))
        self.assertEqual(self.index(), self.full())
        self.assertEqual(self.calls, [""])


if __name__ == "__main__":
    unittest.main()
