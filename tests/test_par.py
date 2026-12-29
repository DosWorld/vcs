"""
Parallel push (task 145): VCS_STREAMS uploads of packs,
HEAD in a last request. A TCP proxy between the client and
the server limits each connection, cuts, refuses, holds
and records requests.
Run: python -m unittest discover -s tests
"""
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fixlib  # noqa: E402
from clicmd import client  # noqa: E402
from peakrun import _peak_nt, run_peak  # noqa: E402
from srvutil import start_server  # noqa: E402

KB, MB = 1 << 10, 1 << 20
WIN = os.name == "nt"
GROUP = subprocess.CREATE_NEW_PROCESS_GROUP if WIN else 0
STOP = signal.CTRL_BREAK_EVENT if WIN else signal.SIGTERM
STOP_CODE = 128 + (signal.SIGBREAK if WIN else signal.SIGTERM)
NOWINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class Request:
    def __init__(self, path, length):
        self.path, self.length = path, length
        self.kind = path.split("?")[0].rsplit("/", 1)[-1]
        self.n = 0          # number among its kind, from 1
        self.status = 0
        self.landed = False
        self.done = threading.Event()


class Link:
    """act(request) gives None, ("cut", bytes of the body),
    or ("refuse", status); it may block to hold the
    request."""

    def __init__(self, test, port, rate=None, act=None):
        self.port, self.rate, self.act = port, rate, act
        self.seen, self.lock = [], threading.Lock()
        self.flying = self.peak = 0
        self.lst = socket.socket()
        self.lst.setsockopt(socket.SOL_SOCKET,
                            socket.SO_RCVBUF, 65536)
        self.lst.bind(("127.0.0.1", 0))
        self.lst.listen(64)
        self.url = "http://127.0.0.1:%d" % \
            self.lst.getsockname()[1]
        threading.Thread(target=self._serve,
                         daemon=True).start()
        test.addCleanup(self.lst.close)

    def of(self, kind):
        with self.lock:
            return [r for r in self.seen if r.kind == kind]

    def _serve(self):
        while True:
            try:
                near, _ = self.lst.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(near,),
                             daemon=True).start()

    def _one(self, near):
        req = None
        try:
            head = b""
            while b"\r\n\r\n" not in head:
                data = near.recv(4096)
                if not data:
                    return
                head += data
            head, body = head.split(b"\r\n\r\n", 1)
            lines = head.decode("latin-1").split("\r\n")
            length = next(
                (int(v.split(":")[1]) for v in lines
                 if v.lower().startswith("content-length:")), 0)
            req = Request(lines[0].split()[1], length)
            with self.lock:
                req.n = 1 + sum(r.kind == req.kind
                                for r in self.seen)
                self.seen.append(req)
                if req.kind == "objects":
                    self.flying += 1
                    self.peak = max(self.peak, self.flying)
            action = self.act(req) if self.act else None
            if action and action[0] == "refuse":
                self._refuse(near, req, body, action[1])
            else:
                self._relay(near, req, head, body,
                            action[1] if action else None)
        except OSError:
            pass
        finally:
            near.close()
            if req:
                self._landed(req)
                req.done.set()

    def _landed(self, req):
        with self.lock:
            if req.kind == "objects" and not req.landed:
                self.flying -= 1
            req.landed = True

    def _refuse(self, near, req, body, status):
        got = len(body)
        while got < req.length:
            data = near.recv(65536)
            if not data:
                return
            got += len(data)
        text = b"refused by the test"
        req.status = status
        near.sendall(b"HTTP/1.1 %d No\r\nContent-Length: %d\r\n"
                     b"Connection: close\r\n\r\n%s"
                     % (status, len(text), text))

    def _relay(self, near, req, head, body, cut):
        far = socket.create_connection(("127.0.0.1",
                                        self.port))

        def answer():
            first = True
            try:
                while data := far.recv(65536):
                    if first:
                        req.status = int(data.split()[1])
                        first = False
                        # the client may go on from here
                        self._landed(req)
                    near.sendall(data)
                near.shutdown(socket.SHUT_WR)
            except OSError:
                pass

        back = threading.Thread(target=answer, daemon=True)
        try:
            far.sendall(head + b"\r\n\r\n")
            back.start()
            start, got = time.monotonic(), 0
            data = body
            while True:
                if data:
                    if cut is not None and got + len(data) > cut:
                        near.shutdown(socket.SHUT_RDWR)
                        return
                    far.sendall(data)
                    got += len(data)
                    if self.rate:
                        wait = got / self.rate - \
                            (time.monotonic() - start)
                        if wait > 0:
                            time.sleep(wait)
                if got >= req.length:
                    break
                data = near.recv(16384)
                if not data:
                    return
            back.join()
        finally:
            far.close()


