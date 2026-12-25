"""
vcs-server answers to crafted pushes, sent over raw
sockets: error status lines (task 87), repo names
that differ in case (88), TLS handshakes (89), commit trees (90),
force push roles (98), damaged archives (94),
limits (95).
"""
import hashlib
import io
import json
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import vcsauth  # noqa: E402
import vcsops  # noqa: E402
import vcsvalid  # noqa: E402
from srvutil import start_server  # noqa: E402


def obj(data: bytes) -> tuple[str, bytes]:
    """(sha, zlib bytes) of an object."""
    return hashlib.sha256(data).hexdigest(), zlib.compress(data)


def commit(tree: str, author: str = "alice",
           parent: str = "", msg: str = "m"):
    return obj(json.dumps({
        "tree": tree, "parent": parent, "message": msg,
        "author": author, "timestamp": "t"}).encode())


def tree(files: dict) -> tuple[str, bytes]:
    return obj(json.dumps(files).encode())


def pack(objs, head=None, extra=()) -> bytes:
    """A push body: objects, then extra (name, bytes)
    entries, then HEAD."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for sha, raw in objs:
            z.writestr("objects/" + sha, raw)
        for name, raw in extra:
            z.writestr(name, raw)
        if head is not None:
            z.writestr("HEAD", head)
    return buf.getvalue()


class Server(unittest.TestCase):
    """One server with users alice (write) and root
    (admin) for the whole class."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.tok = {}
        users = {}
        for name, role in (("alice", "write"),
                           ("root", "admin")):
            tok, digest = vcsauth.gen_token()
            cls.tok[name] = tok
            users[name] = {"token_sha256": digest,
                           "role": role}
        (root / "users.json").write_text(json.dumps(users))
        cls.store = root / "st"
        cls.proc, cls.port = start_server(
            cls.store, "-u", str(root / "users.json"))

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait()
        cls.tmp.cleanup()

    def post(self, path: str, body: bytes,
             user: str = "alice") -> tuple[bytes, bytes]:
        """(header block, body) of a raw POST answer."""
        with socket.create_connection(
                ("127.0.0.1", self.port), 10) as s:
            s.sendall((
                f"POST {path} HTTP/1.0\r\n"
                f"Authorization: Bearer {self.tok[user]}\r\n"
                f"Content-Length: {len(body)}\r\n\r\n"
            ).encode() + body)
            out = b""
            while chunk := s.recv(65536):
                out += chunk
        head, _, data = out.partition(b"\r\n\r\n")
        return head, data


class ErrorAnswers(Server):
    def test_crlf_in_object_name(self):
        head, body = self.post("/a/push", pack([], extra=[
            ("objects/x\r\nX-Injected: yes", b"z")]))
        lines = head.split(b"\r\n")
        self.assertEqual(lines[0], b"HTTP/1.0 400 Bad Request")
        self.assertFalse(any(ln.startswith(b"X-Injected")
                             for ln in lines))
        self.assertIn(b"Invalid object", body)

    def test_non_latin1_detail(self):
        blob = obj(b"1")
        t = tree({"\u0424\u0430\u0439\u043b": blob[0],
                  "\u0444\u0430\u0439\u043b": blob[0]})
        c = commit(t[0])
        head, body = self.post("/b/push",
                               pack([blob, t, c], c[0]))
        self.assertTrue(head.startswith(b"HTTP/1.0 400 "))
        self.assertIn(b"text/plain; charset=utf-8", head)
        text = body.decode("utf-8")
        self.assertIn("\u0424\u0430\u0439\u043b", text)
        self.assertIn("letter case", text)

    def test_tree_is_a_blob(self):
        blob = obj(b"not a tree")
        c = commit(blob[0])
        head, body = self.post("/c/push", pack([blob, c], c[0]))
        self.assertTrue(head.startswith(b"HTTP/1.0 400 "), head)
        self.assertIn(b"is not a tree", body)

    def test_force_needs_admin(self):
        blob = obj(b"f")
        t = tree({"f.txt": blob[0]})
        one = commit(t[0], msg="one")
        two = commit(t[0], msg="two", parent=one[0])
        other = commit(t[0], msg="other")
        ok = b"HTTP/1.0 200 "
        self.assertTrue(self.post(
            "/f/push", pack([blob, t, one], one[0]))[0]
            .startswith(ok))
        # fast-forward: force=1 is harmless for 'write'
        self.assertTrue(self.post(
            "/f/push?force=1", pack([two], two[0]))[0]
            .startswith(ok))
        head, body = self.post(
            "/f/push?force=1", pack([other], other[0]))
        self.assertTrue(head.startswith(b"HTTP/1.0 403 "), head)
        self.assertIn(b"'admin' role", body)
        head, _ = self.post("/f/push?force=1",
                            pack([], ""), "root")
        self.assertTrue(head.startswith(ok), head)

    def test_empty_tree_is_a_tree(self):
        t = tree({})
        c = commit(t[0])
        head, _ = self.post("/e/push", pack([t, c], c[0]))
        self.assertTrue(head.startswith(b"HTTP/1.0 200 "), head)


