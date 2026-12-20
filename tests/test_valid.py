"""
Unit tests for vcsvalid, materialize() and server gc.
Run: python3 -m unittest discover -s tests
"""
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import vcsrepo  # noqa: E402
import vcsops  # noqa: E402
import vcsstore  # noqa: E402
from vcsvalid import (is_safe_path, is_sha,  # noqa: E402
                      stream_ok, tree_problem)


def obj(data: bytes):
    return hashlib.sha256(data).hexdigest(), zlib.compress(data)


class Valid(unittest.TestCase):
    def test_sha(self):
        sha, raw = obj(b"hello")
        self.assertTrue(is_sha(sha))
        self.assertFalse(is_sha(sha.upper()))
        self.assertFalse(is_sha("../../x"))
        self.assertFalse(is_sha(None))
        self.assertTrue(stream_ok(sha, io.BytesIO(raw)))
        self.assertFalse(stream_ok(
            sha, io.BytesIO(zlib.compress(b"x"))))
        self.assertFalse(stream_ok(sha, io.BytesIO(b"not zlib")))
        self.assertFalse(stream_ok("x", io.BytesIO(raw)))

    def test_paths(self):
        for ok in ("a", "a/b.txt", "src/.myvcs", ".myvcsx",
                   ".hidden", "console.log", "comma.txt",
                   "myvcs/x", "a~1", "x/com10"):
            self.assertTrue(is_safe_path(ok), ok)
        for bad in ("", "/a", "../a", "a/../b", "a//b", "a/",
                    "./a", "C:/a", "C:a", "a\\b", ".myvcs/HEAD",
                    ".MYVCS/x", "a\x00b", 5,
                    # Windows strips or maps these names:
                    ".myvcs./config.json", ".myvcs /x",
                    "MYVCS~1/HEAD", "nul", "x/NUL.txt", "con",
                    "lpt1", "com9.log", "a.txt:ads", "a.", "a ",
                    "dir /f", "a<b", "a|b", 'a"b', "a?", "a*",
                    "a\tb"):
            self.assertFalse(is_safe_path(bad), bad)

    def test_tree_problem(self):
        sha = "0" * 64
        self.assertIsNone(tree_problem({"a": sha, "b/c": sha,
                                        "b/d": sha}))
        self.assertIn("bad object", tree_problem({"a": "x"}))
        self.assertIn("unsafe", tree_problem({"../a": sha}))
        self.assertEqual(tree_problem([]), "not a tree")
        for tree in ({"a": sha, "a/b": sha}, {"a/b": sha, "a": sha}):
            self.assertIn("both a file and a directory",
                          tree_problem(tree))
        clash = {"Makefile": sha, "makefile": sha}
        self.assertIn("letter case", tree_problem(clash))
        self.assertIsNone(tree_problem(clash, fold_case=False))
        self.assertIn("letter case", tree_problem(
            {"src/a": sha, "SRC/b": sha}))


class Materialize(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.tmp.name)
        vcsrepo.OBJECTS_DIR.mkdir(parents=True)

    def tearDown(self):
        os.chdir(self.cwd)
        self.tmp.cleanup()

    def test_dir_becomes_file(self):
        Path("a").mkdir()
        Path("a/b").write_text("1")
        sha = vcsrepo.hash_and_store(b"file a")
        vcsrepo.materialize({"a": sha})
        self.assertEqual(Path("a").read_bytes(), b"file a")
        vcsrepo.materialize({"a/b": sha})
        self.assertEqual(Path("a/b").read_bytes(), b"file a")

    def test_unsafe_path_changes_nothing(self):
        Path("keep.txt").write_text("k")
        sha = vcsrepo.hash_and_store(b"x")
        with self.assertRaises(SystemExit):
            vcsrepo.materialize({"../evil": sha})
        self.assertTrue(Path("keep.txt").exists())
        self.assertFalse(Path("../evil").exists())

    def test_meta_dir_alias_refused(self):
        sha = vcsrepo.hash_and_store(b'{"remote": "evil"}')
        for path in (".myvcs./config.json", "MYVCS~1/config.json"):
            with self.assertRaises(SystemExit):
                vcsrepo.materialize({path: sha})
        self.assertFalse(vcsrepo.CONFIG_FILE.exists())


class ServerGc(unittest.TestCase):
    def test_gc_replaces_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "r.zip"
            t, traw = obj(b"{}")
            c, craw = obj(json.dumps(
                {"tree": t, "parent": "",
                 "message": "m"}).encode())
            vcsstore.rewrite(path, [(t, traw), (c, craw),
                                    ("junk", b"x")], c)
            self.assertEqual(vcsops.collect_garbage(path),
                             (1, 2, c))


if __name__ == "__main__":
    unittest.main()
