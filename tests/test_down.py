"""
Download of pull and clone (task 150): batches of 250
objects over up to 4 /fetch requests at once. A proxy
between the client and the server holds, cuts, refuses,
spoils and records the /fetch requests.
Run: python -m unittest discover -s tests
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from clicmd import client  # noqa: E402
from peakrun import run_peak  # noqa: E402
from prxutil import GROUP, NOWINDOW, STOP, STOP_CODE, WIN, \
    Proxy, environment, hold, run_vcs, vcs, \
    writable  # noqa: E402
from srvutil import start_server  # noqa: E402

BATCH = 250
RETRIES = 3
FILES = 1100
BATCHES = 5  # of 1100 files, a tree and a commit


class Download(unittest.TestCase):
    """The repository r: "one" with a file, "two" with 1100
    more; old is a clone made at "one"."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        server, port = start_server(cls.root / "store")
        cls.addClassCleanup(server.wait)
        cls.addClassCleanup(server.kill)
        cls.base = f"http://127.0.0.1:{port}"
        src = cls.root / "src"
        src.mkdir()
        vcs(src, "init")
        vcs(src, "remote", f"{cls.base}/r")
        (src / "first").write_bytes(b"first")
        vcs(src, "commit", "-m", "one")
        vcs(src, "push")
        vcs(cls.root, "clone", f"{cls.base}/r", "old")
        cls.files = {"first": b"first"}
        for i in range(FILES):
            data = b"file %d\n" % i
            cls.files[f"f{i:05}"] = data
            (src / f"f{i:05}").write_bytes(data)
        vcs(src, "commit", "-m", "two")
        vcs(src, "push")
        cls.head = cls.head_of(src)

    @staticmethod
    def head_of(folder):
        return (folder / ".myvcs" / "HEAD").read_text().strip()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def old(self, proxy):
        """A copy of old whose remote is the proxy."""
        dst = self.dir / "old"
        shutil.copytree(self.root / "old", dst)
        vcs(dst, "remote", f"{proxy.url}/r")
        return dst

    def clone(self, proxy, **env):
        r = run_vcs(self.dir, "clone", f"{proxy.url}/r", "c",
                    **env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.check(self.dir / "c")
        return r

    def check(self, dst):
        self.assertEqual(self.head_of(dst), self.head)
        got = {p.name: p.read_bytes() for p in dst.iterdir()
               if p.is_file() and p.name != ".myvcsignore"}
        self.assertEqual(got, self.files)
        self.assertIn("OK", vcs(dst, "fsck").upper())
        self.no_temps(dst)

    def no_temps(self, dst):
        self.assertEqual(
            [p.name for p in (dst / ".myvcs").rglob("*.tmp")],
            [])

    def batches(self, proxy):
        sets = {f.shas for f in proxy.seen}
        for shas in sets:
            self.assertLessEqual(len(shas), BATCH)
        return sets

    def test_four_at_once(self):
        proxy = Proxy(self, self.base, hold(0.7))
        out = self.clone(proxy).stdout
        self.assertEqual(proxy.peak, 4)
        self.assertEqual(len(proxy.seen), BATCHES)
        self.assertEqual(len(self.batches(proxy)), BATCHES)
        self.assertEqual(
            sorted(v for v in out.splitlines() if "batch" in v),
            [f"  batch {i}/{BATCHES} fetched"
             for i in range(1, BATCHES + 1)])

    def test_stream_counts(self):
        for value, peak in (("1", 1), ("2", 2), ("16", 4)):
            proxy = Proxy(self, self.base, hold(0.5))
            self.clone(proxy, VCS_STREAMS=value)
            self.assertEqual(proxy.peak, peak, value)
            self.assertEqual(len(proxy.seen), BATCHES)
            shutil.rmtree(self.dir / "c", onerror=writable)

    def test_bar(self):
        proxy = Proxy(self, self.base, hold(0.8))
        r = self.clone(proxy, VCS_PROGRESS="1")
        self.assertIn("fetch  [", r.stderr)
        self.assertIn(" obj", r.stderr)
        self.assertNotIn("download", r.stderr)
        self.assertNotIn("batch", r.stdout)

    def test_one_batch(self):
        dst = self.dir / "s"
        dst.mkdir()
        vcs(dst, "init")
        (dst / "a").write_bytes(b"a")
        vcs(dst, "commit", "-m", "m")
        vcs(dst, "remote", f"{self.base}/small")
        vcs(dst, "push")
        proxy = Proxy(self, self.base, hold(0.8))
        r = run_vcs(self.dir, "clone", f"{proxy.url}/small",
                    "sc", VCS_PROGRESS="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("download", r.stderr)
        self.assertEqual(len(proxy.seen), 1)

    def test_one_answer_cut(self):
        proxy = Proxy(self, self.base,
                      lambda f, n: ("cut",) if f.n == 2 else None)
        out = self.clone(proxy).stdout
        self.assertIn("next try in 1 s", out)
        self.assertEqual(len(proxy.seen), BATCHES + 1)
        self.batches(proxy)
        cut = proxy.seen[1].shas
        rest = [f.shas for f in proxy.seen if f.shas < cut]
        self.assertEqual(len(rest), 1)  # the others are kept

    def bad_batch(self, action):
        """Every request for the batch of the first one gets
        action until mended; the number of them."""
        bad = []
        mended = []

        def act(fetch, running):
            if not bad:
                bad.append(fetch.shas)
            if not mended and fetch.shas == bad[0]:
                return action

        proxy = Proxy(self, self.base, act)
        dst = self.old(proxy)
        head = self.head_of(dst)
        r = run_vcs(dst, "pull", VCS_PATIENCE="3")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn("goroutine", r.stdout + r.stderr)
        self.assertEqual(self.head_of(dst), head)
        self.assertEqual(
            {p.name for p in dst.iterdir()} - {".myvcsignore"},
            {".myvcs", "first"})
        self.no_temps(dst)
        tries = sum(f.shas == bad[0] for f in proxy.seen)
        mended.append(True)
        vcs(dst, "pull")
        self.check(dst)
        return r.stdout, tries

    def test_batch_always_cut(self):
        # cut before the first object: nothing is kept
        out, tries = self.bad_batch(("cut", 20))
        self.assertIn("Network error", out)
        # a stream that gives way hands the batch on; progress
        # of others starts the pauses anew
        self.assertGreaterEqual(tries, RETRIES)
        self.assertLessEqual(tries, 2 * RETRIES + 1)

    def test_batch_always_500(self):
        out, tries = self.bad_batch(("status", 500))
        self.assertIn("Server error (500)", out)
        self.assertEqual(tries, 1)

    def test_batch_damaged(self):
        out, tries = self.bad_batch(("spoil",))
        self.assertIn("is damaged. HEAD not updated.", out)
        self.assertEqual(tries, 1)

    def test_batch_not_an_archive(self):
        out, tries = self.bad_batch(("status", 200))
        self.assertIn("invalid archive", out)
        self.assertEqual(tries, 1)

    def test_server_down_ends_soon(self):
        proxy = Proxy(self, self.base,
                      lambda f, n: ("status", 503))
        dst = self.old(proxy)
        start = time.monotonic()
        r = run_vcs(dst, "pull", VCS_PATIENCE="3")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertLess(time.monotonic() - start, 12)
        self.assertLessEqual(len(proxy.seen), 4 * RETRIES + 1)
        self.no_temps(dst)

    def test_few_connections(self):
        for limit, seconds in ((1, 2.0), (2, 2.0), (1, 0.1)):
            def act(fetch, running):
                if running >= limit:
                    return ("status", 503)
                time.sleep(seconds)

            proxy = Proxy(self, self.base, act)
            self.clone(proxy)
            shutil.rmtree(self.dir / "c", onerror=writable)

    def test_last_stream_tries_again(self):
        """Every try of one stream is refused while the other
        gets its batches."""
        refused = []

        def act(fetch, running):
            if fetch.n == 2:
                refused.append(fetch.shas)
            if refused and fetch.shas == refused[0]:
                if len(refused) <= RETRIES:
                    refused.append(fetch.shas)
                    return ("status", 503)

        proxy = Proxy(self, self.base, act)
        self.clone(proxy, VCS_STREAMS="2")
        self.assertEqual(
            sum(f.shas == refused[0] for f in proxy.seen),
            RETRIES + 1)

    def test_no_marker_file(self):
        """UNSYNCED cannot be written: the pull ends in order,
        without temporary files (task 159)."""
        proxy = Proxy(self, self.base)
        dst = self.old(proxy)
        head = self.head_of(dst)
        (dst / ".myvcs" / "UNSYNCED").mkdir()
        (dst / ".myvcs" / "UNSYNCED" / "x").write_bytes(b"")
        r = run_vcs(dst, "pull")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("Error: ", r.stdout + r.stderr)
        self.assertEqual(self.head_of(dst), head)
        self.no_temps(dst)

    @unittest.skipIf(WIN, "no file size limit")
    def test_disk_error(self):
        """A file that cannot be written is no network error:
        no other try, the name of the file is told."""
        import resource

        def limit():
            resource.setrlimit(resource.RLIMIT_FSIZE,
                               (4096, 4096))

        proxy = Proxy(self, self.base)
        dst = self.old(proxy)
        head = self.head_of(dst)
        r = subprocess.run(
            [*client(), "pull"], cwd=dst, env=environment(),
            stdin=subprocess.DEVNULL, capture_output=True,
            text=True, timeout=60, preexec_fn=limit)
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 1, out)
        self.assertNotIn("etwork error", out)
        self.assertIn("fetch-", out)
        self.assertLessEqual(len(proxy.seen), 4)
        self.assertEqual(self.head_of(dst), head)
        self.no_temps(dst)

    def stop(self, cwd, *args):
        """Run vcs, send a stop signal once two /fetch are
        held; the output."""
        held, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def act(fetch, running):
            if fetch.n > 2:
                held.set()
                release.wait(30)

        proxy = Proxy(self, self.base, act)
        if args[0] == "pull":
            cwd = self.old(proxy)
        args = [a.replace("URL", proxy.url) for a in args]
        p = subprocess.Popen(
            [*client(), *args], cwd=cwd, env=environment(),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True,
            creationflags=GROUP)
        self.addCleanup(p.kill)
        self.assertTrue(held.wait(30))
        time.sleep(0.5)
        start = time.monotonic()
        os.kill(p.pid, STOP)
        out = p.communicate(timeout=20)[0]
        self.assertLess(time.monotonic() - start, 5)
        self.assertEqual(p.returncode, STOP_CODE, out)
        self.assertIn("Operation cancelled", out)
        release.set()
        return cwd, out

    def test_stop_in_pull(self):
        dst, out = self.stop(self.dir, "pull")
        vcs(dst, "status")
        self.no_temps(dst)
        vcs(dst, "remote", f"{self.base}/r")
        vcs(dst, "pull")
        self.check(dst)

    def test_stop_in_clone(self):
        out = self.stop(self.dir, "clone", "URL/r", "c")[1]
        self.assertIn("What was received is kept in 'c'.", out)
        dst = self.dir / "c"
        self.assertTrue((dst / ".myvcs" / "CLONE").exists())
        self.no_temps(dst)
        vcs(dst, "remote", f"{self.base}/r")
        vcs(dst, "pull")
        self.assertFalse((dst / ".myvcs" / "CLONE").exists())
        self.check(dst)


class Memory(unittest.TestCase):
    def test_clone_of_60_mb(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            server, port = start_server(d / "store")
            try:
                src = d / "src"
                src.mkdir()
                vcs(src, "init")
                for i in range(1200):
                    (src / f"f{i:05}").write_bytes(
                        os.urandom(50 << 10))
                vcs(src, "commit", "-m", "m")
                url = f"http://127.0.0.1:{port}/m"
                vcs(src, "remote", url)
                vcs(src, "push")
                code, out, peak = run_peak(
                    [*client(), "clone", url, "c"], cwd=d,
                    env=environment(),
                    stdin=subprocess.DEVNULL,
                    creationflags=NOWINDOW)
                self.assertEqual(code, 0, out)
                print("\n  clone of 60 MB: peak %d MB" % peak,
                      file=sys.stderr)
                self.assertLess(peak, 60)
            finally:
                server.kill()
                server.wait()


if __name__ == "__main__":
    unittest.main()
