"""
Tests of the browser login (Basic) to the web UI.
Run: python -m unittest discover -s tests
"""
import base64
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from srvutil import start_server  # noqa: E402
from vcsauth import token_hash  # noqa: E402

CLI = str(ROOT / "vcs-cli.py")
TOKEN = "writer-token"
SECRET = "legacy-secret"
CHALLENGE = 'Basic realm="vcs", charset="UTF-8"'


def basic(name, token):
    pair = f"{name}:{token}".encode("utf-8")
    return "Basic " + base64.b64encode(pair).decode("ascii")


def request(port, path, auth=None, method="GET"):
    """Return (status, WWW-Authenticate or None)."""
    conn = http.client.HTTPConnection("127.0.0.1", port,
                                      timeout=10)
    try:
        conn.request(method, path, headers={
            "Authorization": auth} if auth else {})
        resp = conn.getresponse()
        resp.read()
        return resp.status, resp.getheader("WWW-Authenticate")
    finally:
        conn.close()


class BrowserLogin(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        root = Path(cls.tmp.name)
        users = root / "users.json"
        users.write_text(json.dumps({"alice": {
            "token_sha256": token_hash(TOKEN),
            "role": "write"}}))
        cls.auth_args = ("-u", str(users), "-t", SECRET)
        cls.port = cls.serve(root / "store", *cls.auth_args)
        work = root / "work"
        work.mkdir()
        (work / "a.txt").write_text("a")
        url = f"http://127.0.0.1:{cls.port}/proj"
        env = dict(os.environ, VCS_TOKEN=TOKEN,
                   VCS_USER="alice")
        for args in (("init",), ("commit", "one"),
                     ("remote", url), ("push",)):
            subprocess.run([sys.executable, CLI, *args],
                           cwd=work, env=env, check=True,
                           capture_output=True)
        cls.head = (work / ".myvcs" / "HEAD").read_text().strip()

    @classmethod
    def serve(cls, store, *args):
        server, port = start_server(store, *args)
        cls.addClassCleanup(server.wait, 10)
        cls.addClassCleanup(server.terminate)  # runs first
        return port

    def serve_copy(self, name, *args):
        """Start another server on a copy of the storage."""
        store = Path(self.tmp.name) / name
        shutil.copytree(Path(self.tmp.name) / "store", store)
        return self.serve(store, *args)

    def status(self, auth, path="/repo/proj"):
        return request(self.port, path, auth)[0]

    def test_right_name_and_token(self):
        auth = basic("alice", TOKEN)
        for path in ("/repo/proj", "/history/proj?path=a.txt",
                     "/blob/proj?path=a.txt",
                     "/commit/proj/" + self.head,
                     "/snapshot/proj"):
            self.assertEqual(self.status(auth, path), 200, path)
        self.assertEqual(
            self.status("bAsIc " + auth.split()[1]), 200)
        self.assertEqual(
            self.status(basic("admin", SECRET)), 200)

    def test_rejected(self):
        for auth in (basic("bob", TOKEN), basic("admin", TOKEN),
                     basic("alice", SECRET),
                     basic("alice", "wrong"),
                     basic("alice", "")):
            self.assertEqual(
                request(self.port, "/repo/proj", auth),
                (401, CHALLENGE), auth)

    def test_malformed(self):
        def enc(data):
            return "Basic " + base64.b64encode(data).decode()

        for auth in ("Basic", "Basic !!!", "Basic abc",
                     "Basic \xe9\xe9\xe9\xe9",
                     enc(b"no-colon"), enc(b"\xff:\xfe")):
            self.assertEqual(self.status(auth), 401, auth)

    def test_challenge_on_pages_only(self):
        for path in ("/repo/proj", "/blob/proj", "/history/proj",
                     "/commit/proj/abc", "/snapshot/proj"):
            code, challenge = request(self.port, path)
            self.assertEqual(code, 401, path)
            self.assertEqual(challenge, CHALLENGE)
        for method, path in (("GET", "/proj/info"),
                             ("GET", "/repos"),
                             ("POST", "/proj/gc")):
            self.assertEqual(
                request(self.port, path, method=method),
                (401, None), path)

    def test_api_takes_no_basic(self):
        auth = basic("admin", SECRET)
        for method, path in (("GET", "/proj/info"),
                             ("POST", "/proj/gc")):
            self.assertEqual(
                request(self.port, path, auth, method),
                (401, None), path)

    def test_bearer_and_public_pages(self):
        for path in ("/repo/proj", "/proj/info", "/repos"):
            self.assertEqual(
                self.status("Bearer " + TOKEN, path), 200, path)
        for path in ("/", "/manual"):
            self.assertEqual(self.status(None, path), 200, path)

    def test_public_ui(self):
        port = self.serve_copy("public", *self.auth_args,
                               "--public-ui")
        self.assertEqual(request(port, "/repo/proj")[0], 200)
        self.assertEqual(request(port, "/proj/info"),
                         (401, None))

    def test_open_mode(self):
        port = self.serve_copy("open")
        for auth in (None, basic("anyone", "anything")):
            self.assertEqual(
                request(port, "/repo/proj", auth)[0], 200)


if __name__ == "__main__":
    unittest.main()