@unittest.skipUnless(vcsvalid.CASE_INSENSITIVE,
                     "file names differ in case here")
class CaseFold(Server):
    """Task 88: Foo and foo are one file, one lock."""

    def test_one_lock(self):
        self.assertIs(vcsops.repo_lock("Foo"),
                      vcsops.repo_lock("foo"))

    def test_parallel_pushes_keep_all(self):
        packs = [pack([obj(f"{i}-{j}".encode())
                       for j in range(50)])
                 for i in range(16)]
        names = ("Foo", "foo", "FOO", "fOo")

        def send(i):
            head, _ = self.post(f"/{names[i % 4]}/objects",
                                packs[i])
            return head.split(b"\r\n")[0]
        with ThreadPoolExecutor(8) as ex:
            codes = list(ex.map(send, range(len(packs))))
        self.assertTrue(all(c.endswith(b"200 OK")
                            for c in codes), codes)
        with socket.create_connection(
                ("127.0.0.1", self.port), 10) as s:
            s.sendall((
                "GET /foo/info HTTP/1.0\r\nAuthorization: "
                f"Bearer {self.tok['alice']}\r\n\r\n").encode())
            out = b""
            while chunk := s.recv(65536):
                out += chunk
        info = json.loads(out.partition(b"\r\n\r\n")[2])
        self.assertEqual(len(info["objects"]), 16 * 50)


class Damaged(Server):
    """Task 94: a ZIP whose directory is broken gives the
    'damaged' 500, without a traceback; /repos lists it
    as damaged and lists the others."""

    def get(self, path: str) -> tuple[bytes, bytes]:
        with socket.create_connection(
                ("127.0.0.1", self.port), 10) as s:
            s.sendall((
                f"GET {path} HTTP/1.0\r\n"
                f"Authorization: Bearer {self.tok['alice']}"
                "\r\n\r\n").encode())
            out = b""
            while chunk := s.recv(65536):
                out += chunk
        head, _, data = out.partition(b"\r\n\r\n")
        return head, data

    def test_damaged(self):
        self.store.mkdir(exist_ok=True)
        good = pack([obj(b"x")])
        (self.store / "fine.zip").write_bytes(good)
        start = good.index(b"PK\x01\x02")
        (self.store / "broken.zip").write_bytes(
            good[:start] + b"XX" + good[start + 2:])
        sha = obj(b"x")[0]
        for path, body in (("missing", {"objects": [sha]}),
                           ("since", {"have": []}),
                           ("fetch", {"objects": [sha]})):
            head, data = self.post(f"/broken/{path}",
                                   json.dumps(body).encode())
            self.assertTrue(head.startswith(b"HTTP/1.0 500"), head)
            self.assertIn(b"damaged", data, path)
            self.assertNotIn(b"Traceback", data)
        head, data = self.get(f"/broken/objects/{sha}")
        self.assertTrue(head.startswith(b"HTTP/1.0 500"), head)
        self.assertIn(b"damaged", data)
        head, data = self.get("/repos")
        self.assertTrue(head.startswith(b"HTTP/1.0 200"), head)
        repos = {r["name"]: r["head"]
                 for r in json.loads(data)["repos"]}
        self.assertEqual(repos["broken"], "damaged")
        self.assertEqual(repos["fine"], "empty")
        (self.store / "broken.zip").unlink()

    def test_spool_closed_on_error(self):
        closed = []

        def fill(spool):
            spool.write(b"x")
            closed.append(spool)
            raise zipfile.BadZipFile("bad")
        with self.assertRaises(zipfile.BadZipFile):
            vcsops.spooled(fill)
        self.assertTrue(closed[0].closed)
        self.assertIsNone(vcsops.spooled(lambda s: False))

