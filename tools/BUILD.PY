"""Build the vcs programs: ogo translates the main module
of each program to Go, go builds it for the targets into
bin/.
Usage: python tools/BUILD.PY [--only win64]...
                             [--prog vcs-server]..."""
import argparse
import shutil
import subprocess
import sys
import zipfile

import CFG


def run(cmd, **args):
    """Run a tool without a window; stop the build if it fails."""
    try:
        r = subprocess.run(
            [str(a) for a in cmd], stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess,
                                  "CREATE_NO_WINDOW", 0),
            **args)
    except OSError as e:
        sys.exit("BUILD: cannot run %s: %s" % (cmd[0], e))
    if r.returncode:
        sys.stderr.buffer.write(r.stdout)
        sys.exit("BUILD: failed (%d): %s" % (
            r.returncode, " ".join(str(a) for a in cmd)))


def pack_lib():
    """src/lib as build/VLIB.ogo, the same files giving the
    same bytes; no list element if it has no modules."""
    mods = sorted(CFG.LIB.glob("*.MOD"))
    if not mods:
        return []
    files = mods + sorted(
        p for p in (CFG.LIB / "obrt").rglob("*")
        if p.is_file() and not p.name.endswith("_test.go"))
    out = CFG.BUILD / "VLIB.ogo"
    with zipfile.ZipFile(out, "w") as z:
        for p in files:
            name = p.relative_to(CFG.LIB).as_posix()
            z.writestr(zipfile.ZipInfo(name), p.read_bytes(),
                       zipfile.ZIP_DEFLATED)
    return [out]


def main():
    ap = argparse.ArgumentParser(description="Build vcs programs.")
    ap.add_argument("--only", action="append",
                    choices=[t[0] for t in CFG.TARGETS],
                    help="build this target only (repeatable)")
    ap.add_argument("--prog", action="append",
                    choices=[p[0] for p in CFG.PROGRAMS],
                    help="build this program only (repeatable)")
    args = ap.parse_args()
    only = args.only
    progs = [p for p in CFG.PROGRAMS
             if not args.prog or p[0] in args.prog]

    CFG.BUILD.mkdir(exist_ok=True)
    env = CFG.go_env()
    libs = pack_lib()
    godir = CFG.SRC / "__go__"
    try:
        for folder, goos, goarch, suffix in CFG.TARGETS:
            if only and folder not in only:
                continue
            for name, module in progs:
                out = CFG.BIN / folder / (name + suffix)
                out.parent.mkdir(parents=True, exist_ok=True)
                run([CFG.OGO, "build", CFG.SRC / module, "-o", out,
                     "-GOOS", goos, "-GOARCH", goarch,
                     "-CGO_ENABLED", "0"] + libs, env=env)
                print("built %s"
                      % out.relative_to(CFG.ROOT).as_posix())
    finally:
        if godir.exists():
            shutil.rmtree(godir)


if __name__ == "__main__":
    main()
