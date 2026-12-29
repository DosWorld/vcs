"""
Task 149: the client finds .myvcs in a parent folder;
commit and clean are limited to the current folder, the
other commands work on the whole copy.
Run: python -m unittest tests.test_root
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from srvutil import start_server  # noqa: E402
from clicmd import client  # noqa: E402
import fixlib  # noqa: E402

NT = os.name == "nt"
NOWINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def link_dir(link: Path, target: Path) -> None:
    """A junction on Windows (no rights needed), else a
    symbolic link."""
    if NT:
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link),
             str(target)], check=True, capture_output=True,
            creationflags=NOWINDOW)
    else:
        os.symlink(target, link, target_is_directory=True)


class Base(unittest.TestCase):
    """A copy w: top.txt, sub/s.txt, sub/in/i.txt,
    other/o.txt, committed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.w = self.root / "w"
        self.w.mkdir()
        self.vcs("init")
        self.write("top.txt", "top")
        self.write("sub/s.txt", "s")
        self.write("sub/in/i.txt", "i")
        self.write("other/o.txt", "o")
        self.vcs("commit", "-m", "base")
        self.sub = self.w / "sub"
        self.deep = self.sub / "in"

    def vcs(self, *args, cwd=None, code=0):
        r = subprocess.run(
            [*client(), *args], cwd=cwd or self.w,
            capture_output=True, text=True, timeout=60,
            creationflags=NOWINDOW,
            # PWD: the path as given, as a shell sets it
            env=dict(os.environ, VCS_USER="alice",
                     PWD=str(cwd or self.w)))
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, code, out)
        return out

    def write(self, rel, text):
        p = self.w / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def read(self, rel):
        return (self.w / rel).read_text()

    def head(self, w=None):
        return (w or self.w).joinpath(
            ".myvcs", "HEAD").read_text().strip()

    def tree(self, w=None):
        """{path: content} of HEAD."""
        cwd = os.getcwd()
        os.chdir(w or self.w)
        try:
            commit = fixlib.load_json(fixlib.get_head())
            return {
                n: fixlib.read_object(s).decode()
                for n, s in fixlib.load_json(
                    commit["tree"]).items()}
        finally:
            os.chdir(cwd)

    def stored(self, data: bytes) -> bool:
        sha = fixlib.sha_of(data)
        return (self.w / ".myvcs" / "objects" / sha[:2] /
                sha).exists()

    def index(self):
        return json.loads(
            (self.w / ".myvcs" / "INDEX").read_text())


