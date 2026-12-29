"""
Shared parts of the tests that build an Oberon driver
program from src/ and run it.
"""
import hashlib
import os
import shutil
import sys
import zlib
from pathlib import Path

from test_ob7 import CFG, run

ROOT = Path(__file__).resolve().parent.parent


def obj(data: bytes) -> tuple[str, bytes]:
    """(name, stored form) of an object."""
    return hashlib.sha256(data).hexdigest(), zlib.compress(data)


def out(r) -> str:
    return (r.stdout + r.stderr).decode("utf-8", "replace")


def build_driver(test, work: Path, name: str,
                 source: str) -> Path:
    """Build the module name (its text is source) with the
    modules of src/ for the host, in work."""
    host_goos = {
        "win32": "windows",
        "darwin": "darwin",
        "linux": "linux",
    }.get(sys.platform)
    matches = [t for t in CFG.TARGETS if t[1] == host_goos]
    if not matches:
        test.skipTest(f"no target for host {sys.platform}")
    _, goos, goarch, suffix = matches[0]
    src_dir = work / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    for p in (ROOT / "src").glob("*.MOD"):
        shutil.copy2(p, src_dir / p.name)
    mod = src_dir / (name + ".MOD")
    mod.write_bytes(
        source.replace("\n", "\r\n").encode("utf-8"))
    exe = work / (name.lower() + suffix)
    env = CFG.go_env()
    env["PATH"] = str(Path(CFG.GO).parent) + os.pathsep + \
        env.get("PATH", "")
    r = run(CFG.OGO, "build", mod, "-o", exe,
            "-GOOS", goos, "-GOARCH", goarch,
            "-CGO_ENABLED", "0", env=env, timeout=120)
    test.assertEqual(r.returncode, 0, out(r))
    return exe
