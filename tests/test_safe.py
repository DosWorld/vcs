"""Nothing is lost or taken over by a bad server, a bad tree or
a failing disk (review, task 155)."""
import ctypes
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixlib  # noqa: E402,F401  (sets VCS_CEILING)
from clicmd import client  # noqa: E402
from srvutil import start_proxy, start_server  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = Path(tmp.name)
        self.w = self.top / "w"
        self.w.mkdir()
        self.vcs("init")

    def vcs(self, *args, rc=0):
        r = subprocess.run(
            [*client(), *args], cwd=self.w, capture_output=True,
            text=True, encoding="utf-8",
            env=dict(os.environ, VCS_USER="a"),
            creationflags=getattr(subprocess,
                                  "CREATE_NO_WINDOW", 0))
        self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
        return r.stdout + r.stderr

    def head(self):
        return (self.w / ".myvcs/HEAD").read_text().strip()

    def objects(self):
        return {p.name for p in
                (self.w / ".myvcs/objects").rglob("*")
                if p.is_file()}


class Gc(Base):
    """gc deletes what the server does not list: the list must
    be a real one."""

    def setUp(self):
        super().setUp()
        proc, port = start_server(self.top / "st")
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        self.answer = None

        def change(path, status, body):
            if path == "/r/info" and self.answer:
                return (*self.answer, None)
            return status, body, None
        url, _ = start_proxy(self, f"http://127.0.0.1:{port}",
                             change)
        (self.w / "a.txt").write_text("a")
        self.vcs("commit", "-m", "1")
        self.vcs("remote", url + "/r")
        self.vcs("push")

    def test_bad_lists(self):
        before = self.head(), self.objects()
        head = before[0]
        for answer in (
                (200, b"{}"), (200, b"[]"), (200, b""),
                (200, b"<html>login</html>"), (204, b""),
                (200, json.dumps({"head": head}).encode()),
                (200, json.dumps({"head": head,
                                  "objects": []}).encode()),
                (200, json.dumps({"head": "",
                                  "objects": []}).encode()),
                (200, json.dumps({"head": head, "objects":
                                  None}).encode())):
            for args in ((), ("-f",)):
                with self.subTest(answer=answer, args=args):
                    self.answer = answer
                    self.vcs("gc", *args, rc=1)
                    self.assertEqual(
                        (self.head(), self.objects()), before)
        self.answer = None
        self.vcs("gc")
        self.vcs("fsck")
        self.assertEqual(self.head(), head)


class NestedMeta(Base):
    def put(self, obj):
        data = json.dumps(obj).encode() if isinstance(
            obj, dict) else obj
        sha = hashlib.sha256(data).hexdigest()
        p = self.w / ".myvcs/objects" / sha[:2] / sha
        p.parent.mkdir(exist_ok=True)
        p.write_bytes(zlib.compress(data))
        return sha

    def test_no_checkout(self):
        """A commit must not bring a .myvcs of its own: vcs run
        in that folder would obey it."""
        blob = self.put(b'{"remote": "http://bad/"}')
        for path in ("s/.myvcs/config.json", ".myvcs/config.json",
                     "s/t/.MyVcs/HEAD", "s/MYVCS~1/HEAD"):
            with self.subTest(path=path):
                c = self.put({
                    "tree": self.put({path: blob}), "parent": "",
                    "author": "a", "timestamp": "t",
                    "message": "m"})
                out = self.vcs("checkout", c, rc=1)
                self.assertIn("unsafe path", out)
                self.assertFalse((self.w / "s").exists())


@unittest.skipUnless(os.name == "nt", "locks files by sharing")
class Disk(Base):
    def hold_new_object(self, seconds):
        """Keep the first new object open without sharing."""
        k = ctypes.windll.kernel32
        k.CreateFileW.restype = ctypes.c_void_p
        old = self.objects()
        self.held = []

        def run():
            end = time.monotonic() + 20
            root = self.w / ".myvcs/objects"
            while time.monotonic() < end and not self.held:
                for p in root.glob("??/*"):
                    if p.name in old:
                        continue
                    h = k.CreateFileW(str(p), 0x80000000, 0, None,
                                      3, 0, None)
                    if h not in (None, ctypes.c_void_p(-1).value):
                        self.held.append(p.name)
                        time.sleep(seconds)
                        k.CloseHandle(ctypes.c_void_p(h))
                        return
        t = threading.Thread(target=run)
        t.start()
        return t

    def many(self, tag):
        for i in range(1500):
            (self.w / f"{tag}{i}").write_bytes(os.urandom(300))

    def test_not_saved_is_an_error(self):
        """HEAD does not move to objects that may not be on
        disk."""
        self.many("a")
        self.vcs("commit", "-m", "1")
        head = self.head()
        self.many("b")
        t = self.hold_new_object(12)
        out = self.vcs("commit", "-m", "2", rc=1)
        self.assertTrue(self.held)
        self.assertIn("cannot save objects to disk", out)
        self.assertEqual(self.head(), head)
        self.assertTrue((self.w / ".myvcs/UNSYNCED").exists())
        t.join()
        self.vcs("commit", "-m", "2")
        self.assertNotEqual(self.head(), head)
        self.assertFalse((self.w / ".myvcs/UNSYNCED").exists())
        self.vcs("fsck")

    def test_short_lock_is_waited_for(self):
        self.many("a")
        t = self.hold_new_object(0.7)
        self.vcs("commit", "-m", "1")
        t.join()
        self.assertTrue(self.held)
        self.vcs("fsck")


if __name__ == "__main__":
    unittest.main()
