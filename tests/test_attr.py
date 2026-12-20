"""
Attributes of overwritten working files are kept
(vcsfile): hidden, system, read-only, creation time,
ACL, alternate streams on Windows; owner and mode bits
on POSIX (checked with mocks). A pull over read-only
files does not fail midway.
Run: python -m unittest discover -s tests
"""
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import vcsfile  # noqa: E402
from srvutil import start_server  # noqa: E402

NT = os.name == "nt"
HID, SYS, RO = 0x2, 0x4, 0x1


def attrib(path, *flags):
    subprocess.run(["attrib", *flags, str(path)], check=True,
                   capture_output=True)


def attrs(path) -> int:
    return os.stat(path).st_file_attributes & (HID | SYS | RO)


@unittest.skipUnless(NT, "Windows attributes")
def born(st) -> int:
    """Creation time; Windows before 3.12 has it in
    st_ctime_ns only."""
    return getattr(st, "st_birthtime_ns", st.st_ctime_ns)


class ReplaceNt(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        for f in self.d.iterdir():
            os.chmod(f, stat.S_IWRITE)
        self.tmp.cleanup()

    def swap(self, name, flags=()):
        target = self.d / name
        target.write_bytes(b"old")
        if flags:
            attrib(target, *flags)
        before = os.stat(target)
        time.sleep(0.05)
        tmp = self.d / (name + ".tmp")
        tmp.write_bytes(b"new")
        vcsfile.replace(tmp, target)
        self.assertFalse(tmp.exists())
        self.assertEqual(target.read_bytes(), b"new")
        self.assertEqual(born(os.stat(target)), born(before))
        return target, before

    def test_flags(self):
        for flags in (["+H"], ["+S"], ["+R"], ["+H", "+S", "+R"],
                      []):
            with self.subTest(flags=flags):
                t, before = self.swap("f" + "".join(flags), flags)
                self.assertEqual(attrs(t), attrs_of(before))

    def test_acl_and_stream(self):
        target = self.d / "acl"
        target.write_bytes(b"old")
        with open(str(target) + ":note", "w") as f:
            f.write("stream")
        subprocess.run(["icacls", str(target), "/grant",
                        "*S-1-5-32-546:R"], check=True,
                       capture_output=True)
        acl = subprocess.run(["icacls", str(target)],
                             capture_output=True).stdout
        tmp = self.d / "acl.tmp"
        tmp.write_bytes(b"new")
        vcsfile.replace(tmp, target)
        self.assertEqual(subprocess.run(
            ["icacls", str(target)], capture_output=True).stdout,
            acl)
        self.assertIn(b"(R)", acl)
        with open(str(target) + ":note") as f:
            self.assertEqual(f.read(), "stream")

    def test_new_file(self):
        tmp = self.d / "n.tmp"
        tmp.write_bytes(b"x")
        vcsfile.replace(tmp, self.d / "n")
        self.assertEqual((self.d / "n").read_bytes(), b"x")

    def test_fallback(self):
        target = self.d / "fb"
        target.write_bytes(b"old")
        attrib(target, "+H", "+R")
        tmp = self.d / "fb.tmp"
        tmp.write_bytes(b"new")
        with mock.patch.object(vcsfile, "_ReplaceFileW",
                               return_value=False):
            vcsfile.replace(tmp, target)
        self.assertEqual(target.read_bytes(), b"new")
        self.assertEqual(attrs(target), HID | RO)

    def test_locked_target_raises(self):
        target = self.d / "lk"
        target.write_bytes(b"old")
        attrib(target, "+R")
        tmp = self.d / "lk.tmp"
        tmp.write_bytes(b"new")
        with mock.patch.object(vcsfile, "_ReplaceFileW",
                               return_value=False), \
                mock.patch.object(vcsfile.os, "replace",
                                  side_effect=PermissionError):
            with self.assertRaises(OSError):
                vcsfile.replace(tmp, target)
        self.assertEqual(target.read_bytes(), b"old")
        self.assertEqual(attrs(target), RO)

    def test_remove_read_only(self):
        f = self.d / "r"
        f.write_bytes(b"x")
        attrib(f, "+R")
        vcsfile.remove(f)
        self.assertFalse(f.exists())


def attrs_of(st) -> int:
    return st.st_file_attributes & (HID | SYS | RO)


class ReplacePosix(unittest.TestCase):
    def test_owner_then_mode(self):
        st = mock.Mock(st_uid=5, st_gid=6, st_mode=0o100755)
        calls = mock.Mock()
        with mock.patch.object(vcsfile.os, "chown", calls.chown,
                               create=True), \
                mock.patch.object(vcsfile.os, "chmod", calls.chmod), \
                mock.patch.object(vcsfile.os, "replace",
                                  calls.replace):
            vcsfile._replace_posix("t", "f", st)
        self.assertEqual(calls.mock_calls, [
            mock.call.chown("t", 5, 6), mock.call.chmod("t", 0o755),
            mock.call.replace("t", "f")])

    def test_not_owner(self):
        st = mock.Mock(st_uid=0, st_gid=0, st_mode=0o100644)
        with mock.patch.object(vcsfile.os, "chown", create=True,
                               side_effect=PermissionError), \
                mock.patch.object(vcsfile.os, "chmod") as chmod, \
                mock.patch.object(vcsfile.os, "replace") as rep:
            vcsfile._replace_posix("t", "f", st)
        chmod.assert_called_once_with("t", 0o644)
        rep.assert_called_once_with("t", "f")


@unittest.skipUnless(NT, "Windows attributes")
class PullKeepsAttributes(unittest.TestCase):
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
            [sys.executable, str(ROOT / "vcs-cli.py"), *args],
            cwd=self.d / who if args[0] != "clone" else self.d,
            capture_output=True, text=True,
            env=dict(os.environ, VCS_USER=who))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def test_pull(self):
        a = self.d / "a"
        a.mkdir()
        self.vcs("a", "init")
        self.vcs("a", "remote", self.url)
        for n in ("ro", "hid", "gone"):
            (a / n).write_text("v1")
        self.vcs("a", "commit", "-m", "1")
        self.vcs("a", "push")
        self.vcs("b", "clone", self.url, "b")
        b = self.d / "b"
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
        self.assertFalse((b / "gone").exists())
        self.assertFalse((b / ".myvcs" / "TARGET").exists())
        self.assertIn("clean", self.vcs("b", "status"))


if __name__ == "__main__":
    unittest.main()
