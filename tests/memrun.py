"""
Server memory bench (tasks 101-104). Builds synthetic
repos (once) in DIR, starts vcs-server on them and
prints RSS and peak RSS after each request type, then
the memory of each cache part (tracemalloc).
Run: python tests/memrun.py DIR
Repos: big (10k files, 300 commits), wide (50k files,
30 commits), deep (2k files, 5000 commits); each
commit changes 20 files.
"""
import gc
import hashlib
import json
import random
import subprocess
import sys
import threading
import time
import tracemalloc
import urllib.request
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import vcshidx  # noqa: E402
import vcsops  # noqa: E402
import vcsstore  # noqa: E402
import vcsweb  # noqa: E402
from srvutil import start_server  # noqa: E402

REPOS = (("big", 10000, 300), ("wide", 50000, 30),
         ("deep", 2000, 5000))


def make_repo(path: Path, files: int, commits: int) -> None:
    objs = {}

    def put(data: bytes) -> str:
        sha = hashlib.sha256(data).hexdigest()
        objs[sha] = zlib.compress(data)
        return sha
    rnd = random.Random(1)
    tree = {f"src/d{i % 50}/file{i}.txt":
            put(f"line {i}\n".encode() * 30)
            for i in range(files)}
    paths, parent = list(tree), ""
    for c in range(commits):
        for p in rnd.sample(paths, 20):
            tree[p] = put(f"{p} v{c}\n".encode() * 30)
        t = put(json.dumps(tree).encode())
        parent = put(json.dumps({
            "tree": t, "parent": parent, "author": "u",
            "message": f"commit {c}",
            "timestamp": "2026-12-25"}).encode())
    vcsstore.rewrite(path, sorted(objs.items()), parent)


def rss(pid: int) -> int:
    """Resident memory of a process in MB."""
    out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)],
                         capture_output=True, text=True).stdout
    return int(out or 0) >> 10


def serve(store: Path) -> None:
    proc, port = start_server(store)
    base = f"http://127.0.0.1:{port}"
    peak = [0]

    def sample():
        while proc.poll() is None:
            peak[0] = max(peak[0], rss(proc.pid))
            time.sleep(0.02)
    threading.Thread(target=sample, daemon=True).start()

    def req(path: str, body: bytes = None) -> bytes:
        peak[0], t = 0, time.time()
        r = urllib.request.urlopen(urllib.request.Request(
            base + path, body), timeout=600).read()
        time.sleep(0.05)
        print(f"  {path[:34]:34} {time.time() - t:6.2f} s"
              f"  RSS {rss(proc.pid):4} MB"
              f"  peak {peak[0]:4} MB")
        return r
    try:
        print(f"  {'start':34} {'':8}  RSS {rss(proc.pid):4} MB")
        req("/")
        for name, _, _ in REPOS:
            info = json.loads(req(f"/{name}/info"))
            req(f"/repo/{name}")
            req(f"/commit/{name}/{info['head']}")
            req(f"/{name}/fetch", json.dumps(
                {"objects": info["objects"][:1000]}).encode())
            req(f"/{name}/since", json.dumps(
                {"head": info["head"], "have": []}).encode())
            req(f"/snapshot/{name}")
    finally:
        proc.terminate()
        proc.wait()


def traced(compute):
    gc.collect()
    tracemalloc.start()
    before = tracemalloc.get_traced_memory()[0]
    result = compute()
    gc.collect()
    used = tracemalloc.get_traced_memory()[0] - before
    tracemalloc.stop()
    return result, used / (1 << 20)


def parts(store: Path) -> None:
    for name, _, _ in REPOS:
        z = store / f"{name}.zip"
        arc, a = traced(lambda: vcsops.archive(z))
        info, d = traced(lambda: vcsweb.get_repo_details(z))
        _, i = traced(lambda: vcshidx.repo_index(
            z, arc.zf, arc.head))
        print(f"  {name:5} archive {a:5.1f} MB  details "
              f"{d:5.1f} MB  index {i:5.1f} MB")


def main() -> None:
    store = Path(sys.argv[1]).resolve()
    store.mkdir(parents=True, exist_ok=True)
    for name, files, commits in REPOS:
        if not (store / f"{name}.zip").exists():
            make_repo(store / f"{name}.zip", files, commits)
    print("Server (RSS after each request, peak during):")
    serve(store)
    print("Cache parts (tracemalloc, one process):")
    parts(store)


if __name__ == "__main__":
    main()
