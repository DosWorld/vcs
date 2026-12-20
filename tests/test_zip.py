"""
SharedZip: reads from many threads never overlap on the
file (Python < 3.10.14 called tell() outside the zip
lock: Bad CRC-32 on pull), files are closed; a damaged
archive from /fetch stops pull with a message.
Run: python -m unittest discover -s tests
"""
import hashlib
import io
import os
import sys
import tempfile
import threading
import time
import unittest
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import vcsrepo  # noqa: E402
from vcsvalid import SharedZip, _LockedFile  # noqa: E402


class Overlap(io.BytesIO):
    """BytesIO that records calls running at once."""

    def __init__(self, data: bytes):
        super().__init__(data)
        self.busy = 0
        self.clash = 0
        self.guard = threading.Lock()

    def _enter(self):
        with self.guard:
            self.busy += 1
            if self.busy > 1:
                self.clash += 1
        time.sleep(0.0005)  # widen the window

    def _leave(self):
        with self.guard:
            self.busy -= 1

    def seek(self, *a):
        self._enter()
        try:
            return super().seek(*a)
        finally:
            self._leave()

    def read(self, *a):
        self._enter()
        try:
            return super().read(*a)
        finally:
            self._leave()

    def tell(self):
        self._enter()
        try:
            return super().tell()
        finally:
            self._leave()


def archive(n: int) -> tuple[bytes, dict]:
    objs = {}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for i in range(n):
            raw = zlib.compress(os.urandom(3000 + i * 50))
            name = f"objects/{i:064d}"
            zf.writestr(name, raw)
            objs[name] = raw
    return buf.getvalue(), objs


class Shared(unittest.TestCase):
    def test_locked_file_serializes(self):
        f = Overlap(b"x" * 10000)
        lf = _LockedFile(f)

        def work(i):
            for _ in range(20):
                lf.seek(i)
                lf.read(10)
                lf.tell()
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(work, range(8)))
        self.assertEqual(f.clash, 0)

    def test_parallel_reads(self):
        data, objs = archive(60)
        f = Overlap(data)
        with SharedZip(f) as zf:
            def read(name):
                with zf.open(name) as e:
                    return name, e.read()
            with ThreadPoolExecutor(8) as pool:
                got = dict(pool.map(read, objs))
        self.assertEqual(got, objs)
        self.assertEqual(f.clash, 0)
        self.assertFalse(f.closed)  # a passed file stays open

    def test_spooled_body(self):
        """A push body is a SpooledTemporaryFile: no
        seekable() before 3.11."""
        data, objs = archive(3)
        with tempfile.SpooledTemporaryFile(1 << 20) as sp:
            sp.write(data)
            with SharedZip(sp) as zf:
                got = {n: zf.read(n) for n in zf.namelist()}
        self.assertEqual(got, objs)

    def test_path_closed(self):
        data, objs = archive(3)
        with tempfile.TemporaryDirectory() as d:
            good = Path(d, "a.zip")
            good.write_bytes(data)
            with SharedZip(good) as zf:
                self.assertEqual(sorted(zf.namelist()),
                                 sorted(objs))
            raw = zf._raw
            self.assertTrue(raw.closed)
            bad = Path(d, "b.zip")
            bad.write_bytes(b"not a zip")
            opened = []
            real = open

            def spy(*a, **k):
                opened.append(real(*a, **k))
                return opened[-1]
            with mock.patch("builtins.open", spy), \
                    self.assertRaises(zipfile.BadZipFile):
                SharedZip(bad)
            self.assertTrue(opened and opened[0].closed)
            bad.unlink()  # Windows: fails if left open


class DamagedFetch(unittest.TestCase):
    def test_pull_stops_with_message(self):
        raw = zlib.compress(b"payload" * 1000)
        sha = hashlib.sha256(b"payload" * 1000).hexdigest()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("objects/" + sha, raw)
        data = bytearray(buf.getvalue())
        data[data.rfind(b"PK\x01\x02") + 16] ^= 0xFF  # CRC

        def post(url, body, ctype, out=None):
            out.seek(0)
            out.truncate()
            out.write(bytes(data))
            return b""
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as d:
            os.chdir(d)
            try:
                vcsrepo.OBJECTS_DIR.mkdir(parents=True)
                with mock.patch.object(vcsrepo, "post", post), \
                        mock.patch("builtins.print") as out, \
                        self.assertRaises(SystemExit) as ex:
                    vcsrepo.fetch_objects("http://x/r", [sha])
                self.assertEqual(ex.exception.code, 1)
                said = str(out.call_args_list)
                self.assertIn("from the server is damaged",
                              said)
                self.assertFalse(vcsrepo.object_exists(sha))
            finally:
                os.chdir(cwd)


if __name__ == "__main__":
    unittest.main()
