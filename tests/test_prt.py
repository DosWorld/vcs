"""
Server port: default 42000; a request without a Host
header gets URLs with the port the server listens on.
Run: python -m unittest discover -s tests
"""
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

from srvutil import start_server  # noqa: E402


class ServerPort(unittest.TestCase):
    def test_default_port(self):
        r = subprocess.run(
            [sys.executable, str(ROOT / "vcs-server.py"), "-h"],
            capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("default: 42000", r.stdout)

    def test_no_host_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            proc, port = start_server(d / "store")
            try:
                self.push_repo(d, f"http://127.0.0.1:{port}/r")
                page = self.get_root(port)
            finally:
                proc.terminate()
                proc.wait(10)
        self.assertIn(f":{port}/r", page)

    def push_repo(self, d: Path, url: str):
        (d / "w").mkdir()
        (d / "w" / "a.txt").write_text("a\n")
        for args in (("init",), ("remote", url),
                     ("commit", "-m", "a"), ("push",)):
            r = subprocess.run(
                [sys.executable, str(ROOT / "vcs-cli.py"),
                 *args], cwd=d / "w", capture_output=True,
                text=True, env=dict(os.environ, VCS_USER="u"))
            self.assertEqual(r.returncode, 0,
                             r.stdout + r.stderr)

    def get_root(self, port: int) -> str:
        """GET / over HTTP/1.0 with no Host header."""
        with socket.create_connection(
                ("127.0.0.1", port), 10) as s:
            s.sendall(b"GET / HTTP/1.0\r\n\r\n")
            data = b""
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
        return data.decode("utf-8", "replace")


if __name__ == "__main__":
    unittest.main()
