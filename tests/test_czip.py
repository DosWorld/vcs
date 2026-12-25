"""
vcsidx.IndexedZip (tasks 105, 108) answers like a
plain ZipFile: names, membership, reads by name and by
stream, a zip64 entry, an old HEAD entry; its own
directory parse gives what zipfile gives, falls back
to zipfile on unusual archives, rejects damage.
Run: python -m unittest discover -s tests
"""
import hashlib
import sys
import tempfile
import threading
import unittest
import zipfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import vcsidx  # noqa: E402
import vcsstore  # noqa: E402
from vcsidx import IndexedZip  # noqa: E402


def obj(data: bytes):
    return hashlib.sha256(data).hexdigest(), zlib.compress(data)


class Indexed(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "r.zip"
        self.objs = dict(obj(f"o{i}".encode() * (i + 1))
                         for i in range(300))
        vcsstore.rewrite(self.path, sorted(self.objs.items()),
                         next(iter(self.objs)))
        big, raw = obj(b"zip64")
        self.objs[big] = raw
        with zipfile.ZipFile(self.path, "a") as z:
            z.writestr("HEAD", "old-head\n")
            info = zipfile.ZipInfo(vcsstore.PREFIX + big)
            with z.open(info, "w", force_zip64=True) as w:
                w.write(raw)
        self.zip64 = big

    def tearDown(self):
        self.tmp.cleanup()

    def test_same_as_zipfile(self):
        with zipfile.ZipFile(self.path) as plain, \
                IndexedZip(self.path) as idx:
            self.assertEqual(sorted(idx.namelist()),
                             sorted(plain.namelist()))
            self.assertEqual(len(idx.NameToInfo),
                             len(plain.NameToInfo))
            self.assertEqual(vcsstore.object_names(idx),
                             set(self.objs))
            for name in plain.namelist():
                self.assertIn(name, idx.NameToInfo)
                self.assertEqual(idx.read(name),
                                 plain.read(name), name)
                with idx.open(name) as f:
                    self.assertEqual(f.read(), plain.read(name))
            self.assertEqual(vcsstore.read_head(idx),
                             vcsstore.read_head(plain))
            self.assertEqual(idx.read("HEAD"), b"old-head\n")

    def test_lookups(self):
        sha = next(iter(self.objs))
        with IndexedZip(self.path) as idx:
            has = vcsstore.has(idx)
            self.assertTrue(has(sha))
            self.assertTrue(has(self.zip64))
            for bad in ("0" * 64, sha.upper(), sha[:-1],
                        sha + "0", "zz" * 32, ""):
                self.assertFalse(has(bad), bad)
            self.assertNotIn(sha, idx.NameToInfo)  # no prefix
            with self.assertRaises(KeyError):
                idx.getinfo(vcsstore.PREFIX + "0" * 64)
            self.assertEqual(vcsstore.getter(idx)(sha),
                             self.objs[sha])
            self.assertEqual(b"".join(vcsstore.blocks(idx)(
                self.zip64)), self.objs[self.zip64])

    def test_threads(self):
        """Many readers at once get the right bytes."""
        errors = []
        with IndexedZip(self.path) as idx:
            def read(names):
                for n in names:
                    if vcsstore.getter(idx)(n) != self.objs[n]:
                        errors.append(n)
            names = sorted(self.objs)
            ts = [threading.Thread(target=read,
                                   args=(names[i::8],))
                  for i in range(8)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
        self.assertEqual(errors, [])


class OwnParse(unittest.TestCase):
    """Task 108: the central directory read without a
    ZipInfo per entry."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "r.zip"
        self.objs = dict(obj(f"p{i}".encode() * i)
                         for i in range(200))
        self.fallbacks = 0
        real = zipfile.ZipFile._RealGetContents

        def spy(zf):
            self.fallbacks += 1
            return real(zf)
        zipfile.ZipFile._RealGetContents = spy
        self.addCleanup(setattr, zipfile.ZipFile,
                        "_RealGetContents", real)

    def write(self, zip64=False, comment=b"c0ffee"):
        """Objects stored as vcsstore does; zip64: every
        entry and the end record in zip64 form."""
        limit = zipfile.ZIP64_LIMIT
        if zip64:
            zipfile.ZIP64_LIMIT = 16
        try:
            with zipfile.ZipFile(self.path, "w") as z:
                for sha, raw in self.objs.items():
                    z.writestr(vcsstore.PREFIX + sha, raw)
                z.comment = comment
        finally:
            zipfile.ZIP64_LIMIT = limit
        self.fallbacks = 0

    def same(self, own: bool):
        with zipfile.ZipFile(self.path) as plain:
            want = {i.filename: (i.header_offset, i.compress_size,
                                 i.file_size, i.CRC)
                    for i in plain.infolist()}
            meta = plain.comment, plain.start_dir
        self.fallbacks = 0
        with IndexedZip(self.path) as z:
            self.assertEqual(self.fallbacks, 0 if own else 1)
            got = {i.filename: (i.header_offset, i.compress_size,
                                i.file_size, i.CRC)
                   for i in z.infolist()}
            self.assertEqual(got, want)
            self.assertEqual((z.comment, z.start_dir), meta)
            for name in want:
                self.assertEqual(z.read(name),
                                 self.objs.get(name[len(
                                     vcsstore.PREFIX):],
                                     b"head\n"))

    def test_plain_and_zip64(self):
        for zip64 in (False, True):
            self.write(zip64)
            self.same(own=True)

    def test_small_blocks(self):
        self.write()
        block = vcsidx.BLOCK
        vcsidx.BLOCK = 7  # records across block ends
        self.addCleanup(setattr, vcsidx, "BLOCK", block)
        self.same(own=True)

    def test_unusual_falls_back(self):
        self.write()
        with zipfile.ZipFile(self.path, "a") as z:
            z.writestr("HEAD", "head\n")
        self.same(own=False)
        self.write()
        with zipfile.ZipFile(self.path, "a") as z:
            z.writestr(vcsstore.PREFIX + "\u0444" * 64, b"x")
        self.objs["\u0444" * 64] = b"x"
        self.same(own=False)
        del self.objs["\u0444" * 64]
        self.write()
        data = self.path.read_bytes()
        self.path.write_bytes(b"prefix" + data)
        self.same(own=False)

    def test_damage_rejected(self):
        self.write()
        data = self.path.read_bytes()
        with zipfile.ZipFile(self.path) as plain:
            start = plain.start_dir
        for bad in (data[:start] + b"XX" + data[start + 2:],
                    data[:start + 100] + data[-22:],
                    b"not a zip"):
            self.path.write_bytes(bad)
            with self.assertRaises(zipfile.BadZipFile):
                IndexedZip(self.path)

    def test_short_zip64_extra(self):
        self.assertEqual(vcsidx._zip64(
            b"\x01\x00\x08\x00" + bytes(8), 0xFFFFFFFF, 5, 6),
            (0, 5, 6))
        with self.assertRaises(zipfile.BadZipFile):
            vcsidx._zip64(b"\x01\x00\x08\x00" + bytes(8),
                          0xFFFFFFFF, 0xFFFFFFFF, 6)


if __name__ == "__main__":
    unittest.main()
