"""
Tests of the working copy check, the repair of a
damaged .myvcs by init, and clone with tokens.
Run: python -m unittest discover -s tests
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from srvutil import start_server  # noqa: E402
from vcsauth import token_hash  # noqa: E402

CLI = str(ROOT / "vcs-cli.py")
TOKEN = "secret-token"
NOT_REPO = "not a vcs repository (run 'vcs init' first)"
DAMAGED = ".myvcs is damaged: objects/ is missing."


def vcs(cwd, *args, token=""):
    """Return (exit code, stdout + stderr)."""
    env = dict(os.environ, VCS_TOKEN=token, VCS_USER="alice")
    r = subprocess.run([sys.executable, CLI, *args], cwd=cwd,
                       env=env, capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr


class WorkingCopy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.meta = self.dir / ".myvcs"

    def damage(self):
        self.meta.mkdir()
        (self.meta / "config.json").write_text(
            json.dumps({"user": "bob"}))
        (self.dir / "a.txt").write_text("a")

    def test_no_repository(self):
        for args in (("status",), ("commit", "m"), ("push",),
                     ("log",), ("remote",), ("reset",)):
            code, out = vcs(self.dir, *args)
            self.assertEqual(code, 1, args)
            self.assertIn(NOT_REPO, out, args)
        self.assertFalse(self.meta.exists())

    def test_damaged_then_repaired(self):
        self.damage()
        code, out = vcs(self.dir, "commit", "m")
        self.assertEqual(code, 1)
        self.assertIn(DAMAGED, out)
        self.assertIn("Run 'vcs init' to repair it.", out)
        self.assertNotIn("Traceback", out)
        self.assertEqual(os.listdir(self.meta), ["config.json"])
        code, out = vcs(self.dir, "init")
        self.assertEqual(code, 0, out)
        self.assertIn("Repaired .myvcs (created objects/, "
                      "tags/, HEAD).", out)
        self.assertEqual(vcs(self.dir, "user"), (0, "bob\n"))
        code, out = vcs(self.dir, "commit", "m")
        self.assertEqual(code, 0, out)
        self.assertEqual(vcs(self.dir, "fsck")[0], 0)
        self.assertIn("already initialized",
                      vcs(self.dir, "init")[1])

    def test_real_world_layout_repaired(self):
        self.damage()
        (self.meta / "INDEX").write_text(json.dumps(
            {"a.txt": [1, 1, "0" * 64]}))
        (self.meta / "LOCK").write_bytes(b"")
        self.assertIn(DAMAGED, vcs(self.dir, "commit", "m")[1])
        code, out = vcs(self.dir, "init")
        self.assertEqual(code, 0, out)
        code, out = vcs(self.dir, "commit", "m")
        self.assertEqual(code, 0, out)
        self.assertEqual(vcs(self.dir, "fsck")[0], 0)

    def test_not_a_directory(self):
        self.meta.write_text("x")
        for cmd in ("status", "init"):
            code, out = vcs(self.dir, cmd)
            self.assertEqual(
                (code, out),
                (1, "Error: .myvcs is not a directory.\n"), cmd)

    def test_objects_or_tags_is_a_file(self):
        for name in ("objects", "tags"):
            self.meta.mkdir(exist_ok=True)
            (self.meta / name).write_text("x")
            for cmd in ("status", "init"):
                code, out = vcs(self.dir, cmd)
                self.assertEqual(code, 1, out)
                self.assertIn(f"{name} is not a directory", out)
                self.assertNotIn("Traceback", out)
            (self.meta / name).unlink()

    def test_damaged_with_history(self):
        self.damage()
        (self.meta / "HEAD").write_text("0" * 64)
        for cmd in ("init", "status"):
            code, out = vcs(self.dir, cmd)
            self.assertEqual(code, 1, cmd)
            self.assertIn("History is lost", out, cmd)
        self.assertFalse((self.meta / "objects").exists())


class CloneToken(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.dir = Path(tmp.name)
        users = {"alice": {"token_sha256": token_hash(TOKEN),
                           "role": "write"},
                 "bob": {"token_sha256": token_hash("--clear"),
                         "role": "read"}}
        (cls.dir / "users.json").write_text(json.dumps(users))
        server, port = start_server(
            cls.dir / "store", "-u", str(cls.dir / "users.json"))
        cls.addClassCleanup(server.wait, 10)
        cls.addClassCleanup(server.terminate)  # runs first
        cls.url = f"http://127.0.0.1:{port}/proj"
        src = cls.dir / "src"
        src.mkdir()
        (src / "a.txt").write_text("a")
        for args in (("init",), ("remote", cls.url),
                     ("commit", "m"), ("push",)):
            code, out = vcs(src, *args, token=TOKEN)
            assert code == 0, out

    def test_without_token_hints(self):
        for args in (("clone", self.url, "no"),
                     ("repos", self.url.rsplit("/", 1)[0])):
            code, out = vcs(self.dir, *args)
            self.assertEqual(code, 1, out)
            self.assertIn("401", out)
            self.assertIn("Hint: set VCS_TOKEN", out)
        self.assertFalse((self.dir / "no").exists())

    def test_token_option(self):
        """Saved in the clone and used by its pull (the
        server refuses requests without it)."""
        for name, args in (
                ("t1", ("--token", TOKEN, self.url, "t1")),
                ("t2", (self.url, f"--token={TOKEN}", "t2"))):
            code, out = vcs(self.dir, "clone", *args)
            self.assertEqual(code, 0, out)
            dest = self.dir / name
            self.assertEqual((dest / "a.txt").read_text(), "a")
            cfg = json.loads(
                (dest / ".myvcs" / "config.json").read_text())
            self.assertEqual(cfg["token"], TOKEN)
            code, out = vcs(dest, "pull")
            self.assertEqual(code, 0, out)

    def test_token_missing_value(self):
        for args in ((self.url, "--token"),
                     (self.url, "--token=")):
            code, out = vcs(self.dir, "clone", *args)
            self.assertEqual(
                (code, out),
                (1, "Error: --token needs a value.\n"))
        code, out = vcs(self.dir, "pull", "--token", "x")
        self.assertIn("unknown option '--token'", out)

    def test_bad_token_leaves_nothing(self):
        empty = self.dir / "empty"
        empty.mkdir()
        for name in ("gone", "empty"):
            code, out = vcs(self.dir, "clone", "--token", "bad",
                            self.url, name)
            self.assertEqual(code, 1, out)
            self.assertIn("401", out)
        self.assertFalse((self.dir / "gone").exists())
        self.assertEqual(os.listdir(empty), [])

    def test_token_named_like_a_flag(self):
        code, out = vcs(self.dir, "clone", "--token",
                        "--clear", self.url, "flag")
        self.assertEqual(code, 0, out)
        cfg = self.dir / "flag" / ".myvcs" / "config.json"
        self.assertEqual(
            json.loads(cfg.read_text())["token"], "--clear")

    def test_invalid_token_not_printed(self):
        bad = ("Sec ret", "Sec\r\nret", "Sec\u00e9ret")
        for value in bad:
            for args in (("clone", "--token", value,
                          self.url, "inv"),
                         ("token", value)):
                code, out = vcs(self.dir / "src", *args)
                self.assertEqual(
                    (code, out), (1, "Error: invalid token.\n"))
            code, out = vcs(self.dir, "clone", self.url,
                            "inv", token=value)
            self.assertEqual(code, 1, out)
            self.assertIn("Error: invalid token.", out)
            self.assertNotIn("Sec", out)
            self.assertNotIn("Traceback", out)
        self.assertFalse((self.dir / "inv").exists())

    def test_mistyped_option_not_printed(self):
        for args in (("token", "-Secret"),
                     ("clone", "--tokn=Secret", self.url)):
            code, out = vcs(self.dir / "src", *args)
            self.assertEqual(code, 1, out)
            self.assertIn("unknown option", out)
            self.assertNotIn("Secret", out)

    def test_with_env_token(self):
        code, out = vcs(self.dir, "clone", self.url, "yes",
                        token=TOKEN)
        self.assertEqual(code, 0, out)
        self.assertEqual(
            (self.dir / "yes" / "a.txt").read_text(), "a")


if __name__ == "__main__":
    unittest.main()
