"""
Tests of the offline exporter vcs-export.
Run: python -m unittest discover -s tests
"""
import hashlib
import json
import os
import random
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import srvutil  # noqa: E402,F401  (no VCS_PROGRESS)
import fixlib  # noqa: E402
from fixlib import Repo  # noqa: E402
from clicmd import exporter  # noqa: E402

WIN = os.name == "nt"
NOWINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# Windows: a child in its own group gets Ctrl+Break
GROUP = subprocess.CREATE_NEW_PROCESS_GROUP if WIN else 0
STOP = signal.CTRL_BREAK_EVENT if WIN else signal.SIGTERM
STOP_CODE = 128 + (signal.SIGBREAK if WIN else signal.SIGTERM)
STOP_NAME = "Ctrl+Break" if WIN else "SIGTERM"


def files_of(root):
    """Relative POSIX path -> content of the files under
    root; also of paths over 260 characters."""
    top = os.path.abspath(root)
    if WIN:
        top = "\\\\?\\" + top
    out = {}
    for folder, _, names in os.walk(top):
        for name in names:
            path = os.path.join(folder, name)
            with open(path, "rb") as f:
                rel = os.path.relpath(path, top)
                out[rel.replace(os.sep, "/")] = f.read()
    return out


class ExportError(Exception):
    pass