class Search(Base):
    def test_status_and_diff_show_the_whole_copy(self):
        self.write("top.txt", "top2")
        self.write("sub/in/new.txt", "n")
        for cwd in (self.sub, self.deep):
            out = self.vcs("status", "-s", cwd=cwd)
            self.assertIn("M top.txt", out)
            self.assertIn("A sub/in/new.txt", out)
            self.assertIn("-top", self.vcs("diff", cwd=cwd))
            self.assertIn("base", self.vcs("log", cwd=cwd))
        self.vcs("tag", "v1", cwd=self.deep)
        self.assertTrue((self.w / ".myvcs/tags/v1").is_file())
        self.vcs("user", "bob", cwd=self.deep)
        self.assertEqual(
            self.vcs("user", cwd=self.w).strip(), "bob")
        self.assertFalse((self.deep / ".myvcs").exists())

    def test_reset_hard_takes_the_whole_copy(self):
        self.write("top.txt", "changed")
        self.write("sub/s.txt", "changed")
        self.vcs("reset", "--hard", self.head()[:8],
                 cwd=self.deep)
        self.assertEqual(self.read("top.txt"), "top")
        self.assertEqual(self.read("sub/s.txt"), "s")

    def test_nearest_copy_wins(self):
        self.vcs("init", cwd=self.sub)
        head = self.head()
        self.vcs("commit", "-m", "inner", cwd=self.deep)
        self.assertEqual(self.head(), head)
        self.assertEqual(
            sorted(self.tree(self.sub)), ["in/i.txt"])

    def test_damaged_nearest_copy_stops_the_search(self):
        head = self.head()
        (self.sub / ".myvcs").mkdir()
        for args in (("status",), ("commit", "-m", "x"),
                     ("clean", "-f")):
            out = self.vcs(*args, cwd=self.deep, code=1)
            self.assertIn("damaged", out)
        (self.sub / ".myvcs").rmdir()
        (self.sub / ".myvcs").write_text("x")
        out = self.vcs("status", cwd=self.deep, code=1)
        self.assertIn("not a directory", out)
        self.assertEqual(self.head(), head)

    def test_no_copy_at_all(self):
        d = self.root / "plain" / "a"
        d.mkdir(parents=True)
        out = self.vcs("status", cwd=d, code=1)
        self.assertIn("not a vcs repository", out)
        self.assertEqual(list(d.iterdir()), [])

    def test_ceiling(self):
        """The search ends below VCS_CEILING; the current
        folder is always looked at."""
        def run(cwd, ceiling):
            return subprocess.run(
                [*client(), "status"], cwd=cwd,
                capture_output=True, text=True,
                creationflags=NOWINDOW,
                env=dict(os.environ, VCS_CEILING=str(ceiling)))
        self.assertEqual(run(self.deep, self.root).returncode, 0)
        self.assertEqual(run(self.w, self.w).returncode, 0)
        for ceiling in (self.w, self.sub):
            r = run(self.deep, ceiling)
            self.assertEqual(r.returncode, 1)
            self.assertIn("not a vcs repository",
                          r.stdout + r.stderr)

    def test_inside_the_meta_folder(self):
        meta = self.w / ".myvcs"
        for cwd in (meta, meta / "objects"):
            for args in (("status",), ("commit", "-m", "x"),
                         ("clean", "-f")):
                out = self.vcs(*args, cwd=cwd, code=1)
                self.assertIn("inside .myvcs", out)
        self.assertIn("clean", self.vcs("status"))

    def test_lock_from_a_subfolder(self):
        cwd = os.getcwd()
        os.chdir(self.w)
        try:
            self.assertTrue(fixlib.lock_repo())
        finally:
            os.chdir(cwd)
        try:
            out = self.vcs("status", cwd=self.deep, code=1)
            self.assertIn("another vcs command", out)
        finally:
            os.close(fixlib._LOCKS.pop())

    def test_interrupted_checkout_is_finished(self):
        head = self.head()
        tree = fixlib.load_json
        cwd = os.getcwd()
        os.chdir(self.w)
        try:
            sha = tree(head)["tree"]
        finally:
            os.chdir(cwd)
        (self.w / "other/o.txt").unlink()
        (self.w / ".myvcs/TARGET").write_text(
            json.dumps({"tree": sha, "head": head}))
        out = self.vcs("status", cwd=self.deep)
        self.assertIn("Finishing", out)
        self.assertEqual(self.read("other/o.txt"), "o")


