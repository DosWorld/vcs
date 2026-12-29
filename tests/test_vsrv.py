"""
The server binary: what the other server tests do not
cover (options, methods, bodies, TLS, temporary files,
stop, one server per storage), and answers to many
requests compared with those kept in vsrv.dat.
Run: python -m unittest tests.test_vsrv
"""
import base64
import io
import json
import os
import re
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixlib  # noqa: E402
from srvutil import free_port  # noqa: E402
from test_srv import commit, obj, pack, tree  # noqa: E402

WIN = os.name == "nt"
NOWINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
GROUP = subprocess.CREATE_NEW_PROCESS_GROUP if WIN else 0
STOP = signal.CTRL_BREAK_EVENT if WIN else signal.SIGTERM
EXE = fixlib.binary("VCS_SRV_BIN", "vcs-server")
gold = fixlib.Gold("vsrv")
TOKENS = {"reader": "tokR", "writer": "tokW", "root": "tokA"}
ROLES = {"reader": "read", "writer": "write",
         "root": "admin"}


def write_users(path: Path):
    path.write_text(json.dumps({
        name: {"token_sha256": fixlib.token_hash(tok),
               "role": ROLES[name]}
        for name, tok in TOKENS.items()}))


class Server:
    """A running server with its own store and temporary
    folder; output is kept in files."""

    def __init__(self, argv, work: Path, *extra, group=0):
        self.work = work
        self.tmp = work / "tmp"
        self.tmp.mkdir(parents=True, exist_ok=True)
        self.store = work / "store"
        self.port = free_port()
        self.out = work / "out.txt"
        self.err = work / "err.txt"
        env = dict(os.environ, TMP=str(self.tmp),
                   TEMP=str(self.tmp), TMPDIR=str(self.tmp),
                   PYTHONUNBUFFERED="1",
                   PYTHONIOENCODING="utf-8")
        with open(self.out, "wb") as out, \
                open(self.err, "wb") as err:
            self.proc = subprocess.Popen(
                [*argv, "-p", str(self.port),
                 "-b", "127.0.0.1", "-s", str(self.store),
                 *extra],
                stdin=subprocess.DEVNULL, stdout=out,
                stderr=err, env=env,
                creationflags=group or NOWINDOW)
        # "Press ... to stop." ends the banner
        for _ in range(400):
            if b"to stop." in self.out.read_bytes() or \
                    self.proc.poll() is not None:
                return
            time.sleep(0.025)

    def close(self):
        self.proc.kill()
        self.proc.wait(10)

    def private(self) -> Path:
        """The temporary folder named in server.run."""
        return Path((self.store / "server.run")
                    .read_text(encoding="utf-8")
                    .split("\n")[0])

    def temps(self) -> list:
        """Everything below the temporary folder; only a
        running server's own folder does not count."""
        own = self.private() if self.proc.poll() is None \
            else None
        return sorted(p.name for p in self.tmp.rglob("*")
                      if p != own)

    def files(self) -> list:
        """The storage without the lock file, which stays;
        server.run belongs to a running server only."""
        skip = {"server.lock"}
        if self.proc.poll() is None:
            skip.add("server.run")
        return sorted(p.name for p in self.store.iterdir()
                      if p.name not in skip)


def parse(data: bytes):
    """(status, headers, body) of a raw answer."""
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.lower()] = value.strip()
    status = int(lines[0].split()[1]) if lines[0] else 0
    return status, headers, body


def exchange(port: int, data: bytes, half=False) -> bytes:
    with socket.create_connection(("127.0.0.1", port),
                                  20) as s:
        s.sendall(data)
        if half:
            s.shutdown(socket.SHUT_WR)
        out = b""
        try:
            while chunk := s.recv(65536):
                out += chunk
        except ConnectionResetError:
            pass
    return out


def request(port, method, path, body=b"", auth=None,
            headers=(), length=None):
    """One HTTP/1.0 request with a fixed Host."""
    lines = [f"{method} {path} HTTP/1.0", "Host: h:1"]
    if auth:
        lines.append(f"Authorization: {auth}")
    if method == "POST":
        size = len(body) if length is None else length
        lines.append(f"Content-Length: {size}")
    lines.extend(headers)
    data = "\r\n".join(lines).encode("latin-1") + \
        b"\r\n\r\n" + body
    return parse(exchange(port, data))


def bearer(name):
    return f"Bearer {TOKENS[name]}"


def basic(name, token):
    return "Basic " + base64.b64encode(
        f"{name}:{token}".encode()).decode()


