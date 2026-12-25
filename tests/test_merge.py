"""
Unit tests for vcsmerge (three-way merge) and vcsauth.
Run: python3 -m unittest discover -s tests
"""
import json
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from vcsauth import Users, gen_token, role_ok  # noqa: E402
from vcsmerge import (MARK_OURS, has_markers,  # noqa: E402
                      merge_lines, merge_trees)


def L(*xs):
    return [x + "\n" for x in xs]


class MergeLines(unittest.TestCase):
    def test_disjoint_edits(self):
        base = L("1", "2", "3", "4", "5")
        ours = L("1", "two", "3", "4", "5")
        theirs = L("1", "2", "3", "4", "five")
        out, n = merge_lines(base, ours, theirs)
        self.assertEqual(n, 0)
        self.assertEqual(out, L("1", "two", "3", "4", "five"))

    def test_same_edit_both_sides(self):
        base = L("a", "b")
        out, n = merge_lines(base, L("a", "X"), L("a", "X"))
        self.assertEqual((out, n), (L("a", "X"), 0))

    def test_conflict(self):
        base = L("a", "b", "c")
        out, n = merge_lines(base, L("a", "R", "c"),
                             L("a", "T", "c"))
        self.assertEqual(n, 1)
        self.assertIn(MARK_OURS, out)
        self.assertTrue(has_markers("".join(out)))
        self.assertEqual(out[0], "a\n")
        self.assertEqual(out[-1], "c\n")

    def test_lone_separator_is_text(self):
        self.assertFalse(has_markers("Title\n=======\n"))
        self.assertTrue(has_markers("x\r\n>>>>>>> local\r\n"))

    def test_insert_same_point_conflicts(self):
        base = L("a")
        _, n = merge_lines(base, L("a", "x"), L("a", "y"))
        self.assertEqual(n, 1)

    def test_one_side_only(self):
        base = L("a", "b")
        theirs = L("a", "b", "c")
        self.assertEqual(merge_lines(base, base, theirs),
                         (theirs, 0))

    def test_missing_final_newline(self):
        out, n = merge_lines(["a"], ["b"], ["c"])
        self.assertEqual(n, 1)
        self.assertTrue(all(x.endswith("\n") for x in out))

    def test_crlf_kept(self):
        base = ["a\r\n", "b\r\n", "c\r\n"]
        ours = ["A\r\n", "b\r\n", "c\r\n"]
        theirs = ["a\r\n", "b\r\n", "C\r\n"]
        out, n = merge_lines(base, ours, theirs)
        self.assertEqual(out, ["A\r\n", "b\r\n", "C\r\n"])


class MergeTrees(unittest.TestCase):
    def setUp(self):
        self.blobs = {
            "b1": b"1\n2\n3\n", "o1": b"one\n2\n3\n",
            "t1": b"1\n2\nthree\n", "bin": b"\xff\x00",
            "bin2": b"\xfe\x01",
        }

    def load(self, h):
        return self.blobs[h]

    def store(self, data: bytes) -> bytes:
        return data  # the merged bytes stand for their hash

    def test_add_delete_and_merge(self):
        base = {"f": "b1", "gone": "b1", "keep": "b1"}
        ours = {"f": "o1", "keep": "b1", "new_r": "o1"}
        theirs = {"f": "t1", "gone": "b1", "keep": "b1",
                  "new_l": "t1"}
        res, conf = merge_trees(base, ours, theirs, self.load,
                                self.store)
        self.assertEqual(conf, [])
        self.assertEqual(res["f"], b"one\n2\nthree\n")
        self.assertNotIn("gone", res)
        self.assertEqual(res["new_r"], "o1")
        self.assertEqual(res["new_l"], "t1")
        self.assertEqual(res["keep"], "b1")

    def test_modify_delete_conflict(self):
        res, conf = merge_trees({"f": "b1"}, {}, {"f": "t1"},
                                self.load, self.store)
        self.assertEqual(conf, ["f"])
        self.assertEqual(res["f"], "t1")

    def test_binary_conflict_keeps_local(self):
        res, conf = merge_trees({"x": "bin"}, {"x": "bin2"},
                                {"x": "b1"}, self.load, self.store)
        self.assertEqual(conf, ["x"])
        self.assertEqual(res["x"], "b1")


