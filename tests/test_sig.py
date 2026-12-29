"""
Stopping the tools: a stop signal breaks a network wait
of the client at once and stops the server gracefully.
"""
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from srvutil import free_port, server  # noqa: E402
from clicmd import client  # noqa: E402

WIN = os.name == "nt"
# Windows: a child in its own group gets Ctrl+Break
GROUP = subprocess.CREATE_NEW_PROCESS_GROUP if WIN else 0
STOP = signal.CTRL_BREAK_EVENT if WIN else signal.SIGTERM
STOP_CODE = 128 + (signal.SIGBREAK if WIN else signal.SIGTERM)


def hanging_server():
    """(port, accepted event): accepts, never answers."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    accepted = threading.Event()
    conns = []

    def run():
        conns.append(srv.accept()[0])
        accepted.set()
        time.sleep(60)
    threading.Thread(target=run, daemon=True).start()
    return srv.getsockname()[1], accepted


def child_env():
    return dict(os.environ)


class Signals(unittest.TestCase):
    def test_cli_network_wait(self):
        port, accepted = hanging_server()
        proc = subprocess.Popen(
            [*client(), "repos",
             f"http://127.0.0.1:{port}"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True,
            env=child_env(), creationflags=GROUP)
        try:
            self.assertTrue(accepted.wait(20))
            time.sleep(0.3)
            t = time.monotonic()
            os.kill(proc.pid, STOP)
            out = proc.communicate(timeout=10)[0]
        finally:
            proc.kill()
        self.assertLess(time.monotonic() - t, 5)
        self.assertEqual(proc.returncode, STOP_CODE, out)
        self.assertIn("Operation cancelled", out)

    def test_server_stops(self):
        port = free_port()
        with __import__("tempfile").TemporaryDirectory() as d:
            proc = subprocess.Popen(
                [*server(), "-p", str(port),
                 "-b", "127.0.0.1", "-s", d],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True,
                env=child_env(), creationflags=GROUP)
            try:
                for _ in range(100):
                    try:
                        socket.create_connection(
                            ("127.0.0.1", port), 0.2).close()
                        break
                    except OSError:
                        time.sleep(0.1)
                os.kill(proc.pid, STOP)
                out = proc.communicate(timeout=20)[0]
            finally:
                proc.kill()
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("Server stopped cleanly", out)
        self.assertNotIn("or Esc", out)  # no console


if __name__ == "__main__":
    unittest.main()
