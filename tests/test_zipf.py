"""
Archive format (task 156): an object entry is a deflated
entry of the plain data, readable by any ZIP tool; the
server still reads stored zlib entries of old archives, and
"vcs-server --convert" rewrites them.
VCS_OLD_SRV names a server binary of before the change (an
absolute path); without it the tests that need one skip.
Run: python -m unittest tests.test_zipf
"""
import hashlib
import io
import json
import os
import random
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import warnings
import zipfile
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixlib  # noqa: E402  (sets VCS_CEILING)
from clicmd import client, exporter  # noqa: E402
from srvutil import server, start_server  # noqa: E402

NOWINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
OLD = os.environ.get("VCS_OLD_SRV", "")
UNZIP = shutil.which("unzip")
SEVEN = shutil.which("7z") or shutil.which(
    r"C:\Program Files\7-Zip\7z.exe")
EXTRA_ID = 0x7A76
PREFIX = fixlib.PREFIX


def run(argv, **kw):
    kw.setdefault("timeout", 120)
    return subprocess.run(
        [str(a) for a in argv], capture_output=True,
        stdin=subprocess.DEVNULL, creationflags=NOWINDOW, **kw)


def stop(proc):
    proc.kill()
    proc.wait()


def http(port, path, data=None):
    """(status, body)."""
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}{path}", data,
                timeout=60) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        with e:
            return e.code, e.read()


