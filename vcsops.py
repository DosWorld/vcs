
#
# MIT License
#
# (c) 2026 Viacheslav Komenda
"""
Repository operations of vcs-server on one ZIP archive
(see vcsstore): open, garbage collection, push checks
and object negotiation for push (missing) and pull
(since); a cache of open archives and a read-write
lock for the server threads. No HTTP here.
"""
from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import os
import threading
import zipfile
import zlib
from pathlib import Path

import vcsstore
from vcshist import history, load_commit, load_tree
from vcspack import objects_since
from vcsvalid import SharedZip, stream_ok, tree_problem


def collect_garbage(zip_path: Path, keep_last: int = 0
                    ) -> tuple[int, int, str]:
    """Keep objects reachable from HEAD (only the last
    keep_last commits if > 0, re-parenting the oldest).
    Returns (removed, kept, new_head)."""
    drop(zip_path)
    if not zip_path.exists() or not zipfile.is_zipfile(zip_path):
        return 0, 0, ""
    with zipfile.ZipFile(zip_path, "r") as zin:
        names = vcsstore.object_names(zin)

        def get(sha):
            return zin.read(vcsstore.PREFIX + sha) \
                if sha in names else None

        head = vcsstore.read_head(zin)
        chain = []
        for sha, c in history(get, head):
            if "tree" not in c:
                break
            chain.append((sha, c))
            if 0 < keep_last <= len(chain):
                break
        if head and not chain:
            return 0, len(names), head  # corrupted: no-op
        keep: set[str] = set()
        rebuilt: dict[str, bytes] = {}
        parent = ""
        for sha, c in reversed(chain):
            tree_sha = c.get("tree", "")
            tree = load_tree(get, tree_sha)
            keep.add(tree_sha)
            keep.update(b for b in tree.values() if b in names)
            if c.get("parent", "") == parent:
                keep.add(sha)
                parent = sha
                continue
            raw = json.dumps({**c, "parent": parent},
                             ensure_ascii=False).encode("utf-8")
            parent = hashlib.sha256(raw).hexdigest()
            rebuilt[parent] = zlib.compress(raw)
        keep &= names
    # zin is closed here: Windows cannot replace an open file
    vcsstore.rewrite(zip_path, itertools.chain(
        vcsstore.read_objects(zip_path, sorted(keep)),
        rebuilt.items()), parent)
    total = len(keep) + len(rebuilt)
    return len(names - keep - set(rebuilt)), total, parent


class RWLock:
    """Many readers or one writer; a waiting writer
    blocks new readers. Not reentrant."""

    def __init__(self):
        self._cond = threading.Condition()
        self._readers = 0
        self._writer = False
        self._waiting = 0

    @contextlib.contextmanager
    def read(self):
        with self._cond:
            while self._writer or self._waiting:
                self._cond.wait()
            self._readers += 1
        try:
            yield
        finally:
            with self._cond:
                self._readers -= 1
                self._cond.notify_all()

    @contextlib.contextmanager
    def write(self):
        if _CLOSING.is_set():
            raise ShuttingDown("server is shutting down")
        with _ACTIVE:
            _ACTIVE.writes += 1
        try:
            with self._write():
                yield
        finally:
            with _ACTIVE:
                _ACTIVE.writes -= 1
                _ACTIVE.notify_all()

    @contextlib.contextmanager
    def _write(self):
        with self._cond:
            self._waiting += 1
            while self._writer or self._readers:
                self._cond.wait()
            self._waiting -= 1
            self._writer = True
        try:
            yield
        finally:
            with self._cond:
                self._writer = False
                self._cond.notify_all()


class ShuttingDown(RuntimeError):
    """A write was started after drain_writes()."""


_CLOSING = threading.Event()
_ACTIVE = threading.Condition()
_ACTIVE.writes = 0


def drain_writes() -> None:
    """Refuse new writes; wait until running ones end
    (server threads are daemons: exit would kill them
    in the middle of an append)."""
    _CLOSING.set()
    with _ACTIVE:
        while _ACTIVE.writes:
            _ACTIVE.wait(0.5)  # signal handlers run between


def active_writes() -> int:
    with _ACTIVE:
        return _ACTIVE.writes


_LOCKS: dict[str, RWLock] = {}
_LOCKS_LOCK = threading.Lock()
SPOOL_BYTES = 8 << 20  # larger responses spill to disk


def _key(name) -> str:
    """One key per file: 'Foo' and 'foo' are the same
    file on Windows (normcase folds case there only)."""
    return os.path.normcase(str(name))


