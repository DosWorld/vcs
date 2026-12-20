"""
Unit tests for vcsstore (repo archive storage).
Run: python3 -m unittest discover -s tests
"""
import os
import struct
import sys
import tempfile
import unittest
from unittest import mock
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import vcsstore as vs  # noqa: E402


def contents(path):
    with zipfile.ZipFile(path) as zf:
        return vs.read_head(zf), {
            n: zf.read(vs.PREFIX + n)
            for n in vs.object_names(zf)}


class Store(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "r.zip"

    def tearDown(self):
        self.tmp.cleanup()

    def test_legacy_head_entry(self):
        with zipfile.ZipFile(self.path, "w") as zf:
            zf.writestr("HEAD", "aaa\n")
            zf.writestr(vs.PREFIX + "aaa", b"1")
        self.assertEqual(contents(self.path),
                         ("aaa", {"aaa": b"1"}))
        vs.append(self.path, [("bbb", b"2")], "bbb")
        self.assertEqual(contents(self.path),
                         ("bbb", {"aaa": b"1", "bbb": b"2"}))

    def test_append_in_place(self):
        vs.append(self.path, [("a", b"x" * 1000)], "a")
        ino = os.stat(self.path).st_ino
        with zipfile.ZipFile(self.path) as zf:
            start = zf.start_dir
        before = self.path.read_bytes()[:start]
        vs.append(self.path, [("b", b"y")], "b")
        self.assertEqual(os.stat(self.path).st_ino, ino)
        self.assertEqual(self.path.read_bytes()[:start], before)
        self.assertEqual(contents(self.path)[0], "b")

    def test_empty_head(self):
        vs.rewrite(self.path, [], "")
        self.assertEqual(contents(self.path), ("", {}))

    def test_error_during_append_rolls_back(self):
        vs.append(self.path, [("a", b"1")], "a")
        original = self.path.read_bytes()

        def boom():
            yield "b", b"2"
            raise RuntimeError("disk full")
        with self.assertRaises(RuntimeError):
            vs.append(self.path, boom(), "b")
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse(Path(str(self.path) + vs.JOURNAL)
                         .exists())

    def test_crash_recovery(self):
        vs.append(self.path, [("a", b"1")], "a")
        original = self.path.read_bytes()
        with zipfile.ZipFile(self.path) as zf:
            start = zf.start_dir
        Path(str(self.path) + vs.JOURNAL).write_bytes(
            struct.pack("<Q", start) + original[start:])
        with open(self.path, "r+b") as f:  # torn write
            f.seek(start)
            f.write(b"\0" * 40)
            f.truncate()
        self.assertFalse(zipfile.is_zipfile(self.path))
        fixed = vs.recover_all(Path(self.tmp.name))
        self.assertEqual(fixed, [self.path])
        self.assertEqual(self.path.read_bytes(), original)


    def test_partial_journal_ignored(self):
        """A journal cut short (old server killed while
        writing it) must not truncate a good archive."""
        vs.append(self.path, [("a", b"1")], "a")
        original = self.path.read_bytes()
        with zipfile.ZipFile(self.path) as zf:
            start = zf.start_dir
        whole = struct.pack("<Q", start) + original[start:]
        jpath = Path(str(self.path) + vs.JOURNAL)
        for cut in (8, 20, len(whole) // 2, len(whole) - 1):
            with self.subTest(cut=cut):
                jpath.write_bytes(whole[:cut])
                self.assertFalse(vs.recover(self.path))
                self.assertEqual(self.path.read_bytes(), original)
                self.assertFalse(jpath.exists())
                vs.append(self.path, [], "a")  # still works

    def test_journal_write_failure(self):
        vs.append(self.path, [("a", b"1")], "a")
        original = self.path.read_bytes()
        with mock.patch.object(vs.os, "fsync",
                               side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                vs.append(self.path, [("b", b"2")], "b")
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(sorted(p.name for p in
                                Path(self.tmp.name).iterdir()),
                         [self.path.name])
        vs.append(self.path, [("b", b"2")], "b")
        with zipfile.ZipFile(self.path) as zf:
            self.assertEqual(zf.comment, b"HEAD:b")


if __name__ == "__main__":
    unittest.main()