class Commit(Base):
    def test_only_the_current_folder(self):
        self.write("top.txt", "outside")
        self.write("outside_new.txt", "new outside")
        (self.w / "other/o.txt").unlink()
        self.write("sub/s.txt", "s2")
        self.write("sub/in/new.txt", "n")
        (self.deep / "i.txt").unlink()
        self.vcs("commit", "-m", "part", cwd=self.sub)
        self.assertEqual(self.tree(), {
            "top.txt": "top", "other/o.txt": "o",
            "sub/s.txt": "s2", "sub/in/new.txt": "n"})
        self.assertFalse(self.stored(b"new outside"))
        self.assertFalse(self.stored(b"outside"))
        out = self.vcs("status", "-s")
        self.assertIn("M top.txt", out)
        self.assertIn("A outside_new.txt", out)
        self.assertIn("D other/o.txt", out)
        self.assertNotIn("sub/", out)

    def test_same_tree_as_from_the_root(self):
        self.write("sub/s.txt", "s2")
        v = self.root / "v"
        shutil.copytree(self.w, v)
        self.vcs("commit", "-m", "a", cwd=self.sub)
        self.vcs("commit", "-m", "a", cwd=v)
        trees = []
        cwd = os.getcwd()
        for w in (self.w, v):
            os.chdir(w)
            trees.append(
                fixlib.load_json(fixlib.get_head())["tree"])
            os.chdir(cwd)
        self.assertEqual(trees[0], trees[1])

    def test_nothing_inside(self):
        self.write("top.txt", "outside")
        head = self.head()
        out = self.vcs("commit", "-m", "x", cwd=self.deep)
        self.assertIn("no changes in sub/in/", out)
        self.assertEqual(self.head(), head)

    def test_prefix_is_a_whole_name(self):
        self.write("src/a.txt", "a")
        self.write("src2/x.txt", "x")
        self.vcs("commit", "-m", "two")
        self.write("src/a.txt", "a2")
        self.write("src2/x.txt", "x2")
        (self.w / "srcf").write_text("f")
        self.vcs("commit", "-m", "src", cwd=self.w / "src")
        t = self.tree()
        self.assertEqual(t["src/a.txt"], "a2")
        self.assertEqual(t["src2/x.txt"], "x")
        self.assertNotIn("srcf", t)

    def test_all_files_of_the_folder_deleted(self):
        (self.sub / "s.txt").unlink()
        (self.deep / "i.txt").unlink()
        self.vcs("commit", "-m", "gone", cwd=self.sub)
        self.assertEqual(
            sorted(self.tree()), ["other/o.txt", "top.txt"])

    def test_file_became_a_folder(self):
        self.write("a", "file")
        self.write("sub/b", "file too")
        self.vcs("commit", "-m", "files")
        (self.w / "a").unlink()
        (self.sub / "b").unlink()
        self.write("a/c/n.txt", "n")
        self.write("sub/b/m.txt", "m")
        self.vcs("commit", "-m", "a", cwd=self.w / "a" / "c")
        t = self.tree()
        self.assertNotIn("a", t)
        self.assertEqual(t["a/c/n.txt"], "n")
        self.assertEqual(t["sub/b"], "file too")
        self.vcs("commit", "-m", "b", cwd=self.sub / "b")
        t = self.tree()
        self.assertNotIn("sub/b", t)
        self.assertEqual(t["sub/b/m.txt"], "m")
        self.vcs("fsck")

    def test_first_commit(self):
        w = self.root / "fresh"
        (w / "d").mkdir(parents=True)
        self.vcs("init", cwd=w)
        (w / "top.txt").write_text("t")
        (w / "d/f.txt").write_text("f")
        self.vcs("commit", "-m", "first", cwd=w / "d")
        self.assertEqual(self.tree(w), {"d/f.txt": "f"})

    def test_ignored_folder(self):
        self.write(".myvcsignore", "skip\nsub/gen\n*.dir\n")
        self.vcs("commit", "-m", "ignore")
        head = self.head()
        for name in ("skip", "skip/deeper", "sub/gen", "x.dir",
                     "build/x"):
            self.write(name + "/f.txt", "ignored file")
            for args in (("commit", "-m", "x"), ("clean",),
                         ("clean", "-f")):
                out = self.vcs(*args, cwd=self.w / name, code=1)
                self.assertIn("is ignored", out)
            self.assertEqual(self.read(name + "/f.txt"),
                             "ignored file")
            self.vcs("status", cwd=self.w / name)
        self.assertEqual(self.head(), head)
        self.assertFalse(self.stored(b"ignored file"))

    def test_index_keeps_the_other_files(self):
        old = 1_600_000_000
        for p in self.w.rglob("*.txt"):
            os.utime(p, (old, old))
        self.vcs("status")
        full = self.index()
        self.assertIn("top.txt", full)
        self.write("sub/in/new.txt", "n")
        for args in (("commit", "-m", "x"), ("clean",)):
            self.vcs(*args, cwd=self.deep)
            now = self.index()
            for name in full:
                self.assertEqual(now.get(name), full[name])


