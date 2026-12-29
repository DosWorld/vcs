"""
Resume on the server (task 161): Range of an object and
uploads of big objects in pieces.
"""
import hashlib
import http.client
import io
import json
import os
import random
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
import zlib
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixlib  # noqa: E402  (sets VCS_CEILING)
import peakrun  # noqa: E402
from srvutil import free_port, server, start_server  # noqa: E402

MB = 1 << 20
PIECE = 8 * MB
WIN = os.name == "nt"
GROUP = subprocess.CREATE_NEW_PROCESS_GROUP if WIN else 0
STOP = signal.CTRL_BREAK_EVENT if WIN else signal.SIGTERM
OLD = time.time() - 9 * 86400


def noise(n: int, seed: int) -> bytes:
    return random.Random(seed).randbytes(n)


class Obj:
    """An object, its stream and the pieces of it."""

    def __init__(self, data: bytes, stream: bytes = None):
        self.data = data
        self.sha = fixlib.sha_of(data)
        self.z = zlib.compress(data, 1) \
            if stream is None else stream
        self.stream = fixlib.sha_of(self.z)
        self.size = len(self.z)
        self.count = (self.size + PIECE - 1) // PIECE

    def piece(self, n: int) -> bytes:
        return self.z[n * PIECE:(n + 1) * PIECE]

    def names(self) -> dict:
        return {"sha": self.sha, "stream": self.stream,
                "size": self.size}


def call(port, method, path, body=None, headers=None,
         token=""):
    """(status, headers, body) of one request."""
    head = dict(headers or {})
    if token:
        head["Authorization"] = "Bearer " + token
    c = http.client.HTTPConnection("127.0.0.1", port,
                                   timeout=60)
    try:
        try:
            c.request(method, path, body, head)
        except (BrokenPipeError, ConnectionAbortedError,
                ConnectionResetError):
            pass  # refused before all was sent
        r = c.getresponse()
        return r.status, r.headers, r.read()
    finally:
        c.close()


def post(port, path, value, token=""):
    """(status, JSON or text) of a JSON request."""
    status, _, body = call(port, "POST", path,
                           json.dumps(value).encode(),
                           token=token)
    try:
        return status, json.loads(body)
    except ValueError:
        return status, body.decode()


class Base(unittest.TestCase):
    ARGS = ()
    ENV = {}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name) / "store"
        self.store.mkdir()
        self.proc = None
        self.addCleanup(self.stop)
        self.start()

    def start(self, *extra):
        old = dict(os.environ)
        # a killed server leaves its folder: keep it in ours
        tmp = str(self.store.parent)
        os.environ.update(self.ENV, TMP=tmp, TEMP=tmp,
                          TMPDIR=tmp)
        try:
            self.proc, self.port = start_server(
                self.store, *self.ARGS, *extra)
        finally:
            os.environ.clear()
            os.environ.update(old)

    def stop(self):
        if self.proc is not None:
            self.proc.kill()
            self.proc.wait(10)
            self.proc = None

    def pieces(self, o, repo="r", token=""):
        return post(self.port, f"/{repo}/pieces", o.names(),
                    token)

    def join(self, o, repo="r", token=""):
        return post(self.port, f"/{repo}/join", o.names(),
                    token)

    def send(self, o, n, repo="r", body=None, token="",
             **change):
        query = dict(o.names(), n=n, **change)
        status, _, out = call(
            self.port, "POST",
            f"/{repo}/piece?" + urlencode(query),
            o.piece(n) if body is None else body,
            token=token)
        return status, out

    def upload(self, o, repo="r", which=None):
        for n in range(o.count) if which is None else which:
            status, out = self.send(o, n, repo)
            self.assertEqual(status, 200, out)

    def get(self, sha, repo="r", rng=None):
        return call(self.port, "GET", f"/{repo}/objects/{sha}",
                    headers={"Range": rng} if rng else None)

    def folder(self, o, repo="r") -> Path:
        return self.store / "pieces" / repo / \
            f"{o.stream}-{o.size}"

    def temps(self) -> list:
        return list(self.store.glob("pieces/*.tmp"))

    def check(self, o, repo="r"):
        """The archive is sound and holds o."""
        with zipfile.ZipFile(self.store / f"{repo}.zip") as z:
            self.assertIsNone(z.testzip())
            names = z.namelist()
            self.assertEqual(
                names.count("objects/" + o.sha), 1)
            got = z.read("objects/" + o.sha)
            self.assertEqual(fixlib.sha_of(got), o.sha)


