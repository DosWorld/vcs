"""
Ctrl+C while vcs, vcs-server or vcs_export still load
their modules (task 111): "Cancelled.", exit 130, no
traceback; Python's own handler is back once they are
loaded; a SIGINT ignored at start stays ignored; a
Ctrl+C after the work (while Python exits) is quiet.
Run: python -m unittest discover -s tests
"""
import os
import signal
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Runs a tool as __main__; SIGINT arrives while it
# imports zipfile (every tool does, after the guard).
CHILD = """
import builtins, runpy, signal, sys
real = builtins.__import__
def imp(name, *a, **k):
    if name == "zipfile":
        builtins.__import__ = real
        signal.raise_signal(signal.SIGINT)
    return real(name, *a, **k)
builtins.__import__ = imp
sys.argv = [sys.argv[1], "--help"]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def run(code: str, *args: str, ignore: bool = False):
    return subprocess.run(
        [sys.executable, "-c", code, *args],
        capture_output=True, text=True, timeout=60,
        cwd=ROOT, env=dict(os.environ, PYTHONPATH=str(ROOT)),
        preexec_fn=None if os.name == "nt" else (
            lambda: signal.signal(signal.SIGINT,
                                  signal.SIG_IGN if ignore
                                  else signal.SIG_DFL)))


class Start(unittest.TestCase):
    def test_ctrl_c_while_loading(self):
        for tool in ("vcs-cli.py", "vcs-server.py",
                     "vcs_export.py"):
            r = run(CHILD, str(ROOT / tool))
            self.assertEqual(r.returncode, 130, (tool, r.stderr))
            self.assertIn("Cancelled.", r.stderr, tool)
            self.assertNotIn("Traceback", r.stderr, tool)

    def test_ctrl_c_after_the_work(self):
        code = ("import runpy, signal, sys\n"
                "sys.argv = [sys.argv[1], '--version']\n"
                "try:\n"
                "    runpy.run_path(sys.argv[0], "
                "run_name='__main__')\n"
                "except SystemExit:\n"
                "    pass\n"
                "signal.raise_signal(signal.SIGINT)\n"
                "print('after')\n")
        for tool in ("vcs-cli.py", "vcs_export.py"):
            r = run(code, str(ROOT / tool))
            self.assertIn("after", r.stdout, (tool, r.stderr))
            self.assertNotIn("Traceback", r.stderr, tool)

    def test_loaded_restores_handler(self):
        r = run("import signal, vcsstart\n"
                "vcsstart.guard()\n"
                "a = signal.getsignal(signal.SIGINT)\n"
                "vcsstart.loaded()\n"
                "print(a is vcsstart._cancel, signal.getsignal("
                "signal.SIGINT) is signal.default_int_handler)")
        self.assertEqual(r.stdout.split(), ["True", "True"],
                         r.stderr)

    @unittest.skipIf(os.name == "nt", "no preexec_fn")
    def test_ignored_stays_ignored(self):
        r = run("import signal, vcsstart\n"
                "vcsstart.guard()\n"
                "vcsstart.loaded()\n"
                "print(signal.getsignal(signal.SIGINT) is "
                "signal.SIG_IGN)", ignore=True)
        self.assertEqual(r.stdout.strip(), "True", r.stderr)


if __name__ == "__main__":
    unittest.main()
