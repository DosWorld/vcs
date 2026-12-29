"""
Big objects go on from the last byte (pull, clone) or piece
(push), task 162. A proxy cuts, holds, spoils and counts
what goes over the link.
Run: python -m unittest discover -s tests
"""
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from clicmd import client  # noqa: E402
from peakrun import run_peak  # noqa: E402
from prxutil import GROUP, NOWINDOW, STOP, STOP_CODE, Proxy, \
    environment, run_vcs, vcs, writable  # noqa: E402
from srvutil import start_server  # noqa: E402
from test_par import Link as Wire  # noqa: E402

MB = 1 << 20
SIZE = 20 * MB
PIECE = 8 * MB
# what an exchange without the big object may cost
SLACK = MB // 2
FAST = {"VCS_PATIENCE": "3", "VCS_STREAMS": "1"}


class Link(Proxy):
    """A Proxy that counts the bytes of both directions;
    plain: a server that knows no Range."""

    def __init__(self, test, base, act=None, any=None,
                 plain=False):
        self.up = self.down = 0
        self.plain = plain
        super().__init__(test, base, act, any)

    def serve(self, h, act, other, data):
        with self.lock:
            self.up += len(data or b"")
        super().serve(h, act, other, data)

    def answer(self, action, body):
        if action and len(action) > 2 and action[0] == "cut":
            action[2]()
        body, length = super().answer(action, body)
        with self.lock:
            self.down += len(body)
        return body, length

    def ask(self, url, data, rng):
        return super().ask(url, data,
                           None if self.plain else rng)

    def count(self, part):
        return sum(part in p for p in self.paths)


def cuts(*lengths):
    """An any() and act() cutting the answers that carry the
    big object, one length each."""
    left = list(lengths)

    def cut(*what):
        fetch = hasattr(what[0], "shas")
        if left and (fetch or "/objects/" in what[1]):
            return ("cut", left.pop(0))
    return cut


def both(act):
    return {"act": act, "any": act}


class Base(unittest.TestCase):
    """A server; src holds "one", pushed, and old is a clone
    made then; big() adds a big object."""
    ARGS = ()

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.store = cls.root / "store"
        cls.server, port = start_server(cls.store)
        cls.addClassCleanup(cls.kill_server)
        cls.base = f"http://127.0.0.1:{port}"

    @classmethod
    def kill_server(cls):
        cls.server.kill()
        cls.server.wait(10)

    @classmethod
    def restart(cls, *proxies):
        cls.kill_server()
        cls.server, port = start_server(cls.store)
        cls.base = f"http://127.0.0.1:{port}"
        for p in proxies:
            p.base = cls.base

    @classmethod
    def repo(cls, name, files):
        """A copy at cls.root/name pushed as "one", then the
        files committed as "two"."""
        src = cls.root / name
        src.mkdir()
        vcs(src, "init")
        vcs(src, "remote", f"{cls.base}/{name}")
        (src / "first").write_bytes(name.encode())
        vcs(src, "commit", "-m", "one")
        vcs(src, "push")
        shutil.copytree(src, cls.root / (name + ".old"))
        for f, data in files.items():
            (src / f).write_bytes(data)
        vcs(src, "commit", "-m", "two")
        return src

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    @staticmethod
    def head(folder):
        return (folder / ".myvcs" / "HEAD").read_text().strip()

    def clean(self, folder):
        meta = folder / ".myvcs"
        self.assertEqual(
            [p.name for p in meta.rglob("*.tmp")], [])
        self.assertFalse((meta / "part").exists())

    def pieces_left(self, name):
        return list((self.store / "pieces" / name).rglob("*"))

    def ok(self, r):
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def spawn(self, cwd, *args):
        p = subprocess.Popen(
            [*client(), *args], cwd=cwd,
            env=environment(**FAST), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, creationflags=GROUP)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p

    def interrupt(self, p, held, how):
        """Stop or kill p once held is set."""
        self.assertTrue(held.wait(30), "not held")
        # what was sent reaches the client
        threading.Event().wait(0.5)
        if how == "stop":
            os.kill(p.pid, STOP)
            out = p.communicate(timeout=20)[0]
            self.assertEqual(p.returncode, STOP_CODE, out)
        else:
            p.kill()
            p.wait(20)


