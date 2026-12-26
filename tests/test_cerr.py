"""
Client errors without a traceback (tasks 112, 113): a
silent or closing server is a network error (retried
by post), disk and access errors print one line,
clone onto a file is refused. Also push with nothing
new (115), GET retries (116), a damaged REBASE (117),
an odd 'repos' answer (118), a cut body copied to a
file (123).
Run: python -m unittest discover -s tests
"""
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import vcsprog  # noqa: E402
import vcsrepo  # noqa: E402
sys.path.insert(0, str(ROOT / "tests"))
from srvutil import start_server  # noqa: E402


def server(answer):
    """Port of a server that accepts and runs answer(conn)
    for each connection."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    conns = []

    def run():
        while True:
            c = srv.accept()[0]
            conns.append(c)
            answer(c)
    threading.Thread(target=run, daemon=True).start()
    return srv.getsockname()[1]


def get(port: int, timeout: float):
    req = vcsrepo.make_request(f"http://127.0.0.1:{port}/r/info")
    return vcsrepo.http_read(req, timeout)


CUT = (b"HTTP/1.0 200 OK\r\n"
       b"Content-Length: 100\r\n\r\nabc")


def cut_fetch(base: str, cuts: int):
    """Proxy of the server at base that sends only half
    of the first cuts /fetch answers; return (proxy,
    list of /fetch requests seen)."""
    seen = []

    class Proxy(BaseHTTPRequestHandler):
        def do_GET(self, data=None):
            req = urllib.request.Request(base + self.path, data)
            with urllib.request.urlopen(req) as r:
                body = r.read()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.path.endswith("/fetch"):
                seen.append(self.path)
                if len(seen) <= cuts:
                    body = body[:len(body) // 2]
            self.wfile.write(body)

        def do_POST(self):
            n = int(self.headers["Content-Length"])
            self.do_GET(self.rfile.read(n))

        def log_message(self, *args):
            pass

    proxy = HTTPServer(("127.0.0.1", 0), Proxy)
    threading.Thread(target=proxy.serve_forever,
                     daemon=True).start()
    return proxy, seen


# vcs-cli without the retry delays
NO_WAIT = ("import runpy, sys, time; time.sleep = lambda s: 0; "
           "sys.path.insert(0, sys.argv[1]); "
           "sys.argv = sys.argv[2:]; "
           "runpy.run_path(sys.argv[0], run_name='__main__')")


def vcs(cwd, *args):
    return subprocess.run(
        [sys.executable, str(ROOT / "vcs-cli.py"), *args],
        cwd=cwd, capture_output=True, text=True, timeout=60,
        env=dict(os.environ, VCS_USER="t"))


class Network(unittest.TestCase):
    def test_silent_server(self):
        port = server(lambda c: None)
        with self.assertRaises(urllib.error.URLError) as cm:
            get(port, 0.5)
        self.assertIn("timed out", str(cm.exception.reason))
        self.assertTrue(vcsrepo._transient(cm.exception))

    def test_closed_without_answer(self):
        def close(c):
            c.recv(65536)
            c.close()
        with self.assertRaises(urllib.error.URLError):
            get(server(close), 5)

    def test_cut_answer(self):
        with self.assertRaises(urllib.error.URLError):
            get(answers(CUT), 5)

    def test_cut_answer_to_file(self):
        req = vcsrepo.make_request(
            f"http://127.0.0.1:{answers(CUT)}/r/fetch")
        with tempfile.TemporaryFile() as f, \
                vcsprog.Progress("d", unit="B") as bar:
            with self.assertRaises(urllib.error.URLError) as cm:
                vcsrepo.http_read(req, 5, f)
            self.assertEqual(bar.done, 0)  # a retry counts anew
        self.assertTrue(vcsrepo._transient(cm.exception))
        self.assertIn("97 more expected",
                      str(cm.exception.reason))


class CutFetch(unittest.TestCase):
    """pull through a proxy that cuts /fetch answers."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        proc, port = start_server(d / "st")
        self.addCleanup(proc.wait)
        self.addCleanup(proc.terminate)
        self.base = f"http://127.0.0.1:{port}"
        self.src, self.dst = d / "src", d / "dst"
        self.src.mkdir()
        vcs(self.src, "init")
        vcs(self.src, "remote", f"{self.base}/r")
        self.commit("one")
        vcs(d, "clone", f"{self.base}/r", "dst")
        self.old = self.head()
        self.commit("two")

    def commit(self, text):
        (self.src / "a").write_text(text)
        vcs(self.src, "commit", "-m", text)
        r = vcs(self.src, "push")
        self.assertIn("Push complete", r.stdout, r.stderr)

    def head(self):
        return (self.dst / ".myvcs" / "HEAD").read_text()

    def pull(self, cuts):
        proxy, seen = cut_fetch(self.base, cuts)
        self.addCleanup(proxy.server_close)
        self.addCleanup(proxy.shutdown)
        vcs(self.dst, "remote",
            f"http://127.0.0.1:{proxy.server_port}/r")
        r = subprocess.run(
            [sys.executable, "-c", NO_WAIT, str(ROOT),
             str(ROOT / "vcs-cli.py"), "pull"],
            cwd=self.dst, capture_output=True, text=True,
            timeout=60, env=dict(os.environ, VCS_USER="t"))
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertNotIn("invalid archive", r.stdout)
        return r, len(seen)

    def test_first_answer_cut(self):
        r, fetches = self.pull(1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(fetches, 2)
        self.assertIn("retry 1/2", r.stdout)
        self.assertNotEqual(self.head(), self.old)
        self.assertEqual((self.dst / "a").read_text(), "two")

    def test_every_answer_cut(self):
        objects = self.dst / ".myvcs" / "objects"
        before = sorted(objects.rglob("*"))
        r, fetches = self.pull(99)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(fetches, vcsrepo.RETRIES)
        self.assertIn("answer cut short after", r.stdout)
        self.assertEqual(self.head(), self.old)
        self.assertEqual((self.dst / "a").read_text(), "one")
        self.assertEqual(sorted(objects.rglob("*")), before)


class Disk(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0,
                     "POSIX modes, not root")
    def test_read_only_objects(self):
        vcs(self.d, "init")
        (self.d / "a.txt").write_text("a")
        objects = self.d / ".myvcs" / "objects"
        objects.chmod(0o555)
        self.addCleanup(objects.chmod, 0o755)
        r = vcs(self.d, "commit", "-m", "x")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("Permission denied", r.stdout)
        self.assertNotIn("Traceback", r.stdout + r.stderr)

    def test_clone_onto_file(self):
        (self.d / "f").write_text("x")
        r = vcs(self.d, "clone", "http://127.0.0.1:9/r", "f")
        self.assertEqual(r.returncode, 1)
        self.assertIn("not a directory", r.stdout)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertEqual((self.d / "f").read_text(), "x")


def answers(*replies: bytes) -> int:
    """Port of a server sending replies in turn, one per
    connection (the last one again after that)."""
    left = list(replies)

    def answer(c):
        c.recv(65536)
        c.sendall(left.pop(0) if len(left) > 1 else left[0])
        c.close()
    return server(answer)


def http(status: str, body: bytes) -> bytes:
    return (f"HTTP/1.0 {status}\r\nContent-Length: "
            f"{len(body)}\r\n\r\n").encode() + body


class Small(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)

    def test_get_retried(self):
        port = answers(http("503 Busy", b"x"),
                       http("200 OK", b'{"head": ""}'))
        with mock.patch.object(vcsrepo.time, "sleep"):
            self.assertEqual(vcsrepo.get(vcsrepo.make_request(
                f"http://127.0.0.1:{port}/r/info"), 5),
                b'{"head": ""}')

    def test_repos_odd_answer(self):
        for body in (b"[1]", b'{"repos": [{"name": 1}]}',
                     b"not json"):
            port = answers(http("200 OK", body))
            r = vcs(self.d, "repos", f"http://127.0.0.1:{port}")
            self.assertEqual(r.returncode, 1, body)
            self.assertIn("unexpected answer", r.stdout, body)
            self.assertNotIn("Traceback", r.stdout + r.stderr)

    def test_damaged_rebase(self):
        vcs(self.d, "init")
        (self.d / ".myvcs" / "REBASE").write_text("{junk")
        for flag in ("--continue", "--abort"):
            r = vcs(self.d, "pull", flag)
            self.assertEqual(r.returncode, 1)
            self.assertIn("REBASE is damaged", r.stdout)
            self.assertNotIn("Traceback", r.stdout + r.stderr)

    def test_push_up_to_date(self):
        proc, port = start_server(self.d / "st")
        self.addCleanup(proc.wait)
        self.addCleanup(proc.terminate)
        w = self.d / "w"
        w.mkdir()
        vcs(w, "init")
        vcs(w, "remote", f"http://127.0.0.1:{port}/r")
        (w / "a").write_text("a")
        vcs(w, "commit", "-m", "a")
        self.assertIn("Push complete", vcs(w, "push").stdout)
        r = vcs(w, "push")
        self.assertIn("Everything up to date.", r.stdout)
        self.assertNotIn("Push complete", r.stdout)


if __name__ == "__main__":
    unittest.main()
