"""
Test helper: start the server on a free local port.
VCS_SRV_BIN names another server binary than that of
bin/, relative to the project root.
Importing it also drops a developer's VCS_PROGRESS, so
tool output in tests does not depend on it.
"""
import os
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from fixlib import binary

ROOT = Path(__file__).resolve().parent.parent
os.environ.pop("VCS_PROGRESS", None)


def server() -> list:
    """argv prefix of the server."""
    return [binary("VCS_SRV_BIN", "vcs-server")]


def start_proxy(test, base: str, change) -> tuple:
    """(url, paths seen) of a proxy of the server at base,
    stopped with the test. change(path, status, body) gives
    (status, body to send, length to announce or None)."""
    seen = []

    class Proxy(BaseHTTPRequestHandler):
        def do_GET(self, data=None):
            seen.append(self.path)
            req = urllib.request.Request(base + self.path, data)
            try:
                with urllib.request.urlopen(req) as r:
                    status, body = r.status, r.read()
            except urllib.error.HTTPError as e:
                with e:
                    status, body = e.code, e.read()
            status, body, length = change(self.path, status,
                                          body)
            self.send_response(status)
            self.send_header("Content-Length", str(
                len(body) if length is None else length))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            n = int(self.headers["Content-Length"])
            self.do_GET(self.rfile.read(n))

        def log_message(self, *args):
            pass

    proxy = HTTPServer(("127.0.0.1", 0), Proxy)
    threading.Thread(target=proxy.serve_forever,
                     daemon=True).start()
    test.addCleanup(proxy.server_close)
    test.addCleanup(proxy.shutdown)
    return f"http://127.0.0.1:{proxy.server_port}", seen


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_server(store: Path, *extra: str):
    """Return (process, port) once the port accepts."""
    port = free_port()
    proc = subprocess.Popen(
        [*server(), "-p", str(port), "-b", "127.0.0.1",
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
