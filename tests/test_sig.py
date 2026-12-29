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
    def stop_client(self, *sigs, before=None):
        """Send sigs to a client that waits for the network;
        (exit code, output)."""
        port, accepted = hanging_server()
        proc = subprocess.Popen(
            [*client(), "repos",
             f"http://127.0.0.1:{port}"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True,
            env=child_env(), creationflags=GROUP,
            preexec_fn=before)
        try:
            self.assertTrue(accepted.wait(20))
            for sig in sigs:
                time.sleep(0.3)
                self.assertIsNone(proc.poll())
                t = time.monotonic()
                os.kill(proc.pid, sig)
            out = proc.communicate(timeout=10)[0]
        finally:
            proc.kill()
        self.assertLess(time.monotonic() - t, 5)
        return proc.returncode, out

    def test_cli_network_wait(self):
        code, out = self.stop_client(STOP)
        self.assertEqual(code, STOP_CODE, out)
        self.assertIn("Operation cancelled", out)

    @unittest.skipIf(WIN, "POSIX signals")
    def test_each_signal(self):
        for sig, code, name in ((signal.SIGINT, 130, "Ctrl+C"),
                                (signal.SIGHUP, 129, "SIGHUP"),
                                (signal.SIGTERM, 143, "SIGTERM")):
            with self.subTest(name):
                # it may be ignored here already
                got, out = self.stop_client(
                    sig, before=lambda: signal.signal(
                        sig, signal.SIG_DFL))
                self.assertEqual(got, code, out)
                self.assertIn(f"cancelled ({name})", out)

    @unittest.skipIf(WIN, "POSIX signals")
    def test_ignored_at_start(self):
        """nohup, and a shell job started with &."""
        def ignore():
            signal.signal(signal.SIGHUP, signal.SIG_IGN)
            signal.signal(signal.SIGINT, signal.SIG_IGN)
        got, out = self.stop_client(
            signal.SIGHUP, signal.SIGINT, signal.SIGTERM,
            before=ignore)
        self.assertEqual(got, 143, out)
        self.assertIn("cancelled (SIGTERM)", out)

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
