"""
Test helper for the client against a failing link: runs vcs
with a clean environment, and a proxy of the server that
holds, drops, cuts, refuses, spoils and records requests.
"""
import io
import json
import os
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from http.server import BaseHTTPRequestHandler, \
    ThreadingHTTPServer

import fixlib  # noqa: F401  (sets VCS_CEILING)
from clicmd import client

WIN = os.name == "nt"
GROUP = subprocess.CREATE_NEW_PROCESS_GROUP if WIN else 0
STOP = signal.CTRL_BREAK_EVENT if WIN else signal.SIGTERM
STOP_CODE = 128 + (signal.SIGBREAK if WIN else signal.SIGTERM)
NOWINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def environment(**more):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("VCS_")
           or k == "VCS_CEILING" or k.endswith("_BIN")}
    env["VCS_USER"] = "u"
    env.update(more)
    return env


def run_vcs(cwd, *args, **env):
    return subprocess.run(
        [*client(), *args], cwd=cwd, env=environment(**env),
        stdin=subprocess.DEVNULL, capture_output=True,
        text=True, timeout=90, creationflags=NOWINDOW)


def vcs(cwd, *args, **env):
    r = run_vcs(cwd, *args, **env)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


def spoil(body):
    """The answer with other data in its first object."""
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        items = [(i.filename, z.read(i)) for i in z.infolist()]
    items[0] = (items[0][0], zlib.compress(b"other data"))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, raw in items:
            z.writestr(name, raw)
    return out.getvalue()


class Fetch:
    def __init__(self, n, shas):
        self.n, self.shas = n, shas


class Proxy:
    """act(fetch, running) is asked for every /fetch, any(n,
    path) for every other request; running counts the /fetch
    accepted before. They may block to hold the request and
    give None, ("status", code), ("drop",) (close without an
    answer), ("cut",) (half of the body), ("cut", length),
    ("edit", function of the body), ("spoil",),
    ("send", function of the request body), ("reply", code,
    body) or ("stall", length, event, sent): that much of the
    answer, sent (if given) is set, then silence until the
    event. base may be set anew."""

    def __init__(self, test, base, act=None, any=None):
        self.seen, self.lock = [], threading.Lock()
        self.paths = []
        self.flying = self.peak = 0
        proxy = self
        self.base = base

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self, data=None):
                try:
                    proxy.serve(self, act, any, data)
                except OSError:
                    pass  # the client has gone

            def do_POST(self):
                n = int(self.headers["Content-Length"])
                self.do_GET(self.rfile.read(n))

            def log_message(self, *args):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever,
                         daemon=True).start()
        test.addCleanup(srv.server_close)
        test.addCleanup(srv.shutdown)
        self.url = "http://127.0.0.1:%d" % srv.server_port

    def serve(self, h, act, other, data):
        fetch = action = crange = None
        with self.lock:
            self.paths.append(h.path)
            n = len(self.paths)
            if h.path.endswith("/fetch"):
                fetch = Fetch(len(self.seen) + 1, frozenset(
                    json.loads(data)["objects"]))
                self.seen.append(fetch)
                running = self.flying
                self.flying += 1
                self.peak = max(self.peak, self.flying)
        try:
            if fetch and act:
                action = act(fetch, running)
            elif not fetch and other:
                action = other(n, h.path)
            kind = action[0] if action else None
            if kind == "drop":
                return
            if kind == "status":
                status, body = action[1], b"refused by the test"
            elif kind == "reply":
                status, body = action[1], action[2]
            else:
                if kind == "send":
                    data = action[1](data)
                status, body, crange = self.ask(
                    self.base + h.path, data,
                    h.headers.get("Range"))
        finally:
            if fetch:
                with self.lock:
                    self.flying -= 1
        if kind == "spoil":
            body = spoil(body)
        elif kind == "edit":
            body = action[1](body)
        body, length = self.answer(action, body)
        h.send_response(status)
        h.send_header("Content-Length", str(length))
        if crange:
            h.send_header("Content-Range", crange)
        h.end_headers()
        h.wfile.write(body)
        if kind == "stall":
            h.wfile.flush()
            if len(action) > 3:
                action[3].set()
            action[2].wait(30)

    def answer(self, action, body):
        """The bytes to send and the length to announce."""
        length = len(body)
        if action and action[0] in ("cut", "stall"):
            body = body[:action[1] if len(action) > 1
                        else length // 2]
        return body, length

    def ask(self, url, data, rng):
        """(status, body, Content-Range) of the server."""
        req = urllib.request.Request(url, data)
        if rng:
            req.add_header("Range", rng)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.read(), \
                    r.headers["Content-Range"]
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read(), \
                    e.headers["Content-Range"]


def hold(seconds):
    def act(fetch, running):
        time.sleep(seconds)
    return act


def writable(remove, path, info):
    os.chmod(path, 0o600)
    remove(path)
