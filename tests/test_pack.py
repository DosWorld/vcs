"""
Push and pull of many objects in packs against a live
server: POST /objects keeps HEAD, packs are split by
VCS_PACK_MB, a rerun sends only what is missing, bad
objects are rejected on both sides; a server without
/missing and /since is still served.
Run: python -m unittest discover -s tests
"""
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
import zipfile
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from srvutil import start_proxy, start_server  # noqa: E402
from clicmd import client  # noqa: E402

KB = 1 << 10


def pack(objs: dict, head=None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        if head is not None:
            zf.writestr("HEAD", head)
        for sha, raw in objs.items():
            zf.writestr("objects/" + sha, raw)
    return buf.getvalue()


def obj(data: bytes):
    return hashlib.sha256(data).hexdigest(), zlib.compress(data)


def spoil_first(path, status, body):
    """A /fetch answer whose first object holds other
    data."""
    if not path.endswith("/fetch"):
        return status, body, None
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        items = [(i.filename, z.read(i)) for i in z.infolist()]
    items[0] = (items[0][0], zlib.compress(b"other data"))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, raw in items:
            z.writestr(name, raw)
    return status, out.getvalue(), None


def old_server(path, status, body):
    """A server from before /missing and /since."""
    if path.endswith(("/missing", "/since")):
        return 404, b"Not found", None
    return status, body, None


class Packs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.server, port = start_server(cls.dir / "store")
        cls.base = f"http://127.0.0.1:{port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.terminate()
        cls.server.wait(10)
        cls.tmp.cleanup()

    def vcs(self, cwd, *args, pack_mb="1"):
        env = dict(os.environ, VCS_PACK_MB=pack_mb,
                   VCS_USER="u")
        r = subprocess.run(
            [*client(), *args],
            cwd=cwd, env=env, capture_output=True, text=True)
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        return out

    def info(self, repo):
        with urllib.request.urlopen(
                f"{self.base}/{repo}/info") as r:
            return json.loads(r.read())

    def post(self, repo, path, body):
        req = urllib.request.Request(
            f"{self.base}/{repo}/{path}", data=body,
            method="POST")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status
        except urllib.error.HTTPError as e:
            e.close()
            return e.code

    def work(self, name):
        d = self.dir / name
        d.mkdir()
        return d

    def test_push_in_packs_and_clone(self):
        src = self.work("src")
        self.vcs(src, "init")
        self.vcs(src, "remote", f"{self.base}/big")
        files = {f"f{i}.bin": os.urandom(400 * KB)
                 for i in range(6)}
        for name, data in files.items():
            (src / name).write_bytes(data)
        self.vcs(src, "commit", "-m", "big")
        out = self.vcs(src, "push")
        self.assertIn("pack 1/", out)
        self.assertIn("Push complete: 8 objects", out)
        out = self.vcs(self.dir, "clone", f"{self.base}/big",
                       "dst")
        for name, data in files.items():
            self.assertEqual(
                (self.dir / "dst" / name).read_bytes(), data)
        out = self.vcs(src, "push")
        self.assertIn("Everything up to date.", out)  # task 115

    def test_objects_keep_head_and_resume(self):
        src = self.work("res")
        self.vcs(src, "init")
        self.vcs(src, "remote", f"{self.base}/res")
        (src / "a").write_bytes(b"a" * 10)
        (src / "b").write_bytes(b"b" * 10)
        self.vcs(src, "commit", "-m", "one")
        blob = hashlib.sha256(b"a" * 10).hexdigest()
        raw = (src / ".myvcs" / "objects" / blob[:2] / blob
               ).read_bytes()
        self.assertEqual(self.post(
            "res", "objects", pack({blob: raw})), 200)
        info = self.info("res")
        self.assertEqual(info["head"], "")
        self.assertEqual(info["objects"], [blob])
        out = self.vcs(src, "push")
        self.assertIn("Push complete: 3 objects", out)

    def test_bad_object_rejected(self):
        sha, _ = obj(b"real")
        self.assertEqual(self.post(
            "bad", "objects",
            pack({sha: zlib.compress(b"fake")})), 400)
        self.assertEqual(self.post(
            "bad", "objects", pack({sha: b"not zlib"})), 400)
        self.assertEqual(self.info("bad")["objects"], [])

    def pushed(self, repo, count=2):
        """A working copy with count files, pushed."""
        src = self.work(repo)
        self.vcs(src, "init")
        self.vcs(src, "remote", f"{self.base}/{repo}")
        for i in range(count):
            (src / f"f{i}").write_text(f"data {i}")
        self.vcs(src, "commit", "-m", "m")
        self.vcs(src, "push")
        return src

    def test_fetch_in_batches(self):
        self.pushed("fb", 1001)  # 1003 objects
        out = self.vcs(self.dir, "clone", f"{self.base}/fb",
                       "fbd")
        self.assertIn("batch 5/5", out)
        self.assertEqual(
            (self.dir / "fbd" / "f1000").read_text(), "data 1000")

    def test_fetched_object_checked(self):
        self.pushed("sp")
        url, _ = start_proxy(self, self.base, spoil_first)
        r = subprocess.run(
            [*client(), "clone", f"{url}/sp", "spd"],
            cwd=self.dir, capture_output=True, text=True,
            timeout=60)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("damaged", r.stdout)
        dst = self.dir / "spd"  # the failed clone is undone
        self.assertEqual(
            list(dst.iterdir()) if dst.exists() else [], [])

    def test_negotiation(self):
        src = self.work("neg")
        self.vcs(src, "init")
        self.vcs(src, "remote", f"{self.base}/neg")
        (src / "a").write_bytes(b"v1")
        (src / "b").write_bytes(b"b")
        self.vcs(src, "commit", "-m", "1")
        self.vcs(src, "push")
        self.vcs(self.dir, "clone", f"{self.base}/neg", "negc")
        (src / "a").write_bytes(b"v2")
        self.vcs(src, "commit", "-m", "2")
        (src / "a").write_bytes(b"v1")  # tree of commit 1
        self.vcs(src, "commit", "-m", "3")
        out = self.vcs(src, "push")
        self.assertIn("Push complete: 4 objects", out)
        out = self.vcs(self.dir / "negc", "pull")
        self.assertIn("Fetched 4 objects", out)
        with urllib.request.urlopen(
                f"{self.base}/neg/info?objects=0") as r:
            self.assertEqual(sorted(json.loads(r.read())),
                             ["head"])

    def test_old_server_fallback(self):
        src = self.pushed("old")
        url, seen = start_proxy(self, self.base, old_server)
        self.vcs(self.dir, "clone", f"{url}/old", "olddst")
        self.vcs(src, "remote", f"{url}/old")
        (src / "f0").write_text("new")
        self.vcs(src, "commit", "-m", "2")
        out = self.vcs(src, "push")
        self.assertIn("Push complete: 3 objects", out)
        out = self.vcs(self.dir / "olddst", "pull")
        self.assertIn("Fetched 3 objects", out)
        self.assertIn("/old/missing", seen)
        self.assertIn("/old/since", seen)

    def test_push_needs_all_blobs(self):
        blob, _ = obj(b"never sent")
        t, traw = obj(json.dumps({"f": blob}).encode())
        c, craw = obj(json.dumps(
            {"tree": t, "parent": "", "author": "u",
             "message": "m"}).encode())
        self.assertEqual(self.post(
            "holes", "push", pack({t: traw, c: craw}, c)), 400)
        self.assertEqual(self.info("holes")["head"], "")


if __name__ == "__main__":
    unittest.main()
