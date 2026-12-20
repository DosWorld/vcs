"""
Tests of the .myvcs/INDEX stat cache (StatCache,
scan_workspace, snapshot_tree).
Run: python -m unittest discover -s tests
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import vcsrepo  # noqa: E402


def age(path: str, seconds: int = 60) -> None:
    t = time.time() - seconds
    os.utime(path, (t, t))


class Index(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.tmp.name)
        vcsrepo.OBJECTS_DIR.mkdir(parents=True)
        for name in ("a", "b"):
            Path(name).write_bytes(name.encode() * 10)
            age(name)

    def tearDown(self):
        os.chdir(self.cwd)
        self.tmp.cleanup()

    def reads(self, store=False):
        """Scan; return (tree, files that were read)."""
        seen = []
        real = vcsrepo.file_sha, vcsrepo.store_file

        def spy(i):
            def f(path):
                seen.append(Path(path).as_posix())
                return real[i](path)
            return f
        with mock.patch.object(vcsrepo, "file_sha", spy(0)), \
                mock.patch.object(vcsrepo, "store_file", spy(1)):
            tree = vcsrepo.scan_workspace(store)
        return tree, sorted(seen)

    def test_unchanged_files_not_read(self):
        tree, seen = self.reads()
        self.assertEqual(seen, ["a", "b"])
        tree2, seen = self.reads()
        self.assertEqual((tree2, seen), (tree, []))

    def test_change_detected(self):
        tree, _ = self.reads()
        Path("a").write_bytes(b"A" * 10)  # same size
        age("a", 30)
        tree2, seen = self.reads()
        self.assertEqual(seen, ["a"])
        self.assertNotEqual(tree2["a"], tree["a"])
        self.assertEqual(tree2["b"], tree["b"])

    def test_racy_file_not_cached(self):
        Path("c").write_bytes(b"new")  # mtime = now
        self.reads()
        _, seen = self.reads()
        self.assertEqual(seen, ["c"])
        cached = json.loads(vcsrepo.INDEX_FILE.read_bytes())
        self.assertNotIn("c", cached)

    def test_deleted_pruned_and_bad_index(self):
        self.reads()
        Path("b").unlink()
        self.reads()
        cached = json.loads(vcsrepo.INDEX_FILE.read_bytes())
        self.assertEqual(sorted(cached), ["a"])
        vcsrepo.INDEX_FILE.write_bytes(b"{broken")
        tree, seen = self.reads()
        self.assertEqual(seen, ["a"])
        self.assertTrue(vcsrepo.is_sha(tree["a"]))
        st = Path("a").stat()
        vcsrepo.INDEX_FILE.write_text(json.dumps(
            {"a": [st.st_size, st.st_mtime_ns, "../HEAD"]}))
        tree, seen = self.reads(store=True)
        self.assertEqual(seen, ["a"])
        self.assertTrue(vcsrepo.is_sha(tree["a"]))

    def test_snapshot_restores_lost_object(self):
        tree = vcsrepo.snapshot_tree()
        obj = vcsrepo.obj_path(tree["a"])
        self.assertTrue(obj.exists())
        obj.unlink()
        tree2, seen = self.reads(store=True)
        self.assertEqual(seen, ["a"])
        self.assertEqual(tree2, tree)
        self.assertTrue(obj.exists())

    def test_same_content_many_files(self):
        """Threads storing equal files share one object."""
        for i in range(50):
            Path(f"s{i}").write_bytes(b"same")
        tree = vcsrepo.snapshot_tree()
        self.assertEqual(len({tree[f"s{i}"] for i in range(50)}), 1)
        self.assertEqual(list(Path(".").rglob("*.tmp")), [])

    def test_checkout_not_cached(self):
        """Written files are read once by the next scan
        (task 77: after a power loss a checked-out file
        may hold zeros with the right size and time)."""
        tree = {"x/y": vcsrepo.hash_and_store(b"y"),
                "a": vcsrepo.hash_and_store(b"new a")}
        with mock.patch.object(vcsrepo.StatCache, "RACY_NS", 0):
            vcsrepo.materialize(tree)
            got, seen = self.reads()
            self.assertEqual(got, tree)
            self.assertEqual(sorted(seen), ["a", "x/y"])
            got, seen = self.reads()  # cached now
        self.assertEqual((got, seen), (tree, []))

if __name__ == "__main__":
    unittest.main()
