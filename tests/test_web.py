"""
Unit tests for the server web UI helpers: file stats
(size, last change), the clone box, the dashboard
summary (task 102).
Run: python3 -m unittest discover -s tests
"""
import hashlib
import json
import sys
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import vcshidx  # noqa: E402
import vcshist  # noqa: E402
import vcsops  # noqa: E402
import vcsstore  # noqa: E402

import vcsweb as srv  # noqa: E402


class Repo:
    """In-memory history builder."""

    def __init__(self):
        self.objs = {}
        self.head = ""

    def put(self, data: bytes) -> str:
        sha = hashlib.sha256(data).hexdigest()
        self.objs[sha] = zlib.compress(data)
        return sha

    def commit(self, files: dict, who: str, when: str) -> str:
        tree = self.put(json.dumps(
            {p: self.put(d) for p, d in files.items()},
            sort_keys=True).encode())
        self.head = self.put(json.dumps(
            {"tree": tree, "parent": self.head,
             "author": who, "timestamp": when,
             "message": "m"}).encode())
        return self.head

    def get(self, sha):
        return self.objs.get(sha)


class LastChanges(unittest.TestCase):
    def setUp(self):
        self.r = Repo()
        self.c1 = self.r.commit({"a": b"1", "b": b"1"},
                                "ann", "t1")
        self.c2 = self.r.commit({"a": b"2", "b": b"1",
                                 "d/c": b"c"}, "bob", "t2")
        self.c3 = self.r.commit({"a": b"2", "b": b"22",
                                 "d/c": b"c"}, "cat", "t3")

    def hist(self, path):
        index = vcshist.history_index(self.r.get, self.r.head)
        return [h["hash"] for h in index.get(path, [])]

    def test_index(self):
        self.assertEqual(self.hist("a"), [self.c2, self.c1])
        self.assertEqual(self.hist("b"), [self.c3, self.c1])
        self.assertEqual(self.hist("d/c"), [self.c2])
        self.assertEqual(self.hist("nope"), [])
        first = vcshist.history_index(
            self.r.get, self.r.head)["b"][0]
        self.assertEqual(first, {"hash": self.c3,
                                 "author": "cat",
                                 "timestamp": "t3",
                                 "message": "m"})

    def test_cut_history(self):
        del self.r.objs[self.c1]
        self.assertEqual(self.hist("a"), [self.c2])
        self.assertEqual(self.hist("b"), [self.c3, self.c2])

    def test_file_stats_and_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "r.zip"
            vcsstore.rewrite(path, self.r.objs.items(),
                             self.r.head)
            tree = {"b": hashlib.sha256(b"22").hexdigest()}
            with zipfile.ZipFile(path) as zf:
                st = srv.file_stats(path, zf, self.r.head, tree)
            self.assertEqual(st["b"]["size"], 2)
            self.assertEqual(st["b"]["author"], "cat")
            self.assertEqual(vcshidx._CACHE[
                vcsops.name_key(path)][0], self.r.head)

    def test_fmt_size(self):
        self.assertEqual(srv.fmt_size(5), "5 B")
        self.assertEqual(srv.fmt_size(2048), "2.0 KB")
        self.assertEqual(srv.fmt_size(3 << 20), "3.0 MB")
        self.assertEqual(srv.fmt_size(-1), "?")