class Case(unittest.TestCase):
    extra = ()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.server, self.port = start_server(
            self.dir / "store", *self.extra)
        self.addCleanup(self.server.wait)
        self.addCleanup(self.server.kill)
        self.base = f"http://127.0.0.1:{self.port}"

    def env(self, streams="6", **more):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("VCS_")
               or k == "VCS_CEILING" or k.endswith("_BIN")}
        env["VCS_USER"] = "u"
        if streams is not None:
            env["VCS_STREAMS"] = streams
        env.update(more)
        return env

    def run_vcs(self, cwd, *args, **env):
        return subprocess.run(
            [*client(), *args], cwd=cwd, env=self.env(**env),
            stdin=subprocess.DEVNULL, capture_output=True,
            text=True, timeout=90, creationflags=NOWINDOW)

    def vcs(self, cwd, *args, **env):
        r = self.run_vcs(cwd, *args, **env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def work(self, name, files):
        """A working copy with one commit of files."""
        src = self.dir / name
        src.mkdir()
        self.vcs(src, "init")
        for path, data in files.items():
            (src / path).write_bytes(data)
        self.vcs(src, "commit", "-m", "m")
        return src

    def head(self, repo):
        with urllib.request.urlopen(
                f"{self.base}/{repo}/info?objects=0") as r:
            return json.loads(r.read())["head"]

    def local_head(self, src):
        return (src / ".myvcs" / "HEAD").read_text().strip()

    def no_temps(self, src):
        self.assertEqual(
            [p.name for p in (src / ".myvcs").glob("*.tmp")], [])

    def check_store(self, repo, src):
        """The archive holds every object of src, its HEAD."""
        local = {p.name: p.read_bytes() for p in
                 (src / ".myvcs" / "objects").glob("*/*")}
        with zipfile.ZipFile(
                self.dir / "store" / (repo + ".zip")) as z:
            self.assertEqual(fixlib.object_names(z), set(local))
            for sha, raw in local.items():
                self.assertEqual(z.read("objects/" + sha),
                                 zlib.decompress(raw))
            self.assertEqual(fixlib.read_head(z),
                             self.local_head(src))

    def check_clone(self, repo, files):
        dst = self.dir / (repo + "-clone")
        self.vcs(self.dir, "clone", f"{self.base}/{repo}",
                 dst.name)
        for name, data in files.items():
            self.assertEqual((dst / name).read_bytes(), data,
                             name)
        self.assertIn("OK", self.vcs(dst, "fsck").upper())


def blobs(count, size, tag=""):
    return {f"{tag}{i:05}.bin": os.urandom(size)
            for i in range(count)}


class Parallel(Case):
    def test_faster_on_a_slow_link(self):
        files = blobs(48, 256 * KB)
        src = self.work("src", files)
        link = Link(self, self.port, rate=MB)
        took = {}
        for streams in ("1", "6"):
            self.vcs(src, "remote", f"{link.url}/s{streams}")
            start = time.monotonic()
            out = self.vcs(src, "push", streams=streams)
            took[streams] = time.monotonic() - start
            self.assertIn("Push complete: 50 objects", out)
        print("\n  12 MB at 1 MB/s a connection: 1 stream "
              "%.1f s, 6 streams %.1f s" % (took["1"], took["6"]),
              file=sys.stderr)
        self.assertGreater(took["1"], 3 * took["6"])
        self.assertEqual(link.peak, 6)
        self.check_clone("s6", files)

    def test_one_stream_in_order(self):
        src = self.work("src", blobs(6, 700 * KB))
        link = Link(self, self.port)
        self.vcs(src, "remote", f"{link.url}/one")
        out = self.vcs(src, "push", streams="1", VCS_PACK_MB="1")
        n = len(link.of("objects")) + 1
        self.assertEqual(
            [v for v in out.splitlines() if "uploaded" in v][:-1],
            [f"  pack {i}/{n} uploaded" for i in range(1, n)])
        self.assertEqual(link.peak, 1)
        self.assertEqual(link.seen[-1].kind, "push")
        self.assertGreater(link.seen[-1].length, 0)

    def test_head_moves_with_the_last_request(self):
        src = self.work("src", blobs(10, 500 * KB))
        heads = []

        def act(req):
            if req.kind == "push":
                heads.append((self.head("h"), [
                    r.done.is_set() and r.status == 200
                    for r in link.of("objects")]))

        link = Link(self, self.port, rate=4 * MB, act=act)
        self.vcs(src, "remote", f"{link.url}/h")
        out = self.vcs(src, "push", VCS_PACK_MB="1")
        packs = link.of("objects")
        self.assertEqual(heads, [("", [True] * len(packs))])
        self.assertEqual([r.kind for r in link.seen][-1], "push")
        self.assertLess(link.of("push")[0].length, 300)
        for i in range(1, len(packs) + 1):
            self.assertIn(f"pack {i}/{len(packs)} uploaded", out)
        self.assertEqual(self.head("h"), self.local_head(src))
        self.no_temps(src)

    def test_streams_values(self):
        src = self.work("src", blobs(20, 500 * KB))
        link = Link(self, self.port, rate=8 * MB)
        for i, (value, peak) in enumerate((
                (None, 8), ("0", 8), ("17", 8), ("x", 8),
                ("-2", 8), ("3", 3), ("16", 16))):
            link.peak = 0
            self.vcs(src, "remote", f"{link.url}/v{i}")
            self.vcs(src, "push", streams=value, VCS_PACK_MB="0")
            self.assertEqual(link.peak, peak, value)

    def test_one_bar(self):
        src = self.work("src", blobs(8, 600 * KB))
        link = Link(self, self.port, rate=MB)
        self.vcs(src, "remote", f"{link.url}/bar")
        r = self.run_vcs(src, "push", VCS_PROGRESS="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("upload  ", r.stderr)
        for part in ("upload 1/", "packing"):
            self.assertNotIn(part, r.stderr)
        self.assertNotIn("uploaded\n  pack", r.stdout)

    def test_cut_pack_is_sent_again_alone(self):
        files = blobs(8, 600 * KB)
        src = self.work("src", files)
        link = Link(self, self.port, act=lambda r: (
            ("cut", 100 * KB)
            if r.kind == "objects" and r.n == 2 else None))
        self.vcs(src, "remote", f"{link.url}/cut")
        out = self.vcs(src, "push", VCS_PACK_MB="1")
        self.assertEqual(out.count("next try in 1 s"), 1, out)
        self.assertEqual(out.count("next try"), 1, out)
        packs = out.count(" uploaded\n")
        self.assertEqual(len(link.of("objects")), packs + 1)
        self.check_clone("cut", files)

    def test_refused_pack_stops_all(self):
        files = blobs(12, 600 * KB)
        src = self.work("src", files)
        sent = []

        def act(req):
            if req.kind == "objects" and req.n == 3 and not sent:
                # after two packs are stored
                for other in link.of("objects")[:2]:
                    other.done.wait(20)
                sent.append(True)
                return ("refuse", 403)

        link = Link(self, self.port, rate=2 * MB, act=act)
        self.vcs(src, "remote", f"{link.url}/no")
        r = self.run_vcs(src, "push", streams="3",
                         VCS_PACK_MB="1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("Server error (403): refused by the test",
                      r.stdout)
        self.assertEqual(link.of("push"), [])
        self.assertLess(len(link.of("objects")), 12)
        self.assertEqual(self.head("no"), "")
        self.no_temps(src)
        first = len(link.seen)
        out = self.vcs(src, "push", VCS_PACK_MB="1")
        again = sum(r.length for r in link.seen[first:])
        self.assertLess(again, 12 * 600 * KB - MB)
        self.assertIn("Push complete", out)
        self.check_clone("no", files)

    def test_old_server_without_objects(self):
        files = blobs(8, 600 * KB)
        src = self.work("src", files)
        link = Link(self, self.port, act=lambda r: (
            ("refuse", 404) if r.kind == "objects" else None))
        self.vcs(src, "remote", f"{link.url}/old")
        out = self.vcs(src, "push")
        self.assertIn("Old server (no /objects)", out)
        self.assertEqual(len(link.of("push")), 1)
        self.check_clone("old", files)

    def test_two_clients(self):
        src = self.work("a", {"base": b"base"})
        self.vcs(src, "remote", f"{self.base}/two")
        self.vcs(src, "push")
        self.vcs(self.dir, "clone", f"{self.base}/two", "b")
        other = self.dir / "b"
        both = threading.Barrier(2, timeout=30)

        def act(req):
            if req.kind == "push":  # both have sent packs
                both.wait()

        link = Link(self, self.port, rate=4 * MB, act=act)
        results, sets = {}, {}

        def push(path, tag):
            sets[tag] = blobs(6, 600 * KB, tag)
            for name, data in sets[tag].items():
                (path / name).write_bytes(data)
            self.vcs(path, "remote", f"{link.url}/two")
            self.vcs(path, "commit", "-m", tag)
            results[tag] = self.run_vcs(path, "push",
                                        VCS_PACK_MB="1")

        threads = [threading.Thread(target=push, args=v)
                   for v in ((src, "a"), (other, "b"))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        codes = {t: r.returncode for t, r in results.items()}
        self.assertEqual(sorted(codes.values()), [0, 1], results)
        won, lost = sorted(codes, key=codes.get)
        self.assertIn("remote HEAD moved while pushing",
                      results[lost].stdout)
        self.assertIn("vcs pull", results[lost].stdout)
        self.no_temps(src)
        self.no_temps(other)
        self.check_clone("two", sets[won])

    def test_huge_object(self):
        files = {"huge": os.urandom(24 * MB), "small": b"s"}
        src = self.work("src", files)
        link = Link(self, self.port)
        self.vcs(src, "remote", f"{link.url}/huge")
        self.assertIn("Push complete: 4 objects",
                      self.vcs(src, "push"))
        self.check_clone("huge", files)

    def test_many_tiny(self):
        small = blobs(300, 100)
        src = self.work("small", small)
        link = Link(self, self.port)
        self.vcs(src, "remote", f"{link.url}/small")
        self.vcs(src, "push")
        self.assertEqual(
            [r.kind for r in link.seen if r.kind != "info?objects=0"
             and r.length and r.kind != "missing"], ["push"])
        files = blobs(2500, KB)
        src = self.work("tiny", files)
        self.vcs(src, "remote", f"{link.url}/tiny")
        self.assertIn("Push complete: 2502 objects",
                      self.vcs(src, "push"))
        self.assertGreater(len(link.of("objects")), 1)
        # not cloned: a clone of so many files takes minutes
        self.check_store("tiny", src)

    def ctrl_c(self, streams):
        src = self.work("src" + streams, blobs(12, 600 * KB))
        link = Link(self, self.port, rate=256 * KB)
        self.vcs(src, "remote", f"{link.url}/c{streams}")
        proc = subprocess.Popen(
            [*client(), "push"], cwd=src,
            env=self.env(streams, VCS_PACK_MB="1"),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True,
            creationflags=GROUP)
        try:
            deadline = time.monotonic() + 20
            while len(link.of("objects")) < int(streams):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
            time.sleep(0.3)
            start = time.monotonic()
            os.kill(proc.pid, STOP)
            out = proc.communicate(timeout=20)[0]
        finally:
            proc.kill()
        self.assertLess(time.monotonic() - start, 4, out)
        self.assertEqual(proc.returncode, STOP_CODE, out)
        self.assertIn("Operation cancelled", out)
        self.no_temps(src)
        self.assertEqual(self.head("c" + streams), "")

    def test_ctrl_c(self):
        self.ctrl_c("6")

    def test_ctrl_c_one_stream(self):
        self.ctrl_c("1")


class ReadRole(Case):
    def setUp(self):
        tok, digest = fixlib.gen_token()
        self.token = tok
        users = tempfile.TemporaryDirectory()
        self.addCleanup(users.cleanup)
        path = Path(users.name) / "users.json"
        path.write_text(json.dumps(
            {"r": {"token_sha256": digest, "role": "read"}}))
        self.extra = ("-u", str(path))
        super().setUp()

    def test_push_refused(self):
        src = self.work("src", blobs(8, 600 * KB))
        self.vcs(src, "remote", f"{self.base}/ro")
        r = self.run_vcs(src, "push", VCS_TOKEN=self.token)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("Server error (403)", r.stdout)
        self.assertNotIn("uploaded", r.stdout)
        self.no_temps(src)
        self.assertEqual(
            list((self.dir / "store").glob("ro*")), [])


class FewConnections(Case):
    """A server busier than the client's streams."""

    def push(self, cap, rate):
        self.extra = ("--max-conn", cap)
        self.server.kill()
        self.server.wait()
        Case.setUp(self)
        files = blobs(12, 600 * KB)
        src = self.work("src" + cap, files)
        link = Link(self, self.port, rate=rate)
        self.vcs(src, "remote", f"{link.url}/few")
        time.sleep(0.3)
        out = self.vcs(src, "push", VCS_PACK_MB="1")
        self.assertIn("Push complete: 14 objects", out)
        time.sleep(0.3)
        self.check_clone("few", files)

    def test_two(self):
        self.push("2", 2 * MB)

    def test_two_direct(self):
        self.extra = ("--max-conn", "2")
        self.server.kill()
        self.server.wait()
        Case.setUp(self)
        files = blobs(12, 600 * KB)
        src = self.work("src", files)
        self.vcs(src, "remote", f"{self.base}/few")
        time.sleep(0.3)
        out = self.vcs(src, "push", VCS_PACK_MB="1")
        self.assertIn("Push complete: 14 objects", out)


class Memory(Case):
    def test_peak_60_mb(self):
        src = self.work("src", blobs(60, MB))
        peaks = {}
        for streams in ("1", "6"):
            server, port = start_server(
                self.dir / ("m" + streams))
            try:
                self.vcs(src, "remote",
                         f"http://127.0.0.1:{port}/mem")
                code, out, peak = run_peak(
                    [*client(), "push"], cwd=src,
                    env=self.env(streams),
                    stdin=subprocess.DEVNULL,
                    creationflags=NOWINDOW)
                self.assertEqual(code, 0, out)
                served = _peak_nt(server._handle) if WIN else 0
            finally:
                server.kill()
                server.wait()
            peaks[streams] = (peak, served)
        print("\n  push of 60 MB, peak MB (client, server):"
              " 1 stream %s, 6 streams %s"
              % (peaks["1"], peaks["6"]), file=sys.stderr)
        for peak, served in peaks.values():
            self.assertLess(peak, 200)
            self.assertLess(served, 300)


if __name__ == "__main__":
    unittest.main()
