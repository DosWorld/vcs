"""
Client errors without a traceback (tasks 112, 113): a
silent or closing server is a network error (retried
by post), disk and access errors print one line,
clone onto a file is refused. Also push with nothing
new (115), GET retries (116), a damaged REBASE (117),
an odd 'repos' answer (118).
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
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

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
        def cut(c):
            c.recv(65536)
            c.sendall(b"HTTP/1.0 200 OK\r\n"
                      b"Content-Length: 100\r\n\r\nabc")
            c.close()
        with self.assertRaises(urllib.error.URLError):
            get(server(cut), 5)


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