class CommitDiff(unittest.TestCase):
    def setUp(self):
        self.r = Repo()
        self.c1 = self.r.commit({"m": b"1\n2\n3\n", "d": b"x\n",
                                 "bin": b"\xff\x00"}, "a", "t1")
        self.c2 = self.r.commit({"m": b"1\ntwo\n3\n", "n": b"new\n",
                                 "bin": b"\xff\x01"}, "b", "t2")

    def test_statuses_and_counts(self):
        d = vcshist.commit_diff(self.r.get, self.c2)
        self.assertEqual(d["parent"], self.c1)
        self.assertEqual(d["commit"]["author"], "b")
        f = {x["path"]: x for x in d["files"]}
        self.assertEqual([(p, f[p]["status"]) for p in sorted(f)],
                         [("bin", "M"), ("d", "D"), ("m", "M"),
                          ("n", "A")])
        self.assertEqual((f["m"]["add"], f["m"]["del"]), (1, 1))
        self.assertIn("+two", f["m"]["lines"])
        self.assertEqual(f["bin"]["note"], "binary file")
        self.assertEqual(f["d"]["lines"], ["@@ -1 +0,0 @@", "-x"])

    def test_root_commit_and_not_a_commit(self):
        d = vcshist.commit_diff(self.r.get, self.c1)
        self.assertEqual(d["parent"], "")
        self.assertTrue(all(x["status"] == "A"
                            for x in d["files"]))
        blob = hashlib.sha256(b"new\n").hexdigest()
        self.assertIsNone(vcshist.commit_diff(self.r.get, blob))
        self.assertIsNone(vcshist.commit_diff(self.r.get,
                                              "0" * 64))

    def test_limits(self):
        old = vcshist.DIFF_MAX_LINES, vcshist.DIFF_MAX_BYTES
        try:
            vcshist.DIFF_MAX_LINES = 3
            d = vcshist.commit_diff(self.r.get, self.c2)
            f = {x["path"]: x for x in d["files"]}
            self.assertEqual(len(f["d"]["lines"]), 2)
            self.assertEqual(f["m"]["lines"], ["@@ -1,3 +1,3 @@"])
            self.assertEqual(f["m"]["note"], "diff truncated")
            self.assertEqual(f["n"]["lines"], [])
            self.assertEqual(f["n"]["add"], 1)
            vcshist.DIFF_MAX_BYTES = 2
            d = vcshist.commit_diff(self.r.get, self.c2)
            self.assertIn("too large", d["files"][2]["note"])
        finally:
            vcshist.DIFF_MAX_LINES, vcshist.DIFF_MAX_BYTES = old

    def test_diff_html(self):
        h = srv.diff_html(["@@ -1 +1 @@", "-<a>", "+b", " c"])
        self.assertIn('<span class="del">-&lt;a&gt;</span>', h)
        self.assertIn('<span class="add">+b</span>', h)
        self.assertIn('<span class="hunk">', h)


class CloneBox(unittest.TestCase):
    def test_escaped_with_button(self):
        h = srv.clone_box("vcs clone http://h/<x>")
        self.assertIn("&lt;x&gt;", h)
        self.assertIn('onclick="copyCmd(this)"', h)
        self.assertIn("function copyCmd",
                      srv.wrap_page("t", "repos", h))


class Dashboard(unittest.TestCase):
    """Task 102: '/' does not fill the archive cache;
    the repo page lists RECENT commits of all counted."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.st = Path(self.tmp.name)
        r = Repo()
        for i in range(srv.RECENT + 10):
            r.commit({"a.txt": f"{i}".encode()}, "u", f"t{i}")
        self.zip = self.st / "dash.zip"
        vcsstore.rewrite(self.zip, sorted(r.objs.items()), r.head)

    def tearDown(self):
        vcsops.drop(self.zip)
        self.tmp.cleanup()

    def test_index_without_archive_cache(self):
        vcsops.drop(self.zip)
        page = srv.index_page(self.st, "http://h")
        self.assertIn(f"Commits: {srv.RECENT + 10}", page)
        self.assertNotIn(vcsops.name_key(self.zip),
                         vcsops._ARCHIVES)

    def test_repo_page_recent(self):
        info = srv.get_repo_details(self.zip)
        self.assertEqual(info["commit_count"], srv.RECENT + 10)
        self.assertEqual(len(info["commits"]), srv.RECENT)
        self.assertEqual(info["commits"][0]["timestamp"],
                         f"t{srv.RECENT + 9}")
        self.assertIn("a.txt", info["tree"])


if __name__ == "__main__":
    unittest.main()
