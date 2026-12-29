"""
Behaviour of the client and the server that no other test
holds (task 146): the bars of a push, the Esc key, the
INDEX cache, access rights over a replaced file, a merge of
big texts.
Run: python -m unittest discover -s tests
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fixlib  # noqa: E402, F401  (sets VCS_CEILING)
from clicmd import client  # noqa: E402
from srvutil import free_port, server, start_server  # noqa: E402
from test_par import Link  # noqa: E402

NT = os.name == "nt"
NOWINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
GUESTS = "*S-1-5-32-546"
MERGE_MAX = 8 << 20


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        self.a = self.d / "a"
        self.a.mkdir()
        self.vcs(self.a, "init")

    def serve(self):
        proc, port = start_server(self.d / "store")
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        self.url = f"http://127.0.0.1:{port}/r"
        self.vcs(self.a, "remote", self.url)

    def vcs(self, cwd, *args, rc=0, **env):
        r = subprocess.run(
            [*client(), *args], cwd=cwd, capture_output=True,
            stdin=subprocess.DEVNULL, creationflags=NOWINDOW,
            env=dict(os.environ, VCS_USER="u", **env))
        out = (r.stdout + r.stderr).decode()
        self.assertEqual(r.returncode, rc, out)
        return out


class Bars(Base):
    def test_push(self):
        self.serve()
        link = Link(self, int(self.url.split(":")[2][:-2]),
                    rate=1 << 20)
        self.vcs(self.a, "remote", f"{link.url}/r")
        for i in range(3):
            (self.a / f"f{i}").write_bytes(os.urandom(1 << 20))
        self.vcs(self.a, "commit", "-m", "m")
        out = self.vcs(self.a, "push", VCS_PROGRESS="1",
                       VCS_STREAMS="2", VCS_PACK_MB="1")
        self.assertRegex(out, r"upload +\[[\u2588#]")
        self.assertRegex(out, r" MB/s")
        self.assertIn("Push complete", out)
        self.assertNotIn(" uploaded\n", out)


class Index(Base):
    """An entry of INDEX is trusted while size and time of
    the file are the same, and only if the file was at rest
    when it was read."""
    def setUp(self):
        super().setUp()
        self.f = self.a / "f"
        self.index = self.a / ".myvcs" / "INDEX"

    def write(self, data, age):
        self.f.write_bytes(data)
        t = time.time_ns() - age * 10**9
        os.utime(self.f, ns=(t, t))

    def entries(self):
        return json.loads(self.index.read_text())

    def test_trusted_and_checked(self):
        self.write(b"one", 100)
        self.vcs(self.a, "commit", "-m", "m")
        st = os.stat(self.f)
        self.assertEqual(self.entries()["f"][:2],
                         [st.st_size, st.st_mtime_ns])
        # the same size and time: not read again
        self.f.write_bytes(b"two")
        os.utime(self.f, ns=(st.st_mtime_ns, st.st_mtime_ns))
        self.assertIn("clean", self.vcs(self.a, "status"))
        # another time: read, seen
        self.write(b"two", 50)
        self.assertIn("[modified]", self.vcs(self.a, "status"))
        # another size, the old time
        self.f.write_bytes(b"three")
        os.utime(self.f, ns=(st.st_mtime_ns, st.st_mtime_ns))
        self.assertIn("[modified]", self.vcs(self.a, "status"))

    def test_fresh_file_not_trusted(self):
        """Changed within 2 s of its reading: a second change
        may leave the time as it is."""
        self.write(b"one", -30)
        self.vcs(self.a, "commit", "-m", "m")
        if self.index.exists():
            self.assertNotIn("f", self.entries())
        st = os.stat(self.f)
        self.f.write_bytes(b"two")
        os.utime(self.f, ns=(st.st_mtime_ns, st.st_mtime_ns))
        self.assertIn("[modified]", self.vcs(self.a, "status"))

    def test_damaged(self):
        self.write(b"one", 100)
        self.vcs(self.a, "commit", "-m", "m")
        good = self.entries()
        size, mtime, sha = good["f"]
        for bad in ("", "{", "[]", '{"f": 1}',
                    '{"f": [1, 2]}',
                    json.dumps({"f": [size, mtime, "x"]}),
                    json.dumps({"f": [str(size), mtime, sha]}),
                    json.dumps({"../f": good["f"]})):
            self.index.write_text(bad)
            self.assertIn("clean", self.vcs(self.a, "status"),
                          bad)
            self.assertEqual(self.entries(), good, bad)

    def test_object_gone(self):
        """A commit needs the object, not only its name."""
        self.write(b"one", 100)
        self.vcs(self.a, "status")
        self.assertIn("f", self.entries())
        self.vcs(self.a, "commit", "-m", "m")
        self.assertIn("OK", self.vcs(self.a, "fsck"))


@unittest.skipUnless(NT, "Windows access rights")
class Rights(Base):
    def rights(self, path, *args):
        return subprocess.run(
            ["icacls", str(path), *args], check=True,
            capture_output=True, creationflags=NOWINDOW).stdout

    def guard(self, path):
        """Own rights of the file, not those of its folder."""
        me = os.environ["USERNAME"]
        self.rights(path, "/inheritance:r", "/grant:r",
                    f"{me}:F", f"{GUESTS}:R")
        return self.rights(path)

    def test_config_keeps_them(self):
        """config.json holds the token."""
        self.vcs(self.a, "remote", "http://127.0.0.1:9/r")
        config = self.a / ".myvcs" / "config.json"
        before = self.guard(config)
        self.assertNotIn(b"(I)", before)
        self.vcs(self.a, "remote", "http://127.0.0.1:9/other")
        self.assertIn("other", config.read_text())
        self.assertEqual(self.rights(config), before)

    def test_pulled_file_keeps_them(self):
        self.serve()
        (self.a / "f").write_bytes(b"1")
        self.vcs(self.a, "commit", "-m", "1")
        self.vcs(self.a, "push")
        self.vcs(self.d, "clone", self.url, "b")
        f = self.d / "b" / "f"
        before = self.guard(f)
        (self.a / "f").write_bytes(b"2")
        self.vcs(self.a, "commit", "-m", "2")
        self.vcs(self.a, "push")
        self.vcs(self.d / "b", "pull")
        self.assertEqual(f.read_bytes(), b"2")
        self.assertEqual(self.rights(f), before)


class BigMerge(Base):
    """Two sides change different lines: texts are merged; over
    8 MB the local file is kept and a conflict reported, as
    with binary files."""
    def pull(self, size):
        self.serve()
        lines = [b"line %07d of a big text\n" % i
                 for i in range(size // 27)]
        f = self.a / "f.txt"
        f.write_bytes(b"".join(lines))
        self.vcs(self.a, "commit", "-m", "1")
        self.vcs(self.a, "push")
        self.vcs(self.d, "clone", self.url, "b")
        self.theirs = b"".join([b"theirs\n"] + lines[1:])
        self.ours = b"".join(lines[:-1] + [b"ours\n"])
        self.both = b"".join([b"theirs\n"] + lines[1:-1]
                             + [b"ours\n"])
        f.write_bytes(self.theirs)
        self.vcs(self.a, "commit", "-m", "2")
        self.vcs(self.a, "push")
        self.b = self.d / "b"
        (self.b / "f.txt").write_bytes(self.ours)
        self.vcs(self.b, "commit", "-m", "3")
        r = subprocess.run(
            [*client(), "pull"], cwd=self.b,
            stdin=subprocess.DEVNULL, capture_output=True,
            creationflags=NOWINDOW,
            env=dict(os.environ, VCS_USER="u"))
        return r.returncode, (r.stdout + r.stderr).decode()

    def files(self):
        return {p.name: p.read_bytes() for p in self.b.iterdir()
                if p.is_file() and p.name != ".myvcsignore"}

    def test_below_the_limit(self):
        rc, out = self.pull(MERGE_MAX - 100000)
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.files() == {"f.txt": self.both})

    def test_over_the_limit(self):
        rc, out = self.pull(MERGE_MAX + 100000)
        self.assertEqual(rc, 1, out)
        self.assertIn("f.txt", out)
        # no assertEqual: it would print 8 MB
        self.assertTrue(self.files() == {"f.txt": self.ours})


PRESS = r"""
import ctypes, subprocess, sys, time
from ctypes import wintypes as w
k = ctypes.WinDLL("kernel32", use_last_error=True)
class Key(ctypes.Structure):
    _fields_ = [("down", w.BOOL), ("n", w.WORD), ("vk", w.WORD),
                ("scan", w.WORD), ("ch", w.WCHAR),
                ("state", w.DWORD)]
