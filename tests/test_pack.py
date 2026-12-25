"""
Push and pull of many objects in packs against a live
server: POST /objects keeps HEAD, packs are split by
VCS_PACK_MB, a rerun sends only what is missing, bad
objects are rejected; vcsstore.put() copies by blocks.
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
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import vcsrepo  # noqa: E402
import vcsstore  # noqa: E402
from srvutil import start_server  # noqa: E402

KB = 1 << 10


def read_obj(sha: str) -> bytes:
    return b"".join(vcsrepo.iter_object(sha))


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
            [sys.executable, str(ROOT / "vcs-cli.py"), *args],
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

    def test_fetch_in_batches(self):
        src = self.work("fb")
        self.vcs(src, "init")
        self.vcs(src, "remote", f"{self.base}/fb")
        for i in range(5):
            (src / f"f{i}").write_bytes(os.urandom(100))
        self.vcs(src, "commit", "-m", "m")
        self.vcs(src, "push")
        names = self.info("fb")["objects"]
        dst = self.work("fbd")
        cwd = os.getcwd()
        os.chdir(dst)
        try:
            vcsrepo.OBJECTS_DIR.mkdir(parents=True)
            with mock.patch.object(vcsrepo, "FETCH_BATCH", 2), \
                    mock.patch("builtins.print") as out:
                vcsrepo.fetch_objects(f"{self.base}/fb", names)
            self.assertEqual(sorted(vcsrepo.local_objects()),
                             sorted(names))
            self.assertIn("batch 4/4", str(out.call_args_list))
            with self.assertRaises(SystemExit):
                vcsrepo.fetch_objects(f"{self.base}/fb",
                                      ["0" * 64])
        finally:
            os.chdir(cwd)

    def test_store_packed_checks(self):
        d = self.work("sp")
        cwd = os.getcwd()
        os.chdir(d)
        try:
            vcsrepo.OBJECTS_DIR.mkdir(parents=True)
            sha, raw = obj(b"x" * 5000)
            with self.assertRaises(vcsrepo.CorruptObject):
                vcsrepo.store_packed(
                    sha, io.BytesIO(zlib.compress(b"y")))
            self.assertEqual(list(vcsrepo.OBJECTS_DIR.iterdir()),
                             [])
            vcsrepo.store_packed(sha, io.BytesIO(raw))
            self.assertEqual(read_obj(sha), b"x" * 5000)
        finally:
            os.chdir(cwd)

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
        src = self.work("old")
        cwd = os.getcwd()
        os.chdir(src)
        try:
            vcsrepo.OBJECTS_DIR.mkdir(parents=True)
            blob = vcsrepo.hash_and_store(b"x")
            info = {"head": "", "objects": [blob]}
            err = urllib.error.HTTPError("u", 404, "nf", {},
                                         None)
            with mock.patch.object(vcsrepo, "post",
                                   side_effect=err), \
                    mock.patch.object(vcsrepo, "remote_info",
                                      return_value=info):
                self.assertEqual(vcsrepo.to_pull("r", "h"), [])
                info["objects"] = [blob, "1" * 64]
                self.assertEqual(vcsrepo.to_pull("r", "h"),
                                 ["1" * 64])
        finally:
            os.chdir(cwd)

    def test_push_needs_all_blobs(self):
        blob, _ = obj(b"never sent")
        t, traw = obj(json.dumps({"f": blob}).encode())
        c, craw = obj(json.dumps(
            {"tree": t, "parent": "", "author": "u",
             "message": "m"}).encode())
        self.assertEqual(self.post(
            "holes", "push", pack({t: traw, c: craw}, c)), 400)
        self.assertEqual(self.info("holes")["head"], "")


class Put(unittest.TestCase):
    def test_copy_by_blocks(self):
        with tempfile.TemporaryDirectory() as d:
            data = os.urandom(3 << 20)
            sha, raw = obj(data)
            src = Path(d) / "src.zip"
            vcsstore.rewrite(src, [(sha, raw)], "h1")
            dst = Path(d) / "dst.zip"
            vcsstore.rewrite(dst, vcsstore.read_objects(
                src, [sha]), "h2")
            vcsstore.append(dst, [("0" * 64, b"x")], "h3")
            with zipfile.ZipFile(dst) as zf:
                self.assertEqual(zf.read("objects/" + sha), raw)
                self.assertEqual(vcsstore.read_head(zf), "h3")
                self.assertIsNone(zf.testzip())


if __name__ == "__main__":
    unittest.main()
