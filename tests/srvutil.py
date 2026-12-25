"""
Test helper: start vcs-server.py on a free local port.
Importing it also drops a developer's VCS_PROGRESS, so
tool output in tests does not depend on it.
"""
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ.pop("VCS_PROGRESS", None)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_server(store: Path, *extra: str):
    """Return (process, port) once the port accepts."""
    port = free_port()
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "vcs-server.py"),
         "-p", str(port), "-b", "127.0.0.1",
         "-s", str(store), *extra],
        stdin=subprocess.DEVNULL,  # no Esc watcher
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL)
    for _ in range(100):
        try:
            socket.create_connection(
                ("127.0.0.1", port), 0.1).close()
            break
        except OSError:
            time.sleep(0.05)
    return proc, port