class Base(unittest.TestCase):
    """A repository in a folder of its own; the tools
    get an empty system temp folder."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.zip = self.dir / "r.zip"
        self.r = Repo()
        self.systmp = self.dir / "systmp"
        self.systmp.mkdir()
        self.env = dict(os.environ, PYTHONIOENCODING="utf-8",
                        **dict.fromkeys(("TMP", "TEMP", "TMPDIR"),
                                        str(self.systmp)))

    def tearDown(self):
        self.tmp.cleanup()

    def save(self):
        fixlib.write_zip(self.zip, self.r.objs.items(),
                         self.r.head)

    def files(self, root):
        return files_of(root)

    def leftovers(self):
        return ([p.name for p in self.dir.iterdir()
                 if p.name.endswith(".tmp")]
                + [p.name for p in self.systmp.iterdir()])

    def run_tool(self, *args, tool=None):
        return subprocess.run(
            [*(tool or exporter()), *map(str, args)],
            stdin=subprocess.DEVNULL, capture_output=True,
            encoding="utf-8", env=self.env, cwd=self.dir,
            creationflags=NOWINDOW, timeout=60)

    def export(self, zip_path, dest, ref=""):
        """(commit, files) of an export; ExportError with
        the text of a failure."""
        r = self.run_tool(zip_path, dest, *([ref] if ref else []))
        if r.returncode:
            self.assertEqual((r.returncode, r.stdout), (1, ""))
            self.assertRegex(r.stderr, r"\AError: .*\n\Z")
            raise ExportError(r.stderr[7:-1])
        self.assertEqual(r.stderr, "")
        m = re.match(r"Exported (\d+) files of commit (\w{12}) "
                     r"to ", r.stdout)
        self.assertTrue(m, r.stdout)
        [sha] = [h for h in self.r.objs
                 if h.startswith(m[2])]
        return sha, int(m[1])


class Export(Base):
    def setUp(self):
        super().setUp()
        self.c1 = self.r.commit({"a.txt": b"one",
                                 "src/b.py": b"b"}, "x", "t1")
        self.c2 = self.r.commit({"a.txt": b"two"}, "x", "t2")
        self.save()

    def test_head_and_prefix(self):
        sha, n = self.export(self.zip, self.dir / "h")
        self.assertEqual((sha, n), (self.c2, 1))
        self.assertEqual(self.files(self.dir / "h"),
                         {"a.txt": b"two"})
        self.export(self.zip, self.dir / "old", self.c1[:6].upper())
        self.assertEqual(self.files(self.dir / "old"),
                         {"a.txt": b"one", "src/b.py": b"b"})

    def test_bad_ref(self):
        with self.assertRaisesRegex(ExportError, "not found"):
            self.export(self.zip, self.dir / "x", "zz")
        blob = next(h for h in self.r.objs
                    if h not in (self.c1, self.c2))
        with self.assertRaises(ExportError):
            self.export(self.zip, self.dir / "x", blob)
        self.assertFalse((self.dir / "x").exists())

    def test_ambiguous_prefix(self):
        while self.r.head[0] != self.c1[0]:
            self.r.commit({"a.txt": self.r.head.encode()},
                          "x", "t")
        self.save()
        with self.assertRaisesRegex(ExportError, "ambiguous"):
            self.export(self.zip, self.dir / "x", self.c1[0])

    def test_dest_must_be_empty(self):
        (self.dir / "full").mkdir()
        (self.dir / "full" / "f").write_text("keep")
        with self.assertRaisesRegex(ExportError, "not an empty"):
            self.export(self.zip, self.dir / "full")
        (self.dir / "empty").mkdir()
        self.export(self.zip, self.dir / "empty")
        self.assertTrue((self.dir / "empty" / "a.txt").exists())

    def test_corrupted_blob_leaves_nothing(self):
        blob = hashlib.sha256(b"two").hexdigest()
        self.r.objs[blob] = zlib.compress(b"evil")
        self.save()
        with self.assertRaisesRegex(ExportError, "corrupted"):
            self.export(self.zip, self.dir / "out")
        self.assertFalse((self.dir / "out").exists())
        self.assertEqual(self.leftovers(), [])

    def test_unsafe_path(self):
        self.r.commit({"../evil": b"e"}, "x", "t3")
        self.save()
        with self.assertRaisesRegex(ExportError, "unsafe"):
            self.export(self.zip, self.dir / "out")
        self.assertFalse((self.dir / "evil").exists())
        self.assertEqual(self.leftovers(), [])

    def test_interrupted_push_without_server(self):
        original = self.zip.read_bytes()
        with zipfile.ZipFile(self.zip) as zf:
            start = zf.start_dir
        journal = Path(str(self.zip) + fixlib.JOURNAL)
        journal.write_bytes(struct.pack("<Q", start)
                            + original[start:])
        with open(self.zip, "r+b") as f:  # torn write
            f.seek(start)
            f.write(b"\0" * 40)
            f.truncate()
        self.assertFalse(zipfile.is_zipfile(self.zip))
        torn = self.zip.read_bytes()
        sha, _ = self.export(self.zip, self.dir / "out")
        self.assertEqual(sha, self.c2)
        self.assertEqual(self.zip.read_bytes(), torn)
        self.assertTrue(journal.exists())

    def test_cli(self):
        run = self.run_tool
        r = run(self.zip, self.dir / "cli")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Exported 1 files", r.stdout)
        r = run(self.zip, self.dir / "cli")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Error:", r.stderr)
        self.assertEqual(run().returncode, 1)
        self.assertEqual(run(self.dir / "no.zip",
                             self.dir / "o").returncode, 1)


class Trees(Base):
    """Task 136."""

    def put(self, data):
        sha = hashlib.sha256(data).hexdigest()
        self.r.objs[sha] = zlib.compress(data)
        return sha

    def commit_tree(self, raw):
        """HEAD: a commit whose tree object holds raw."""
        tree = self.put(raw)
        self.r.head = self.put(json.dumps(
            {"tree": tree, "message": "m"}).encode())
        return tree

    def save(self, head=None):
        fixlib.write_zip(self.zip, self.r.objs.items(),
                         self.r.head if head is None else head)

    def fails(self, text, ref=""):
        with self.assertRaises(ExportError) as cm:
            self.export(self.zip, self.dir / "out", ref)
        self.assertEqual(str(cm.exception), text)
        self.assertFalse((self.dir / "out").exists())
        self.assertEqual(self.leftovers(), [])

    def test_damaged_tree(self):
        def bad():
            self.save()
            self.fails(f"tree of {self.r.head[:12]} "
                       "is corrupted")
        for raw in (b"[1]", b'"s"', b"null", b"7", b"{no", b""):
            with self.subTest(raw):
                self.commit_tree(raw)
                bad()
        for stored in (b"junk", zlib.compress(b"{}")[:-2]):
            with self.subTest(stored):
                self.r.objs[self.commit_tree(b"{}")] = stored
                bad()

    def test_missing_tree(self):
        del self.r.objs[self.commit_tree(b"{}")]
        self.save()
        self.fails(f"tree of {self.r.head[:12]} is missing")

    def test_empty_tree(self):
        self.commit_tree(b"{}")
        self.save()
        self.assertEqual(
            self.export(self.zip, self.dir / "out"),
            (self.r.head, 0))
        self.assertEqual(list((self.dir / "out").iterdir()), [])
        self.assertEqual(self.leftovers(), [])

    def test_empty_repository(self):
        self.save()
        self.fails("repository is empty (no HEAD)")
        self.fails("commit 'ab' not found", "AB")

    def test_unicode_names(self):
        files = {"Юникод/файл ☺.txt": b"1", "日本語": b"2",
                 "e\u0301 \U0001F600/x y": b"3", "empty": b""}
        self.r.commit(files, "x", "t")
        self.save()
        out = self.dir / "вывод ☺"
        self.assertEqual(self.export(self.zip, out),
                         (self.r.head, 4))
        self.assertEqual(self.files(out), files)
        self.assertEqual(self.leftovers(), [])

    def test_long_paths(self):
        deep = "/".join(["d" * 60] * 5)
        files = {f"{deep}/{'f' * 80}": b"long", "a": b"a"}
        self.r.commit(files, "x", "t")
        self.save()
        out = self.dir / ("o" * 100) / "out"
        self.assertGreater(len(str(out / max(files, key=len))),
                           400)
        try:
            self.assertEqual(self.export(self.zip, out),
                             (self.r.head, 2))
            self.assertEqual(self.files(out), files)
        finally:  # TemporaryDirectory may not remove it
            shutil.rmtree(("\\\\?\\" if WIN else "")
                          + str(out.parent), ignore_errors=True)

    def save_deflated(self):
        with zipfile.ZipFile(self.zip, "w",
                             zipfile.ZIP_DEFLATED) as zf:
            for sha, raw in self.r.objs.items():
                zf.writestr(fixlib.PREFIX + sha, raw)
            zf.comment = f"HEAD:{self.r.head}".encode()

    def test_deflated_entries(self):
        """Not written by the server, but valid; the big
        one takes many blocks."""
        files = {"big": random.Random(1).randbytes(300_000) + bytes(3 << 20),
                 "small": b"s" * 100}
        self.r.commit(files, "x", "t")
        self.save_deflated()
        with zipfile.ZipFile(self.zip) as zf:
            self.assertEqual({i.compress_type
                              for i in zf.infolist()}, {8})
        self.assertEqual(
            self.export(self.zip, self.dir / "out"),
            (self.r.head, 2))
        self.assertEqual(self.files(self.dir / "out"), files)
        self.assertEqual(self.leftovers(), [])

    def test_damaged_deflated_entry(self):
        self.r.commit({"a": random.Random(2).randbytes(100_000)}, "x", "t")
        self.save_deflated()
        blob = max(self.r.objs, key=lambda h: len(self.r.objs[h]))
        with zipfile.ZipFile(self.zip) as zf:
            info = zf.getinfo(fixlib.PREFIX + blob)
        data = bytearray(self.zip.read_bytes())
        # past the local header (30) and the name
        at = info.header_offset + 30 + len(info.filename)
        data[at + info.compress_size // 2] ^= 0xFF
        self.zip.write_bytes(data)
        r = self.run_tool(self.zip, self.dir / "out")
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        self.assertTrue(r.stderr.startswith("Error: "), r.stderr)
        self.assertFalse((self.dir / "out").exists())
        self.assertEqual(self.leftovers(), [])

    def test_bad_crc(self):
        self.r.commit({"a": b"Z" * 100}, "x", "t")
        self.save()
        stored = zlib.compress(b"Z" * 100)
        data = bytearray(self.zip.read_bytes())
        data[data.index(stored) + len(stored) - 1] ^= 1
        self.zip.write_bytes(data)
        blob = hashlib.sha256(b"Z" * 100).hexdigest()
        r = self.run_tool(self.zip, self.dir / "out")
        self.assertEqual(
            (r.returncode, r.stderr),
            (1, "Error: Bad CRC-32 for file "
             f"'objects/{blob}'\n"))
        self.assertEqual(self.leftovers(), [])

    def test_journal_temp_removed(self):
        """The copy of an interrupted push is a temporary
        file: gone after success and after a failure."""
        self.r.commit({"a": b"a"}, "x", "t")
        self.save()
        data = self.zip.read_bytes()
        with zipfile.ZipFile(self.zip) as zf:
            start = zf.start_dir
        Path(str(self.zip) + fixlib.JOURNAL).write_bytes(
            struct.pack("<Q", start) + data[start:])
        self.assertEqual(
            self.export(self.zip, self.dir / "out")[1], 1)
        self.assertEqual(self.leftovers(), [])
        self.fails_ref()

    def fails_ref(self):
        r = self.run_tool(self.zip, self.dir / "no", "zz")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertEqual(self.leftovers(), [])


class Running(Base):
    """Task 136: a stop signal or a name collision while
    a long export runs."""

    def save(self):
        fixlib.write_zip(self.zip, self.r.objs.items(),
                         self.r.head)

    def start(self, ready):
        """Start an export of HEAD into "out"; return
        (process, its temporary folder) once ready(folder)."""
        proc = subprocess.Popen(
            [*exporter(), str(self.zip), str(self.dir / "out")],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, encoding="utf-8",
            env=self.env, creationflags=GROUP)
        self.addCleanup(proc.communicate)
        self.addCleanup(proc.kill)
        end = time.monotonic() + 40
        while time.monotonic() < end:
            for tmp in self.dir.glob(".out.*.tmp"):
                if ready(tmp):
                    return proc, tmp
            self.assertIsNone(proc.poll(), "over too soon")
            time.sleep(0.002)
        self.fail("the export did not start")

    def stop(self, proc):
        t = time.monotonic()
        os.kill(proc.pid, STOP)
        out, err = proc.communicate(timeout=30)
        self.assertLess(time.monotonic() - t, 10)
        self.assertEqual(
            (proc.returncode, out, err),
            (STOP_CODE, "", f"Export cancelled ({STOP_NAME}); "
             "nothing was written.\n"))
        self.assertFalse((self.dir / "out").exists())
        self.assertEqual(self.leftovers(), [])

    def many(self):
        self.r.commit({f"d{i % 20}/{i:05}": b"%d" % i
                       for i in range(6000)} | {"zzz": b"z"},
                      "x", "t")
        self.save()

    def test_stop_many_files(self):
        self.many()
        self.stop(self.start(
            lambda tmp: (tmp / "d0").is_dir())[0])

    def test_stop_within_a_file(self):
        """Polled per block: no wait for the whole blob."""
        size, block = 1 << 29, bytes(1 << 20)
        h, z = hashlib.sha256(), zlib.compressobj(1)
        parts = []
        for _ in range(size // len(block)):
            h.update(block)
            parts.append(z.compress(block))
        blob = h.hexdigest()
        self.r.objs[blob] = b"".join(parts) + z.flush()
        tree = json.dumps({"big": blob}).encode()
        for raw in (tree, json.dumps(
                {"tree": hashlib.sha256(tree).hexdigest(),
                 "message": "m"}).encode()):
            self.r.head = hashlib.sha256(raw).hexdigest()
            self.r.objs[self.r.head] = zlib.compress(raw)
        self.save()

        def writing(tmp):
            try:
                return (tmp / "big").stat().st_size > 1 << 20
            except FileNotFoundError:
                return False
        self.stop(self.start(writing)[0])

    def test_collision(self):
        """Files are created exclusively."""
        self.many()
        proc, tmp = self.start(lambda tmp: (tmp / "d0").is_dir())
        (tmp / "zzz").write_bytes(b"other")
        out, err = proc.communicate(timeout=60)
        self.assertEqual(
            (proc.returncode, out, err),
            (1, "", "Error: 'zzz' collides with another file "
             "(case-insensitive file system?)\n"))
        self.assertFalse((self.dir / "out").exists())
        self.assertEqual(self.leftovers(), [])


gold = fixlib.Gold("export")


class Outputs(Base):
    """Exit code, output and files of many command lines:
    those kept in export.dat."""

    def both(self, *args):
        """(status, out, err, files), as kept."""
        want = gold.of(self,
                       subs=[(str(self.dir), "<D>")])
        if os.name != "nt":
            # the answers were taken on Windows
            want = (*want[:2], want[2].replace("\\", "/"), want[3])
        got = self.result(self.run_tool(*args), args)
        self.assertEqual(got, want, args)
        self.assertEqual(self.leftovers(), [])
        return got

    def result(self, r, args):
        out = self.dir / "out"
        tree = None
        if len(args) > 1 and args[1] == "out" and out.is_dir():
            plain = self.dir / "plain"
            plain.mkdir(exist_ok=True)
            self.assertEqual(out.stat().st_mode,
                             plain.stat().st_mode)
            tree = files_of(out)
            shutil.rmtree(out)
        return (r.returncode, r.stdout, r.stderr, tree)

    def test_outputs(self):
        r = self.r
        c1 = r.commit({"a.txt": b"one", "s/b": b"b" * 70000},
                      "x", "t1")
        r.commit({"a.txt": b"two", "Я": b""}, "x", "t2")
        fixlib.write_zip(self.zip, r.objs.items(), r.head)
        (self.dir / "full").mkdir()
        (self.dir / "full" / "f").write_bytes(b"keep")
        (self.dir / "junk.zip").write_bytes(b"j" * 100)
        (self.dir / "0.zip").write_bytes(b"")
        for args in ((), ("-h",), ("--help", "x"), ("a",),
                     ("a", "b", "c", "d"), ("r.zip", "out"),
                     ("r.zip", "out", c1[:8].upper()),
                     ("r.zip", "out", c1), ("r.zip", "out", ""),
                     ("./r.zip/", "out"), ("r.zip", "out", "zz"),
                     (".//x/./no.zip", "out"),
                     ("x/../no.zip", "out"), (".", "out"),
                     ("r.zip", "full"), ("r.zip", "r.zip"),
                     ("r.zip", "."), ("junk.zip", "out"),
                     ("0.zip", "out")):
            with self.subTest(args=args):
                self.both(*args)
        self.assertEqual((self.dir / "full" / "f").read_bytes(),
                         b"keep")

    def test_bad_trees(self):
        h = hashlib.sha256(b"q").hexdigest()
        for tree in ({"../e": h}, {"a": 1}, {"a": "ab"},
                     {"a": h, "A": h}, {"a": h, "a/b": h},
                     {"z/..": h, "a": 1}, {"d/a": h},
                     {"con.txt": h}, {"b": h, "a": 1}):
            with self.subTest(tree=tree):
                self.r.objs.clear()
                raw = json.dumps(tree).encode()
                for data in (raw, json.dumps(
                        {"tree": hashlib.sha256(raw).hexdigest(),
                         "message": "m"}).encode()):
                    head = hashlib.sha256(data).hexdigest()
                    self.r.objs[head] = zlib.compress(data)
                fixlib.write_zip(self.zip, self.r.objs.items(),
                                 head)
                if "A" in tree and not fixlib.CASE_INSENSITIVE:
                    # two files here; the kept answer is not for us
                    r = self.run_tool("r.zip", "out")
                    self.assertIn("is missing", r.stderr)
                    kept = gold.of(self, subs=[
                        (str(self.dir), "<D>")])
                    self.assertEqual(kept[0], 1)
                    continue
                self.assertEqual(self.both("r.zip", "out")[0], 1)


if __name__ == "__main__":
    unittest.main()
