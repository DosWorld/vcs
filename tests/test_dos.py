"""
Server limits (task 67): repeated names in /fetch, JSON
body size, HEAD entry size, commit/tree objects that
are huge, slow readers holding the repo lock, and a
linear-time markdown renderer.
Run: python -m unittest discover -s tests
"""
import http.client
import json
import os
import socket
import sys
import tempfile
import time
import unittest
import urllib.request
import zipfile
import zlib
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import vcshist  # noqa: E402
from srvutil import start_server  # noqa: E402
from test_pack import obj, pack  # noqa: E402
from vcsmd import markdown_to_html  # noqa: E402

MB = 1 << 20


class Limits(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.server, cls.port = start_server(
            Path(cls.tmp.name) / "store")
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.big, raw = obj(os.urandom(8 * MB))
        tree, traw = obj(json.dumps({"big.bin": cls.big})
                         .encode())
        cls.head, craw = obj(json.dumps(
            {"tree": tree, "parent": "", "author": "u",
             "message": "m", "timestamp": ""}).encode())
        status = cls.post("r/push", pack(
            {cls.big: raw, tree: traw, cls.head: craw},
            cls.head))[0]
        assert status == 200, status

    @classmethod
    def tearDownClass(cls):
        cls.server.terminate()
        cls.server.wait(10)
        cls.tmp.cleanup()

    @classmethod
    def post(cls, path, body, ctype="application/zip"):
        req = urllib.request.Request(
            f"{cls.base}/{path}", data=body, method="POST",
            headers={"Content-Type": ctype})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read()

    def test_fetch_repeats_sent_once(self):
        status, body = self.post("r/fetch", json.dumps(
            {"objects": [self.big] * 50}).encode(),
            "application/json")
        self.assertEqual(status, 200)
        self.assertLess(len(body), 9 * MB)

    def test_json_body_limit(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port,
                                          timeout=10)
        conn.putrequest("POST", "/r/missing")
        conn.putheader("Content-Length", str(100 * MB))
        conn.endheaders()  # no body: refused before reading
        self.assertEqual(conn.getresponse().status, 413)
        conn.close()

    def test_big_head_entry(self):
        status, _ = self.post("r/push", pack({}, "0" * 300))
        self.assertEqual(status, 400)

    def test_tree_bigger_than_limit_not_read(self):
        data = zlib.compress(b'{"a": "b"' + b" " * 2000 + b"}")
        get = lambda sha: data  # noqa: E731
        self.assertEqual(vcshist.load_tree(get, "x"), {"a": "b"})
        with mock.patch.object(vcshist, "META_MAX", 1000):
            self.assertEqual(vcshist.load_tree(get, "x"), {})
            self.assertIsNone(vcshist.load_commit(get, "x"))

    def test_slow_reader_does_not_block_push(self):
        sock = socket.create_connection(("127.0.0.1", self.port))
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        sock.sendall(f"GET /r/objects/{self.big} HTTP/1.1\r\n"
                     "Host: x\r\n\r\n".encode())
        time.sleep(0.5)  # the server is stuck sending
        try:
            sha, raw = obj(b"pushed while a reader stalls")
            t = time.time()
            status, _ = self.post("r/objects", pack({sha: raw}))
            self.assertEqual(status, 200)
            self.assertLess(time.time() - t, 10)
        finally:
            sock.close()


class Damaged(unittest.TestCase):
    def test_damaged_archive_is_not_a_bad_body(self):
        with tempfile.TemporaryDirectory() as d:
            store = Path(d) / "store"
            store.mkdir()
            (store / "bad.zip").write_bytes(b"PK junk" * 100)
            server, port = start_server(store)
            saved = getattr(Limits, "base", None)
            try:
                Limits.base = f"http://127.0.0.1:{port}"
                status, body = Limits.post("bad/push", pack({}, ""))
                self.assertEqual(status, 500)
                self.assertIn(b"damaged", body)
                status, body = Limits.post("good/push", b"junk")
                self.assertEqual(status, 400)
                self.assertIn(b"not a ZIP", body)
            finally:
                Limits.base = saved
                server.terminate()
                server.wait(10)


class Markdown(unittest.TestCase):
    def test_placeholder_bytes_in_input(self):
        html = markdown_to_html("a\x00 0\x00 `x` \x01 0\x01 *b*")
        self.assertIn("<code>x</code>", html)
        self.assertNotIn("\x00", html)

    def test_linear_time(self):
        """Twice the text takes about twice the time (a
        quadratic parser: 4x). Best of 3 runs of each, so
        a loaded machine slows both sizes alike."""
        cases = (lambda n: "`a" * n,
                 lambda n: "".join("`" * k + "x"
                                   for k in range(1, int(n))),
                 lambda n: "|" + "`a|" * n + "\n|-|\n",
                 lambda n: "``" + "a`b" * n)
        sizes = ((128 << 10, 2), (1000, 2 ** 0.5),
                 (150000, 2), (150000, 2))
        for case, (n, half) in zip(cases, sizes):
            small, big = case(int(n / half)), case(n)
            self.assertAlmostEqual(len(big) / len(small), 2,
                                   delta=0.1)
            times = [min(self.timed(text) for _ in range(3))
                     for text in (small, big)]
            self.assertLess(times[1], 3 * times[0] + 0.05,
                            (len(big), times))

    @staticmethod
    def timed(text: str) -> float:
        t = time.perf_counter()
        markdown_to_html(text)
        return time.perf_counter() - t

if __name__ == "__main__":
    unittest.main()
