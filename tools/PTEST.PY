"""Run the test suite against a client binary and report
the outcome of every test. Exit 0 unless the run itself
crashed. STEST.PY does the same for the server binary.
Usage: python tools/PTEST.PY [--bin PATH] [--list-failed]
                             [test_module]..."""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import unittest

import CFG

NOWINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def ids(suite):
    for t in suite:
        if isinstance(t, unittest.TestSuite):
            yield from ids(t)
        else:
            yield t.id()


class Result(unittest.TestResult):
    """Outcome of every test by its id."""

    def __init__(self):
        super().__init__()
        self.buffer = True  # keep what the tests print
        self.outcome = {}

    def put(self, test, kind):
        self.outcome[test.id()] = kind

    def addSuccess(self, test):
        self.put(test, "passed")

    addExpectedFailure = addSuccess

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.put(test, "failed")

    def addError(self, test, err):
        super().addError(test, err)
        self.put(test, "errors")

    def addSkip(self, test, reason):
        self.put(test, "skipped")

    def addUnexpectedSuccess(self, test):
        self.put(test, "failed")

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err:
            self.put(test, "failed" if issubclass(
                err[0], test.failureException) else "errors")


def load(modules):
    """The whole suite, or the named test modules."""
    loader = unittest.defaultTestLoader
    if not modules:
        return loader.discover("tests")
    sys.path.insert(0, str(CFG.ROOT / "tests"))
    return loader.loadTestsFromNames(modules)


def child(out, modules):
    """Run the suite; write {test id: outcome} to out."""
    os.chdir(CFG.ROOT)
    sys.path.insert(0, str(CFG.ROOT))
    suite = load(modules)
    # not run at all (setUpClass failed): an error
    every = dict.fromkeys(ids(suite), "errors")
    result = Result()
    suite.run(result)
    every.update((k, v) for k, v in result.outcome.items()
                 if k in every)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(every, f)


def run(variable, binary, modules):
    """{test id: outcome} of a run in a child process with
    the environment variable naming the binary."""
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "result.json")
        r = subprocess.run(
            [sys.executable, __file__, "--child", out,
             *modules],
            env=dict(os.environ, **{variable: str(binary)}),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, creationflags=NOWINDOW)
        if r.returncode or not os.path.isfile(out):
            sys.stderr.buffer.write(r.stdout[-4000:])
            sys.exit("PTEST: the run crashed (%d)"
                     % r.returncode)
        with open(out, encoding="utf-8") as f:
            return json.load(f)


def main(variable="VCS_BIN", default="bin/win64/vcs.exe",
         what="client"):
    ap = argparse.ArgumentParser(
        description="Test a %s binary." % what)
    ap.add_argument("--bin", default=default,
                    help="path, relative to the project")
    ap.add_argument("--list-failed", action="store_true")
    ap.add_argument("--child", help=argparse.SUPPRESS)
    ap.add_argument("modules", nargs="*",
                    help="test modules only, as test_srv")
    args = ap.parse_args()
    if args.child:
        return child(args.child, args.modules)
    binary = CFG.ROOT / args.bin
    if not binary.is_file():
        sys.exit("PTEST: no binary %s" % binary)
    result = run(variable, binary, args.modules)

    def of(*kinds):
        return sorted(k for k, v in result.items() if v in kinds)

    print("total %d" % len(result))
    for kind in ("passed", "failed", "errors", "skipped"):
        print("%s %d" % (kind, len(of(kind))))
    print("\nPassing:")
    print("\n".join(of("passed")))
    if args.list_failed:
        print("\nFailing:")
        print("\n".join(of("failed", "errors")))


if __name__ == "__main__":
    main()