class Speed(unittest.TestCase):
    def test_large_files_merge_fast(self):
        """Repeated lines made the old diff quadratic
        (60k lines: > 2 min)."""
        base = [("}\n" if i % 3 else f"x{i}\n")
                for i in range(60000)]
        ours, theirs = list(base), list(base)
        ours[10], theirs[-10] = "ours\n", "theirs\n"
        t = time.perf_counter()
        merged, n = merge_lines(base, ours, theirs)
        self.assertLess(time.perf_counter() - t, 5)
        self.assertEqual(n, 0)
        self.assertEqual(merged[10], "ours\n")
        self.assertEqual(merged[-10], "theirs\n")
        other = [f"{i}\n" for i in range(60000, 120000)]
        t = time.perf_counter()
        merged, n = merge_lines(base, other, theirs)
        self.assertLess(time.perf_counter() - t, 10)
        self.assertEqual(n, 1)


class Auth(unittest.TestCase):
    def test_users_file_and_legacy(self):
        tok, digest = gen_token()
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "users.json"
            p.write_text(json.dumps({"alice": {
                "token_sha256": digest, "role": "write"}}))
            u = Users(p, "legacy")
            self.assertFalse(u.open_mode)
            self.assertEqual(u.lookup(tok), ("alice", "write"))
            self.assertEqual(u.lookup("legacy"),
                             ("admin", "admin"))
            self.assertIsNone(u.lookup("bad"))
            self.assertIsNone(u.lookup(""))

    def test_bad_record(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "users.json"
            tok, digest = gen_token()
            p.write_text(json.dumps({
                "bob": "write", "eve": {"role": ["x"]},
                "max": {"role": "read", "token_sha256": 5},
                "ann": {"role": "write", "token_sha256": digest}}))
            with mock.patch("sys.stdout"):
                users = Users(p)  # bad records skipped
                self.assertEqual(users.lookup(tok), ("ann", "write"))
            p.write_text("[]")
            with self.assertRaises(ValueError):
                Users(p)

    def test_reload_stamp_and_delete(self):
        """Task 96: an edit with the same mtime second (a
        new size) reloads; a deleted file refuses all
        tokens and is reported once; a broken file keeps
        the old table."""
        import io
        import os
        tok, digest = gen_token()
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "users.json"
            p.write_text(json.dumps({"alice": {
                "token_sha256": digest, "role": "read"}}))
            st = p.stat()
            u = Users(p)
            p.write_text(json.dumps({"alice": {
                "token_sha256": digest, "role": "admin"}}))
            os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
            self.assertEqual(u.lookup(tok), ("alice", "admin"))
            out = io.StringIO()
            with mock.patch("sys.stdout", out):
                p.write_text("{broken")
                self.assertEqual(u.lookup(tok), ("alice", "admin"))
                self.assertEqual(u.lookup(tok), ("alice", "admin"))
                p.unlink()
                self.assertIsNone(u.lookup(tok))
                self.assertIsNone(u.lookup(tok))
            lines = out.getvalue().splitlines()
            self.assertEqual(len(lines), 2, lines)
            self.assertIn("missing", lines[1])
            p.write_text(json.dumps({"alice": {
                "token_sha256": digest, "role": "write"}}))
            self.assertEqual(u.lookup(tok), ("alice", "write"))

    def test_open_mode(self):
        self.assertEqual(Users().lookup(""), ("", "admin"))

    def test_roles(self):
        self.assertTrue(role_ok("admin", "write"))
        self.assertFalse(role_ok("read", "write"))
        self.assertFalse(role_ok("bogus", "read"))


if __name__ == "__main__":
    unittest.main()
