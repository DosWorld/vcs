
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
import tempfile
import threading
import weakref
import zipfile
import zlib
from collections import OrderedDict
from pathlib import Path

import vcsstore
from vcsidx import IndexedZip
from vcshist import history, load_commit, load_tree, read_tree
from vcspack import objects_since
from vcsvalid import (CASE_INSENSITIVE, stream_ok,
                      tree_problem)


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
        with _ACTIVE:  # one step: drain_writes sees it
            if _CLOSING.is_set():
                raise ShuttingDown("server is shutting down")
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
    with _ACTIVE:
        _CLOSING.set()
        while _ACTIVE.writes:
            _ACTIVE.wait(0.5)  # signal handlers run between


def active_writes() -> int:
    with _ACTIVE:
        return _ACTIVE.writes


_LOCKS: weakref.WeakValueDictionary[str, RWLock] = \
    weakref.WeakValueDictionary()  # held locks only
_LOCKS_LOCK = threading.Lock()
SPOOL_BYTES = 1 << 20  # request bodies and answers
# above it go to a temp file: RAM per connection stays
# bounded (two spools at most)


def spooled(fill):
    """A spooled temp file filled by fill(spool), closed
    if fill raises; None (closed) if fill returns False.
    The caller sends and closes it."""
    spool = tempfile.SpooledTemporaryFile(SPOOL_BYTES)
    try:
        if fill(spool) is False:
            spool.close()
            return None
    except BaseException:
        spool.close()
        raise
    return spool


def name_key(name) -> str:
    """One key per file: 'Foo' and 'foo' are the same
    file on Windows and macOS (normcase folds case on
    Windows only)."""
    key = os.path.normcase(str(name))
    return key.lower() if CASE_INSENSITIVE else key


def repo_lock(name: str) -> RWLock:
    """The lock of a repo: readers share it; push and gc
    take .write(). It is kept while someone holds a
    reference (a with-block on it does), so names of
    finished requests leave no entry."""
    key = name_key(name)
    with _LOCKS_LOCK:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = _LOCKS[key] = RWLock()
        return lock


class Archive:
    """An open repo ZIP with its HEAD and values
    computed from it (memo). Shared by reader threads
    (IndexedZip); has(sha) looks objects up."""

    def __init__(self, path: Path):
        self.zf = IndexedZip(path)
        try:
            self.has = vcsstore.has(self.zf)
            self.head = vcsstore.read_head(self.zf)
        except BaseException:
            self.zf.close()
            raise
        self.memo: dict = {}


ARCHIVES_MAX = 8  # archives kept open (LRU)
_ARCHIVES: OrderedDict[str, tuple[tuple, Archive]] = \
    OrderedDict()
_ARCHIVES_LOCK = threading.Lock()


def archive(path: Path) -> Archive | None:
    """Cached Archive of path, reopened when its mtime or
    size changes; None if absent. Raises BadZipFile.
    Call under the repo lock (read or write). At most
    ARCHIVES_MAX stay cached; one pushed out is not
    closed here (a reader may still use it): it closes
    when its last reference goes."""
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    stamp, key = (st.st_mtime_ns, st.st_size), name_key(path)
    with _ARCHIVES_LOCK:
        entry = _ARCHIVES.get(key)
        if entry and entry[0] == stamp:
            _ARCHIVES.move_to_end(key)
            return entry[1]
    arc = Archive(path)
    with _ARCHIVES_LOCK:
        _ARCHIVES[key] = (stamp, arc)
        _ARCHIVES.move_to_end(key)
        while len(_ARCHIVES) > ARCHIVES_MAX:
            _ARCHIVES.popitem(last=False)
    return arc


def drop(path: Path) -> None:
    """Close the cached archive before path is written
    (Windows cannot replace an open file). Call under
    the repo write lock."""
    with _ARCHIVES_LOCK:
        entry = _ARCHIVES.pop(name_key(path), None)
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
    zf = arc.zf if arc else None
    stored = vcsstore.has(zf)
    if op == "missing":
        return {"missing": [n for n in names
                            if not stored(n)]}
    head = payload.get("head", "")
    if not zf or not isinstance(head, str):
        return {"objects": []}
    get = vcsstore.getter(zf)
    objs, _ = objects_since(
        lambda s: load_commit(get, s),
        lambda s: load_tree(get, s), head, set(names))
    return {"objects": sorted(filter(stored, objs))}


def entry_ok(z_in: zipfile.ZipFile, sha: str,
             spend=None) -> bool:
    """Object entry of a pack is valid (read by blocks);
    spend: see stream_ok."""
    with z_in.open(vcsstore.PREFIX + sha) as f:
        return stream_ok(sha, f, spend)


def pack_problem(z_in: zipfile.ZipFile, size: int) -> str:
    """Why a pack of size bytes is refused before it is
    read: its entries claim more data than it holds
    (packs are stored, not deflated: a deflated entry
    could expand without bound)."""
    total = 0
    for info in z_in.infolist():
        total += info.file_size
        if info.file_size > size or total > size:
            return "Pack entries are larger than the pack"
    return ""


def _new_commits(get, new_head: str, old_head: str
                 ) -> tuple[list, bool]:
    """(commits of new_head down to old_head, newest
    first; old_head reached). A fast-forward reads only
    the new commits; else the whole new history."""
    walked = []
    for sha, c in history(get, new_head):
        if sha == old_head:
            return walked, True
        walked.append((sha, c))
    return walked, not old_head


def _commit_problem(get, has, sha: str, c: dict,
                    author: str | None):
    """(status, message) if a new commit is invalid;
    author: the required author or None."""
    tree_sha = c["tree"]
    if not has(tree_sha):
        return 400, (f"Commit {sha[:8]} refers to "
                     "objects missing on the server")
    tree = read_tree(get, tree_sha)
    if tree is None:
        return 400, (f"Commit {sha[:8]}: tree "
                     f"{tree_sha[:8]} is not a tree")
    problem = tree_problem(tree)
    if problem:
        return 400, f"Commit {sha[:8]}: {problem}"
    if not all(map(has, tree.values())):
        return 400, (f"Commit {sha[:8]} refers to "
                     "objects missing on the server")
    parent = c.get("parent", "")
    if parent and has(parent) and \
            load_commit(get, parent) is None:
        return 400, (f"Commit {sha[:8]}: parent is not "
                     "a valid commit")
    if author is not None and c.get("author") != author:
        return 403, (f"Commit {sha[:8]} author is not "
                     f"'{author}' (set 'vcs user')")
    return None


def check_push(get, has, new_head, old_head, force, user,
               author_check=True):
    """Return (status, message) if the push is invalid.
    has(sha): the object is stored or being pushed; every
    tree and blob of a new commit must be. user is
    (name, role); admins may push any author and
    overwrite history (force)."""
    if new_head and load_commit(get, new_head) is None:
        return 400, "Invalid push: HEAD is not a commit"
    new, reached = _new_commits(get, new_head, old_head)
    if not reached:
        if not force:
            return 409, ("Conflict: remote HEAD is ahead. "
                         "Pull first or use --force.")
        if user[1] != "admin":
            return 403, ("Forbidden: a force push that "
                         "overwrites remote history needs "
                         "the 'admin' role")
        old = {h for h, _ in history(get, old_head)}
        new = list(itertools.takewhile(
            lambda x: x[0] not in old, new))
    author = user[0] if author_check and \
        user[1] != "admin" else None
    return next(filter(None, (
        _commit_problem(get, has, sha, c, author)
        for sha, c in new)), None)
