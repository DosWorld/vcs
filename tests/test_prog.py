"""
Progress bar: none without a terminal; the exporter
draws it when VCS_PROGRESS asks for it. The phases of
Vprog are tested in test_ob7.
Run: python -m unittest discover -s tests
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fixlib  # noqa: E402
from srvutil import start_server  # noqa: E402
from clicmd import client, exporter  # noqa: E402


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

    def run_tool(self, cmd, *args, cwd=None, bar=False):
        env = {k: v for k, v in os.environ.items()
               if k not in ("VCS_PROGRESS", "VCS_TOKEN")}
        env["VCS_PACK_MB"] = "1"
        if bar:
            env["VCS_PROGRESS"] = "1"
        r = subprocess.run([*cmd, *map(str, args)], env=env,
                           cwd=cwd or self.dir,
                           stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = r.stdout.replace(b"\r\n", b"\n")
        self.assertNotIn(b"\r", out)
        return out, r.stderr

    def check_bar(self, err, *labels):
        for label in labels:
            self.assertIn(b"\r" + label.encode() + b"  ", err)
        self.assertTrue(err.endswith(b" \r"), err[-80:])
        self.assertNotIn(b"\n", err)

    def session(self, name):
        """commit, push, clone, fsck: (out, err) of each."""
        work = self.dir / name
        work.mkdir()

        def vcs(*args, cwd=work):
            return self.run_tool(client(), *args, cwd=cwd)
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

    def test_no_tty_output_unchanged(self):
        res = self.session("off")
        for _, err in res.values():
            self.assertEqual(err, b"")
        self.assertIn(b"  pack 1/", res["push"][0])

    def test_export(self):
        files = {"a.txt": b"one", "d/b": b"two"}
        # long enough to pass the delay of the bar
        files.update((f"f/{i}", b"%d" % i) for i in range(4000))
        repo = fixlib.Repo()
        repo.commit(files, "x", "t")
        archive = self.dir / "e.zip"
        fixlib.write_zip(archive, repo.objs.items(), repo.head)
        out, err = self.run_tool(exporter(), archive, "e-off")
        self.assertEqual(err, b"")
        out_on, err = self.run_tool(exporter(), archive, "e-on",
                                    bar=True)
        self.check_bar(err, "export")
        # the last redraw may be missed
        self.assertRegex(err, rb"\d+/4002 files")
        self.assertEqual(out_on, out.replace(b"e-off", b"e-on"))


if __name__ == "__main__":
    unittest.main()
