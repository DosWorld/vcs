"""
Push notifications: a live vcs-server with --notify and
a fake ntfy server; unit tests of the pure parts.
Run: python3 -m unittest discover -s tests
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import vcsntfy  # noqa: E402
from vcsauth import token_hash  # noqa: E402
from srvutil import free_port, start_server  # noqa: E402


class FakeNtfy(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        size = int(self.headers["Content-Length"])
        body = json.loads(self.rfile.read(size))
        with self.server.lock:
            self.server.posts.append(
                (body, self.headers.get("Authorization")))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()


class Push(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.ntfy = HTTPServer(("127.0.0.1", 0), FakeNtfy)
        self.ntfy.posts = []
        self.ntfy.lock = threading.Lock()
        threading.Thread(target=self.ntfy.serve_forever,
                         args=(0.05,), daemon=True).start()
        self.addCleanup(self.ntfy.server_close)
        self.addCleanup(self.ntfy.shutdown)
        self.cfg = self.dir / "notify.json"
        self.stamp = time.time()
        users = self.dir / "users.json"
        users.write_text(json.dumps({"alice": {
            "token_sha256": token_hash("tA"),
            "role": "admin"}}))  # push --force (task 98)
        self.configure()
        server, self.port = start_server(
            self.dir / "store", "-u", str(users),
            "--notify", str(self.cfg))
        self.addCleanup(server.wait, 10)
        self.addCleanup(server.terminate)

    def configure(self, **changes):
        data = {"enabled": True, "token": "tk_secret",
                "url": "http://127.0.0.1:"
                       f"{self.ntfy.server_port}",
                "prefix": "dev",
                "web_url": "https://example.test:1/"}
        data.update(changes)
        self.cfg.write_text(json.dumps(data))
        self.stamp += 2  # a new mtime on any file system
        os.utime(self.cfg, (self.stamp, self.stamp))

    def vcs(self, *args):
        env = dict(os.environ, VCS_TOKEN="tA",
                   VCS_USER="alice")
        r = subprocess.run(
            [sys.executable, str(ROOT / "vcs-cli.py"), *args],
            cwd=self.work, env=env, capture_output=True,
            text=True)
        self.assertEqual(r.returncode, 0,
                         r.stdout + r.stderr)

    def repo(self, name):
        self.work = self.dir / "work"
        self.work.mkdir()
        self.vcs("init")
        self.vcs("remote",
                 f"http://127.0.0.1:{self.port}/{name}")

    def commit(self, msg):
        (self.work / "a.txt").write_text(msg)
        self.vcs("commit", "-m", msg)

    def posts(self, count):
        """Wait for count POSTs (0: give a stray one time
        to come), then take them."""
        end = time.time() + (5 if count else 1)
        while time.time() < end and \
                (not count or len(self.ntfy.posts) < count):
            time.sleep(0.02)
        with self.ntfy.lock:
            got, self.ntfy.posts = self.ntfy.posts, []
        self.assertEqual(len(got), count, got)
        return got

    def test_push(self):
        self.repo("proj")
        self.commit("first\n\ndetails")
        self.commit("second")
        self.vcs("push")
        got = self.posts(2)
        self.assertEqual(
            [b["topic"] for b, _ in got],
            ["dev_vcs_alert_proj", "dev_vcs_alerts"])
        head = (self.work / ".myvcs/HEAD").read_text().strip()
        for body, auth in got:
            self.assertEqual(auth, "Bearer tk_secret")
            self.assertEqual(body["title"], "alice \u2192 proj")
            lines = body["message"].split("\n")
            self.assertEqual(len(lines), 2)
            self.assertEqual(lines[0], f"[{head[:8]}] second")
            self.assertTrue(lines[1].endswith("] first"))
            self.assertEqual(
                body["click"],
                f"https://example.test:1/commit/proj/{head}")
        self.vcs("push")  # HEAD does not move
        self.posts(0)

        self.commit("third")
        self.vcs("push")
        body = self.posts(2)[0][0]
        self.assertEqual(body["message"].count("\n"), 0)

    def test_force(self):
        self.repo("proj")
        self.commit("first")
        self.commit("second")
        self.vcs("push")
        self.posts(2)
        self.vcs("undo")
        self.commit("other")
        self.vcs("push", "--force")
        body = self.posts(2)[0][0]
        self.assertEqual(body["title"],
                         "alice \u2192 proj (force)")
        # only the new commit, not the common "first"
        self.assertRegex(body["message"],
                         r"^\[[0-9a-f]{8}\] other$")

        self.vcs("undo")  # reset to an ancestor
        self.vcs("push", "--force")
        head = (self.work / ".myvcs/HEAD").read_text()
        body = self.posts(2)[0][0]
        self.assertEqual(body["message"],
                         f"HEAD reset to [{head[:8]}]")
        self.assertEqual(body["title"],
                         "alice \u2192 proj (force)")

    def test_topic_of_dotted_repo(self):
        self.repo("my.proj")
        self.commit("first")
        self.vcs("push")
        body = self.posts(2)[0][0]
        self.assertEqual(body["topic"], "dev_vcs_alert_my_proj")

    def test_disabled_then_enabled(self):
        self.configure(enabled=False)
        self.repo("proj")
        self.commit("first")
        self.vcs("push")
        self.posts(0)
        self.configure()
        self.commit("second")
        self.vcs("push")
        self.posts(2)

    def test_ntfy_down(self):
        self.configure(url=f"http://127.0.0.1:{free_port()}")
        self.repo("proj")
        self.commit("first")
        self.vcs("push")
        self.commit("second")
        self.vcs("push")
        self.posts(0)


CFG = {"url": "http://x/", "prefix": "p", "token": "",
       "web_url": ""}


class Redirect(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        self.server.hits.append(self.command)
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(302)
        self.send_header("Location", "/elsewhere")
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_POST


def sent_errors(cfg):
    """stderr of sending one message."""
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        vcsntfy.send(cfg, [{"topic": "t"}])
    return err.getvalue()


def blob(obj):
    """A stored object of a dict, or None."""
    return None if obj is None else \
        zlib.compress(json.dumps(obj).encode())


class Pure(unittest.TestCase):
    def test_topic_name(self):
        self.assertEqual(
            vcsntfy.topic_name("a.b c/d-E_1\u044f"),
            "a_b_c_d-E_1_")
        self.assertEqual(vcsntfy.topic_name("x" * 80),
                         "x" * 64)

    def test_message(self):
        commits = [
            ("a" * 64, {"message": "new\nbody",
                        "author": "alice"}),
            ("b" * 64, {"message": "old", "author": "bob"})]
        body = vcsntfy.build_messages(
            CFG, "r", "alice", "a" * 64, commits, 2, False)[0]
        self.assertEqual(
            body["message"],
            "[aaaaaaaa] new\n[bbbbbbbb] old (bob)")
        self.assertNotIn("click", body)

    def test_token_masked(self):
        cfg = dict(CFG, token="tk_secret")
        with mock.patch.object(
                vcsntfy._OPENER, "open",
                side_effect=OSError("bad tk_secret")):
            err = sent_errors(cfg)
        self.assertIn("notify: t: bad ***", err)
        self.assertNotIn("tk_secret", err)

    def test_redirect_refused(self):
        server = HTTPServer(("127.0.0.1", 0), Redirect)
        server.hits = []
        threading.Thread(target=server.serve_forever,
                         args=(0.05,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/"
        err = sent_errors(dict(CFG, url=url, token="tk_s"))
        self.assertIn("302", err)
        self.assertNotIn("tk_s", err)
        self.assertEqual(server.hits, ["POST"])

    def test_rewrite_and_walk_cap(self):
        def get(sha):
            if sha == "side":
                return blob({"message": "s", "tree": "",
                             "parent": "1"})
            n = int(sha)
            return blob({"message": "m", "tree": "",
                         "parent": str(n - 1) if n else ""})

        commits, total, reached = vcsntfy.new_commits(
            get, "side", "3")
        self.assertEqual(([s for s, _ in commits], total,
                          reached), (["side"], 1, False))
        self.assertEqual(vcsntfy.new_commits(get, "2", "5"),
                         ([], 0, False))
        with mock.patch.object(vcsntfy, "MAX_WALK", 30):
            commits, total, _ = vcsntfy.new_commits(
                get, "99", "")
        self.assertIsNone(total)
        body = vcsntfy.build_messages(
            CFG, "r", "u", "99", commits, total, False)[0]
        self.assertTrue(
            body["message"].endswith("\n... and more"))

    def test_cap(self):
        objs = {str(i): {"message": f"m{i}", "tree": "",
                         "parent": str(i - 1) if i else ""}
                for i in range(25)}

        def get(sha):
            return blob(objs.get(sha))

        commits, total, reached = vcsntfy.new_commits(
            get, "24", "")
        self.assertEqual((len(commits), total, reached),
                         (20, 25, False))
        self.assertEqual(commits[0][0], "24")
        lines = vcsntfy.build_messages(
            CFG, "r", "u", "24", commits, total,
            False)[0]["message"].split("\n")
        self.assertEqual(len(lines), 21)
        self.assertEqual(lines[-1], "... and 5 more")
        self.assertEqual(
            vcsntfy.new_commits(get, "24", "22")[1:],
            (2, True))

    def test_settings(self):
        self.assertIsNone(vcsntfy.parse_settings(
            {"enabled": False}))
        for bad in ([], {"enabled": "yes"},
                    {"enabled": True, "url": "http://x"},
                    {"enabled": True, "prefix": "p"},
                    dict(CFG, enabled=True, prefix="a.b"),
                    dict(CFG, enabled=True, prefix="p" * 33),
                    dict(CFG, enabled=True, token="t\n")):
            with self.assertRaises(ValueError, msg=bad):
                vcsntfy.parse_settings(bad)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "n.json"
            notifier = vcsntfy.Notifier(path)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertIn(": missing)", notifier.status())
                path.write_text("{bad")
                self.assertIn(": invalid)", notifier.status())
                self.assertIsNone(notifier.settings())
                self.assertIsNone(notifier.settings())
            self.assertEqual(err.getvalue().count("\n"), 1)
            path.write_text('{"enabled": false}')
            self.assertIn(": disabled)", notifier.status())
            path.write_text(json.dumps(
                dict(CFG, enabled=True)))
            self.assertTrue(
                notifier.status().startswith("on ("))
            unreadable = vcsntfy.Notifier(Path(tmp))
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertIsNone(unreadable.settings())
                self.assertIsNone(unreadable.settings())
            self.assertEqual(err.getvalue().count("\n"), 1)


if __name__ == "__main__":
    unittest.main()
