"""
End-to-end multi-user test: a live vcs-server with a
users file and two clients (alice, bob) plus a reader.
Run: python3 -m unittest discover -s tests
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

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from vcsauth import token_hash  # noqa: E402
from srvutil import start_server  # noqa: E402

TOKENS = {"alice": "tA", "bob": "tB", "carol": "tC",
          "root": "tR"}
ROLES = {"alice": "write", "bob": "write", "carol": "read",
         "root": "admin"}


class MultiUser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        users = {n: {"token_sha256": token_hash(t),
                     "role": ROLES[n]}
                 for n, t in TOKENS.items()}
        (cls.dir / "users.json").write_text(json.dumps(users))
        cls.server, cls.port = start_server(
            cls.dir / "store", "-u", str(cls.dir / "users.json"))
        cls.url = f"http://127.0.0.1:{cls.port}/proj"

    @classmethod
    def tearDownClass(cls):
        cls.server.terminate()
        cls.server.wait(10)
        cls.tmp.cleanup()

    def vcs(self, who, *args, ok=True, as_user=None,
            cwd=None):
        env = dict(os.environ, VCS_TOKEN=TOKENS[who],
                   VCS_USER=as_user or who)
        r = subprocess.run(
            [sys.executable, str(ROOT / "vcs-cli.py"), *args],
            cwd=cwd or self.dir / who, env=env,
            capture_output=True, text=True)
        out = r.stdout + r.stderr
        if ok is not None:
            self.assertEqual(r.returncode == 0, ok, out)
        return out

    def write(self, who, name, text):
        (self.dir / who / name).write_text(text)

    def read(self, who, name):
        return (self.dir / who / name).read_text()

    def commit(self, who, msg):
        self.vcs(who, "commit", "-m", msg)

    def remote_head(self):
        req = urllib.request.Request(
            f"{self.url}/info",
            headers={"Authorization": "Bearer tR"})
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read())

    def post(self, path, body):
        req = urllib.request.Request(
            f"{self.url}/{path}", data=body, method="POST",
            headers={"Authorization": "Bearer tR"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status
        except urllib.error.HTTPError as e:
            e.close()
            return e.code

    def test_bad_json(self):
        for path, body in (("fetch", b"{bad"),
                           ("fetch", b"[1]"),
                           ("fetch", b'{"objects": 5}'),
                           ("gc", b'{"keep": "x"}'),
                           ("gc", b'{"keep": -1}')):
            self.assertEqual(self.post(path, body), 400,
                             (path, body))

    def test_flow(self):
        lines = "".join(f"{i}\n" for i in range(1, 11))
        (self.dir / "alice").mkdir()
        self.vcs("alice", "init")
        self.vcs("alice", "remote", self.url)
        self.write("alice", "a.txt", lines)
        self.commit("alice", "init")
        self.vcs("alice", "push")
        self.vcs("bob", "clone", self.url, "bob",
                 cwd=self.dir)
        self.assertEqual(self.read("bob", "a.txt"), lines)

        # CLI argument errors exit non-zero
        self.vcs("bob", "clone", self.url, "bob",
                 cwd=self.dir, ok=False)
        self.assertIn("-m needs", self.vcs(
            "alice", "commit", "-m", ok=False))
        self.assertIn("must be a number", self.vcs(
            "alice", "gc", "abc", ok=False))

        # disjoint edits: bob's pull rebases
        self.write("alice", "a.txt",
                   lines.replace("2\n", "two\n", 1))
        self.commit("alice", "alice edit")
        self.vcs("alice", "push")
        self.write("bob", "a.txt",
                   lines.replace("9\n", "nine\n"))
        self.commit("bob", "bob edit")
        orig_bob = (self.dir / "bob/.myvcs/HEAD").read_text()
        out = self.vcs("bob", "push", ok=False)
        self.assertIn("vcs pull", out)
        self.vcs("bob", "pull")
        merged = self.read("bob", "a.txt")
        self.assertIn("two\n", merged)
        self.assertIn("nine\n", merged)
        self.vcs("bob", "push")
        info = self.remote_head()
        self.assertNotIn(orig_bob, info["objects"])
        self.vcs("alice", "pull")
        self.assertEqual(self.read("alice", "a.txt"), merged)
        log = self.vcs("alice", "log")
        self.assertIn("| bob |", log)
        self.assertIn("| alice |", log)
        log = self.vcs("alice", "log", "--oneline")
        self.assertTrue(log.splitlines()[0].endswith(" init"))
        log = self.vcs("alice", "log", "--oneline",
                       "--reverse")
        self.assertTrue(log.splitlines()[-1].endswith(" init"))

        # conflict, abort, then resolve
        self.write("alice", "a.txt",
                   merged.replace("5\n", "five-A\n"))
        self.commit("alice", "A5")
        self.vcs("alice", "push")
        self.write("bob", "a.txt",
                   merged.replace("5\n", "five-B\n"))
        self.commit("bob", "B5")
        bob_head = (self.dir / "bob/.myvcs/HEAD").read_text()
        out = self.vcs("bob", "pull", ok=False)
        self.assertIn("Conflict", out)
        self.assertIn("<<<<<<< remote",
                      self.read("bob", "a.txt"))
        self.vcs("bob", "commit", "-m", "x", ok=False)
        self.vcs("bob", "pull", "--abort")
        self.assertEqual(
            (self.dir / "bob/.myvcs/HEAD").read_text(),
            bob_head)
        self.assertIn("five-B", self.read("bob", "a.txt"))
        self.vcs("bob", "pull", ok=False)
        self.vcs("bob", "pull", "--continue", ok=False)
        self.write("bob", "a.txt",
                   merged.replace("5\n", "five-AB\n"))
        self.vcs("bob", "pull", "--continue")
        self.vcs("bob", "push")
        self.vcs("alice", "pull")
        self.assertIn("five-AB", self.read("alice", "a.txt"))

        # dirty workspace protection
        self.write("bob", "a.txt", "dirty\n")
        self.vcs("bob", "pull", ok=False)
        self.vcs("bob", "undo", ok=False)
        self.vcs("bob", "gc", ok=False)
        self.assertEqual(self.read("bob", "a.txt"), "dirty\n")
        self.vcs("bob", "reset", "--hard")

        # roles and author check
        self.write("bob", "b.txt", "b\n")
        self.vcs("bob", "commit", "-m", "fake",
                 as_user="alice")
        out = self.vcs("bob", "push", ok=False)
        self.assertIn("403", out)
        self.vcs("bob", "undo")
        self.vcs("carol", "clone", self.url, "carol",
                 cwd=self.dir)
        self.write("carol", "c.txt", "c\n")
        self.commit("carol", "reader")
        self.assertIn("403", self.vcs("carol", "push",
                                      ok=False))
        self.assertIn("403", self.vcs("bob", "gc", ok=False))
        self.assertIn("not on the server",
                      self.vcs("carol", "gc", ok=False))

        # admin gc keeps only the last commit
        before = len(self.remote_head()["objects"])
        self.vcs("root", "clone", self.url, "root",
                 cwd=self.dir)
        old = self.vcs("root", "log", "--oneline",
                       "--reverse").splitlines()[1].split()[0]
        self.vcs("root", "tag", "old", old)
        out = self.vcs("root", "gc", "1")
        self.assertIn("Removed tag old", out)
        info = self.remote_head()
        self.assertLess(len(info["objects"]), before)
        self.vcs("root", "clone", self.url, "root2",
                 cwd=self.dir)
        self.assertEqual(self.read("root2", "a.txt"),
                         self.read("root", "a.txt"))
        self.assertEqual(
            self.vcs("root", "log", "--oneline").count("\n"),
            1)

    def push_pack(self, objects, head):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("HEAD", head)
            for name, raw in objects.items():
                zf.writestr("objects/" + name, raw)
        return self.post("push", buf.getvalue())

    def test_reject_unsafe(self):
        def obj(data):
            return hashlib.sha256(data).hexdigest(), \
                zlib.compress(data)
        blob, braw = obj(b"x")
        parent = self.remote_head()["head"]
        self.assertEqual(self.push_pack(
            {"../../evil": braw}, ""), 400)
        self.assertEqual(self.push_pack(
            {"0" * 64: braw}, ""), 400)
        for path in ("../x", "/x", "C:/x", ".myvcs/HEAD",
                     "a\\..\\..\\x"):
            tree, traw = obj(json.dumps({path: blob}).encode())
            c, craw = obj(json.dumps(
                {"tree": tree, "parent": parent,
                 "author": "root",
                 "message": "m"}).encode())
            self.assertEqual(self.push_pack(
                {blob: braw, tree: traw, c: craw}, c), 400,
                path)

    def test_web_ui(self):
        if not self.remote_head()["head"]:
            self.skipTest("repo is empty (run with test_flow)")
        for path in ("/", "/repo/proj"):
            req = urllib.request.Request(
                f"http://127.0.0.1:{self.port}{path}",
                headers={"Authorization": "Bearer tR"})
            with urllib.request.urlopen(req) as r:
                page = r.read().decode("utf-8")
            self.assertIn('class="copy-btn"', page, path)
        self.assertIn("<th>Size</th><th>Date</th>", page)
        self.assertRegex(page, r'meta-col">\d+(\.\d)? K?B<')
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/blob/proj?path=a.txt",
            headers={"Authorization": "Bearer tR"})
        with urllib.request.urlopen(req) as r:
            page = r.read().decode("utf-8")
        self.assertIn("History (last 16 changes)", page)
        self.assertIn("<th>Message</th>", page)
        self.assertIn("Commits 1&ndash;", self.page(
            "/history/proj?path=a.txt&page=99"))
        self.assertEqual(self.page("/history/proj?path=nope"),
                         404)
        head = self.remote_head()["head"]
        page = self.page(f"/commit/proj/{head}")
        self.assertIn('<pre class="diff">', page)
        self.assertIn(f'href="/commit/proj/', self.page(
            "/repo/proj"))
        for bad in ("x" * 64, "0" * 64):
            self.assertEqual(self.page(f"/commit/proj/{bad}"),
                             404, bad)
        # 'commit' is a reserved repo name, not a page here
        self.assertEqual(self.page("/commit/proj/../../etc"), 400)

    def page(self, path):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            headers={"Authorization": "Bearer tR"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            e.close()
            return e.code


if __name__ == "__main__":
    unittest.main()