def repo_lock(name: str) -> RWLock:
    """The lock of a repo: readers share it; push and gc
    take .write()."""
    with _LOCKS_LOCK:
        return _LOCKS.setdefault(_key(name), RWLock())


class Archive:
    """An open repo ZIP with its object names, HEAD and
    values computed from it (memo). Shared by reader
    threads (SharedZip)."""

    def __init__(self, path: Path):
        self.zf = SharedZip(path)
        try:
            self.names = vcsstore.object_names(self.zf)
            self.head = vcsstore.read_head(self.zf)
        except BaseException:
            self.zf.close()
            raise
        self.memo: dict = {}


_ARCHIVES: dict[str, tuple[tuple, Archive]] = {}
_ARCHIVES_LOCK = threading.Lock()


def archive(path: Path) -> Archive | None:
    """Cached Archive of path, reopened when its mtime or
    size changes; None if absent. Raises BadZipFile.
    Call under the repo lock (read or write)."""
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    stamp = (st.st_mtime_ns, st.st_size)
    with _ARCHIVES_LOCK:
        entry = _ARCHIVES.get(_key(path))
    if entry and entry[0] == stamp:
        return entry[1]
    arc = Archive(path)
    with _ARCHIVES_LOCK:
        _ARCHIVES[_key(path)] = (stamp, arc)
    return arc


def drop(path: Path) -> None:
    """Close the cached archive before path is written
    (Windows cannot replace an open file). Call under
    the repo write lock."""
    with _ARCHIVES_LOCK:
        entry = _ARCHIVES.pop(_key(path), None)
    if entry:
        entry[1].zf.close()


def memo(path: Path, key, compute):
    """compute() cached with the archive of path (not
    cached if it is absent or not a ZIP)."""
    try:
        arc = archive(path)
    except zipfile.BadZipFile:
        arc = None
    if arc is None:
        return compute()
    if key not in arc.memo:
        arc.memo[key] = compute()
    return arc.memo[key]


@contextlib.contextmanager
def open_repo(path: Path):
    """Yield the cached repo ZipFile (do not close it),
    or None if absent."""
    arc = archive(path)
    yield arc.zf if arc else None


def negotiate(arc: Archive | None, op: str,
              names: list[str], payload: dict) -> dict:
    """missing: which of names the repo lacks. since:
    objects of the commits from payload["head"] back to
    the first one in names (the client's commits)."""
    stored = arc.names if arc else set()
    zf = arc.zf if arc else None
    if op == "missing":
        return {"missing": [n for n in names
                            if n not in stored]}
    head = payload.get("head", "")
    if not zf or not isinstance(head, str):
        return {"objects": []}
    get = vcsstore.getter(zf)
    objs, _ = objects_since(
        lambda s: load_commit(get, s),
        lambda s: load_tree(get, s), head, set(names))
    return {"objects": sorted(objs & stored)}


def entry_ok(z_in: zipfile.ZipFile, sha: str) -> bool:
    """Object entry of a pack is valid (read by blocks)."""
    with z_in.open(vcsstore.PREFIX + sha) as f:
        return stream_ok(sha, f)


def check_push(get, has, new_head, old_head, force, user,
               author_check=True):
    """Return (status, message) if the push is invalid.
    has(sha): the object is stored or being pushed; every
    tree and blob of a new commit must be. user is
    (name, role); admins may push any author."""
    if new_head:
        if load_commit(get, new_head) is None:
            return 400, "Invalid push: HEAD is not a commit"
    old = {h for h, _ in history(get, old_head)}
    if not force and old_head and old_head not in \
            (h for h, _ in history(get, new_head)):
        return 409, ("Conflict: remote HEAD is ahead. "
                     "Pull first or use --force.")
    check_author = author_check and user[1] != "admin"
    for sha, c in history(get, new_head):
        if sha in old:
            break
        tree = load_tree(get, c.get("tree", ""))
        problem = tree_problem(tree)
        if problem:
            return 400, f"Commit {sha[:8]}: {problem}"
        if not has(c.get("tree", "")) or \
                not all(map(has, tree.values())):
            return 400, (f"Commit {sha[:8]} refers to "
                         "objects missing on the server")
        parent = c.get("parent", "")
        if parent and has(parent) and \
                load_commit(get, parent) is None:
            return 400, (f"Commit {sha[:8]}: parent is not "
                         "a valid commit")
        if check_author and c.get("author") != user[0]:
            return 403, (f"Commit {sha[:8]} author is not "
                         f"'{user[0]}' (set 'vcs user')")
    return None
