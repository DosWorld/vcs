"""Hardening of the server (review, task 155)."""
import http.client
import json
import os
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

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
            "POST", "/r/missing", b"",
            **{"Content-Length": str((16 << 20) + 1)})[0], 413)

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


class Silent(unittest.TestCase):
    """Clients that stop inside a request body (S1)."""

    def start(self, *args):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        users = Path(tmp.name) / "users.json"
        users.write_text(json.dumps({"alice": {
            "token_sha256": "0" * 64, "role": "write"}}))
        with mock.patch.dict(os.environ, VCS_BODY_SILENCE="2"):
            proc, port = start_server(
                Path(tmp.name) / "store", "--max-conn", "8",
                *(str(users) if a == "USERS" else a
                  for a in args))
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        time.sleep(0.3)  # the probe of start_server
        return port

    def served_again(self, port, path):
        for _ in range(8):
            s = socket.create_connection(("127.0.0.1", port), 10)
            self.addCleanup(s.close)
            s.sendall(b"POST " + path + b" HTTP/1.1\r\nHost: h\r\n"
                      b"Content-Length: 200000\r\n\r\nabc")
        start = time.monotonic()
        status = 0
        while status != 200 and time.monotonic() - start < 20:
            c = http.client.HTTPConnection("127.0.0.1", port,
                                           timeout=10)
            try:
                c.request("GET", "/manual")
                status = c.getresponse().status
            except OSError:
                status = 0
            finally:
                c.close()
            time.sleep(0.1)
        self.assertEqual(status, 200)
        self.assertLess(time.monotonic() - start, 6)

    def test_refused_unread(self):
        """401 at once, the body is never read."""
        self.served_again(self.start("--users", "USERS"),
                          b"/r/push")

    def test_while_read(self):
        self.served_again(self.start(), b"/r/objects")

    def test_slow_but_steady(self):
        port = self.start()
        with socket.create_connection(("127.0.0.1", port),
                                      20) as s:
            s.sendall(b"POST /r/objects HTTP/1.1\r\nHost: h\r\n"
                      b"Content-Length: 6\r\n\r\n")
            for _ in range(6):
                time.sleep(1)
                s.sendall(b"x")
            s.shutdown(socket.SHUT_WR)
            got = b""
            while chunk := s.recv(4096):
                got += chunk
            self.assertIn(b"Push body is not a ZIP", got)


if __name__ == "__main__":
    unittest.main()
