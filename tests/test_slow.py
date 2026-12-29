"""
A push over a slow link: one pack takes longer than the
300 s the client waits for an answer. Runs 6 minutes, so
only with VCS_SLOW=1.
"""
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from clicmd import client  # noqa: E402
from srvutil import free_port, start_server  # noqa: E402

RATE = 100 << 10  # bytes per second
NOWINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _pump(src, dst):
    """Copy at RATE, small buffers: src sees the slow link."""
    start, done = time.monotonic(), 0
    try:
        while data := src.recv(8192):
            dst.sendall(data)
            done += len(data)
            wait = done / RATE - (time.monotonic() - start)
            if wait > 0:
                time.sleep(wait)
        dst.shutdown(socket.SHUT_WR)
    except OSError:
        pass


def slow_link(target: int):
    """A listening socket whose connections go to target."""
    lst = socket.socket()
    lst.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
    lst.bind(("127.0.0.1", 0))
    lst.listen(8)

    def serve():
        while True:
            try:
                near, _ = lst.accept()
            except OSError:
                return
            far = socket.create_connection(("127.0.0.1", target))
            for pair in ((near, far), (far, near)):
                threading.Thread(target=_pump, args=pair,
                                 daemon=True).start()
    threading.Thread(target=serve, daemon=True).start()
    return lst


@unittest.skipUnless(os.environ.get("VCS_SLOW"), "set VCS_SLOW=1")
class Slow(unittest.TestCase):
    def test_push(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "r"
            repo.mkdir()
            proc, port = start_server(Path(tmp) / "st")
            link = slow_link(port)

            def vcs(*args):
                r = subprocess.run(
                    [*client(), *args], cwd=repo,
                    stdin=subprocess.DEVNULL,
                    capture_output=True, text=True,
                    creationflags=NOWINDOW)
                self.assertEqual(r.returncode, 0,
                                 r.stdout + r.stderr)
                return r.stdout + r.stderr
            try:
                vcs("init")
                url = "http://127.0.0.1:%d/r" % link.getsockname()[1]
                vcs("remote", url)
                (repo / "big.bin").write_bytes(
                    os.urandom(RATE * 340))
                vcs("commit", "-m", "x")
                start = time.monotonic()
                out = vcs("push")
                self.assertGreater(time.monotonic() - start, 310)
                self.assertNotIn("next try", out)
                self.assertIn("Push complete", out)
            finally:
                link.close()
                proc.kill()
                proc.wait()


if __name__ == "__main__":
    unittest.main()