class Range(Base):
    def forms(self, sha, plain):
        status, head, whole = self.get(sha)
        self.assertEqual(status, 200)
        self.assertEqual(head["Accept-Ranges"], "bytes")
        self.assertEqual(zlib.decompress(whole), plain)
        size = len(whole)
        for n in (0, 1, size // 2, size - 1):
            status, head, body = self.get(sha,
                                          rng=f"bytes={n}-")
            self.assertEqual(status, 206)
            self.assertEqual(head["Content-Range"],
                             f"bytes {n}-{size - 1}/{size}")
            self.assertEqual(body, whole[n:])
        for n in (size, size + 1, 10 ** 30):
            status, head, _ = self.get(sha, rng=f"bytes={n}-")
            self.assertEqual(status, 416)
            self.assertEqual(head["Content-Range"],
                             f"bytes */{size}")
        for other in ("bytes=0-5", "bytes=-5", "items=1-",
                      "bytes=1-,3-", "bytes=-", "bytes=+1-"):
            status, head, body = self.get(sha, rng=other)
            self.assertEqual((status, body), (200, whole),
                             other)
            self.assertEqual(head["Accept-Ranges"], "bytes")
        status, _, body = call(
            self.port, "POST", "/r/fetch",
            json.dumps({"objects": [sha]}).encode())
        self.assertEqual(status, 200)
        with zipfile.ZipFile(io.BytesIO(body)) as z:
            self.assertEqual(z.read("objects/" + sha), whole)

    def test_stored_and_deflated(self):
        plain = noise(200000, 1) + b"a" * 300000
        sha = fixlib.sha_of(plain)
        fixlib.write_zip(self.store / "r.zip",
                         [(sha, zlib.compress(plain, 9))], "")
        self.forms(sha, plain)
        # pushed by the server itself: a deflated entry
        new = plain[::-1]
        o = Obj(new)
        self.upload(o)
        self.assertEqual(self.join(o), (200, {"stored": True}))
        with zipfile.ZipFile(self.store / "r.zip") as z:
            info = z.getinfo("objects/" + o.sha)
            self.assertEqual(info.compress_type, 8)
        self.forms(o.sha, new)
        status, _, _ = self.get("0" * 64, rng="bytes=1-")
        self.assertEqual(status, 404)


class Pieces(Base):
    def test_mixed_and_parallel(self):
        o = Obj(noise(2 * PIECE + 12345, 2))
        self.assertEqual(o.count, 3)
        r = fixlib.Repo()
        r.commit({"f": b"x"}, "t", "")
        fixlib.write_zip(self.store / "r.zip",
                         r.objs.items(), r.head)
        status, got = self.pieces(o)
        self.assertEqual((status, got), (200, {
            "stored": False, "piece": PIECE, "have": []}))
        self.assertFalse((self.store / "pieces").exists())
        self.upload(o, which=[2])
        self.assertEqual(self.pieces(o)[1]["have"], [2])
        self.assertEqual(self.join(o),
                         (409, {"missing": [0, 1]}))
        threads = [threading.Thread(
            target=self.upload, args=(o, "r", [n]))
            for n in (1, 0, 1, 0, 2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(self.pieces(o)[1]["have"], [0, 1, 2])
        self.assertEqual(sorted(os.listdir(self.folder(o))),
                         ["0", "1", "2"])
        self.assertEqual(self.join(o), (200, {"stored": True}))
        self.check(o)
        self.assertFalse(self.folder(o).exists())
        self.assertEqual(self.temps(), [])
        with zipfile.ZipFile(self.store / "r.zip") as z:
            self.assertEqual(fixlib.read_head(z), r.head)
        self.assertEqual(
            zlib.decompress(self.get(o.sha)[2]), o.data)
        # stored: nothing more is kept
        self.assertEqual(self.pieces(o),
                         (200, {"stored": True}))
        self.assertEqual(self.send(o, 0),
                         (200, b'{"ok": true}'))
        self.assertFalse(self.folder(o).exists())
        self.assertEqual(self.join(o), (200, {"stored": True}))

    def test_two_joins_and_late_pieces(self):
        o = Obj(noise(PIECE + 100, 3))
        self.upload(o)
        out = []
        threads = [threading.Thread(
            target=lambda: out.append(self.join(o)))
            for _ in range(2)]
        threads += [threading.Thread(
            target=lambda n=n: out.append(self.send(o, n)[0]))
            for n in (0, 1, 1)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(out.count((200, {"stored": True})), 2,
                         out)
        self.assertEqual(out.count(200), 3, out)
        self.check(o)
        self.assertEqual(self.temps(), [])

    def test_not_a_repository(self):
        self.send(Obj(noise(100, 8)), 0, "kept")
        repos = call(self.port, "GET", "/repos")[2]
        self.assertEqual(json.loads(repos), {"repos": []})
        # names that are special for the folders
        for repo in ("pieces", "a.", "con"):
            o = Obj(repo.encode())
            self.upload(o, repo)
            self.assertEqual(self.join(o, repo),
                             (200, {"stored": True}), repo)
            self.check(o, repo)
        self.stop()
        out = subprocess.run(
            [*server(), "-s", str(self.store), "--convert"],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stdout)
        self.assertIn("3 already converted, 0 failed",
                      out.stdout)


class Errors(Base):
    ARGS = ("--max-body", "64", "--max-unpacked", "1")

    def test_bad_values(self):
        o = Obj(noise(1000, 4))
        body = o.piece(0)
        for n, data in ((0, body[:-1]), (0, body + b"x"),
                        (0, b""), (1, body), (-1, body),
                        ("x", body), ("", body)):
            self.assertEqual(
                self.send(o, n, body=data)[0], 400, (n,))
        status, _ = self.send(o, 0, body=iter([body]))
        self.assertEqual(status, 411)
        bad = {"sha": ["", "../" + o.sha[3:], o.sha + "0",
                       o.sha.upper(), o.sha[:-1] + "g"],
               "stream": ["", "../" + o.stream[3:], "..",
                          o.stream + "/x", o.stream.upper()],
               "size": [0, -1, "1e3", "..", "10/..", 64 * MB + 1,
                        10 ** 30]}
        for key, values in bad.items():
            for v in values:
                names = dict(o.names(), **{key: v})
                for op in ("pieces", "join"):
                    self.assertEqual(
                        post(self.port, f"/r/{op}", names)[0],
                        400, (op, key, v))
                self.assertEqual(self.send(
                    o, 0, body=body, **{key: v})[0], 400,
                    (key, v))
        for names in ({}, {"sha": 1, "stream": [], "size": "9"},
                      dict(o.names(), size=str(o.size))):
            self.assertEqual(
                post(self.port, "/r/pieces", names)[0], 400)
        status, _, _ = call(
            self.port, "POST", "/r/piece?sha=a&sha=b", b"")
        self.assertEqual(status, 400)
        for n in ("-1", "1.0", "%2e%2e", "0/.."):
            status, _, _ = call(
                self.port, "POST",
                f"/r/piece?sha={o.sha}&stream={o.stream}"
                f"&size={o.size}&n={n}", body)
            self.assertEqual(status, 400, n)
        for repo in ("..", "%2e%2e", ".x", "a..b", "repo"):
            self.assertEqual(self.pieces(o, repo)[0], 400, repo)
            self.assertEqual(self.join(o, repo)[0], 400, repo)
            self.assertEqual(self.send(o, 0, repo)[0], 400, repo)
        self.assertFalse((self.store / "pieces").exists())
        self.assertEqual(sorted(os.listdir(self.store)),
                         ["server.lock", "server.run"])

    def test_bad_streams(self):
        data = noise(5000, 5)
        good = Obj(data)
        cases = [Obj(data, b"not zlib at all" * 9),
                 Obj(data, good.z + b"x"),
                 Obj(data, good.z[:-1]),
                 Obj(data, zlib.compress(data + b"!"))]
        for o in cases:
            self.upload(o)
            status, text = self.join(o)
            self.assertEqual(status, 400, text)
            self.assertFalse(self.folder(o).exists())
        # the stream hash is wrong
        self.send(good, 0, body=good.z[::-1])
        status, text = self.join(good)
        self.assertEqual(status, 400, text)
        self.assertFalse(self.folder(good).exists())
        big = Obj(bytes(2 * MB))
        self.upload(big)
        self.assertEqual(self.join(big)[0], 413)
        self.assertFalse(self.folder(big).exists())
        self.assertFalse((self.store / "r.zip").exists())
        self.assertEqual(self.temps(), [])

    def test_damaged_archive(self):
        (self.store / "r.zip").write_bytes(b"junk" * 100)
        o = Obj(b"x")
        self.assertEqual(self.pieces(o)[0], 500)
        self.assertEqual(self.send(o, 0)[0], 500)
        self.assertEqual(self.join(o)[0], 500)
        self.assertEqual((self.store / "r.zip").read_bytes(),
                         b"junk" * 100)


class Roles(Base):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        users, self.tok = {}, {}
        for role in ("read", "write"):
            token, digest = fixlib.gen_token()
            users[role] = {"token_sha256": digest, "role": role}
            self.tok[role] = token
        path = Path(tmp.name) / "users.json"
        path.write_text(json.dumps(users))
        self.ARGS = ("-u", str(path))
        super().setUp()

    def test_roles(self):
        o = Obj(b"role")
        for token, want in (("", 401), (self.tok["read"], 403),
                            (self.tok["write"], 200)):
            self.assertEqual(
                self.pieces(o, token=token)[0], want)
            self.assertEqual(
                self.send(o, 0, token=token)[0], want)
            self.assertEqual(
                self.join(o, token=token)[0], want)


class Total(Base):
    ENV = {"VCS_PIECES_MAX": "1000"}

    def fake(self, n: int, size: int) -> Obj:
        o = Obj(str(n).encode())
        o.size, o.z = size, b"z" * size
        o.stream = fixlib.sha_of(str(n).encode())
        return o

    def test_total(self):
        a, b, c = (self.fake(1, 600), self.fake(2, 600),
                   self.fake(3, 400))
        self.upload(a)
        self.assertEqual(self.pieces(b)[0], 507)
        self.assertEqual(self.send(b, 0, "other")[0], 507)
        self.assertEqual(self.pieces(a)[0], 200)
        self.upload(a)
        self.upload(c, "other")
        self.assertFalse(self.folder(b).exists())

    def test_streams_of_a_repository(self):
        for n in range(100):
            self.upload(self.fake(n, 1), which=[0])
        o = self.fake(100, 1)
        self.assertEqual(self.pieces(o)[0], 507)
        self.assertEqual(self.send(o, 0)[0], 507)
        self.upload(o, "other")


class Space(Base):
    ARGS = ("--max-body", str(10 ** 12))
    ENV = {"VCS_PIECES_MAX": str(10 ** 18)}

    def test_free_space(self):
        o = Obj(b"x")
        o.size = 1 << 55
        status, text = self.pieces(o)
        self.assertEqual(status, 507, text)
        self.assertIn("free space", text)
        self.assertFalse((self.store / "pieces").exists())


class Age(Base):
    def old(self, o, repo="r", when=OLD) -> Path:
        d = self.folder(o, repo)
        d.mkdir(parents=True, exist_ok=True)
        (d / "0").write_bytes(o.piece(0))
        os.utime(d, (when, when))
        return d

    def test_start(self):
        self.stop()
        gone = self.old(Obj(b"1"))
        kept = self.old(Obj(b"2"), "s", time.time() - 6 * 86400)
        left = self.store / "pieces" / "vcs-srv-1.tmp"
        left.write_bytes(b"x")
        self.start()
        self.assertFalse(gone.parent.exists())
        self.assertTrue(kept.exists())
        self.assertFalse(left.exists())
        self.stop()
        self.ENV = {"VCS_PIECES_DAYS": "5"}
        self.start()
        self.assertFalse(kept.exists())

    def test_join_of_an_old_stream(self):
        """The sweep waits for the join."""
        o = Obj(noise(3 * PIECE, 9))
        d = self.old(o)
        for n in range(1, o.count):
            (d / str(n)).write_bytes(o.piece(n))
        os.utime(d, (OLD, OLD))
        out = []
        t = threading.Thread(
            target=lambda: out.append(self.join(o)))
        t.start()
        time.sleep(0.1)
        self.upload(Obj(b"new"), "s")
        t.join()
        self.assertEqual(out, [(200, {"stored": True})])
        self.check(o)

    def test_when_pieces_arrive(self):
        gone = self.old(Obj(b"1"))
        self.upload(Obj(b"new"), "s")
        self.assertFalse(gone.exists())
        later = self.old(Obj(b"2"))
        self.upload(Obj(b"more"), "s")
        self.assertTrue(later.exists())  # once an hour


class Kill(Base):
    O = None

    @classmethod
    def setUpClass(cls):
        cls.O = Obj(noise(3 * PIECE, 6))

    def cut_piece(self, n):
        """Half a piece, then the server is killed."""
        o = self.O
        body = o.piece(n)
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        c.putrequest("POST", "/r/piece?" + urlencode(
            dict(o.names(), n=n)))
        c.putheader("Content-Length", str(len(body)))
        c.endheaders(body[:len(body) // 2])
        for _ in range(200):
            if self.temps():
                break
            time.sleep(0.02)
        self.assertTrue(self.temps())
        self.stop()
        c.close()

    def test_between_and_inside_pieces(self):
        o = self.O
        self.upload(o, which=[0])
        self.stop()
        self.start()
        self.assertEqual(self.pieces(o)[1]["have"], [0])
        self.cut_piece(1)
        self.start()
        self.assertEqual(self.temps(), [])
        self.assertEqual(self.pieces(o)[1]["have"], [0])
        self.upload(o, which=range(1, o.count))
        self.assertEqual(self.join(o), (200, {"stored": True}))
        self.check(o)

    def cut_join(self, delay, how):
        def run():
            try:
                self.answers.append(self.join(self.O)[0])
            except (OSError, http.client.HTTPException):
                self.answers.append(0)
        t = threading.Thread(target=run)
        t.start()
        time.sleep(delay)
        how()
        t.join()

    def finish(self):
        """After a restart the upload ends well."""
        o = self.O
        if (self.store / "r.zip").exists():
            with zipfile.ZipFile(self.store / "r.zip") as z:
                self.assertIsNone(z.testzip())
        status, got = self.pieces(o)
        self.assertEqual(status, 200, got)
        self.found.append(got["stored"])
        if not got["stored"]:
            self.assertEqual(got["have"], list(range(o.count)))
        self.assertEqual(self.join(o), (200, {"stored": True}))
        self.check(o)
        self.assertEqual(self.temps(), [])
        self.assertFalse(self.folder(o).exists())

    def test_in_join(self):
        first = fixlib.Repo()
        first.commit({"f": b"x"}, "t", "")
        self.answers, self.found = [], []
        for delay in (0.02, 0.15, 0.3, 0.4, 0.45, 0.5, 0.6):
            fixlib.write_zip(self.store / "r.zip",
                             first.objs.items(), first.head)
            self.upload(self.O)
            self.cut_join(delay, self.stop)
            self.start()
            self.finish()
        print("\n  join cut by a kill:", self.answers,
              "stored:", self.found, end=" ")

    def test_stop_in_join(self):
        self.answers, self.found = [], []
        for delay in (0.05, 0.3):
            self.stop()
            (self.store / "r.zip").unlink(missing_ok=True)
            port = free_port()
            self.proc = subprocess.Popen(
                [*server(), "-p", str(port), "-b", "127.0.0.1",
                 "-s", str(self.store)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, creationflags=GROUP)
            self.port = port
            for _ in range(100):
                try:
                    call(port, "GET", "/repos")
                    break
                except OSError:
                    time.sleep(0.05)
            self.upload(self.O)
            out = []

            def stop():
                os.kill(self.proc.pid, STOP)
                out.append(self.proc.communicate(timeout=20)[0])
            self.cut_join(delay, stop)
            self.assertIn(b"Server stopped cleanly", out[0])
            self.assertEqual(self.proc.returncode, 0)
            self.assertEqual(self.temps(), [])
            self.proc = None
            self.start()
            self.finish()
        print("\n  join cut by a stop:", self.answers, end=" ")


def peak_mb(proc) -> int:
    if WIN:
        return peakrun._peak_nt(proc._handle)
    status = Path(f"/proc/{proc.pid}/status")
    if not status.exists():
        return 0
    for line in status.read_text().splitlines():
        if line.startswith("VmHWM"):
            return int(line.split()[1]) >> 10
    return 0


class Life(Base):
    def test_60_mb(self):
        o = Obj(noise(60 * MB, 7))
        start = time.time()
        self.assertFalse(self.pieces(o)[1]["stored"])
        self.upload(o)
        sent = time.time()
        self.assertEqual(self.join(o), (200, {"stored": True}))
        joined = time.time()
        status, _, head = self.get(o.sha)
        self.assertEqual(status, 200)
        status, _, tail = self.get(o.sha,
                                   rng=f"bytes={PIECE}-")
        self.assertEqual((status, tail), (206, head[PIECE:]))
        peak = peak_mb(self.proc)
        print(f"\n  {o.count} pieces {sent - start:.1f} s, "
              f"join {joined - sent:.1f} s, server peak "
              f"{peak} MB", end=" ")
        self.assertEqual(zlib.decompress(head), o.data)
        self.check(o)
        self.assertLess(peak, 60)


if __name__ == "__main__":
    unittest.main()
