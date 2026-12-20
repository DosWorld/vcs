"""
Tests of vcsops: RWLock, the archive cache (archive,
drop, memo) and negotiate().
Run: python -m unittest discover -s tests
"""
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import vcsops  # noqa: E402
import vcsstore  # noqa: E402


def obj(data: bytes):
    return hashlib.sha256(data).hexdigest(), zlib.compress(data)


class Lock(unittest.TestCase):
    def test_readers_share_writer_excludes(self):
        lock = vcsops.RWLock()
        log = []
        both_in = threading.Barrier(2, timeout=5)

        def reader(n):
            with lock.read():
                both_in.wait()  # needs 2 readers at once
                log.append(f"r{n}")
        ts = [threading.Thread(target=reader, args=(i,))
              for i in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(5)
        self.assertEqual(sorted(log), ["r0", "r1"])

        order = []
        release = threading.Event()

        def writer():
            with lock.write():
                order.append("w")
                release.wait(5)

        def late_reader():
            with lock.read():
                order.append("r")
        with lock.read():
            w = threading.Thread(target=writer)
            w.start()
            time.sleep(0.1)
            r = threading.Thread(target=late_reader)
            r.start()
            time.sleep(0.1)
            self.assertEqual(order, [])  # both wait
        time.sleep(0.1)
        self.assertEqual(order, ["w"])  # writer first
        release.set()
        w.join(5)
        r.join(5)
        self.assertEqual(order, ["w", "r"])


class Cache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "r.zip"
        t, traw = obj(b"{}")
        c, craw = obj(json.dumps({"tree": t, "parent": "",
                                  "message": "m"}).encode())
        self.c, self.t = c, t
        vcsstore.rewrite(self.path, [(t, traw), (c, craw)], c)

    def tearDown(self):
        vcsops.drop(self.path)
        self.tmp.cleanup()

    def test_reuse_and_reopen(self):
        a = vcsops.archive(self.path)
        self.assertIs(vcsops.archive(self.path), a)
        self.assertEqual(a.head, self.c)
        calls = []
        self.assertEqual(vcsops.memo(
            self.path, "k", lambda: calls.append(1) or 7), 7)
        vcsops.memo(self.path, "k", lambda: calls.append(1))
        self.assertEqual(calls, [1])
        vcsops.drop(self.path)  # as push does
        sha, raw = obj(b"new")
        vcsstore.append(self.path, [(sha, raw)], self.c)
        b = vcsops.archive(self.path)
        self.assertIsNot(b, a)
        self.assertIn(sha, b.names)
        self.assertIsNone(a.zf.fp)  # closed by drop

    def test_missing_and_corrupt(self):
        self.assertIsNone(vcsops.archive(self.path.with_name("x")))
        bad = self.path.with_name("bad.zip")
        bad.write_bytes(b"not a zip")
        self.assertEqual(vcsops.memo(bad, "k", lambda: 5), 5)

    def test_negotiate(self):
        a = vcsops.archive(self.path)
        other = "0" * 64
        self.assertEqual(vcsops.negotiate(
            a, "missing", [self.t, other], {}),
            {"missing": [other]})
        self.assertEqual(vcsops.negotiate(
            a, "since", [], {"head": self.c}),
            {"objects": sorted([self.c, self.t])})
        self.assertEqual(vcsops.negotiate(
            a, "since", [self.c], {"head": self.c}),
            {"objects": []})
        self.assertEqual(vcsops.negotiate(
            None, "since", [], {"head": self.c}),
            {"objects": []})


class CheckPush(unittest.TestCase):
    def push(self, paths, parent=None, **fields):
        objs = {}

        def put(data: bytes) -> str:
            sha = hashlib.sha256(data).hexdigest()
            objs[sha] = zlib.compress(data)
            return sha
        blob = put(b"x")
        t = put(json.dumps({p: blob for p in paths}).encode())
        c = {"tree": t, "parent": "", "author": "u",
             "message": "m", "timestamp": ""}
        if parent is not None:
            c["parent"] = put(json.dumps(parent).encode())
        c = put(json.dumps({**c, **fields}).encode())
        return vcsops.check_push(objs.get, objs.__contains__, c,
                                 "", False, ("u", "write"))

    def test_commit_fields_are_strings(self):
        """A number in a field made every page 500."""
        for field in ("message", "timestamp", "author", "tree"):
            status, msg = self.push(["a"], **{field: 5})
            self.assertEqual(status, 400, field)
            self.assertIn("not a commit", msg)
        status, msg = self.push(["a"], parent={"tree": [1]})
        self.assertEqual(status, 400)
        self.assertIn("parent is not", msg)

    def test_tree_rules(self):
        self.assertIsNone(self.push(["a.txt", "src/b.c"]))
        for tree, why in ((["Makefile", "makefile"], "letter case"),
                          (["a", "a/b"], "file and a directory"),
                          ([".myvcs./config.json"], "unsafe"),
                          (["nul"], "unsafe")):
            status, msg = self.push(tree)
            self.assertEqual(status, 400)
            self.assertIn(why, msg)


class Shutdown(unittest.TestCase):
    def tearDown(self):
        vcsops._CLOSING.clear()

    def test_drain_waits_for_writes(self):
        lock = vcsops.RWLock()
        started, done = threading.Event(), []

        def write():
            with lock.write():
                started.set()
                time.sleep(0.3)
                done.append(1)
        threading.Thread(target=write, daemon=True).start()
        started.wait()
        vcsops.drain_writes()
        self.assertEqual(done, [1])
        with self.assertRaises(vcsops.ShuttingDown):
            with lock.write():
                pass


class Names(unittest.TestCase):
    def test_reserved_and_case(self):
        from vcsvalid import is_safe_repo_name
        for name in ("repo", "Blob", "HISTORY", "snapshot",
                     "commit"):
            self.assertFalse(is_safe_repo_name(name), name)
        self.assertTrue(is_safe_repo_name("repos2"))
        same = vcsops.repo_lock("CaseRepo") is \
            vcsops.repo_lock("caserepo")
        self.assertEqual(same, os.name == "nt")


if __name__ == "__main__":
    unittest.main()
