"""Hardening of the server (review, task 155)."""
import http.client
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from srvutil import start_server  # noqa: E402


class Hard(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name) / "store"
        self.manual = Path(tmp.name) / "man.md"
        self.manual.write_bytes(b"# Manual")
        self.proc, self.port = start_server(
            self.store, "--manual", str(self.manual))
        self.addCleanup(self.proc.wait)
        self.addCleanup(self.proc.kill)

    def ask(self, method, path, body=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.port,
                                       timeout=30)
        self.addCleanup(c.close)
        c.request(method, path, body, headers)
        r = c.getresponse()
        return r.status, r.read(), r.headers

    def test_foreign_page(self):
        """A web page must not write to an open server."""
        for op in ("gc", "push", "objects", "missing"):
            for origin in ("http://evil.example", "null"):
                with self.subTest(op=op, origin=origin):
                    self.assertEqual(self.ask(
                        "POST", "/r/" + op, b"{}",
                        Origin=origin)[0], 403)
        self.assertEqual(self.ask("POST", "/r/gc", b"{}")[0],
                         200)

    def test_headers(self):
        for path in ("/", "/manual", "/repos"):
            h = self.ask("GET", path)[2]
            with self.subTest(path=path):
                self.assertEqual(h["X-Content-Type-Options"],
                                 "nosniff")
                self.assertEqual("frame-ancestors 'none'" in (
                    h["Content-Security-Policy"] or ""),
                    path != "/repos")

    def test_dense_json(self):
        """Many tiny values would take 50 times the memory."""
        for item in ("[]", "1", '""', "{}", "[[]]"):
            body = '{"objects": [' + ",".join(
                [item] * 100000) + "]}"
            with self.subTest(item=item):
                status, text, _ = self.ask(
                    "POST", "/r/missing", body.encode())
                self.assertEqual(
                    (status, text),
                    (400, b"Body must be a JSON object\n"))
        self.assertEqual(self.ask(
            "POST", "/r/missing", b"a" * (16 << 20) + b"b")[0],
            413)

    def test_biggest_question(self):
        """A client asks for up to 100000 names at once."""
        names = ["%064x" % i for i in range(100000)]
        for body in (json.dumps({"objects": names}),
                     json.dumps({"objects": names}, indent=1),
                     '{"objects":["' + '","'.join(names) + '"]}'):
            status, text, _ = self.ask("POST", "/r/missing",
                                       body.encode())
            self.assertEqual(status, 200)
            self.assertEqual(len(json.loads(text)["missing"]),
                             100000)

    def test_no_paths_in_errors(self):
        self.manual.unlink()
        self.manual.mkdir()
        status, text, _ = self.ask("GET", "/manual")
        self.assertEqual((status, text), (
            500, b"Internal server error (see the server log)\n"))


if __name__ == "__main__":
    unittest.main()