class Record(ctypes.Structure):
    _fields_ = [("type", w.WORD), ("key", Key)]
con = open("CONIN$", "r+b", buffering=0)
p = subprocess.Popen(sys.argv[1:], stdin=con)
time.sleep(1.5)
import msvcrt
h = msvcrt.get_osfhandle(con.fileno())
def press(vk, ch):
    done = w.DWORD()
    for down in (1, 0):
        r = Record(1, Key(down, 1, vk, 0, ch, 0))
        assert k.WriteConsoleInputW(w.HANDLE(h), ctypes.byref(r),
                                    1, ctypes.byref(done))
press(0x41, "a")
time.sleep(0.7)
if p.poll() is not None:
    sys.exit(50)
press(0x1B, "\x1b")
try:
    sys.exit(p.wait(10))
except subprocess.TimeoutExpired:
    p.kill()
    sys.exit(51)
"""


class Esc(Base):
    """Esc in the terminal of the server stops it, another
    key does not."""
    def setUp(self):
        super().setUp()
        self.args = [*server(), "-p", str(free_port()), "-b",
                     "127.0.0.1", "-s", str(self.d / "store")]

    @unittest.skipUnless(NT, "Windows console")
    def test_console(self):
        script = self.d / "press.py"
        script.write_text(PRESS)
        hidden = subprocess.STARTUPINFO()
        hidden.dwFlags = subprocess.STARTF_USESHOWWINDOW
        r = subprocess.run(
            [sys.executable, "-B", str(script),
             *self.args], startupinfo=hidden,
            creationflags=subprocess.CREATE_NEW_CONSOLE,
            timeout=40)
        self.assertEqual(r.returncode, 0)

    @unittest.skipIf(NT, "POSIX terminal")
    def test_terminal(self):
        import pty
        # fork: the terminal must be the controlling one
        pid, master = pty.fork()
        if pid == 0:
            try:
                os.execv(self.args[0], self.args)
            finally:
                os._exit(99)
        self.addCleanup(os.close, master)
        try:
            time.sleep(1.5)
            os.write(master, b"a")
            time.sleep(0.7)
            self.assertEqual(os.waitpid(pid, os.WNOHANG)[0], 0)
            os.write(master, b"\x1b")
            end = time.monotonic() + 10
            done = (0, 0)
            while done[0] == 0 and time.monotonic() < end:
                os.set_blocking(master, False)
                try:
                    os.read(master, 4096)
                except OSError:
                    pass
                time.sleep(0.05)
                done = os.waitpid(pid, os.WNOHANG)
            self.assertEqual(done, (pid, 0))
        except BaseException:
            os.kill(pid, 9)
            raise


if __name__ == "__main__":
    unittest.main()
