"""
Tests for vcs_export.py (offline commit export).
Run: python3 -m unittest discover -s tests
"""
import hashlib
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import srvutil  # noqa: E402,F401  (no VCS_PROGRESS)
import vcsstore  # noqa: E402
from test_web import Repo  # noqa: E402
from vcs_export import ExportError, export  # noqa: E402


class Export(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.zip = self.dir / "r.zip"
        self.r = Repo()
        self.c1 = self.r.commit({"a.txt": b"one",
                                 "src/b.py": b"b"}, "x", "t1")
        self.c2 = self.r.commit({"a.txt": b"two"}, "x", "t2")
        self.save()

    def tearDown(self):
        self.tmp.cleanup()

    def save(self):
        vcsstore.rewrite(self.zip, self.r.objs.items(),
                         self.r.head)

    def files(self, root):
        return {p.relative_to(root).as_posix(): p.read_bytes()
                for p in root.rglob("*") if p.is_file()}

    def leftovers(self):
        return [p.name for p in self.dir.iterdir()
                if p.name.endswith(".tmp")]

    def test_head_and_prefix(self):
        sha, n = export(self.zip, self.dir / "h")
        self.assertEqual((sha, n), (self.c2, 1))
        self.assertEqual(self.files(self.dir / "h"),
                         {"a.txt": b"two"})
        export(self.zip, self.dir / "old", self.c1[:6].upper())
        self.assertEqual(self.files(self.dir / "old"),
                         {"a.txt": b"one", "src/b.py": b"b"})

    def test_bad_ref(self):
        with self.assertRaisesRegex(ExportError, "not found"):
            export(self.zip, self.dir / "x", "zz")
        blob = next(h for h in self.r.objs
                    if h not in (self.c1, self.c2))
        with self.assertRaises(ExportError):
            export(self.zip, self.dir / "x", blob)
        self.assertFalse((self.dir / "x").exists())

    def test_ambiguous_prefix(self):
        while self.r.head[0] != self.c1[0]:
            self.r.commit({"a.txt": self.r.head.encode()},
                          "x", "t")
        self.save()
        with self.assertRaisesRegex(ExportError, "ambiguous"):
            export(self.zip, self.dir / "x", self.c1[0])

    def test_dest_must_be_empty(self):
        (self.dir / "full").mkdir()
        (self.dir / "full" / "f").write_text("keep")
        with self.assertRaisesRegex(ExportError, "not an empty"):
            export(self.zip, self.dir / "full")
        (self.dir / "empty").mkdir()
        export(self.zip, self.dir / "empty")
        self.assertTrue((self.dir / "empty" / "a.txt").exists())

    def test_corrupted_blob_leaves_nothing(self):
        blob = hashlib.sha256(b"two").hexdigest()
        self.r.objs[blob] = zlib.compress(b"evil")
        self.save()
        with self.assertRaisesRegex(ExportError, "corrupted"):
            export(self.zip, self.dir / "out")
        self.assertFalse((self.dir / "out").exists())
        self.assertEqual(self.leftovers(), [])

    def test_unsafe_path(self):
        self.r.commit({"../evil": b"e"}, "x", "t3")
        self.save()
        with self.assertRaisesRegex(ExportError, "unsafe"):
            export(self.zip, self.dir / "out")
        self.assertFalse((self.dir / "evil").exists())
        self.assertEqual(self.leftovers(), [])

    def test_interrupted_push_without_server(self):
        original = self.zip.read_bytes()
        with zipfile.ZipFile(self.zip) as zf:
            start = zf.start_dir
        journal = Path(str(self.zip) + vcsstore.JOURNAL)
        journal.write_bytes(struct.pack("<Q", start)
                            + original[start:])
        with open(self.zip, "r+b") as f:  # torn write
            f.seek(start)
            f.write(b"\0" * 40)
            f.truncate()
        self.assertFalse(zipfile.is_zipfile(self.zip))
        torn = self.zip.read_bytes()
        sha, _ = export(self.zip, self.dir / "out")
        self.assertEqual(sha, self.c2)
        self.assertEqual(self.zip.read_bytes(), torn)
        self.assertTrue(journal.exists())

    def test_cli(self):
        def run(*args):
            return subprocess.run(
                [sys.executable, str(ROOT / "vcs_export.py"),
                 *map(str, args)], capture_output=True,
                text=True)
        r = run(self.zip, self.dir / "cli")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Exported 1 files", r.stdout)
        r = run(self.zip, self.dir / "cli")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Error:", r.stderr)
        self.assertEqual(run().returncode, 1)
        self.assertEqual(run(self.dir / "no.zip",
                             self.dir / "o").returncode, 1)


if __name__ == "__main__":
    unittest.main()
