"""
Client errors without a trap (tasks 112, 113): a closing
server or a cut answer is a network error (retried),
disk and access errors print one line, clone onto a file
is refused. Also push with nothing new (115), GET
retries (116), a damaged REBASE (117), an odd 'repos'
answer (118).
Run: python -m unittest discover -s tests
"""
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from srvutil import start_proxy, start_server  # noqa: E402
from clicmd import client  # noqa: E402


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


RETRIES = 3  # Vnet.Retries
CUT = (b"HTTP/1.0 200 OK\r\n"
       b"Content-Length: 100\r\n\r\nabc")


def vcs(cwd, *args):
    return subprocess.run(
        [*client(), *args],
        cwd=cwd, capture_output=True, text=True, timeout=60,
        env=dict(os.environ, VCS_USER="t"))


class Network(unittest.TestCase):
    def fails(self, port: int):
        with tempfile.TemporaryDirectory() as d:
            r = vcs(d, "repos", f"http://127.0.0.1:{port}")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("Network error", r.stdout)
        self.assertEqual(r.stdout.count("next try"), 2, r.stdout)

    def test_closed_without_answer(self):
        def close(c):
            c.recv(65536)
            c.close()
        self.fails(server(close))

    def test_cut_answer(self):
        self.fails(answers(CUT))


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

    def pull(self, cuts, keep=None):
        """Pull; the first cuts /fetch answers end after
        keep bytes, or at half of their length."""
        fetches = []

        def cut(path, status, body):
            if not path.endswith("/fetch"):
                return status, body, None
            fetches.append(path)
            if len(fetches) > cuts:
                return status, body, None
            return status, body[:keep or len(body) // 2], \
                len(body)
        url, _ = start_proxy(self, self.base, cut)
        vcs(self.dst, "remote", f"{url}/r")
        with mock.patch.dict(os.environ, VCS_PATIENCE="3"):
            r = vcs(self.dst, "pull")
        self.assertNotIn("goroutine", r.stdout + r.stderr)
        self.assertNotIn("invalid archive", r.stdout)
        return r, len(fetches)

    def test_first_answer_cut(self):
        r, fetches = self.pull(1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(fetches, 2)
        self.assertIn("next try in 1 s", r.stdout)
        self.assertNotEqual(self.head(), self.old)
        self.assertEqual((self.dst / "a").read_text(), "two")

    def test_every_answer_cut(self):
        objects = self.dst / ".myvcs" / "objects"
        before = sorted(objects.rglob("*"))
        # before the first object: nothing to keep
        r, fetches = self.pull(99, 20)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(fetches, RETRIES)
        self.assertIn("Network error", r.stdout)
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
        # the second answer is read after a retry
        r = vcs(self.d, "repos", f"http://127.0.0.1:{port}")
        self.assertIn("next try in 1 s", r.stdout)
        self.assertEqual(r.stdout.count("next try"), 1, r.stdout)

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