class Clean(Base):
    def test_only_the_current_folder(self):
        self.write("junk.txt", "j")
        self.write("other/junk.txt", "j")
        self.write("sub/junk.txt", "j")
        self.write("sub/in/junk.txt", "j")
        for d in ("empty", "sub/empty/deeper", "sub/in/e"):
            (self.w / d).mkdir(parents=True)
        out = self.vcs("clean", cwd=self.sub)
        self.assertIn("  sub/junk.txt", out)
        self.assertIn("  sub/in/junk.txt", out)
        self.assertNotIn("  junk.txt", out)
        self.assertNotIn("other/", out)
        self.assertTrue((self.sub / "junk.txt").exists())
        self.vcs("clean", "-f", cwd=self.sub)
        self.assertFalse((self.sub / "junk.txt").exists())
        self.assertFalse((self.deep / "junk.txt").exists())
        self.assertFalse((self.sub / "empty").exists())
        self.assertFalse((self.deep / "e").exists())
        self.assertTrue((self.w / "junk.txt").exists())
        self.assertTrue((self.w / "other/junk.txt").exists())
        self.assertTrue((self.w / "empty").is_dir())

    @unittest.skipUnless(NT or sys.platform == "darwin",
                         "case is folded")
    def test_renamed_in_case_only(self):
        """Tracked files keep their changes (task 151)."""
        os.rename(self.sub, self.w / "x")
        os.rename(self.w / "x", self.w / "SUB")
        os.rename(self.w / "top.txt", self.w / "Top.TXT")
        self.write("SUB/s.txt", "changed")
        self.write("SUB/new.txt", "n")
        for cwd in (self.w / "SUB", self.w):
            self.vcs("clean", "-f", cwd=cwd)
            self.assertEqual(self.read("SUB/s.txt"), "changed")
            self.assertEqual(self.read("SUB/in/i.txt"), "i")
            self.assertEqual(self.read("Top.TXT"), "top")
            self.assertFalse((self.w / "SUB/new.txt").exists())

    def test_ignored_folders_keep_empty_ones(self):
        """Task 152: an empty folder in an ignored one."""
        self.write(".myvcsignore", "out/\n")
        self.vcs("commit", "-m", "rules")
        self.write("junk.txt", "j")
        for d in ("build/empty", "out/a/b", "gone/a"):
            (self.w / d).mkdir(parents=True)
        self.vcs("clean", "-f")
        self.assertTrue((self.w / "build/empty").is_dir())
        self.assertTrue((self.w / "out/a/b").is_dir())
        self.assertFalse((self.w / "gone").exists())

    def test_the_current_folder_stays(self):
        d = self.w / "new" / "leaf"
        d.mkdir(parents=True)
        (d / "j.txt").write_text("j")
        self.vcs("clean", "-f", cwd=d)
        self.assertEqual(list(d.iterdir()), [])


