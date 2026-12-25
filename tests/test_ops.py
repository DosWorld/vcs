"""
Tests of vcsops: RWLock, the archive cache (archive,
drop, memo) and negotiate().
Run: python -m unittest discover -s tests
"""
import gc
import hashlib
import json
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
        self.assertTrue(b.has(sha))
        self.assertIsNone(a.zf.fp)  # closed by drop

    def test_lru_bound(self):
        """Task 101: at most ARCHIVES_MAX stay open; one
        pushed out still works for its holder, then
        closes when released."""
        paths = []
        for i in range(vcsops.ARCHIVES_MAX + 12):
            p = self.path.with_name(f"r{i}.zip")
            p.write_bytes(self.path.read_bytes())
            paths.append(p)
        first = vcsops.archive(paths[0])
        for p in paths[1:]:
            vcsops.archive(p)
        self.assertEqual(len(vcsops._ARCHIVES),
                         vcsops.ARCHIVES_MAX)
        self.assertNotIn(vcsops.name_key(paths[0]),
                         vcsops._ARCHIVES)
        self.assertEqual(vcsstore.read_head(first.zf), self.c)
        self.assertTrue(first.zf.read("objects/" + self.c))
        raw = first.zf._raw
        del first
        gc.collect()
        self.assertTrue(raw.closed)
        for p in paths:
            vcsops.drop(p)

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


class PushWalk(unittest.TestCase):
    """Task 91: a fast-forward push reads only the new
    commits, not the whole history."""

    def setUp(self):
        self.objs, self.reads = {}, []
        blob = self.put(b"x")
        self.tree = self.put(json.dumps({"a": blob}).encode())
        head = ""
        for i in range(2000):
            head = self.commit(head, f"c{i}")
        self.old = head

    def put(self, data: bytes) -> str:
        sha = hashlib.sha256(data).hexdigest()
        self.objs[sha] = zlib.compress(data)
        return sha

    def commit(self, parent: str, msg: str) -> str:
        return self.put(json.dumps({
            "tree": self.tree, "parent": parent, "author": "u",
            "message": msg, "timestamp": ""}).encode())

    def get(self, sha):
        self.reads.append(sha)
        return self.objs.get(sha)

    def check(self, new, force=False, role="write"):
        self.reads.clear()
        return vcsops.check_push(
            self.get, self.objs.__contains__, new, self.old,
            force, ("u", role))

    def test_fast_forward_reads_new_commits(self):
        new = self.commit(self.commit(self.old, "n1"), "n2")
        self.assertIsNone(self.check(new))
        self.assertLess(len(self.reads), 20)

    def test_not_fast_forward(self):
        other = self.commit("", "other")
        self.assertEqual(self.check(other)[0], 409)
        self.assertEqual(self.check(other, True)[0], 403)
        self.assertIsNone(self.check(other, True, "admin"))

    def test_new_commits_are_checked(self):
        mid = self.commit(self.old, "n1")
        bad = self.put(json.dumps({
            "tree": self.tree, "parent": mid, "author": "x",
            "message": "m", "timestamp": ""}).encode())
        status, msg = self.check(bad)
        self.assertEqual(status, 403)
        self.assertIn("author", msg)


class Spool(unittest.TestCase):
    def test_spool_spills_to_disk(self):
        """Task 104: a body or answer over SPOOL_BYTES
        (1 MB) is not kept in RAM."""
        self.assertLessEqual(vcsops.SPOOL_BYTES, 1 << 20)
        with tempfile.SpooledTemporaryFile(
                vcsops.SPOOL_BYTES) as f:
            f.write(b"x" * (vcsops.SPOOL_BYTES + 1))
            self.assertTrue(f._rolled)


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
        self.assertEqual(vcsops.active_writes(), 0)

    def test_drain_races_new_writes(self):
        """Task 92: a write that has passed the closing
        check is waited for by drain_writes()."""
        checked, late = threading.Event(), []
        drained = threading.Event()
        real = vcsops._CLOSING

        class Slow:
            """The closing flag; its check pauses in the
            window between the check and the count."""

            def is_set(self):
                value = real.is_set()
                if threading.current_thread() is writer:
                    checked.set()
                    time.sleep(0.2)
                return value

            def set(self):
                real.set()

            def clear(self):
                real.clear()
        vcsops._CLOSING = Slow()
        self.addCleanup(setattr, vcsops, "_CLOSING", real)

        def write():
            with vcsops.RWLock().write():
                late.append(drained.is_set())
        writer = threading.Thread(target=write, daemon=True)
        writer.start()
        checked.wait()
        vcsops.drain_writes()
        drained.set()
        writer.join()
        self.assertEqual(late, [False])
        self.assertEqual(vcsops.active_writes(), 0)


class Locks(unittest.TestCase):
    def test_unused_names_leave_no_entry(self):
        """Task 93."""
        for i in range(10000):
            with vcsops.repo_lock(f"absent{i}").read():
                pass
        self.assertEqual(
            [k for k in vcsops._LOCKS if k.startswith("absent")],
            [])

    def test_held_lock_is_shared(self):
        inside, release = threading.Event(), threading.Event()
        got = []

        def hold():
            lock = vcsops.repo_lock("shared")
            got.append(lock)
            with lock.write():
                inside.set()
                release.wait()
        t = threading.Thread(target=hold, daemon=True)
        t.start()
        inside.wait()
        got.append(vcsops.repo_lock("shared"))
        release.set()
        t.join()
        self.assertIs(got[0], got[1])
        with got[1].write():  # free again: not deadlocked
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
        from vcsvalid import CASE_INSENSITIVE
        self.assertEqual(same, CASE_INSENSITIVE)


if __name__ == "__main__":
    unittest.main()
