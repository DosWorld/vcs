"""
Large file guards: bounded peek/size of objects,
diff and merge limits, fsck by blocks, web pages and
snapshot of a big file.
Run: python -m unittest discover -s tests
"""
import hashlib
import io
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import tracemalloc
import unittest
import urllib.request
import zipfile
import zlib
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import vcsmerge  # noqa: E402
import vcsvalid  # noqa: E402
from srvutil import start_server  # noqa: E402

MB = 1 << 20
CLI = str(ROOT / "vcs-cli.py")


def blocks(raw: bytes, n: int = 64 << 10):
    return (raw[i:i + n] for i in range(0, len(raw), n))


class Peek(unittest.TestCase):
    def test_peek_and_size(self):
        raw = zlib.compress(bytes(40 * MB))
        tracemalloc.start()
        head, more = vcsvalid.peek(blocks(raw), MB)
        size = vcsvalid.unpacked_size(blocks(raw))
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        self.assertEqual((len(head), more, size),
                         (MB, True, 40 * MB))
        self.assertLess(peak, 8 * MB)
        small = zlib.compress(b"abc")
        self.assertEqual(vcsvalid.peek(blocks(small), 3),
                         (b"abc", False))
        self.assertEqual(vcsvalid.peek(blocks(small), 2),
                         (b"ab", True))

    def test_merge_large_is_binary(self):
        merged, conflicts = vcsmerge.merge_trees(
            {"f": "b"}, {"f": "o"}, {"f": "t"},
            lambda h: None, lambda data: data)
        self.assertEqual((merged, conflicts), ({"f": "t"}, ["f"]))


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def vcs(self, *args, ok=True):
        r = subprocess.run([sys.executable, CLI, *args],
                           cwd=self.d, capture_output=True,
                           text=True, env=dict(os.environ,
                                               VCS_USER="u"))
        self.assertEqual(r.returncode == 0, ok,
                         r.stdout + r.stderr)
        return r.stdout

    def test_diff_large_and_fsck(self):
        self.vcs("init")
        (self.d / "big.txt").write_text("x\n" * MB)
        (self.d / "s.txt").write_text("same")
        (self.d / "s2.txt").write_text("same")
        self.vcs("commit", "-m", "1")
        (self.d / "big.txt").write_text("y\n" * MB)
        self.assertIn("Large file big.txt differs",
                      self.vcs("diff"))
        self.vcs("commit", "-m", "2")
        self.assertIn("(2 commits, 3 blobs verified)",
                      self.vcs("fsck"))
        objs = self.d / ".myvcs" / "objects"
        sha = hashlib.sha256(b"same").hexdigest()
        (objs / sha[:2] / sha).write_bytes(zlib.compress(b"evil"))
        self.assertIn("corrupted blob", self.vcs("fsck", ok=False))

    def test_fsck_tags_hashes_and_paths(self):
        self.vcs("init")
        (self.d / "a").write_text("1")
        self.vcs("commit", "-m", "1")
        self.vcs("tag", "v1")
        (self.d / "a").write_text("2")
        self.vcs("commit", "-m", "2")
        self.assertIn("(2 commits, 2 blobs verified)",
                      self.vcs("fsck"))
        objs = self.d / ".myvcs" / "objects"
        v1 = (self.d / ".myvcs" / "tags" / "v1").read_text().strip()
        head = (self.d / ".myvcs" / "HEAD").read_text().strip()
        c = json.loads(zlib.decompress(
            (objs / head[:2] / head).read_bytes()))
        c["message"] = "forged"  # valid JSON, wrong hash
        (objs / head[:2] / head).write_bytes(
            zlib.compress(json.dumps(c).encode()))
        out = self.vcs("fsck", ok=False)
        self.assertIn(f"corrupted commit {head[:12]}", out)
        (objs / v1[:2] / v1).unlink()
        out = self.vcs("fsck", ok=False)
        self.assertIn(f"missing commit {v1[:12]} (tag v1)", out)
        self.assertIn("corrupted commit", out)  # both reported

    def test_bad_arguments_refused(self):
        self.vcs("init")
        out = self.vcs("push", "--dryrun", ok=False)
        self.assertIn("unknown option '--dryrun'", out)
        self.assertIn("unknown option", self.vcs(
            "gc", "1", "--dryrun", ok=False))
        self.assertIn("too many", self.vcs(
            "status", "x", ok=False))
        self.assertIn("unknown command", self.vcs(
            "comit", ok=False))
        self.assertIn("needs an argument", self.vcs(
            "show", ok=False))
        self.assertIn("one of", self.vcs(
            "reset", "--soft", "--hard", ok=False))
        self.assertIn("not found", self.vcs(
            "checkout", "abcdef", ok=False))
        self.vcs("commit", "-m", "-dash message")
        self.assertIn("-dash message",
                      self.vcs("log", "--oneline"))

    def test_tags(self):
        self.vcs("init")
        (self.d / "a").write_text("1")
        self.vcs("commit", "-m", "1")
        head = (self.d / ".myvcs" / "HEAD").read_text()
        for bad in ("../HEAD", "..", "a/b", "con", "x.", "-x"):
            self.vcs("tag", bad, ok=False)
        self.assertEqual((self.d / ".myvcs" / "HEAD").read_text(),
                         head)
        self.vcs("tag", "v1.0")
        (self.d / "a").write_text("2")
        self.vcs("commit", "-m", "2")
        self.assertIn("exists", self.vcs("tag", "v1.0", ok=False))
        self.assertIn(head[:12], self.vcs("tag"))
        self.vcs("tag", "v1.0", "-f")
        self.assertNotIn(head[:12], self.vcs("tag"))

    def test_damaged_config_kept(self):
        self.vcs("init")
        cfg = self.d / ".myvcs" / "config.json"
        cfg.write_text('{"remote": "http://x/r", "tok')
        self.assertIn("damaged", self.vcs("user", "bob", ok=False))
        self.assertEqual(cfg.read_text(),
                         '{"remote": "http://x/r", "tok')

    @unittest.skipIf(os.name == "nt", "POSIX modes")
    def test_config_private(self):
        self.vcs("init")
        cfg = self.d / ".myvcs" / "config.json"
        self.vcs("token", "secret")
        self.assertEqual(cfg.stat().st_mode & 0o777, 0o600)

    def test_clone_rollback_removes_files(self):
        """A clone that fails after writing files leaves
        nothing behind."""
        dest = self.d / "c"
        dest.mkdir()
        cwd = os.getcwd()

        def pull():
            Path("f.txt").write_text("written")
            Path("d").mkdir()
            Path("d/g").write_text("x")
            os.chmod("d/g", 0o444)
            raise KeyboardInterrupt
        spec = importlib.util.spec_from_file_location("cli", CLI)
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        try:
            with mock.patch.object(cli, "cmd_pull", pull), \
                    mock.patch.object(cli, "cmd_remote"), \
                    mock.patch("sys.stdout"), \
                    self.assertRaises(KeyboardInterrupt):
                cli.cmd_clone("http://x/r", str(dest))
        finally:
            os.chdir(cwd)
        self.assertEqual(list(dest.iterdir()), [])

    def test_damaged_head_tree_is_an_error(self):
        """Read as empty, a lost tree made every file look
        new (a commit would then re-add, a checkout
        delete)."""
        self.vcs("init")
        (self.d / "a.txt").write_text("1")
        self.vcs("commit", "-m", "1")
        first = self.vcs("log", "--oneline").split()[0]
        (self.d / "a.txt").write_text("2")
        self.vcs("commit", "-m", "2")
        head = (self.d / ".myvcs" / "HEAD").read_text().strip()
        objs = self.d / ".myvcs" / "objects"
        tree = json.loads(zlib.decompress(
            (objs / head[:2] / head).read_bytes()))["tree"]
        (objs / tree[:2] / tree).unlink()
        for cmd in (["status"], ["diff"], ["show", head[:8]]):
            out = self.vcs(*cmd, ok=False)
            self.assertIn("missing or damaged", out)
        self.vcs("reset", "--hard", first)  # a way out
        self.assertEqual((self.d / "a.txt").read_text(), "1")
        self.vcs("reset", "--soft", head[:8])
        self.vcs("status", ok=False)
        (self.d / "a.txt").write_text("2")
        self.vcs("commit", "-m", "x")  # same files: tree stored
        self.assertIn("clean", self.vcs("status"))
        self.vcs("reset", "--hard", first)
        self.assertEqual((self.d / "a.txt").read_text(), "1")


class Web(unittest.TestCase):
    def test_blob_page_and_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            proc, port = start_server(d / "store")
            try:
                w = d / "w"
                w.mkdir()
                data = b"line\n" * (MB // 2)  # 2.5 MB
                (w / "big.txt").write_bytes(data)
                env = dict(os.environ, VCS_USER="u")
                for args in (["init"], ["remote",
                             f"http://127.0.0.1:{port}/r"],
                             ["commit", "-m", "m"], ["push"]):
                    subprocess.run([sys.executable, CLI, *args],
                                   cwd=w, env=env, check=True,
                                   capture_output=True)
                base = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(
                        f"{base}/blob/r?path=big.txt") as r:
                    page = r.read().decode()
                self.assertIn("only the first 1.0 MB", page)
                self.assertLess(len(page), 3 * MB)
                with urllib.request.urlopen(
                        f"{base}/snapshot/r") as r:
                    zf = zipfile.ZipFile(io.BytesIO(r.read()))
                self.assertEqual(zf.read("r/big.txt"), data)
            finally:
                proc.terminate()
                proc.wait(10)


if __name__ == "__main__":
    unittest.main()