class Paths(Base):
    @unittest.skipUnless(NT, "Windows: cd ignores the case")
    def test_case_of_the_names_on_disk(self):
        self.write("Mixed/In/m.txt", "m")
        self.vcs("commit", "-m", "mixed")
        self.write("Mixed/In/m.txt", "m2")
        self.write("Mixed/In/new.txt", "n")
        self.vcs("commit", "-m", "x",
                 cwd=str(self.w).upper() + r"\mIXED\in")
        t = self.tree()
        self.assertEqual(t["Mixed/In/m.txt"], "m2")
        self.assertEqual(t["Mixed/In/new.txt"], "n")
        self.assertEqual(len(t), 6)

    @unittest.skipUnless(fixlib.CASE_INSENSITIVE,
                         "case-sensitive file system")
    def test_folder_renamed_in_case_only(self):
        self.write("Up/In/m.txt", "m")
        self.write("Up/keep.txt", "k")
        self.vcs("commit", "-m", "up")
        (self.w / "Up").rename(self.w / "up")
        (self.w / "up/In").rename(self.w / "up/in")
        self.write("up/in/m.txt", "m2")
        self.vcs("commit", "-m", "x", cwd=self.w / "up/in")
        t = self.tree()
        self.assertEqual(t["Up/in/m.txt"], "m2")
        self.assertEqual(t["Up/keep.txt"], "k")
        self.assertNotIn("Up/In/m.txt", t)
        self.vcs("fsck")

    def test_link_out_of_the_copy(self):
        out_dir = self.root / "outside"
        out_dir.mkdir()
        (out_dir / "secret.txt").write_text("secret")
        link_dir(self.sub / "link", out_dir)
        head = self.head()
        for args in (("commit", "-m", "x"), ("clean", "-f")):
            out = self.vcs(*args, cwd=self.sub / "link", code=1)
            self.assertIn("link", out)
        self.assertEqual(self.head(), head)
        self.assertTrue((out_dir / "secret.txt").exists())
        self.assertFalse(self.stored(b"secret"))

    def test_link_to_a_folder_of_a_copy(self):
        """From outside the textual parents hold no copy."""
        link_dir(self.root / "jump", self.deep)
        out = self.vcs("status", cwd=self.root / "jump", code=1)
        self.assertIn("not a vcs repository", out)


class Remote(Base):
    def setUp(self):
        super().setUp()
        self.proc, port = start_server(self.root / "st")
        self.addCleanup(self.proc.wait)
        self.addCleanup(self.proc.terminate)
        self.url = f"http://127.0.0.1:{port}/r"
        self.vcs("remote", self.url, cwd=self.deep)

    def test_push_and_pull_from_a_subfolder(self):
        self.vcs("push", cwd=self.deep)
        v = self.root / "v"
        self.vcs("clone", self.url, str(v), cwd=self.root)
        self.write("top.txt", "top2")
        self.vcs("commit", "-m", "two")
        self.vcs("push", cwd=self.deep)
        self.vcs("pull", cwd=v / "sub" / "in")
        self.assertEqual((v / "top.txt").read_text(), "top2")
        self.assertEqual(self.head(v), self.head())

    def test_folder_removed_by_a_pull_from_inside_it(self):
        self.vcs("push")
        v = self.root / "v"
        self.vcs("clone", self.url, str(v), cwd=self.root)
        shutil.rmtree(self.w / "other")
        self.vcs("commit", "-m", "no other")
        self.vcs("push")
        self.vcs("pull", cwd=v / "other")
        self.assertFalse((v / "other/o.txt").exists())
        self.assertEqual(self.head(v), self.head())

    def test_clone_and_init_in_a_subfolder(self):
        self.vcs("push")
        self.vcs("clone", self.url, "here", cwd=self.deep)
        here = self.deep / "here"
        self.assertEqual(self.head(here), self.head())
        self.assertEqual(
            (here / "sub/s.txt").read_text(), "s")
        self.vcs("init", cwd=self.sub)
        self.assertTrue((self.sub / ".myvcs").is_dir())

    def test_repos_uses_the_config_of_the_copy(self):
        self.vcs("push")
        url = self.url.rsplit("/", 1)[0]
        self.assertIn("- r ", self.vcs("repos", url,
                                       cwd=self.deep))
        (self.w / ".myvcs/config.json").write_text("{")
        out = self.vcs("repos", url, cwd=self.deep, code=1)
        self.assertIn("damaged", out)


if __name__ == "__main__":
    unittest.main()
