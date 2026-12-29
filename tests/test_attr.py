"""
Attributes of working files rewritten by a pull are
kept: hidden, system, read-only, creation time and
alternate streams on Windows, mode bits on POSIX. A
pull over read-only files does not fail midway.
Run: python -m unittest discover -s tests
"""
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

from srvutil import start_server  # noqa: E402
from clicmd import client  # noqa: E402

NT = os.name == "nt"
HID, SYS, RO = 0x2, 0x4, 0x1


def attrib(path, *flags):
    subprocess.run(["attrib", *flags, str(path)], check=True,
                   capture_output=True)


def attrs(path) -> int:
    return os.stat(path).st_file_attributes & (HID | SYS | RO)


def born(st) -> int:
    """Creation time; Windows before 3.12 has it in
    st_ctime_ns only."""
    return getattr(st, "st_birthtime_ns", st.st_ctime_ns)


class Pull(unittest.TestCase):
    """Two working copies of one repository."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.server, port = start_server(self.d / "store")
        self.url = f"http://127.0.0.1:{port}/r"

    def tearDown(self):
        self.server.terminate()
        self.server.wait(10)
        for f in self.d.rglob("*"):
            if f.is_file():
                os.chmod(f, stat.S_IWRITE)
        self.tmp.cleanup()

    def vcs(self, who, *args):
        r = subprocess.run(
            [*client(), *args],
            cwd=self.d / who if args[0] != "clone" else self.d,
            capture_output=True, text=True,
            env=dict(os.environ, VCS_USER=who))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def pair(self, *names):
        """a pushes the files, b clones them."""
        a = self.d / "a"
        a.mkdir()
        self.vcs("a", "init")
        self.vcs("a", "remote", self.url)
        for n in names:
            (a / n).write_text("v1")
        self.vcs("a", "commit", "-m", "1")
        self.vcs("a", "push")
        self.vcs("b", "clone", self.url, "b")
        return a, self.d / "b"


@unittest.skipUnless(NT, "Windows attributes")
class PullKeepsAttributes(Pull):
    def test_pull(self):
        a, b = self.pair("ro", "hid", "gone")
        with open(str(b / "hid") + ":note", "w") as f:
            f.write("stream")
        created = born(os.stat(b / "hid"))
        attrib(b / "ro", "+R")
        attrib(b / "hid", "+H", "+S")
        attrib(b / "gone", "+R")
        (a / "ro").write_text("v2")
        (a / "hid").write_text("v2")
        (a / "gone").unlink()
        self.vcs("a", "commit", "-m", "2")
        self.vcs("a", "push")
        self.vcs("b", "pull")
        self.assertEqual((b / "ro").read_text(), "v2")
        self.assertEqual((b / "hid").read_text(), "v2")
        self.assertEqual(attrs(b / "ro"), RO)
        self.assertEqual(attrs(b / "hid"), HID | SYS)
        self.assertEqual(born(os.stat(b / "hid")), created)
        with open(str(b / "hid") + ":note") as f:
            self.assertEqual(f.read(), "stream")
        self.assertFalse((b / "gone").exists())
        self.assertFalse((b / ".myvcs" / "TARGET").exists())
        self.assertIn("clean", self.vcs("b", "status"))


@unittest.skipIf(NT, "POSIX modes")
class PullKeepsMode(Pull):
    def test_pull(self):
        a, b = self.pair("run")
        os.chmod(b / "run", 0o750)
        (a / "run").write_text("v2")
        self.vcs("a", "commit", "-m", "2")
        self.vcs("a", "push")
        self.vcs("b", "pull")
        self.assertEqual((b / "run").read_text(), "v2")
        self.assertEqual(stat.S_IMODE(os.stat(b / "run").st_mode),
                         0o750)


if __name__ == "__main__":
    unittest.main()