def pack(objects, head=None) -> bytes:
    """A push body of (name, stream) pairs."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for sha, raw in objects:
            z.writestr(PREFIX + sha, raw)
        if head is not None:
            z.writestr("HEAD", head)
    return buf.getvalue()


def extra_of(info) -> tuple:
    """(Adler-32, CRC-32 of the stream) or None."""
    data = info.extra
    while len(data) >= 4:
        kind, size = struct.unpack_from("<HH", data)
        if kind == EXTRA_ID and size == 8:
            return struct.unpack_from("<II", data, 4)
        data = data[4 + size:]
    return None


def body_of(path: Path, info) -> bytes:
    """The compressed bytes of an entry, as they lie."""
    with open(path, "rb") as f:
        f.seek(info.header_offset + 26)
        n, m = struct.unpack("<HH", f.read(4))
        f.seek(n + m, 1)
        return f.read(info.compress_size)


def contents(path: Path) -> tuple:
    """(comment, {name: plain data}) of an archive of either
    format, every object checked against its name."""
    with zipfile.ZipFile(path) as z:
        assert z.testzip() is None, path
        out = {}
        for info in z.infolist():
            data = z.read(info)
            if info.filename.startswith(PREFIX):
                sha = info.filename[len(PREFIX):]
                # stored, or a stream deflated again
                if len(sha) == 64 and (
                        info.compress_type == zipfile.ZIP_STORED
                        or fixlib.sha_of(data) != sha):
                    data = zlib.decompress(data)
                if len(sha) == 64:
                    assert fixlib.sha_of(data) == sha, sha
            out[info.filename] = data
        return z.comment, out


def history(seed=1, files=12, commits=4, size=3000):
    """A fixlib.Repo with some commits."""
    rnd = random.Random(seed)
    r = fixlib.Repo()
    tree = {}
    for c in range(commits):
        for i in range(files // commits + 1):
            tree[f"d/f{c}_{i}.txt"] = (
                f"file {c} {i}\n".encode() * rnd.randint(1, 50))
        tree["bin.dat"] = rnd.randbytes(size + c)
        tree["empty"] = b""
        tree["README.md"] = f"# commit {c}\n".encode()
        r.commit(tree, "t", f"2026-01-0{c + 1}")
    return r, tree


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.store = self.dir / "st"
        self.store.mkdir()

    def serve(self, *extra):
        proc, port = start_server(self.store, *extra)
        self.addCleanup(stop, proc)
        return proc, port

    def vcs(self, cwd, *args):
        r = run([*client(), *args], cwd=cwd,
                env=dict(os.environ, VCS_USER="t"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout.decode("utf-8", "replace")

    def convert(self, *names, env=None, code=0):
        r = run([*server(), "-s", self.store, "--convert",
                 *names], env=env)
        self.assertEqual(r.returncode, code,
                         r.stdout + r.stderr)
        return r.stdout.decode() + r.stderr.decode()

    def make_old(self, name, repo, **kw) -> Path:
        path = self.store / f"{name}.zip"
        fixlib.write_zip(path, sorted(repo.objs.items()),
                         repo.head)
        return path

    def files(self, folder: Path) -> dict:
        return {p.relative_to(folder).as_posix(): p.read_bytes()
                for p in folder.rglob("*")
                if p.is_file() and ".myvcs" not in p.parts}

    def clone(self, port, name, into) -> dict:
        self.vcs(self.dir, "clone",
                 f"http://127.0.0.1:{port}/{name}", into)
        return self.files(self.dir / into)

    def assert_all_new(self, path: Path):
        """Every object entry: deflated, with the field that
        gives the zlib stream back."""
        with zipfile.ZipFile(path) as z:
            infos = [i for i in z.infolist()
                     if len(i.filename) == 72
                     and i.filename.startswith(PREFIX)]
            self.assertTrue(infos)
            for i in infos:
                self.assertEqual(i.compress_type, 8, i.filename)
                adler, crc = extra_of(i)
                data = z.read(i)
                self.assertEqual(adler, zlib.adler32(data))
                stream = (b"\x78\x9c" + body_of(path, i)
                          + struct.pack(">I", adler))
                self.assertEqual(zlib.crc32(stream), crc)
                self.assertEqual(zlib.decompress(stream), data)
        contents(path)

    def assert_tools(self, path: Path):
        """unzip and 7-Zip test and extract it, silently."""
        want = contents(path)[1]
        tools = []
        if UNZIP:
            tools.append(([UNZIP, "-t", path],
                          lambda d: [UNZIP, "-q", path, "-d", d]))
        if SEVEN:
            tools.append(([SEVEN, "t", path],
                          lambda d: [SEVEN, "x", f"-o{d}", path]))
        for n, (test, extract) in enumerate(tools):
            r = run(test)
            text = (r.stdout + r.stderr).decode("utf-8", "replace")
            self.assertEqual(r.returncode, 0, text)
            self.assertNotIn("warning", text.lower())
            out = self.dir / f"x{n}_{path.stem}"
            r = run(extract(out))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(
                {p.relative_to(out).as_posix(): p.read_bytes()
                 for p in out.rglob("*") if p.is_file()}, want)

    def assert_export(self, path: Path, want: dict):
        """vcs-export of HEAD gives the files of want."""
        out = self.dir / f"e_{path.stem}_{len(want)}"
        r = run([*exporter(), path, out])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.files(out), want)

    def pages(self, port, name, repo, tree):
        """Every page and the snapshot."""
        for url in ("/", f"/repo/{name}", f"/history/{name}?path=README.md",
                    f"/commit/{name}/{repo.head}"):
            status, body = http(port, url)
            self.assertEqual(status, 200, url)
            for word in (b"orrupt", b"missing", b"amaged"):
                self.assertNotIn(word, body, url)
        status, body = http(port, f"/blob/{name}?path=README.md")
        self.assertEqual(status, 200)
        self.assertIn(b"# commit", body)
        status, body = http(port, f"/snapshot/{name}")
        self.assertEqual(status, 200)
        with zipfile.ZipFile(io.BytesIO(body)) as z:
            self.assertEqual(
                {n.split("/", 1)[1]: z.read(n)
                 for n in z.namelist()}, tree)

    def serve_objects(self, port, name, repo):
        """/objects/<sha> and /fetch give zlib streams."""
        for sha, raw in repo.objs.items():
            status, got = http(port, f"/{name}/objects/{sha}")
            self.assertEqual(status, 200)
            self.assertEqual(zlib.decompress(got),
                             zlib.decompress(raw))
        status, body = http(port, f"/{name}/fetch", json.dumps(
            {"objects": list(repo.objs)}).encode())
        self.assertEqual(status, 200)
        with zipfile.ZipFile(io.BytesIO(body)) as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(
                {i.compress_type for i in z.infolist()}, {0})
            got = {n[len(PREFIX):]: zlib.decompress(z.read(n))
                   for n in z.namelist()}
        self.assertEqual(got, {s: zlib.decompress(v)
                               for s, v in repo.objs.items()})


class Push(Base):
    def test_pushed_entries_and_gc(self):
        _, port = self.serve()
        url = f"http://127.0.0.1:{port}/a"
        work = self.dir / "a"
        work.mkdir()
        rnd = random.Random(5)
        (work / "text").write_bytes(b"line\n" * 5000)
        (work / "rnd").write_bytes(rnd.randbytes(700_000))
        (work / "empty").write_bytes(b"")
        self.vcs(work, "init")
        self.vcs(work, "remote", url)
        self.vcs(work, "commit", "-m", "one")
        self.vcs(work, "push")
        (work / "text").write_bytes(b"other\n" * 70000)
        self.vcs(work, "commit", "-m", "two")
        self.vcs(work, "push")
        path = self.store / "a.zip"
        self.assert_all_new(path)
        self.assert_tools(path)
        self.assert_export(path, self.files(work))
        self.assertEqual(self.clone(port, "a", "c1"),
                         self.files(work))
        before = contents(path)
        status, body = http(port, "/a/gc", b"{}")
        self.assertEqual(status, 200, body)
        self.assert_all_new(path)
        self.assertEqual(contents(path), before)

    def test_old_archive_and_new_push(self):
        old, tree = history(2)
        path = self.make_old("m", old)
        stored = set(old.objs)
        _, port = self.serve()
        self.pages(port, "m", old, tree)
        self.assertEqual(self.clone(port, "m", "w"), tree)
        work = self.dir / "w"
        (work / "added").write_bytes(b"new data\n" * 100)
        self.vcs(work, "commit", "-m", "added")
        self.vcs(work, "push")
        with zipfile.ZipFile(path) as z:
            kinds = {i.filename[len(PREFIX):]: i.compress_type
                     for i in z.infolist()}
        self.assertEqual({kinds[s] for s in stored}, {0})
        self.assertEqual({k for s, k in kinds.items()
                          if s not in stored}, {8})
        contents(path)
        tree = self.files(work)
        self.assert_export(path, tree)
        head = fixlib.read_head(zipfile.ZipFile(path))
        old.head = head
        self.pages(port, "m", old, tree)
        self.serve_objects(port, "m", old)
        self.assertEqual(self.clone(port, "m", "c2"), tree)
        status, body = http(port, "/m/gc", b"{}")
        self.assertEqual(status, 200, body)
        self.assert_all_new(path)
        self.assertEqual(self.clone(port, "m", "c3"), tree)


class Streams(Base):
    def post(self, port, name, sha, raw):
        return http(port, f"/{name}/objects",
                    pack([(sha, raw)]))

    def test_accepted(self):
        data = random.Random(3).randbytes(200_000) + bytes(300_000)
        cases = [(data, zlib.compress(data, 1)),       # 78 01
                 (data + b"9", zlib.compress(data + b"9", 9)),
                 (data + b"0", zlib.compress(data + b"0", 0)),
                 (b"", zlib.compress(b"")),
                 (b"x", zlib.compress(b"x"))]
        small = zlib.compressobj(9, zlib.DEFLATED, 9)
        cases.append((b"window " * 999,
                      small.compress(b"window " * 999)
                      + small.flush()))
        self.assertEqual({c[1][:2] for c in cases[:2]},
                         {b"\x78\x01", b"\x78\xda"})
        _, port = self.serve()
        for data, raw in cases:
            sha = fixlib.sha_of(data)
            status, body = self.post(port, "s", sha, raw)
            self.assertEqual(status, 200, body)
            status, got = http(port, f"/s/objects/{sha}")
            self.assertEqual(status, 200)
            self.assertEqual(got, b"\x78\x9c" + raw[2:])
        path = self.store / "s.zip"
        self.assert_all_new(path)
        self.assert_tools(path)

    def test_refused(self):
        data = b"refuse me " * 100
        sha = fixlib.sha_of(data)
        good = zlib.compress(data)
        with_dict = zlib.compressobj(zdict=b"refuse me ")
        cases = {
            "trailing byte": good + b"\0",
            "second trailer": good + good[-4:],
            "junk before trailer": good[:-4] + b"junk" + good[-4:],
            "cut": good[:-1],
            "no trailer": good[:-4],
            "adler": good[:-1] + bytes([good[-1] ^ 1]),
            "dictionary": with_dict.compress(data)
            + with_dict.flush(),
            # FDICT with the Adler-32 of no dictionary
            "empty dictionary": b"\x78\x20\0\0\0\x01" + good[2:],
            "not zlib": data,
            "raw deflate": good[2:-4],
        }
        _, port = self.serve()
        for name, raw in cases.items():
            with self.subTest(name):
                status, body = self.post(port, "r", sha, raw)
                self.assertEqual(status, 400, body)
        self.assertFalse((self.store / "r.zip").exists())


class Foreign(Base):
    """Archives that another tool wrote."""

    def check(self, path, repo, tree, name="f"):
        _, port = self.serve()
        self.serve_objects(port, name, repo)
        self.pages(port, name, repo, tree)
        self.assertEqual(self.clone(port, name, "c"), tree)

    def repacked(self, repo, plain: bool, extra=None) -> Path:
        path = self.store / "f.zip"
        with zipfile.ZipFile(path, "w") as z:
            for sha, raw in repo.objs.items():
                info = zipfile.ZipInfo(PREFIX + sha)
                if extra:
                    info.extra = extra[sha]
                z.writestr(info,
                           zlib.decompress(raw) if plain else raw,
                           zipfile.ZIP_DEFLATED, 1)
            z.comment = f"HEAD:{repo.head}".encode()
        return path

    def converted(self, path, plain: bool):
        with zipfile.ZipFile(path) as z:
            bodies = {i.filename: body_of(path, i)
                      for i in z.infolist()}
        before = contents(path)
        self.assertIn("1 converted", self.convert())
        self.assert_all_new(path)
        if plain:
            with zipfile.ZipFile(path) as z:
                self.assertEqual(
                    {i.filename: body_of(path, i)
                     for i in z.infolist()}, bodies)
            self.assertEqual(contents(path), before)

    def test_deflated_plain(self):
        repo, tree = history(4)
        path = self.repacked(repo, True)
        self.check(path, repo, tree)

    def test_deflated_plain_converted(self):
        repo, _ = history(4)
        self.converted(self.repacked(repo, True), True)

    def test_deflated_stream(self):
        """A zlib stream deflated again."""
        repo, tree = history(6)
        path = self.repacked(repo, False)
        self.check(path, repo, tree)

    def test_deflated_stream_converted(self):
        repo, _ = history(6)
        path = self.repacked(repo, False)
        self.converted(path, False)
        self.assertEqual(
            {n[len(PREFIX):] for n in contents(path)[1]},
            set(repo.objs))

    def test_field_that_no_longer_fits(self):
        """Python keeps the extra field and deflates anew."""
        repo, tree = history(8)
        self.make_old("f", repo)
        self.convert()
        path = self.store / "f.zip"
        with zipfile.ZipFile(path) as z:
            extra = {i.filename[len(PREFIX):]: i.extra
                     for i in z.infolist()}
        self.check(self.repacked(repo, True, extra), repo, tree)


class Convert(Base):
    def two(self):
        a, atree = history(11)
        b, btree = history(12, files=40)
        return (self.make_old("a", a), self.make_old("b", b),
                a, atree, b, btree)

    def test_convert_and_skip(self):
        pa, pb, a, atree, b, btree = self.two()
        with zipfile.ZipFile(pa, "a") as z:
            z.writestr("HEAD", "old head entry\n")
            z.writestr(PREFIX + "stray", b"kept as it is")
            z.writestr("note.txt", b"note " * 100,
                       zipfile.ZIP_DEFLATED)
        before = contents(pa), contents(pb)
        out = self.convert()
        self.assertIn("a: converted, ", out)
        self.assertIn("2 converted, 0 already converted, 0 failed",
                      out)
        self.assertEqual((contents(pa), contents(pb)), before)
        self.assert_all_new(pa)
        self.assert_tools(pb)
        data = pa.read_bytes(), pb.read_bytes()
        self.assertIn("0 converted, 2 already converted",
                      self.convert())
        self.assertEqual((pa.read_bytes(), pb.read_bytes()), data)
        self.assertEqual(sorted(p.name for p in self.store.iterdir()),
                         ["a.zip", "b.zip", "server.lock"])
        _, port = self.serve()
        self.assertEqual(self.clone(port, "b", "cb"), btree)
        self.serve_objects(port, "b", b)

    def test_names_and_failures(self):
        pa, pb, a, atree, b, btree = self.two()
        data = bytearray(pa.read_bytes())
        blob = a.objs[max(a.objs, key=lambda s: len(a.objs[s]))]
        data[data.index(blob) + len(blob) // 2] ^= 1
        pa.write_bytes(data)
        (self.store / "junk.zip").write_bytes(b"not a zip" * 9)
        out = self.convert(code=1)
        self.assertIn("a: FAILED", out)
        self.assertIn("junk: FAILED", out)
        self.assertIn("b: converted", out)
        self.assertIn("1 converted, 0 already converted, 2 failed",
                      out)
        self.assertEqual(pa.read_bytes(), data)
        self.assert_all_new(pb)
        # names after "--" count, an unknown option is refused
        out = self.convert("--", "b")
        self.assertIn("0 converted, 1 already converted", out)
        self.assertNotIn("a:", out)
        self.assertIn("--bogus", self.convert("--bogus", code=2))
        out = self.convert("nothing", "b", "..", code=1)
        self.assertIn("nothing: FAILED", out)
        self.assertIn("b: already converted", out)
        self.assertEqual(
            [p.name for p in self.store.glob("*.tmp")], [])

    def test_wrong_hash_and_trailing_bytes(self):
        repo, _ = history(13)
        sha = next(iter(repo.objs))
        for bad in (zlib.compress(b"something else"),
                    repo.objs[sha] + b"tail"):
            keep = repo.objs[sha]
            repo.objs[sha] = bad
            path = self.make_old("w", repo)
            repo.objs[sha] = keep
            data = path.read_bytes()
            self.assertIn("corrupted", self.convert(code=1))
            self.assertEqual(path.read_bytes(), data)

    def test_journal_and_left_temps(self):
        pa, pb, a, atree, b, btree = self.two()
        data = pa.read_bytes()
        with zipfile.ZipFile(pa) as z:
            start = z.start_dir
        journal = Path(str(pa) + fixlib.JOURNAL)
        journal.write_bytes(struct.pack("<Q", start) + data[start:])
        pa.write_bytes(data[:start] + b"cut append")
        (self.store / ".b.zip.77.tmp").write_bytes(b"left over")
        out = self.convert()
        self.assertIn("Recovered interrupted write: a.zip", out)
        self.assertIn("2 converted", out)
        self.assertFalse(journal.exists())
        self.assertEqual(list(self.store.glob("*.tmp")), [])
        self.assert_all_new(pa)

    def test_running_server(self):
        pa = self.two()[0]
        data = pa.read_bytes()
        self.serve()
        out = self.convert(code=1)
        self.assertIn("in use by another vcs-server", out)
        self.assertEqual(pa.read_bytes(), data)

    def test_no_space(self):
        pa, pb = self.two()[:2]
        data = pa.read_bytes(), pb.read_bytes()
        out = self.convert(
            env=dict(os.environ, VCS_CONVERT_MAX="1000"), code=1)
        self.assertIn("not enough space", out)
        self.assertEqual((pa.read_bytes(), pb.read_bytes()), data)
        self.assertEqual(list(self.store.glob("*.tmp")), [])

    def test_no_storage(self):
        self.store = self.dir / "absent"
        self.assertIn("no storage", self.convert(code=1))
        self.assertFalse(self.store.exists())

    def test_killed(self):
        rnd = random.Random(21)
        want = {}
        for n in range(4):
            r = fixlib.Repo()
            r.commit({f"f{i}": rnd.randbytes(2000)
                      for i in range(150)} | {
                          "big": rnd.randbytes(3 << 20)}, "t", "d")
            want[n] = contents(self.make_old(f"k{n}", r))
        kills = 0
        delay = 0.05
        while True:
            proc = subprocess.Popen(
                [*server(), "-s", str(self.store), "--convert"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, creationflags=NOWINDOW)
            try:
                code = proc.wait(delay)
            except subprocess.TimeoutExpired:
                stop(proc)
                code = None
            for n in want:
                self.assertEqual(
                    contents(self.store / f"k{n}.zip"), want[n])
            if code is not None:
                break
            kills += 1
            delay *= 1.4
        self.assertEqual(code, 0)
        self.assertGreater(kills, 2)
        for n in want:
            self.assert_all_new(self.store / f"k{n}.zip")
        self.assertEqual(list(self.store.glob("*.tmp")), [])


class Damage(Base):
    def test_flipped_byte(self):
        repo, tree = history(31)
        path = self.make_old("d", repo)
        self.convert()
        sha = fixlib.sha_of(tree["bin.dat"])
        with zipfile.ZipFile(path) as z:
            info = z.getinfo(PREFIX + sha)
        data = bytearray(path.read_bytes())
        data[info.header_offset + 30 + 72
             + info.compress_size // 2] ^= 1
        path.write_bytes(data)
        _, port = self.serve()
        self.assertEqual(http(port, f"/d/objects/{sha}")[0], 500)
        status, _ = http(port, "/d/fetch", json.dumps(
            {"objects": [sha]}).encode())
        self.assertEqual(status, 500)
        status, body = http(port, "/blob/d?path=bin.dat")
        self.assertIn(b"corrupted", body)
        self.assertEqual(http(port, "/snapshot/d")[0], 500)
        status, body = http(port, "/d/gc", b"{}")
        self.assertEqual(status, 500, body)
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(list(self.store.glob("*.tmp")), [])

    def test_flipped_commit(self):
        repo, _ = history(32)
        path = self.make_old("d", repo)
        self.convert()
        with zipfile.ZipFile(path) as z:
            info = z.getinfo(PREFIX + repo.head)
        data = bytearray(path.read_bytes())
        data[info.header_offset + 30 + 72
             + info.compress_size // 2] ^= 1
        path.write_bytes(data)
        _, port = self.serve()
        status, body = http(port, "/d/push", pack([], ""))
        self.assertIn(status, (409, 500), body)
        status, body = http(port, "/d/push?force=1",
                            pack([], ""))
        self.assertEqual(status, 500, body)
        self.assertEqual(path.read_bytes(), data)


@unittest.skipUnless(OLD, "VCS_OLD_SRV is not set")
class OldServer(Base):
    def old_server(self):
        os.environ["VCS_SRV_BIN"], keep = (
            OLD, os.environ.get("VCS_SRV_BIN"))
        try:
            return start_server(self.store)
        finally:
            if keep is None:
                del os.environ["VCS_SRV_BIN"]
            else:
                os.environ["VCS_SRV_BIN"] = keep

    def test_convert(self):
        proc, port = self.old_server()
        try:
            url = f"http://127.0.0.1:{port}/o"
            work = self.dir / "o"
            work.mkdir()
            rnd = random.Random(41)
            self.vcs(work, "init")
            self.vcs(work, "remote", url)
            for n in range(3):
                (work / "README.md").write_bytes(
                    b"# commit %d\n" % n)
                (work / f"r{n}").write_bytes(rnd.randbytes(100_000))
                (work / "t").write_bytes(b"text %d\n" % n * 999)
                self.vcs(work, "commit", "-m", str(n))
                self.vcs(work, "push")
            before = self.clone(port, "o", "c1")
            log = self.vcs(self.dir / "c1", "log")
            # makes the history index
            self.assertEqual(http(port, "/history/o?path=README.md")[0], 200)
            web = http(port, "/history/o?path=README.md")[1]
        finally:
            stop(proc)
        path = self.store / "o.zip"
        old = contents(path)
        self.assertTrue(fixlib.idx_path(path).exists())
        with zipfile.ZipFile(path) as z:
            self.assertEqual(
                {i.compress_type for i in z.infolist()}, {0})
        self.assertIn("1 converted", self.convert())
        self.assertEqual(contents(path), old)
        self.assert_all_new(path)
        self.assert_tools(path)
        _, port = self.serve()
        self.assertEqual(self.clone(port, "o", "c2"), before)
        self.assertEqual(self.vcs(self.dir / "c2", "log"), log)
        self.assertEqual(http(port, "/history/o?path=README.md")[1], web)


if __name__ == "__main__":
    unittest.main()