class Options(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def run_exe(self, *args, **kw):
        r = subprocess.run(
            [str(EXE), *args], capture_output=True,
            timeout=30, stdin=subprocess.DEVNULL,
            creationflags=NOWINDOW, cwd=self.dir, **kw)
        return (r.returncode, r.stdout.decode(),
                r.stderr.decode())

    def test_help(self):
        code, out, err = self.run_exe("-h")
        self.assertEqual((code, err), (0, ""))
        for text in ("default: 42000", "--storage", "--manual",
                     "--bind", "--token", "--users",
                     "--gen-token", "--no-author-check",
                     "--public-ui", "4096", "16384",
                     "default: 64", "--notify", "--cert",
                     "--key"):
            self.assertIn(text, out)

    def test_bad_usage(self):
        cases = (
            (["--bogus"], "unrecognized arguments: --bogus"),
            (["x", "y"], "unrecognized arguments: x y"),
            (["--p", "1"], "ambiguous option: --p could match "
             "--port, --public-ui"),
            (["--max", "1"], "ambiguous option"),
            (["-p"], "argument -p/--port: expected one "
             "argument"),
            (["-t", "-x"], "argument -t/--token: expected one "
             "argument"),
            (["-p", "x"], "invalid int value: 'x'"),
            (["-p", "65536"], "out of range"),
            (["-p", "-1"], "out of range"),
            (["--max-body", "-1"], "out of range"),
            (["--max-unpacked", "9999999999999"],
             "out of range"),
            (["--max-conn", "99999999999999999999"],
             "invalid int value"),
            (["--public-ui=1"], "ignored explicit argument"),
            (["--cert", "c"], "--cert and --key"),
            (["--key", "k"], "--cert and --key"),
        )
        for args, text in cases:
            with self.subTest(args):
                code, out, err = self.run_exe(*args)
                self.assertEqual((code, out), (2, ""), err)
                self.assertIn("vcs-server: error: ", err)
                self.assertIn(text, err)

    def test_forms(self):
        """Every way to write an option, checked by the
        port that is refused."""
        for args in (["--port", "70000"], ["--port=70000"],
                     ["--po", "70000"], ["--po=70000"],
                     ["-p", "70000"], ["-p70000"],
                     ["-p=70000"]):
            with self.subTest(args):
                code, _, err = self.run_exe(*args)
                self.assertEqual(code, 2, err)
                self.assertIn("out of range: 70000", err)

    def test_gen_token(self):
        code, out, err = self.run_exe("--gen-t")
        self.assertEqual((code, err), (0, ""))
        first, second = out.split()[1], out.split()[3]
        self.assertEqual(fixlib.token_hash(first), second)
        self.assertEqual(len(first), 32)
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_bind_failure(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen()
            code, out, err = self.run_exe(
                "-b", "127.0.0.1",
                "-p", str(s.getsockname()[1]))
        self.assertEqual(code, 1, out)
        self.assertTrue(err.startswith("Error: "), err)
        self.assertEqual(out, "")

    def test_bad_users_file(self):
        (self.dir / "u.json").write_text("[1]")
        code, out, err = self.run_exe("-u", "u.json",
                                      "-p", "0")
        self.assertEqual(code, 1, out)
        self.assertIn("Error: cannot load users file: ", err)

    def test_bad_certificate(self):
        (self.dir / "c.pem").write_text("no")
        code, out, err = self.run_exe(
            "--cert", "c.pem", "--key", "c.pem",
            "-b", "127.0.0.1", "-p", str(free_port()))
        self.assertEqual((code, out), (1, ""), err)
        self.assertTrue(err.startswith("Error: "), err)

    def test_start_recovers_and_cleans(self):
        store = self.dir / "server_storage"
        store.mkdir()
        (store / "junk.tmp").write_bytes(b"x")
        server = Server([str(EXE)], self.dir / "w",
                        "-s", str(store))
        self.addCleanup(server.close)
        self.assertFalse((store / "junk.tmp").exists())


class Protocol(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.server = Server([str(EXE)], Path(tmp.name),
                            "--max-body", "1")
        cls.addClassCleanup(cls.server.close)
        cls.port = cls.server.port

    def test_methods(self):
        for method in ("PUT", "DELETE", "OPTIONS", "PATCH",
                       "HEAD"):
            status, headers, body = request(
                self.port, method, "/")
            self.assertEqual(status, 501, method)
            self.assertEqual(headers["connection"], "close")
            want = f"Unsupported method ('{method}')\n"
            self.assertEqual(int(headers["content-length"]),
                             len(want))
            self.assertEqual(
                body, b"" if method == "HEAD"
                else want.encode())

    def test_close_on_every_answer(self):
        """Also for HTTP/1.1, which would keep alive."""
        for path in ("/", "/repos", "/nope/x", "/x/info"):
            out = exchange(self.port, (
                f"GET {path} HTTP/1.1\r\nHost: h\r\n\r\n"
            ).encode())  # ends only if the server closes
            self.assertEqual(parse(out)[1]["connection"],
                             "close", path)

    def test_chunked(self):
        out = exchange(self.port, (
            b"POST /r/push HTTP/1.1\r\nHost: h\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n"
            b"0\r\n\r\n"))
        self.assertEqual(parse(out)[0], 411)

    def test_bad_length(self):
        out = exchange(self.port, (
            b"POST /r/push HTTP/1.0\r\n"
            b"Content-Length: x\r\n\r\n"))
        self.assertEqual(parse(out)[0], 400)

    def test_short_body(self):
        blob = obj(b"short")
        body = pack([blob])
        data = (f"POST /short/objects HTTP/1.0\r\n"
                f"Content-Length: {len(body) + 1}\r\n\r\n"
                ).encode() + body
        status, _, text = parse(exchange(self.port, data,
                                         half=True))
        self.assertEqual(status, 400, text)
        self.assertEqual(
            text, b"Request body is shorter than "
            b"Content-Length\n")
        self.assertNotIn("short.zip", self.server.files())
        self.assertEqual(self.server.temps(), [])

    def test_limits(self):
        for op, limit in (("push", 1 << 20),
                          ("fetch", 16 << 20)):
            status, _, body = request(
                self.port, "POST", f"/r/{op}",
                length=limit + 1)
            self.assertEqual(status, 413, op)
            self.assertEqual(
                body, b"Payload too large (max %d bytes)\n"
                % limit)

    def test_aborted_requests(self):
        """A client that goes away leaves no temporary
        file and no message."""
        blob = obj(os.urandom(900 << 10))
        status, _, _ = request(
            self.port, "POST", "/big/objects", pack([blob]))
        self.assertEqual(status, 200)
        for cut in (b"POST /big/push HTTP/1.0\r\n"
                    b"Content-Length: 500000\r\n\r\n" +
                    b"x" * 100000,
                    b"GET /big/objects/" +
                    blob[0].encode() + b" HTTP/1.0\r\n\r\n"):
            for _ in range(5):
                s = socket.socket()
                s.setsockopt(socket.SOL_SOCKET,
                             socket.SO_RCVBUF, 4096)
                s.connect(("127.0.0.1", self.port))
                s.sendall(cut)
                time.sleep(0.05)
                s.setsockopt(socket.SOL_SOCKET,
                             socket.SO_LINGER,
                             struct.pack("HH" if WIN else "ii",
                                         1, 0))
                s.close()  # reset
        for _ in range(100):
            if not self.server.temps():
                break
            time.sleep(0.05)
        self.assertEqual(self.server.temps(), [])
        self.assertEqual(self.server.err.read_bytes(), b"")
        self.assertEqual(
            request(self.port, "GET", "/repos")[0], 200)


@unittest.skipUnless(shutil.which("openssl"), "no openssl")
class Tls(unittest.TestCase):
    def test_no_http2(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        cert, key = d / "c.pem", d / "k.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048",
             "-nodes", "-keyout", str(key), "-out", str(cert),
             "-days", "1", "-subj", "/CN=localhost"],
            check=True, capture_output=True,
            creationflags=NOWINDOW)
        server = Server([str(EXE)], d / "w", "--cert",
                        str(cert), "--key", str(key))
        self.addCleanup(server.close)
        self.assertIn(b"TLS: ENABLED (%s)" % str(cert).encode(),
                      server.out.read_bytes())
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        ctx.set_alpn_protocols(["h2", "http/1.1"])
        with socket.create_connection(
                ("127.0.0.1", server.port), 10) as s, \
                ctx.wrap_socket(s) as t:
            self.assertNotEqual(t.selected_alpn_protocol(),
                                "h2")
            t.sendall(b"GET /repos HTTP/1.1\r\n"
                      b"Host: h\r\n\r\n")
            self.assertTrue(
                t.recv(20).startswith(b"HTTP/1.1 200"))


class Stop(unittest.TestCase):
    def start(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        server = Server([str(EXE)], Path(tmp.name),
                        group=GROUP or NOWINDOW)
        self.addCleanup(server.close)
        return server

    def stopped(self, server):
        self.assertEqual(server.proc.wait(20), 0)
        out = server.out.read_text()
        self.assertIn("shutting down server gracefully", out)
        self.assertTrue(
            out.rstrip().endswith("Server stopped cleanly."),
            out)
        self.assertEqual(server.temps(), [])
        self.assertEqual(server.err.read_bytes(), b"")

    def test_during_a_write(self):
        """The push being stored ends and is answered."""
        server = self.start()
        objs = [obj(os.urandom(32 << 20)) for _ in range(6)]
        body = pack(objs)
        del objs
        # apart: a slow machine must not copy it all first
        with socket.create_connection(
                ("127.0.0.1", server.port), 60) as s:
            s.sendall((
                f"POST /w/objects HTTP/1.0\r\n"
                f"Content-Length: {len(body)}\r\n\r\n"
            ).encode())
            s.sendall(body)
            end = time.monotonic() + 30
            while not (server.store.is_dir() and
                       server.files()):
                self.assertLess(time.monotonic(), end)
                time.sleep(0.001)
            os.kill(server.proc.pid, STOP)
            time.sleep(0.05)
            if server.proc.poll() is None:
                os.kill(server.proc.pid, STOP)
            out = b""
            while chunk := s.recv(65536):
                out += chunk
        status, _, text = parse(out)
        self.assertEqual(status, 200, text)
        self.assertEqual(json.loads(text)["uploaded"], 6)
        self.stopped(server)
        self.assertIn("Still stopping: 1 push/gc write(s) in "
                      "progress...", server.out.read_text())
        self.assertEqual(server.files(), ["w.zip"])
        with zipfile.ZipFile(server.store / "w.zip") as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(len(z.namelist()), 6)

    def test_during_an_upload(self):
        """A push not yet received is dropped, and its
        temporary file with it."""
        server = self.start()
        with socket.create_connection(
                ("127.0.0.1", server.port), 20) as s:
            s.sendall(b"POST /u/push HTTP/1.0\r\n"
                      b"Content-Length: 1000000\r\n\r\n" +
                      b"x" * 100000)
            for _ in range(100):
                if server.temps():
                    break
                time.sleep(0.05)
            self.assertTrue(server.temps())
            os.kill(server.proc.pid, STOP)
            self.stopped(server)
        self.assertEqual(server.files(), [])

    def test_with_an_upload_and_a_download(self):
        """Both are cut off; the folder goes with the body
        and the answer still open in it."""
        server = self.start()
        big = obj(os.urandom(32 << 20))
        status, _, _ = request(
            server.port, "POST", "/d/objects", pack([big]))
        self.assertEqual(status, 200)
        with socket.socket() as down, socket.create_connection(
                ("127.0.0.1", server.port), 20) as up:
            down.setsockopt(socket.SOL_SOCKET,
                            socket.SO_RCVBUF, 4096)
            down.connect(("127.0.0.1", server.port))
            down.sendall(b"GET /d/objects/" + big[0].encode()
                         + b" HTTP/1.0\r\n\r\n")
            self.assertTrue(down.recv(100))  # it is being sent
            up.sendall(b"POST /u/push HTTP/1.0\r\n"
                       b"Content-Length: 1000000\r\n\r\n" +
                       b"x" * 100000)
            for _ in range(200):
                if len(server.temps()) == 2:
                    break
                time.sleep(0.05)
            self.assertEqual(len(server.temps()), 2)
            os.kill(server.proc.pid, STOP)
            self.stopped(server)
        self.assertEqual(server.files(), ["d.zip"])


def contents(store: Path) -> dict:
    """Name -> bytes of the storage; the lock file of a
    running server cannot be read."""
    return {p.name: p.read_bytes() for p in store.iterdir()
            if p.name != "server.lock"}


def interrupted_push(store: Path) -> bytes:
    """A storage as in the middle of an append: r.zip, its
    journal and a temporary file. Returns the archive as
    it was before."""
    store.mkdir(parents=True, exist_ok=True)
    path = store / "r.zip"
    fixlib.write_zip(path, [obj(b"1")], "")
    old = path.read_bytes()
    with zipfile.ZipFile(path) as z:
        start = z.start_dir
    (store / "r.zip.journal").write_bytes(
        struct.pack("<Q", start) + old[start:])
    path.write_bytes(old[:start] + b"NEWDATA" * 100)
    (store / "w.tmp").write_bytes(b"live")
    return old


def link_folder(target: Path, link: Path):
    if WIN:
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


class Storage(unittest.TestCase):
    """One server per storage, and its temporary folder."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        self.store = self.dir / "store"
        self.tmp = self.dir / "tmp"
        self.tmp.mkdir()

    def start(self, **kw):
        server = Server([str(EXE)], self.dir, **kw)
        self.addCleanup(server.close)
        return server

    def refused(self, *args, port=None):
        """A start that must end with exit code 1; stderr."""
        env = dict(os.environ, TMP=str(self.tmp),
                   TEMP=str(self.tmp), TMPDIR=str(self.tmp))
        r = subprocess.run(
            [str(EXE), "-b", "127.0.0.1", "-s",
             str(self.store), "-p", str(port or free_port()),
             *args],
            capture_output=True, timeout=30, env=env,
            stdin=subprocess.DEVNULL, cwd=self.dir,
            creationflags=NOWINDOW)
        self.assertEqual((r.returncode, r.stdout), (1, b""),
                         r.stderr)
        return r.stderr.decode("utf-8")

    def test_second_start(self):
        first = self.start()
        interrupted_push(self.store)
        before = contents(self.store)
        temps = sorted(self.tmp.rglob("*"))
        for port in (first.port, free_port()):
            with self.subTest(port=port):
                self.assertEqual(
                    self.refused(port=port),
                    f"Error: storage {self.store} is in use "
                    "by another vcs-server\n")
                self.assertEqual(contents(self.store), before)
                self.assertEqual(
                    sorted(self.tmp.rglob("*")), temps)
        self.assertIsNone(first.proc.poll())

    def test_lock_free_after_a_kill(self):
        first = self.start()
        left = first.private()
        old = interrupted_push(self.store)
        first.close()
        self.assertTrue(left.is_dir())
        second = self.start()
        self.assertIsNone(second.proc.poll())
        self.assertIn("Recovered interrupted write: r.zip",
                      second.out.read_text())
        self.assertEqual((self.store / "r.zip").read_bytes(),
                         old)
        self.assertEqual(second.files(), ["r.zip"])
        self.assertFalse(left.exists())
        self.assertNotEqual(second.private(), left)
        self.assertEqual(second.temps(), [])

    def test_folder_of_a_killed_server(self):
        """With the body of a push in it."""
        first = self.start()
        with socket.create_connection(
                ("127.0.0.1", first.port), 20) as s:
            s.sendall(b"POST /u/push HTTP/1.0\r\n"
                      b"Content-Length: 1000000\r\n\r\n" +
                      b"x" * 100000)
            left = first.private()
            for _ in range(200):
                if first.temps():
                    break
                time.sleep(0.05)
            self.assertEqual(left.parent, self.tmp)
            self.assertTrue(left.name.startswith("vcs-srv-"))
            self.assertEqual(
                [p.parent for p in left.iterdir()], [left])
            first.close()
        second = self.start()
        self.assertFalse(left.exists())
        self.assertEqual(second.temps(), [])

    def test_port_taken(self):
        """By a program that takes no lock."""
        interrupted_push(self.store)
        before = contents(self.store)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen()
            err = self.refused(port=s.getsockname()[1])
        self.assertTrue(err.startswith("Error: listen tcp "),
                        err)
        self.assertEqual(contents(self.store), before)
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_nothing_touched(self):
        interrupted_push(self.store)
        before = contents(self.store)
        for args, code in ((["--gen-token"], 0), (["-h"], 0),
                           (["--cert", "c"], 2),
                           (["--bogus"], 2)):
            with self.subTest(args):
                r = subprocess.run(
                    [str(EXE), "-s", str(self.store), *args],
                    capture_output=True, timeout=30,
                    stdin=subprocess.DEVNULL, cwd=self.dir,
                    creationflags=NOWINDOW)
                self.assertEqual(r.returncode, code, r.stderr)
                self.assertEqual(contents(self.store), before)
                self.assertFalse(
                    (self.store / "server.lock").exists())

    def test_lock_cannot_be_made(self):
        interrupted_push(self.store)
        (self.store / "server.lock").mkdir()
        before = sorted(p.name for p in self.store.iterdir())
        err = self.refused()
        self.assertTrue(err.startswith("Error: open "), err)
        self.assertNotIn("in use", err)
        self.assertEqual(
            sorted(p.name for p in self.store.iterdir()),
            before)

    def test_error_exit_removes_the_folder(self):
        (self.dir / "u.json").write_text("[1]")
        (self.dir / "c.pem").write_text("no")
        for args in (["-u", "u.json"],
                     ["--cert", "c.pem", "--key", "c.pem"]):
            with self.subTest(args):
                err = self.refused(*args)
                self.assertTrue(err.startswith("Error: "), err)
                self.assertEqual(list(self.tmp.iterdir()), [])
                self.assertFalse(
                    (self.store / "server.run").exists())

    def test_server_run_that_names_no_folder_of_ours(self):
        """Relative, other name, link, file, garbage: nothing
        is removed."""
        kept = []
        for name in ("vcs-srv-rel", "other-1", "target"):
            (self.dir / name).mkdir()
            kept.append(self.dir / name / "keep")
        file = self.dir / "vcs-srv-file"
        kept.append(file)
        for p in kept:
            p.write_bytes(b"k")
        link = self.dir / "vcs-srv-link"
        link_folder(self.dir / "target", link)
        self.store.mkdir()
        # "vcs-srv-rel" is there from the current folder
        cwd = os.getcwd()
        os.chdir(self.dir)
        self.addCleanup(os.chdir, cwd)
        tail = f"\n{self.store}\n".encode()
        for text in (b"vcs-srv-rel", str(
                self.dir / "other-1").encode(),
                str(link).encode(), str(file).encode(),
                str(self.dir / "vcs-srv-none").encode(),
                b"\x00\xff\n\x01garbage", b""):
            with self.subTest(text):
                (self.store / "server.run").write_bytes(
                    text + tail)
                server = self.start()
                self.assertIsNone(server.proc.poll(),
                                  server.err.read_text())
                for p in kept:
                    self.assertEqual(p.read_bytes(), b"k", p)
                self.assertTrue(os.path.lexists(link))
                self.assertNotEqual(
                    server.private(), self.dir / "other-1")
                server.close()
        os.chdir(cwd)

    def test_copy_of_a_running_storage(self):
        """Its server.run names the folder of the original,
        which stays."""
        first = self.start()
        left = first.private()
        copy = self.dir / "copy" / "store"
        copy.mkdir(parents=True)
        shutil.copy(self.store / "server.run", copy)
        second = Server([str(EXE)], copy.parent)
        self.addCleanup(second.close)
        self.assertIsNone(second.proc.poll())
        self.assertNotEqual(second.private(), left)
        self.assertTrue(left.is_dir())


def bad_archives(store: Path):
    store.mkdir(parents=True)
    (store / "bad.zip").write_bytes(b"not a zip at all")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("objects/" + "0" * 64, b"x")
        z.writestr("objects/" + "1" * 64, b"y")
    data = bytearray(buf.getvalue())
    # the second entry: is_zipfile() of every Python
    # version still takes it for a ZIP
    pos = data.rfind(b"PK\x01\x02")
    data[pos:pos + 4] = b"XXXX"
    (store / "brk.zip").write_bytes(bytes(data))


class Answers(unittest.TestCase):
    """Requests in order; the answers are those kept in
    vsrv.dat."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name)
        write_users(root / "users.json")
        (root / "MANUAL.md").write_text(
            "# Manual\n\ntext *here*\n")
        bad_archives(root / "w" / "store")
        cls.server = Server(
            [str(EXE)], root / "w",
            "-u", str(root / "users.json"),
            "-m", str(root / "MANUAL.md"),
            "-t", "legacy", "--max-unpacked", "1")
        cls.addClassCleanup(cls.server.close)
        blob = obj(b"# Title\nline <b>\n")
        other = obj(b"two\n")
        t1 = tree({"README.md": blob[0],
                   "d/a b.txt": other[0]})
        c1 = commit(t1[0], "writer", msg="first")
        t2 = tree({"README.md": other[0]})
        c2 = commit(t2[0], "writer", c1[0], msg="second")
        cls.blob, cls.other = blob, other
        cls.c1, cls.c2 = c1, c2
        cls.first = pack([blob, other, t1, c1], c1[0])
        cls.second = pack([t2, c2], c2[0])
        for body in (cls.first, cls.second):
            status, _, text = request(
                cls.server.port, "POST", "/proj/push", body,
                bearer("writer"))
            assert status == 200, text

    def both(self, method, path, body=b"", auth=None,
             note=None):
        want = gold.of(self)
        got = self.answer(method, path, body, auth)
        self.assertEqual(got, want, (note, method, path, auth))
        return got

    def answer(self, method, path, body, auth):
        status, headers, data = request(
            self.server.port, method, path, body, auth)
        kind = headers.get("content-type", "")
        if kind == "application/zip":
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                data = [(i.filename, z.read(i))
                        for i in z.infolist()]
        return (status, kind, data,
                headers.get("www-authenticate"),
                headers.get("content-disposition"))

    def every(self, method, paths, body=b"", auth=None):
        for path in paths:
            with self.subTest(path):
                self.both(method, path, body, auth)

    def test_0_dashboard(self):
        """Without the broken archive."""
        store = self.server.store
        (store / "brk.zip").rename(store / "brk.hide")
        try:
            for path in ("/", "//"):
                for auth in (None, bearer("reader"),
                             basic("reader", "tokR")):
                    with self.subTest((path, auth)):
                        self.both("GET", path, auth=auth)
        finally:
            (store / "brk.hide").rename(store / "brk.zip")

    def test_1_web(self):
        h2 = self.c2[0]
        paths = [
            "/manual", "/repo/proj",
            "/repo/proj/", "/repo/proj?path=",
            "/repo/proj?path=d", "/repo/proj?path=d/",
            "/repo/proj?path=zz", "/repo/nope",
            "/repo/bad", "/repo/brk", "/repo/dir",
            "/repo/a..b", "/repo/repo", "/repo/%2e%2e",
            "/repo/x%20y", "/blob/proj",
            "/blob/proj?path=README.md",
            "/blob/proj?path=R%45ADME.md",
            "/blob/proj?path=&path=README.md",
            "/blob/proj?path=nope&path=README.md",
            "/blob/proj?path=d%2Fa+b.txt",
            "/blob/nope?path=a", "/blob/brk?path=a",
            "/commit/proj/" + h2,
            "/commit/proj/" + self.c1[0],
            "/commit/proj/" + "0" * 64,
            "/commit/proj/xyz", "/commit/nope/" + h2,
            "/history/proj?path=README.md",
            "/history/proj?path=README.md&page=9",
            "/history/proj?path=README.md&page=x",
            "/history/proj?path=nope", "/history/proj",
            "/snapshot/proj", "/snapshot/nope",
            "/snapshot/bad",
        ]
        self.every("GET", paths, auth=bearer("reader"))
        self.every("GET", paths[:6],
                   auth=basic("reader", "tokR"))

    def test_2_auth(self):
        auths = (
            None, "", "Bearer", "Bearer nope",
            "bearer tokR", "BEARER   tokR  ", "Bearer legacy",
            basic("reader", "tokR"), basic("writer", "tokR"),
            basic("admin", "legacy"), basic("x", "legacy"),
            "bAsIc " + basic("reader", "tokR").split()[1],
            "Basic !!!", "Basic " + base64.b64encode(
                b"nocolon").decode(), "Basic /w==",
            "Digest tokR",
        )
        for auth in auths:
            for path in ("/manual", "/repo/proj",
                         "/snapshot/proj", "/repos",
                         "/proj/info", "/repo",
                         "/repo/a..b"):
                with self.subTest((auth, path)):
                    self.both("GET", path, auth=auth)
            self.both("POST", "/proj/missing", b"{}", auth)
        for name in TOKENS:
            for op in ("fetch", "since", "missing", "gc"):
                with self.subTest((name, op)):
                    self.both("POST", f"/brk/{op}", b"[]",
                              bearer(name))

    def test_3_api_get(self):
        self.every("GET", [
            "/repos", "/repos/", "/proj/info",
            "/proj/info?objects=0",
            "/proj/info?objects=1",
            "/proj/info?objects=0&objects=0",
            "/proj/info?objects=", "/proj/info/extra",
            "/nope/info", "/nope/info?objects=0",
            "/bad/info", "/brk/info", "/dir/info",
            f"/proj/objects/{self.blob[0]}",
            f"/proj/objects/{'0' * 64}",
            f"/nope/objects/{self.blob[0]}",
            f"/brk/objects/{self.blob[0]}",
            "/proj/objects/abc", "/proj/objects",
            f"/proj/objects/{self.blob[0]}/x",
            "/proj", "/proj/nothing", "/a..b/info",
            "/repo", "/manual/x", "/commit/proj",
        ], auth=bearer("reader"))

    def test_4_api_post(self):
        sha, c1 = self.blob[0], self.c1[0]
        w = bearer("writer")
        bodies = {
            "missing": [
                b"", b"{}", b"[1]", b"null", b"{bad",
                b"\xff", b"\xef\xbb\xbf{}",
                b'{"objects": 5}', b'{"objects": null}',
                b'{"objects": [1]}',
                json.dumps({"objects": [sha, "x", sha, "y",
                                        "x"]}).encode(),
                '{"objects": ["\u0436\u007f<"]}'.encode()],
            "since": [
                b"{}", b'{"have": "x"}', b'{"head": 5}',
                b'{"head": null}', b'{"head": "zz"}',
                json.dumps({"head": self.c2[0]}).encode(),
                json.dumps({"head": self.c2[0],
                            "have": [c1]}).encode()],
            "fetch": [
                b"", b"{}", b'{"objects": 5}',
                json.dumps({"objects": [
                    self.other[0], sha, "x",
                    self.other[0]]}).encode()],
        }
        for op, cases in bodies.items():
            for body in cases:
                for repo in ("proj", "nope", "bad", "brk"):
                    with self.subTest((op, repo, body)):
                        self.both("POST", f"/{repo}/{op}",
                                  body, w)
        self.every("POST", [
            "/", "/proj", "/a..b/push", "/repo/push",
            "/proj/nothing"], b"{}", w)

    def test_5_push(self):
        blob, big = obj(b"new"), obj(b"\0" * (2 << 20))
        t = tree({"n": blob[0]})
        hole = tree({"n": "1" * 64})
        upper = tree({"a": blob[0], "A": blob[0]})
        side = commit(t[0], "writer", msg="side")
        alien = commit(t[0], "root", self.c2[0])
        nothead = commit(blob[0], "writer", self.c2[0])
        deflated = io.BytesIO()
        with zipfile.ZipFile(deflated, "w",
                             zipfile.ZIP_DEFLATED) as z:
            z.writestr("objects/" + blob[0],
                       bytes(1 << 20))
        cases = [
            b"", b"not a zip", pack([]),
            pack([], extra=[("objects/zz", b"x")]),
            pack([], extra=[("objects/" + "0" * 64,
                             zlib.compress(b"x"))]),
            pack([big]), deflated.getvalue(),
            pack([], "x" * 300), pack([], "f" * 64),
            pack([blob], blob[0]),
            pack([blob, t, side], side[0]),
            pack([hole, commit(hole[0], "writer",
                               self.c2[0])],
                 commit(hole[0], "writer", self.c2[0])[0]),
            pack([blob, upper, commit(upper[0], "writer",
                                      self.c2[0])],
                 commit(upper[0], "writer", self.c2[0])[0]),
            pack([blob, t, alien], alien[0]),
            pack([blob, nothead], nothead[0]),
        ]
        for i, body in enumerate(cases):
            for repo in ("proj", "new", "bad"):
                with self.subTest((i, repo)):
                    self.both("POST", f"/{repo}/push", body,
                              bearer("writer"), note=i)
        good = pack([blob, t, side], side[0])
        for path, who in (
                ("/proj/push?force=0", "writer"),
                ("/proj/push?force=1", "writer"),
                ("/proj/objects", "writer"),
                ("/proj/push?force=YeS", "root"),
                ("/proj/push", "root")):
            with self.subTest((path, who)):
                self.both("POST", path, good, bearer(who))
        self.both("GET", "/proj/info", auth=bearer("root"))
        self.both("GET", "/repos", auth=bearer("root"))

    def test_6_gc(self):
        a = bearer("root")
        for body in (b'{"keep": "x"}', b'{"keep": -1}',
                     b'{"keep": 1.5}', b'{"keep": 1e2}',
                     b'{"keep": true}', b'{"keep": null}',
                     b"[]", b"{}", b'{"keep": -0}',
                     b'{"keep": 99999999999999999999}',
                     b'{"keep": 1}'):
            for repo in ("proj", "nope", "bad", "brk"):
                with self.subTest((body, repo)):
                    self.both("POST", f"/{repo}/gc", body, a)
        self.both("GET", "/proj/info", auth=a)
        self.assertEqual(self.server.temps(), [])

    def test_7_broken_push(self):
        """A push to a damaged archive is the archive's
        fault, not the body's."""
        status, _, body = request(
            self.server.port, "POST", "/brk/push",
            self.first, bearer("root"))
        self.assertEqual(status, 500)
        self.assertIn(b"'brk.zip' is damaged", body)

    def test_8_folder(self):
        """A folder named as an archive."""
        (self.server.store / "dir.zip").mkdir()
        for path in ("/dir/info", "/repo/dir",
                     "/snapshot/dir"):
            with self.subTest(path):
                self.both("GET", path, auth=bearer("root"))
        status, _, body = request(
            self.server.port, "GET", "/repos",
            auth=bearer("root"))
        self.assertEqual(status, 200)
        self.assertIn(b'"dir", "head": "damaged"', body)

    def test_9_banner(self):
        # taken on Windows
        want = [line.replace("\\", os.sep)
                for line in gold.of(self)]
        self.assertEqual(self.banner(), want)

    def banner(self):
        server = self.server
        text = server.out.read_text()
        text = text.replace(str(server.port), "PORT")
        text = text.replace(
            str(server.store.resolve()), "STORE")
        text = text.replace(
            str(server.work.parent.resolve()), "ROOT")
        text = re.sub(r"\d+\.\d+\.\d+\.\d+", "IP", text)
        return [line for line in text.splitlines()
                if not line.startswith("users file")]


if __name__ == "__main__":
    unittest.main()
