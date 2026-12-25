"""
Stopping the tools: Ctrl+C breaks a network wait at
once, stop signals act as Ctrl+C (cli, export) or a
graceful stop (server), Esc stops the server.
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
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import vcs_export  # noqa: E402
import vcssig  # noqa: E402
from srvutil import free_port  # noqa: E402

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
    return dict(os.environ, PYTHONPATH=str(ROOT),
                PYTHONIOENCODING="utf-8")


class Interruptible(unittest.TestCase):
    def test_value_and_error(self):
        self.assertEqual(vcssig.interruptible(lambda: 5), 5)
        with self.assertRaises(ZeroDivisionError):
            vcssig.interruptible(lambda: 1 / 0)

    def test_ctrl_c_breaks_socket_wait(self):
        """Task 110: the default Ctrl+C handler is set
        here; a run started with '&' by a script inherits
        SIGINT ignored."""
        old = signal.signal(signal.SIGINT,
                            signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        port, _ = hanging_server()

        def wait():
            with socket.create_connection(("127.0.0.1", port),
                                          timeout=30) as s:
                s.recv(1)
        threading.Timer(0.5, signal.raise_signal,
                        (signal.SIGINT,)).start()
        t = time.monotonic()
        with self.assertRaises(KeyboardInterrupt):
            vcssig.interruptible(wait)
        self.assertLess(time.monotonic() - t, 5)


class Signals(unittest.TestCase):
    def test_raise_once(self):
        code = ("import signal, vcssig\n"
                "vcssig.raise_on_stop()\n"
                "try:\n"
                "    signal.raise_signal(signal.SIGTERM)\n"
                "except vcssig.Interrupted as e:\n"
                "    print(vcssig.describe(e), vcssig.exit_code(e))\n"
                "    signal.raise_signal(signal.SIGTERM)\n"
                "    signal.raise_signal(signal.SIGINT)\n"
                "    print('ignored')\n")
        r = subprocess.run([sys.executable, "-c", code],
                           capture_output=True, text=True,
                           env=child_env(), timeout=30)
        self.assertEqual(r.stdout.split(),
                         ["SIGTERM", str(128 + signal.SIGTERM),
                          "ignored"], r.stderr)

    def test_ignored_at_start_kept(self):
        """Task 110: SIGINT ignored by the parent stays
        ignored; SIGTERM still stops."""
        code = ("import signal, vcssig\n"
                "vcssig.raise_on_stop()\n"
                "print(signal.getsignal(signal.SIGINT) is "
                "signal.SIG_IGN, signal.SIGINT in "
                "vcssig.stop_signals(), signal.SIGTERM in "
                "vcssig.stop_signals())\n")
        cases = ((signal.SIG_DFL, "False True True"),
                 (signal.SIG_IGN, "True False True"))
        for start, want in cases[:1 if WIN else 2]:
            r = subprocess.run(
                [sys.executable, "-c", code], env=child_env(),
                capture_output=True, text=True, timeout=30,
                preexec_fn=None if WIN else (
                    lambda: signal.signal(signal.SIGINT, start)))
            self.assertEqual(r.stdout.strip(), want, r.stderr)

    def test_describe(self):
        self.assertEqual(vcssig.describe(KeyboardInterrupt()),
                         "Ctrl+C")
        self.assertEqual(vcssig.exit_code(KeyboardInterrupt()), 130)

    def test_export_cancelled(self):
        e = vcssig.Interrupted(signal.SIGTERM)
        with mock.patch.object(vcs_export, "export",
                               side_effect=e):
            self.assertEqual(vcs_export.main(["a.zip", "out"]),
                             128 + signal.SIGTERM)

    def test_cli_network_wait(self):
        port, accepted = hanging_server()
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "vcs-cli.py"), "repos",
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
                [sys.executable, str(ROOT / "vcs-server.py"),
                 "-p", str(port), "-b", "127.0.0.1", "-s", d],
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


class Esc(unittest.TestCase):
    def run_keys(self, keys):
        it = iter(keys)
        calls = []
        t = vcssig.watch_esc(lambda: calls.append(1),
                             lambda: next(it))
        t.join(5)
        self.assertFalse(t.is_alive())
        return len(calls)

    def test_esc_stops_once(self):
        self.assertEqual(self.run_keys(["a", "", vcssig.ESC]), 1)

    def test_end_of_input(self):
        self.assertEqual(self.run_keys(["a", None]), 0)

    def test_no_console(self):
        with mock.patch.object(sys, "stdin", None):
            self.assertIsNone(vcssig.watch_esc(lambda: None))


if __name__ == "__main__":
    unittest.main()