class Down(Base):
    """Pull of one object of 20 MB random data."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.data = random.Random(1).randbytes(SIZE)
        src = cls.repo("r", {"big": cls.data})
        vcs(src, "push")
        cls.want = cls.head(src)

    def old(self, proxy):
        dst = self.dir / "old"
        shutil.copytree(self.root / "r.old", dst)
        vcs(dst, "remote", f"{proxy.url}/r")
        return dst

    def done(self, dst):
        self.assertEqual(self.head(dst), self.want)
        self.assertEqual((dst / "big").read_bytes(), self.data)
        self.assertIn("OK", vcs(dst, "fsck").upper())
        self.clean(dst)

    def parts(self, dst):
        return list((dst / ".myvcs" / "part").glob("*"))


class Cuts(Down):
    def test_pull_cut_repeatedly(self):
        proxy = Link(self, self.base,
                     **both(cuts(6 * MB, 5 * MB, 4 * MB,
                                 3 * MB)))
        dst = self.old(proxy)
        self.ok(run_vcs(dst, "pull", **FAST))
        self.done(dst)
        self.assertLess(proxy.down, SIZE + SLACK)
        self.assertLessEqual(proxy.count("/fetch"), 2)
        self.assertEqual(proxy.count("/objects/"), 4)

    def test_clone_cut(self):
        proxy = Link(self, self.base,
                     **both(cuts(9 * MB, 7 * MB)))
        r = self.ok(run_vcs(self.dir, "clone",
                            f"{proxy.url}/r", "c",
                            VCS_PATIENCE="3",
                            VCS_PROGRESS="1"))
        self.done(self.dir / "c")
        self.assertLess(proxy.down, SIZE + SLACK)
        self.assertNotIn("batch", r.stdout)

    def test_server_without_range(self):
        proxy = Link(self, self.base, plain=True,
                     **both(cuts(6 * MB)))
        dst = self.old(proxy)
        self.ok(run_vcs(dst, "pull", **FAST))
        self.done(dst)
        self.assertLess(proxy.down, SIZE + 6 * MB + SLACK)

    def test_without_range_cut_always(self):
        def cut(*what):
            if hasattr(what[0], "shas") or \
                    "/objects/" in what[1]:
                return ("cut", 6 * MB)
        proxy = Link(self, self.base, plain=True,
                     **both(cut))
        dst = self.old(proxy)
        r = run_vcs(dst, "pull", VCS_PATIENCE="1",
                    VCS_STREAMS="1")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("Network error", r.stdout)
        self.assertLess(proxy.count("/objects/"), 6)

    def test_server_killed(self):
        down = threading.Event()

        def die():
            self.kill_server()
            down.set()

        def act(fetch, running):
            if not down.is_set():
                return ("cut", 8 * MB, die)
        proxy = Link(self, self.base, act=act)
        dst = self.old(proxy)
        r = run_vcs(dst, "pull", VCS_PATIENCE="1")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertTrue(down.is_set())
        self.assertEqual(len(self.parts(dst)), 1)
        self.restart(proxy)
        self.ok(run_vcs(dst, "pull", **FAST))
        self.done(dst)
        self.assertLess(proxy.down, SIZE + SLACK)


class Stops(Down):
    def broken(self, how, where):
        """Pull held after 7 MB of the /fetch answer, or of
        the object after a cut one, then stopped or killed;
        a second run ends it."""
        held, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        first = [True]

        def stall():
            if first[0]:
                first[0] = False
                return ("stall", 7 * MB, release, held)

        def act(fetch, running):
            if where == "fetch":
                return stall()
            if first[0]:
                return ("cut", 6 * MB)

        def other(n, path):
            if where == "object" and "/objects/" in path:
                return stall()
        proxy = Link(self, self.base, act, other)
        dst = self.old(proxy)
        p = self.spawn(dst, "pull")
        self.interrupt(p, held, how)
        release.set()
        meta = dst / ".myvcs"
        if where == "fetch":
            self.assertEqual(
                len(list(meta.glob("fetch-*.tmp"))), 1)
        else:
            self.assertEqual(len(self.parts(dst)), 1)
        self.ok(run_vcs(dst, "pull", **FAST))
        self.done(dst)
        self.assertLess(proxy.down, SIZE + SLACK)

    def test_stop_in_fetch(self):
        self.broken("stop", "fetch")

    def test_kill_in_fetch(self):
        self.broken("kill", "fetch")

    def test_stop_in_object(self):
        self.broken("stop", "object")

    def test_kill_in_object(self):
        self.broken("kill", "object")

    def test_clone_killed_and_rolled_back(self):
        held, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def act(fetch, running):
            if not held.is_set():
                return ("stall", 7 * MB, release, held)
        proxy = Link(self, self.base, act)
        args = ("clone", f"{proxy.url}/r", "c")
        p = self.spawn(self.dir, *args)
        self.interrupt(p, held, "kill")
        release.set()
        self.ok(run_vcs(self.dir, *args, **FAST))
        self.done(self.dir / "c")
        self.assertLess(proxy.down, SIZE + SLACK)


class Bad(Down):
    """A part that is damaged or lies; hostile answers."""

    def left(self):
        """A pull that failed with a part of 8 MB."""
        def act(fetch, running):
            return ("cut", 8 * MB)

        def down(n, path):
            if "/objects/" in path:
                return ("drop",)
        proxy = Link(self, self.base, act, down)
        dst = self.old(proxy)
        r = run_vcs(dst, "pull", VCS_PATIENCE="0",
                    VCS_STREAMS="1")
        self.assertEqual(r.returncode, 1, r.stdout)
        [part] = self.parts(dst)
        return dst, part

    def again(self, dst, **how):
        proxy = Link(self, self.base, **how)
        vcs(dst, "remote", f"{proxy.url}/r")
        self.ok(run_vcs(dst, "pull", **FAST))
        self.done(dst)
        return proxy

    def test_damaged(self):
        dst, part = self.left()
        raw = bytearray(part.read_bytes())
        raw[MB] ^= 255
        part.write_bytes(raw)
        proxy = self.again(dst)
        self.assertEqual(proxy.count("/objects/"), 2)
        self.assertLess(proxy.down, 2 * SIZE)

    def test_too_long_and_stranger(self):
        dst, part = self.left()
        with open(part, "ab") as f:
            f.write(bytes(SIZE))
        (part.parent / ("0" * 64)).write_bytes(b"x")
        (part.parent / "other").mkdir()
        proxy = self.again(dst)
        self.assertEqual(proxy.count("/objects/"), 2)

    def test_empty(self):
        dst, part = self.left()
        part.write_bytes(b"")
        self.again(dst)

    def test_folder(self):
        dst, part = self.left()
        part.unlink()
        part.mkdir()
        (part / "in").write_bytes(b"in")
        self.again(dst)

    def test_whole(self):
        dst, part = self.left()
        url = f"{self.base}/r/objects/{part.name}"
        with urllib.request.urlopen(url) as r:
            part.write_bytes(r.read())
        proxy = self.again(dst)
        self.assertLess(proxy.down, SLACK)

    def test_bad_content_range(self):
        dst, part = self.left()

        class Lies(Link):
            def ask(self, url, data, rng):
                status, body, cr = super().ask(url, data, rng)
                return status, body, cr and "bytes 0-1/2"
        proxy = Lies(self, self.base)
        vcs(dst, "remote", f"{proxy.url}/r")
        self.ok(run_vcs(dst, "pull", **FAST))
        self.done(dst)
        self.assertEqual(proxy.count("/objects/"), 2)

    def spoiled(self, times):
        dst, part = self.left()
        left = [times]

        def other(n, path):
            if "/objects/" in path and left[0]:
                left[0] -= 1
                return ("edit", lambda b: b[:-9] + b"123456789")
        proxy = Link(self, self.base, any=other)
        vcs(dst, "remote", f"{proxy.url}/r")
        return dst, run_vcs(dst, "pull", **FAST)

    def test_answer_damaged_once(self):
        dst, r = self.spoiled(1)
        self.ok(r)
        self.done(dst)

    def test_answer_damaged_twice(self):
        dst, r = self.spoiled(2)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("is damaged", r.stdout)
        self.assertEqual(self.parts(dst), [])
        self.assertNotEqual(self.head(dst), self.want)


class Up(Base):
    """Push of a commit with one object of 20 MB."""

    def setUp(self):
        super().setUp()
        self.name = "p%d" % random.randrange(1 << 30)
        self.data = random.randbytes(SIZE)
        self.src = self.repo(self.name, {"big": self.data})

    def link(self, **how):
        proxy = Link(self, self.base, **how)
        vcs(self.src, "remote", f"{proxy.url}/{self.name}")
        return proxy

    def push(self, **env):
        return run_vcs(self.src, "push", **{**FAST, **env})

    def done(self):
        self.ok(run_vcs(self.dir, "clone",
                        f"{self.base}/{self.name}", "c"))
        self.assertEqual(self.head(self.dir / "c"),
                         self.head(self.src))
        self.assertEqual(
            (self.dir / "c" / "big").read_bytes(), self.data)
        self.clean(self.src)
        shutil.rmtree(self.dir / "c", onerror=writable)


class Pieces(Up):
    def test_plain(self):
        proxy = self.link()
        self.ok(self.push(VCS_STREAMS="8"))
        self.done()
        self.assertEqual(proxy.count("/piece?"), 3)
        self.assertEqual(proxy.count("/join"), 1)
        self.assertEqual(proxy.count("/objects"), 1)
        self.assertLess(proxy.up, SIZE + SLACK)
        self.assertTrue(proxy.paths[-1].endswith("/push"))

    def test_dry_run(self):
        proxy = self.link()
        self.ok(run_vcs(self.src, "push", "--dry-run"))
        self.assertEqual(proxy.count("/pieces"), 0)

    def test_cut_repeatedly(self):
        seen = set()

        def other(n, path):
            if "/piece?" in path and path not in seen:
                seen.add(path)
                return ("drop",)
        proxy = self.link(any=other)
        self.ok(self.push())
        self.done()
        self.assertEqual(proxy.count("/piece?"), 6)
        self.assertLess(proxy.up, 2 * SIZE + SLACK)

    def broken(self, how):
        held, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def other(n, path):
            if "&n=1" in path and not held.is_set():
                held.set()
                release.wait(30)
                return ("drop",)
        proxy = self.link(any=other)
        p = self.spawn(self.src, "push")
        self.interrupt(p, held, how)
        release.set()
        self.ok(self.push())
        self.done()
        self.assertEqual(proxy.count("&n=0"), 1)
        self.assertEqual(proxy.count("&n=1"), 2)
        self.assertLess(proxy.up, SIZE + PIECE + SLACK)

    def test_stop(self):
        self.broken("stop")

    def test_kill(self):
        self.broken("kill")

    def test_server_killed(self):
        dead = [False]

        def other(n, path):
            if "&n=1" in path and not dead[0]:
                dead[0] = True
                self.kill_server()
        proxy = self.link(any=other)
        r = self.push(VCS_PATIENCE="0")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.restart(proxy)
        self.ok(self.push())
        self.done()
        self.assertEqual(proxy.count("&n=0"), 1)
        self.assertLess(proxy.up, SIZE + PIECE + SLACK)


class Answers(Up):
    def packed(self, reply):
        def other(n, path):
            if path.endswith("/pieces"):
                return reply
        proxy = self.link(any=other)
        self.ok(self.push())
        self.done()
        self.assertEqual(proxy.count("/piece?"), 0)
        return proxy

    def test_old_server_asked_once(self):
        (self.src / "big2").write_bytes(random.randbytes(
            9 * MB))
        vcs(self.src, "commit", "-m", "three")
        proxy = self.packed(("status", 404))
        self.assertEqual(proxy.count("/pieces"), 1)

    def test_no_room(self):
        self.packed(("status", 507))

    def test_no_room_in_the_middle(self):
        def other(n, path):
            if "&n=1" in path:
                return ("status", 507)
        link = self.link(any=other)
        self.ok(self.push())
        self.assertEqual(link.count("&n=2"), 0)
        # the small objects, the big one
        self.assertEqual(link.count("/objects"), 2)
        # it makes the server drop piece 0
        self.assertEqual(link.count("/join"), 1)
        self.assertEqual(self.pieces_left(self.name), [])
        self.done()

    def test_nonsense_piece(self):
        self.packed(("reply", 200,
                     b'{"stored": false, "piece": 7}'))

    def test_damaged_on_the_way(self):
        def other(n, path):
            if "&n=1" in path:
                return ("send", lambda d: d[:-1] + bytes(
                    [d[-1] ^ 1]))
        self.link(any=other)
        r = self.push()
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("do not make the stream", r.stdout)
        self.clean(self.src)

    def missing(self, times):
        left = [times]

        def other(n, path):
            if path.endswith("/join") and left[0]:
                left[0] -= 1
                return ("reply", 409, b'{"missing": [1]}')
        proxy = self.link(any=other)
        return proxy, self.push()

    def test_join_misses_once(self):
        proxy, r = self.missing(1)
        self.ok(r)
        self.done()
        self.assertEqual(proxy.count("&n=1"), 2)
        self.assertEqual(proxy.count("/join"), 2)

    def test_join_misses_always(self):
        proxy, r = self.missing(99)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("lacks pieces", r.stdout)
        self.assertEqual(proxy.count("/join"), 3)

    def test_two_at_once(self):
        other = self.dir / "other"
        shutil.copytree(self.src, other)
        ran = [self.spawn(d, "push")
               for d in (self.src, other)]
        for p in ran:
            out = p.communicate(timeout=60)[0]
            self.assertEqual(p.returncode, 0, out)
        self.done()


class Room(Base):
    """The server has room for the pieces of two of four
    objects, which it says only when a piece comes."""

    @classmethod
    def setUpClass(cls):
        os.environ["VCS_PIECES_MAX"] = str(25 * MB)
        try:
            super().setUpClass()
        finally:
            del os.environ["VCS_PIECES_MAX"]

    def push_all(self, name, streams, rate=None):
        rnd = random.Random(name)
        files = {f"f{i}": rnd.randbytes(10 * MB)
                 for i in range(4)}
        src = self.repo(name, files)
        port = int(self.base.rsplit(":", 1)[1])
        link = Wire(self, port, rate)
        vcs(src, "remote", f"{link.url}/{name}")
        # Wire closes at once after an early answer: the client
        # may see a reset, not the 507, and try again
        self.ok(run_vcs(src, "push", VCS_STREAMS=streams,
                        VCS_PATIENCE="10"))
        self.clean(src)
        dst = self.dir / "c"
        vcs(self.dir, "clone", f"{self.base}/{name}", "c")
        for f, data in files.items():
            self.assertEqual((dst / f).read_bytes(), data)
        self.assertEqual(self.pieces_left(name), [])
        # one is that of the small objects
        return len(link.of("objects"))

    def test_eight_streams(self):
        self.assertIn(self.push_all("eight", "8"), (2, 3, 4))

    def test_slow_link(self):
        self.assertIn(self.push_all("slow", "8", 4 * MB),
                      (2, 3, 4))

    def test_one_stream(self):
        # each object is joined before the next one begins
        self.assertEqual(self.push_all("one", "1"), 1)


class Many(Base):
    """Several big objects, several streams."""

    def test_parts_and_pieces_at_once(self):
        rnd = random.Random(3)
        files = {f"f{i}": rnd.randbytes(10 * MB)
                 for i in range(3)}
        src = self.repo("n", files)
        vcs(src, "push", VCS_STREAMS="8")

        def act(fetch, running):
            return ("cut", 8 * MB)

        def other(n, path):
            if "/objects/" in path:
                return ("drop",)
        proxy = Link(self, self.base, act, other)
        dst = self.dir / "old"
        shutil.copytree(self.root / "n.old", dst)
        vcs(dst, "remote", f"{proxy.url}/n")
        r = run_vcs(dst, "pull", VCS_PATIENCE="1")
        self.assertEqual(r.returncode, 1, r.stdout)
        parts = list((dst / ".myvcs" / "part").glob("*"))
        self.assertGreater(len(parts), 1)
        have = sum(p.stat().st_size for p in parts)
        meet, met = threading.Barrier(2), threading.Event()

        def both_wait(n, path):
            if "/objects/" in path and not meet.broken:
                try:
                    meet.wait(10)
                    met.set()
                except threading.BrokenBarrierError:
                    pass
                meet.abort()
        proxy = Link(self, self.base, any=both_wait)
        vcs(dst, "remote", f"{proxy.url}/n")
        self.ok(run_vcs(dst, "pull"))
        self.assertTrue(met.is_set(), "one part at a time")
        for name, data in files.items():
            self.assertEqual((dst / name).read_bytes(), data)
        self.clean(dst)
        self.assertLess(proxy.down, 30 * MB - have + SLACK)


class Memory(Base):
    def test_60_mb(self):
        data = random.Random(6).randbytes(60 * MB)
        src = self.repo("m", {"big": data})
        for label, cwd, args in (
                ("push", src, ("push",)),
                ("clone", self.dir,
                 ("clone", f"{self.base}/m", "c"))):
            code, out, peak = run_peak(
                [*client(), *args], cwd=cwd,
                env=environment(), creationflags=NOWINDOW)
            self.assertEqual(code, 0, out)
            print(f"\n  {label} of 60 MB: peak {peak} MB")
            self.assertLess(peak, 40)
        self.assertEqual(
            (self.dir / "c" / "big").read_bytes(), data)


if __name__ == "__main__":
    unittest.main()