class Limits(Server):
    """Task 95: a deflated pack entry and objects that
    unpack beyond --max-unpacked are refused with 413;
    connections over --max-conn get 503 at once."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        tok, digest = vcsauth.gen_token()
        cls.tok = {"alice": tok}
        (root / "users.json").write_text(json.dumps({
            "alice": {"token_sha256": digest,
                      "role": "write"}}))
        cls.store = root / "st"
        cls.proc, cls.port = start_server(
            cls.store, "-u", str(root / "users.json"),
            "--max-unpacked", "1", "--max-conn", "3")

    def code(self, body: bytes) -> bytes:
        return self.post("/lim/objects", body)[0] \
            .split(b"\r\n")[0]

    def test_deflated_bomb(self):
        sha, raw = obj(b"\0" * (8 << 20))
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("objects/" + sha, raw + bytes(1 << 20))
        self.assertIn(b" 413 ", self.code(buf.getvalue()))

    def test_unpacked_budget(self):
        self.assertIn(b" 413 ", self.code(
            pack([obj(b"\0" * (2 << 20))])))
        self.assertIn(b" 200 ", self.code(
            pack([obj(b"\0" * (512 << 10))])))

    def test_connection_cap(self):
        idle = [socket.create_connection(("127.0.0.1", self.port))
                for _ in range(3)]
        try:
            time.sleep(0.3)
            with socket.create_connection(
                    ("127.0.0.1", self.port), 5) as s:
                s.settimeout(5)
                first = s.recv(100)
            self.assertTrue(first.startswith(b"HTTP/1.0 503"),
                            first)
        finally:
            for c in idle:
                c.close()
        time.sleep(0.3)
        self.assertIn(b" 200 ", self.code(pack([obj(b"ok")])))

@unittest.skipUnless(shutil.which("openssl"), "no openssl")
class Tls(unittest.TestCase):
    """Task 89: a silent client or a plain HTTP request
    on the TLS port does not stop other requests."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        cert, key = d / "c.pem", d / "k.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048",
             "-nodes", "-keyout", str(key), "-out", str(cert),
             "-days", "1", "-subj", "/CN=localhost"],
            check=True, capture_output=True)
        cls.proc, cls.port = start_server(
            d / "st", "--cert", str(cert), "--key", str(key))

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait()
        cls.tmp.cleanup()

    def get(self) -> bytes:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with socket.create_connection(
                ("127.0.0.1", self.port), 5) as s, \
                ctx.wrap_socket(s) as t:
            t.sendall(b"GET /manual HTTP/1.0\r\n\r\n")
            return t.recv(15)

    def test_silent_client(self):
        with socket.create_connection(
                ("127.0.0.1", self.port)):
            self.assertEqual(self.get(), b"HTTP/1.0 200 OK")

    def test_plain_http(self):
        with socket.create_connection(
                ("127.0.0.1", self.port), 5) as s:
            s.sendall(b"GET / HTTP/1.0\r\n\r\n")
            try:
                s.recv(100)
            except ConnectionResetError:
                pass  # the server drops a non-TLS client
        self.assertEqual(self.get(), b"HTTP/1.0 200 OK")


if __name__ == "__main__":
    unittest.main()
