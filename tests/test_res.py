"""
Patient tries, kept clone and salvage of cut answers
(task 160), with the client against a proxy that drops, cuts
and spoils.
Run: python -m unittest discover -s tests
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from clicmd import client  # noqa: E402
from prxutil import GROUP, STOP, STOP_CODE, Proxy, \
    environment, run_vcs, vcs, \
    writable  # noqa: E402
from srvutil import free_port, start_server  # noqa: E402

KEPT = "What was received is kept in 'c'."
OUTAGE = 2.5  # seconds: tries at 0, 1 and 3 s
MANY = 260
shared = {}


def make_repo(root, base, name, files):
    """Push files to base/name from a new copy."""
    src = root / name
    src.mkdir()
    vcs(src, "init")
    vcs(src, "remote", f"{base}/{name}")
    for p, data in files.items():
        (src / p).write_bytes(data)
    vcs(src, "commit", "-m", "m")
    vcs(src, "push")
    return src


def head_of(folder):
    return (folder / ".myvcs" / "HEAD").read_text().strip()


class Outage:
    """Drops every request for seconds, from the request
    where start() says so; None: for ever."""

    def __init__(self, seconds=OUTAGE):
        self.seconds, self.since = seconds, None

    def __call__(self, begin):
        now = time.monotonic()
        if self.since is None:
            if not begin:
                return None
            self.since = now
        if self.seconds is None or \
                now - self.since < self.seconds:
            return ("drop",)


def setUpModule():
    """A server with the repositories many: MANY files (2
    batches); few: 4 files, that is 6 objects in one batch."""
    tmp = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(tmp.cleanup)
    root = Path(tmp.name)
    server, port = start_server(root / "store")
    unittest.addModuleCleanup(server.wait)
    unittest.addModuleCleanup(server.kill)
    base = f"http://127.0.0.1:{port}"
    files = {
        "many": {f"f{i:04}": b"file %d\n" % i
                 for i in range(MANY)},
        "few": {f"g{i}": os.urandom(3000) for i in range(4)}}
    shared.update(base=base, files=files, heads={
        n: head_of(make_repo(root, base, n, f))
        for n, f in files.items()})


class Base(unittest.TestCase):
    def setUp(self):
        self.base = shared["base"]
        self.files = shared["files"]
        self.heads = shared["heads"]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def check(self, dst, name):
        self.assertEqual(head_of(dst), self.heads[name])
        got = {p.name: p.read_bytes() for p in dst.iterdir()
               if p.is_file() and p.name != ".myvcsignore"}
        self.assertEqual(got, self.files[name])
        self.assertIn("OK", vcs(dst, "fsck").upper())
        self.assertFalse((dst / ".myvcs" / "CLONE").exists())
        self.no_temps(dst)

    def no_temps(self, dst):
        self.assertEqual(
            [p.name for p in (dst / ".myvcs").rglob("*.tmp")],
            [])

    def clone(self, url, name, into="c", **env):
        return run_vcs(self.dir, "clone", f"{url}/{name}", into,
                       **env)

    def ok(self, r):
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def failed(self, r):
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        return r.stdout

    def asked(self, proxy):
        """Objects asked for, and the different ones."""
        all_ = [s for f in proxy.seen for s in f.shas]
        return len(all_), len(set(all_))


class Outages(Base):
    def test_clone(self):
        down = Outage()
        proxy = Proxy(self, self.base,
                      lambda f, n: down(f.n >= 2))
        out = self.ok(self.clone(proxy.url, "many",
                                 VCS_STREAMS="1"))
        self.assertIn("; next try in 2 s", out)
        self.check(self.dir / "c", "many")
        # the batches of the dropped tries only
        total, different = self.asked(proxy)
        # 2 dropped tries of the second batch
        self.assertEqual(total - different,
                         2 * (different - 250))

    def test_pull(self):
        down = Outage(1.5)
        proxy = Proxy(self, self.base,
                      lambda f, n: down(True),
                      lambda n, path: down(False))
        dst = self.dir / "p"
        dst.mkdir()
        vcs(dst, "init")
        vcs(dst, "remote", f"{proxy.url}/many")
        out = self.ok(run_vcs(dst, "pull"))
        self.assertIn("next try in", out)
        self.check(dst, "many")

    def test_push(self):
        files = {f"h{i:02}": os.urandom(200000)
                 for i in range(20)}
        down = Outage(1.5)
        packs = []

        def other(n, path):
            if path.endswith("/objects"):
                packs.append(path)
            return down(len(packs) >= 2)

        proxy = Proxy(self, self.base, any=other)
        src = self.dir / "w"
        src.mkdir()
        vcs(src, "init")
        for p, data in files.items():
            (src / p).write_bytes(data)
        vcs(src, "commit", "-m", "m")
        vcs(src, "remote", f"{proxy.url}/pushed")
        out = self.ok(run_vcs(src, "push", VCS_PACK_MB="1",
                              VCS_STREAMS="2"))
        self.assertIn("next try in", out)
        self.assertIn("Push complete", out)
        # 5 packs at most, and 3 tries of each stream dropped
        self.assertLessEqual(len(packs), 5 + 2 * 3)
        self.ok(self.clone(self.base, "pushed"))
        self.assertEqual((self.dir / "c" / "h07").read_bytes(),
                         files["h07"])

    def test_server_gone(self):
        down = Outage(None)
        proxy = Proxy(self, self.base,
                      lambda f, n: down(True))
        start = time.monotonic()
        out = self.failed(self.clone(proxy.url, "few",
                                     VCS_PATIENCE="3"))
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual(len(proxy.seen), 3)
        self.assertIn(KEPT, out)

    def test_server_down_from_the_start(self):
        url = f"http://127.0.0.1:{free_port()}"
        start = time.monotonic()
        out = self.failed(self.clone(url, "few"))
        self.assertLess(time.monotonic() - start, 15)
        self.assertEqual(out.count("next try"), 2, out)
        self.assertIn("next try in 2 s", out)
        self.assertNotIn(KEPT, out)
        self.assertFalse((self.dir / "c").exists())


def entries(body):
    """(start, end) of the entries of a pack."""
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        return [(i.header_offset,
                 i.header_offset + 30 + len(i.filename)
                 + i.compress_size) for i in z.infolist()]


class Salvage(Base):
    def first_cut(self, where, change=None, into="c"):
        """Clone few; the first answer is changed and cut
        after where(entries) bytes. The objects it kept."""
        def act(fetch, running):
            if fetch.n == 1:
                def edit(body):
                    cut = where(entries(body))
                    if change:
                        body = change(bytearray(body),
                                      entries(body))
                    return bytes(body[:cut])
                return ("short", edit)

        proxy = CutProxy(self, self.base, act)
        self.ok(self.clone(proxy.url, "few", into))
        self.check(self.dir / into, "few")
        first = proxy.seen[0].shas
        if len(proxy.seen) == 1:
            return len(first)
        self.assertEqual(len(proxy.seen), 2)
        self.assertLessEqual(proxy.seen[1].shas, first)
        return len(first - proxy.seen[1].shas)

    def cuts(self, cases):
        """The objects kept in each case (where, change), all
        at once."""
        with ThreadPoolExecutor(4) as pool:
            return list(pool.map(
                lambda c: self.first_cut(*c[1], f"c{c[0]}"),
                enumerate(cases)))

    def test_cut_places(self):
        self.assertEqual(self.cuts([
            (lambda e: e[0][0] + 10, None),  # in a header
            (lambda e: e[1][0] + 40, None),  # in a name
            (lambda e: e[2][1] - 1, None),  # in data
            (lambda e: e[3][1], None),  # between entries
            (lambda e: e[-1][1] + 5, None)]),  # the directory
            [0, 1, 2, 4, 6])

    def test_tampered(self):
        def case(at):
            def change(body, e):
                body[e[1][0] + at] ^= 1
                return body
            return lambda e: e[3][1], change

        # in the second entry: flags, method, crc, size,
        # extra length, name, data
        self.assertEqual(self.cuts([
            case(at) for at in
            (6, 8, 14, 18, 28, 30, 30 + 72 + 9)]), [1] * 7)

    def test_one_more_each_time(self):
        def act(fetch, running):
            return ("short", lambda b: b[:entries(b)[0][1]])

        proxy = CutProxy(self, self.base, act)
        out = self.ok(self.clone(proxy.url, "few",
                                 VCS_PATIENCE="3"))
        self.check(self.dir / "c", "few")
        self.assertEqual([len(f.shas) for f in proxy.seen],
                         [6, 5, 4, 3, 2, 1])
        self.assertNotIn("next try in 2 s", out)

    def test_nothing_new(self):
        proxy = Proxy(self, self.base,
                      lambda f, n: ("cut", 20))
        out = self.failed(self.clone(proxy.url, "few",
                                     VCS_PATIENCE="1"))
        self.assertEqual(len(proxy.seen), 2)
        self.assertIn(KEPT, out)
        self.assertEqual(
            list((self.dir / "c" / ".myvcs" / "objects")
                 .rglob("*[0-9a-f]")), [])


class CutProxy(Proxy):
    """Also ("short", f): announce the whole answer, send
    f(answer)."""

    def __init__(self, test, base, act):
        super().__init__(test, base, act)

    def answer(self, action, body):
        if action and action[0] == "short":
            return action[1](body), len(body)
        return super().answer(action, body)


class Clone(Base):
    def broken(self, **env):
        """A clone of many that loses the server after its
        first batch; its folder and the proxy."""
        down = [True]

        def act(fetch, running):
            if fetch.n > 1 and down[0]:
                return ("drop",)

        proxy = Proxy(self, self.base, act)
        out = self.failed(self.clone(
            proxy.url, "many", VCS_STREAMS="1",
            VCS_PATIENCE="1", **env))
        self.assertIn("Network error", out)
        self.assertIn(KEPT, out)
        down[0] = False
        return self.dir / "c", proxy

    def rest_only(self, proxy, before):
        """The requests after before ask nothing of the first
        batch again."""
        for f in proxy.seen[before:]:
            self.assertFalse(f.shas & proxy.seen[0].shas)

    def test_network_then_pull(self):
        dst, proxy = self.broken()
        self.assertTrue((dst / ".myvcs" / "CLONE").exists())
        self.assertEqual(head_of(dst), "")
        self.no_temps(dst)
        before = len(proxy.seen)
        vcs(dst, "pull")
        self.rest_only(proxy, before)
        self.check(dst, "many")

    def test_network_then_clone(self):
        dst, proxy = self.broken()
        out = self.failed(self.clone(self.base, "few"))
        self.assertIn("unfinished clone of", out)
        self.assertTrue((dst / ".myvcs" / "CLONE").exists())
        before = len(proxy.seen)
        self.ok(self.clone(proxy.url, "many"))
        self.rest_only(proxy, before)
        self.check(dst, "many")
        out = self.failed(self.clone(proxy.url, "many"))
        self.assertIn("not empty", out)

    def test_continued_clone_never_removes(self):
        dst, proxy = self.broken()
        bad = Proxy(self, self.base,
                    lambda f, n: ("spoil",))
        vcs(dst, "remote", f"{bad.url}/many")
        out = self.failed(self.clone(bad.url, "many"))
        self.assertIn("is damaged", out)
        self.assertNotIn(KEPT, out)
        self.assertTrue((dst / ".myvcs" / "CLONE").exists())

    def held(self, *args):
        """Start a clone of many that hangs in its second
        /fetch."""
        held, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def act(fetch, running):
            if fetch.n == 2:
                held.set()
                release.wait(30)

        proxy = Proxy(self, self.base, act)
        p = subprocess.Popen(
            [*client(), "clone", f"{proxy.url}/many", "c"],
            cwd=self.dir, env=environment(VCS_STREAMS="1"),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True,
            creationflags=GROUP)
        self.addCleanup(p.kill)
        self.assertTrue(held.wait(30))
        return p, proxy, release

    def test_stop(self):
        p, proxy, release = self.held()
        os.kill(p.pid, STOP)
        out = p.communicate(timeout=20)[0]
        release.set()
        self.assertEqual(p.returncode, STOP_CODE, out)
        self.assertIn(KEPT, out)
        self.no_temps(self.dir / "c")
        self.ok(self.clone(proxy.url, "many"))
        self.check(self.dir / "c", "many")

    def test_kill_and_lock(self):
        p, proxy, release = self.held()
        for args in (("clone", f"{proxy.url}/many", "c"),):
            out = self.failed(run_vcs(self.dir, *args))
            self.assertIn("another vcs command", out)
        out = self.failed(run_vcs(self.dir / "c", "pull"))
        self.assertIn("another vcs command", out)
        p.kill()
        p.communicate(timeout=20)
        release.set()
        dst = self.dir / "c"
        self.assertTrue((dst / ".myvcs" / "CLONE").exists())
        shutil.copytree(dst, self.dir / "d")
        self.ok(self.clone(proxy.url, "many"))
        self.check(dst, "many")
        vcs(self.dir / "d", "pull")
        self.check(self.dir / "d", "many")

    def test_interrupted_checkout(self):
        dst = self.dir / "c"
        self.ok(self.clone(self.base, "few"))
        head = self.heads["few"]
        data = (dst / ".myvcs" / "objects" / head[:2] / head)
        tree = json.loads(zlib.decompress(
            data.read_bytes()))["tree"]
        (dst / ".myvcs" / "TARGET").write_text(
            json.dumps({"tree": tree, "head": head}))
        (dst / ".myvcs" / "CLONE").write_bytes(b"")
        (dst / ".myvcs" / "HEAD").write_bytes(b"")
        (dst / "g1").unlink()
        out = self.ok(self.clone(self.base, "few"))
        self.assertIn("interrupted checkout", out)
        self.check(dst, "few")

    def gone(self, r, text):
        out = self.failed(r)
        self.assertIn(text, out)
        self.assertNotIn(KEPT, out)
        self.assertFalse((self.dir / "c").exists())

    def test_other_failures_remove(self):
        proxy = Proxy(self, self.base,
                      lambda f, n: ("status", 401))
        self.gone(self.clone(proxy.url, "few"), "(401)")
        proxy = Proxy(self, self.base,
                      lambda f, n: ("spoil",))
        self.gone(self.clone(proxy.url, "few"), "is damaged")
        proxy = Proxy(self, self.base,
                      any=lambda n, p: ("status", 401))
        self.gone(self.clone(proxy.url, "few"), "(401)")


if __name__ == "__main__":
    unittest.main()
