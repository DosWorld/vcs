"""
Tests for the progress bar (vcsprog) and its use by
vcs-cli and vcs_export.
Run: python3 -m unittest discover -s tests
"""
import io
import os
import shutil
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

import vcsprog  # noqa: E402
import vcsrepo  # noqa: E402
import vcsstore  # noqa: E402
from srvutil import start_server  # noqa: E402
from test_web import Repo  # noqa: E402

# a tool run with no delay, so short operations draw
EAGER = ("import runpy, sys; sys.path.insert(0, sys.argv[1]); "
         "import vcsprog; vcsprog.DELAY = vcsprog.INTERVAL = 0; "
         "sys.argv = sys.argv[2:]; "
         "runpy.run_path(sys.argv[0], run_name='__main__')")


class Tty(io.StringIO):
    encoding = "utf-8"

    def __init__(self, encoding="utf-8", tty=True):
        super().__init__()
        self.encoding, self.tty = encoding, tty

    def isatty(self):
        return self.tty


class Render(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        env = mock.patch.dict(os.environ, {"COLUMNS": "80",
                                           "LINES": "25"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("VCS_PROGRESS", None)

    def bar(self, *args, **kw):
        kw.setdefault("stream", Tty())
        return vcsprog.Progress(*args, clock=lambda: self.now,
                                **kw)

    def lines(self, stream):
        return [s for s in stream.getvalue().split("\r")
                if s.strip()]

    def test_bytes_line(self):
        with self.bar("push", 100 << 20, "B") as b:
            b.set(1)
            self.now += 10
            b.set(50 << 20)
            line = self.lines(b.stream)[-1]
        self.assertIn("\u2588\u2591", line)
        self.assertIn(" 50%  50.0/100.0 MB  5.0 MB/s  "
                      "ETA 0:10", line)

    def test_items_line(self):
        with self.bar("pull", 200) as b:
            b.add_bytes(1)
            self.now += 4
            b.done = 50
            b.add_bytes(4 << 20)
            line = self.lines(b.stream)[-1]
        self.assertIn(" 25%  50/200 obj  4.0 MB  1.0 MB/s  "
                      "ETA 0:12", line)

    def test_items_keep_bar(self):
        """The bytes give way to the bar of a narrow
        line."""
        b = self.bar("scanning files", 5000, "files")
        b._update(1, 1)
        self.now += 3
        b._update(2100, 90 << 20)
        self.assertIn("MB/s", b.line(100))
        line = b.line(79)
        self.assertIn("[", line)
        self.assertNotIn("MB", line)

    def test_no_total(self):
        with self.bar("fsck") as b:
            self.now += 1
            b.add(7)
            self.assertEqual(self.lines(b.stream),
                             ["fsck  7 obj"])

    def test_width(self):
        b = self.bar("push", 3 << 30, "B")
        b.done, b._first = 1 << 30, (self.now - 4000, 0, 0)
        for width in (100, 70, 55, 40, 12):
            line = b.line(width)
            self.assertLessEqual(len(line), width)
        self.assertIn("[", b.line(70))
        self.assertIn("ETA 2:13:20", b.line(100))
        self.assertNotIn("[", b.line(55))

    def test_ascii_fallback(self):
        for enc in ("ascii", "cp1251"):
            b = self.bar("checkout", 4, "files",
                         stream=Tty(enc))
            b.done = 2
            line = b.line(79)
            self.assertIn("#-", line)
            line.encode(enc)

    def test_delay_throttle_erase(self):
        with self.bar("pull", 10) as b:
            out = b.stream
            self.now += 0.4
            b.add()
            self.assertEqual(out.getvalue(), "")
            self.now += 0.11
            b.add()
            self.now += 0.05
            b.add()
            self.assertEqual(len(self.lines(out)), 1)
            self.now += 0.06
            b.add()
            self.assertEqual(len(self.lines(out)), 2)
            width = len(self.lines(out)[-1])
        self.assertTrue(out.getvalue().endswith(
            "\r" + " " * width + "\r"))
        end = out.getvalue()
        self.now += 1
        b.add()  # a worker still running after the exit
        self.assertEqual(out.getvalue(), end)

    def test_short_operation_draws_nothing(self):
        with self.bar("pull", 1) as b:
            self.now += 0.3
            b.add()
        self.assertEqual(b.stream.getvalue(), "")

    def test_erased_on_interrupt(self):
        out = Tty()
        with self.assertRaises(KeyboardInterrupt):
            with self.bar("pull", 9, stream=out) as b:
                self.now += 1
                b.add()
                raise KeyboardInterrupt
        self.assertTrue(out.getvalue().endswith("  \r"))
        vcsprog.received(5)  # no bar is open
        self.assertEqual(b.bytes, 0)

    def test_enabled(self):
        def on(tty):
            return self.bar("x", stream=Tty(tty=tty)).enabled
        self.assertEqual((on(True), on(False)), (True, False))
        os.environ["VCS_PROGRESS"] = "0"
        self.assertFalse(on(True))
        os.environ["VCS_PROGRESS"] = "1"
        self.assertTrue(on(False))

    def test_label_only(self):
        with self.bar("asking the server", unit="") as b:
            self.now += 1
            vcsprog.received(5)
        self.assertEqual(self.lines(b.stream),
                         ["asking the server"])
        self.assertTrue(b.stream.getvalue().endswith(" \r"))

    def test_speed_from_first_byte(self):
        with self.bar("download", 100 << 20, "B") as b:
            self.now += 6  # the server prepares
            b.add(1 << 20)
            self.assertNotIn("/s", b.line(100))
            self.now += 1
            b.add(2 << 20)
            line = b.line(100)
            self.assertIn("2.0 MB/s", line)
            self.assertNotIn("ETA", line)
            self.now += 1
            b.add(2 << 20)
            self.assertIn("2.0 MB/s  ETA 0:48", b.line(100))
            b.add(-(5 << 20))  # a retry
            self.now += 9
            b.add(1 << 20)
            self.assertNotIn("/s", b.line(100))

    def test_bar_width_fixed(self):
        for unit, total in (("B", 252 << 20),
                            ("files", 5000)):
            for width in (60, 79, 90, 120):
                b = self.bar("copying files", total, unit)
                sizes = set()
                for done in (0, 1, total // 9, total // 2,
                             total - 1, total):
                    self.now += 700
                    b._update(done, done * 3000
                              if unit == "files" else 0)
                    line = b.line(width)
                    sizes.add(line.find("]") - line.find("["))
                self.assertEqual(len(sizes), 1,
                                 (unit, width, sizes))

    def test_label_back_after_clear(self):
        out = Tty()
        with mock.patch.object(vcsprog, "DELAY", 0.05):
            with vcsprog.Progress("waiting", unit="",
                                  stream=out) as b:
                b._show(b._gen)
                b.clear()
                for _ in range(200):
                    if len(self.lines(out)) > 1:
                        break
                    time.sleep(0.01)
                self.assertEqual(self.lines(out),
                                 ["waiting", "waiting"])

    def test_stale_timer_after_clear(self):
        with self.bar("waiting", unit="") as b:
            gen = b._gen
            b.clear()
            b._show(gen)  # was waiting for the lock
            self.assertEqual(b.stream.getvalue(), "")

    def test_drawn_without_updates(self):
        out = Tty()
        with mock.patch.object(vcsprog, "DELAY", 0.05):
            with vcsprog.Progress("waiting", unit="",
                                  stream=out):
                for _ in range(200):
                    if out.getvalue():
                        break
                    time.sleep(0.01)
                self.assertEqual(self.lines(out), ["waiting"])

    def test_download_bytes(self):
        with self.bar("download", unit="B") as b:
            vcsprog.expect(100 << 20)
            vcsprog.received(1)
            self.now += 10
            vcsprog.received((25 << 20) - 1)
            line = self.lines(b.stream)[-1]
            self.assertIn(" 25%  25.0/100.0 MB  2.5 MB/s  "
                          "ETA 0:30", line)
            vcsprog.received(-(25 << 20))  # a retry
            self.assertEqual((b.done, b.bytes), (0, 0))
        with self.bar("download", unit="B") as b:
            vcsprog.expect(0)  # no Content-Length
            vcsprog.received(1)
            self.now += 2
            vcsprog.received(4 << 20)
            self.assertEqual(self.lines(b.stream),
                             ["download  4.0 MB  2.0 MB/s"])

    def test_http_read_total(self):
        class Resp(io.BytesIO):
            length = 3 << 20  # bytes left, as HTTPResponse

            def read1(self, n=-1):
                data = super().read1(n)
                self.length -= len(data)
                return data
        out = io.BytesIO()
        with mock.patch("urllib.request.urlopen",
                        return_value=Resp(bytes(3 << 20))):
            with self.bar("download", unit="B") as b:
                vcsrepo.http_read("url", 1, out)
        self.assertEqual((b.total, b.done), (3 << 20, 3 << 20))

    def test_note_after_reader(self):
        with self.bar("upload", 300, "B") as b:
            self.now += 1
            r = b.reader(io.BytesIO(b"x" * 100), 300, "waiting")
            r.read()
            self.now += 1
            r.read()
            self.assertEqual(self.lines(b.stream)[-1].rstrip(),
                             "waiting")
            r.seek(0)  # retry
            self.assertEqual(b.note, "")

    def test_reader(self):
        with self.bar("push", 300, "B") as b:
            b.set(100)  # packs sent before
            r = b.reader(io.BytesIO(b"x" * 1000), 200)
            r.read(500)
            self.assertEqual(b.done, 200)
            r.read()
            self.assertEqual(b.done, 300)
            r.seek(0)  # retry
            r.read(100)
            self.assertEqual(b.done, 120)


class Tools(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = Path(tempfile.mkdtemp())
        cls.addClassCleanup(shutil.rmtree, cls.dir,
                            ignore_errors=True)
        cls.proc, port = start_server(cls.dir / "store")
        cls.addClassCleanup(cls.proc.wait)
        cls.addClassCleanup(cls.proc.kill)
        cls.url = f"http://127.0.0.1:{port}"

    def run_tool(self, tool, *args, cwd=None, bar=False):
        env = {k: v for k, v in os.environ.items()
               if k not in ("VCS_PROGRESS", "VCS_TOKEN")}
        env["VCS_PACK_MB"] = "1"
        cmd = [str(ROOT / tool), *map(str, args)]
        if bar:
            env["VCS_PROGRESS"] = "1"
            cmd = ["-c", EAGER, str(ROOT), *cmd]
        r = subprocess.run([sys.executable, *cmd], env=env,
                           cwd=cwd or self.dir,
                           stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = r.stdout.replace(b"\r\n", b"\n")
        self.assertNotIn(b"\r", out)
        return out, r.stderr

    def session(self, name, bar):
        """commit, push, clone, fsck: (out, err) of each."""
        work = self.dir / name
        work.mkdir()

        def vcs(*args, cwd=work):
            return self.run_tool("vcs-cli.py", *args, cwd=cwd,
                                 bar=bar)
        vcs("init")
        vcs("remote", f"{self.url}/{name}")
        for i in range(3):
            (work / f"f{i}").write_bytes(os.urandom(700_000))
        res = {"commit": vcs("commit", "one"),
               "push": vcs("push"),
               "clone": vcs("clone", f"{self.url}/{name}",
                            f"{name}-2", cwd=self.dir),
               "fsck": vcs("fsck")}
        for i in range(3):
            self.assertEqual(
                (self.dir / f"{name}-2" / f"f{i}").read_bytes(),
                (work / f"f{i}").read_bytes())
        return res

    def check_bar(self, err, *labels):
        for label in labels:
            self.assertIn(b"\r" + label.encode() + b"  ", err)
        self.assertTrue(err.endswith(b" \r"), err[-80:])
        self.assertNotIn(b"\n", err)

    def test_bar_shown(self):
        res = self.session("on", True)
        self.check_bar(res["commit"][1], "scanning files")
        self.check_bar(res["push"][1], "checking objects",
                       "packing 1/3", "upload 3/3")
        self.check_bar(res["clone"][1], "download",
                       "checking objects", "copying files")
        self.check_bar(res["fsck"][1], "fsck")
        self.assertIn(b"100%", res["push"][1])
        out = res["push"][0]
        self.assertTrue(out.startswith(b"Push complete: "), out)
        self.assertIn(b"Cloned 'on' into", res["clone"][0])
        self.assertIn(b"fsck: OK", res["fsck"][0])

    def phases(self, err):
        """Labels in order of appearance; the line must
        be erased before another label is drawn."""
        seen, erased = [], True
        for part in err.decode("utf-8").split("\r"):
            if not part.strip():
                erased = erased or bool(part)
                continue
            label = part.split("  ")[0].rstrip()
            if not seen or seen[-1] != label:
                # a note replaces its bar on the same line
                if not label.startswith("server "):
                    self.assertTrue(erased, (seen, label))
                seen.append(label)
            erased = False
        self.assertTrue(erased, seen)
        return seen

    def check_order(self, err, *labels):
        rest = iter(self.phases(err))
        for label in labels:
            self.assertIn(label, rest, self.phases(err))

    def test_phases_in_order(self):
        res = self.session("ph", True)
        self.check_order(res["commit"][1], "listing files",
                         "scanning files",
                         "saving objects to disk")
        self.check_order(
            res["push"][1], "collecting commits",
            "checking objects", "asking the server",
            "packing 1/3", "upload 1/3",
            "server stores the objects", "packing 3/3",
            "upload 3/3",
            "server checks the pack and updates HEAD")
        self.check_order(
            res["clone"][1], "asking the server",
            "download", "checking objects",
            "checking working copy", "copying files")
        _, err = self.run_tool("vcs-cli.py", "gc",
                               cwd=self.dir / "ph", bar=True)
        self.check_order(
            err, "scanning working copy",
            "server removes old objects",
            "reading the server object list",
            "checking working copy", "removing objects")

    def test_no_tty_output_unchanged(self):
        res = self.session("off", False)
        for _, err in res.values():
            self.assertEqual(err, b"")
        self.assertIn(b"  pack 1/", res["push"][0])

    def test_export(self):
        repo = Repo()
        repo.commit({"a.txt": b"one", "d/b": b"two"}, "x", "t")
        archive = self.dir / "e.zip"
        vcsstore.rewrite(archive, repo.objs.items(), repo.head)
        out, err = self.run_tool("vcs_export.py", archive,
                                 "e-off")
        self.assertEqual(err, b"")
        out_on, err = self.run_tool("vcs_export.py", archive,
                                    "e-on", bar=True)
        self.check_bar(err, "export")
        self.assertIn(b"2/2 files", err)
        self.assertEqual(out_on, out.replace(b"e-off", b"e-on"))


if __name__ == "__main__":
    unittest.main()
