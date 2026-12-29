"""Token, terminal and memory rules of the client (review
R5-R8, task 155)."""
import http.server
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixlib  # noqa: E402,F401  (sets VCS_CEILING)
from clicmd import client  # noqa: E402
from test_sig import (GROUP, STOP, STOP_CODE,  # noqa: E402
                      hanging_server)

NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.w = Path(tmp.name) / "w"
        self.w.mkdir()
        self.vcs("init")

    def vcs(self, *args, rc=0, **env):
        e = {k: v for k, v in os.environ.items()
             if k != "VCS_TOKEN"}
        e.update({"VCS_USER": "a", **env})
        r = subprocess.run([*client(), *args], cwd=self.w,
                           capture_output=True, env=e,
                           creationflags=NOWIN)
        self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
        return r.stdout + r.stderr


class TokenTarget(Base):
    def listen(self):
        seen = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.headers.get("Authorization"))
                body = b'{"repos": []}'
                self.send_response(200)
                self.send_header("Content-Length", len(body))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass
        s = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=s.serve_forever,
                         daemon=True).start()
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        return f"http://127.0.0.1:{s.server_port}", seen

    def test_only_to_the_remote(self):
        """R5: 'vcs repos' of another server gets no token."""
        mine, seen = self.listen()
        other, foreign = self.listen()
        self.vcs("remote", mine + "/r")
        self.vcs("token", "secret-1")
        self.vcs("repos", mine)
        self.vcs("repos", mine.upper().replace("HTTP", "http"))
        self.assertEqual(seen, ["Bearer secret-1"] * 2)
        self.vcs("repos", other)
        self.vcs("repos", mine.replace("127.0.0.1", "localhost"))
        self.assertEqual(foreign, [None])
        self.assertEqual(seen[2:], [None])
        self.vcs("repos", other, VCS_TOKEN="given")
        self.assertEqual(foreign[1:], ["Bearer given"])


class Escapes(Base):
    def test_message(self):
        """R6: a message cannot drive the terminal."""
        (self.w / "a").write_text("a")
        bad = "x\x1b[2J\x07\r\x7f\x9b1m \u0416 \u00e9\ty"
        self.vcs("commit", "-m", bad, VCS_USER="n\x1b[0m")
        for args in (("log",), ("log", "--oneline"),
                     ("show", None), ("checkout", None)):
            head = (self.w / ".myvcs/HEAD").read_text().strip()
            out = self.vcs(*[a or head for a in args])
            out = out.replace(b"\r\n", b"\n").decode()
            with self.subTest(args=args):
                for c in "\x1b\x07\r\x7f\x9b":
                    self.assertNotIn(c, out)
                self.assertIn(r"x\x1B[2J\x07\x0D\x7F\x9B1m "
                              "\u0416 \u00e9\ty", out)


    def test_server(self):
        """R6: neither can the answers of a server."""
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                bad = self.path.startswith("/bad")
                body = b"no\x1b[2J" if bad else (
                    b'{"repos": [{"name": "n\\u001b[2J",'
                    b' "head": "h"}]}')
                self.send_response(400 if bad else 200)
                self.send_header("Content-Length", len(body))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass
        s = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=s.serve_forever,
                         daemon=True).start()
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        url = f"http://127.0.0.1:{s.server_port}"
        self.assertIn(rb"n\x1B[2J", self.vcs("repos", url))
        self.assertIn(rb"no\x1B[2J",
                      self.vcs("repos", url + "/bad", rc=1))


class Blocked(Base):
    def stop(self, **streams):
        port, accepted = hanging_server()
        p = subprocess.Popen(
            [*client(), "repos", f"http://127.0.0.1:{port}"],
            cwd=self.w, stdin=subprocess.DEVNULL,
            env=dict(os.environ, VCS_PROGRESS="1"),
            creationflags=GROUP, **streams)
        try:
            self.assertTrue(accepted.wait(20))
            time.sleep(1.5)
            os.kill(p.pid, STOP)
            self.assertEqual(p.wait(8), STOP_CODE)
        finally:
            p.kill()
            p.wait()

    def test_output_nobody_reads(self):
        """R8: a full pipe stands for a paused terminal."""
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, w)
        if os.name == "nt":
            os.write(w, b"x" * 4096)  # the size of the pipe
        else:
            os.set_blocking(w, False)
            try:
                while True:
                    os.write(w, b"x" * 512)
            except BlockingIOError:
                os.set_blocking(w, True)
        for streams in ({"stdout": w, "stderr":
                         subprocess.DEVNULL},
                        {"stdout": w, "stderr": w}):
            with self.subTest(streams=streams):
                self.stop(**streams)


if __name__ == "__main__":
    unittest.main()
