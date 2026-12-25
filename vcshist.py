
#
# MIT License
#
# (c) 2026 Viacheslav Komenda
"""
History helpers for vcs-server (no I/O). Objects are
read through get(sha) -> zlib bytes or None.

history() walks commits from HEAD; changes() adds the
paths each commit changed (a commit whose parent is
missing, e.g. after "gc N", changes all its paths);
history_index() maps every path to the commits that
changed it, newest first (also incrementally, from
the index of an older head); commit_diff() builds the
per-file unified diff of a commit against its parent.
"""
from __future__ import annotations

import difflib
import json
import zlib
from typing import Callable, Iterator

from vcsvalid import META_MAX, peek

Getter = Callable[[str], "bytes | None"]
DIFF_MAX_BYTES = 1 << 20
DIFF_MAX_LINES = 10_000


def _load(get: Getter, sha: str) -> dict | None:
    """A commit or tree; None if absent, not JSON, or
    over META_MAX (a blob named as a tree)."""
    raw = get(sha) if sha else None
    if not raw or len(raw) > META_MAX:
        return None
    try:
        z = zlib.decompressobj()
        data = z.decompress(raw, META_MAX)
        if not z.eof:
            return None
        obj = json.loads(data)
    except (zlib.error, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


COMMIT_FIELDS = ("tree", "parent", "message", "author",
                 "timestamp")


def load_commit(get: Getter, sha: str) -> dict | None:
    """A commit: tree and message present, every known
    field a string (pages and history rely on it)."""
    c = _load(get, sha)
    if c is None or "tree" not in c or "message" not in c or \
            not all(isinstance(c.get(k, ""), str)
                    for k in COMMIT_FIELDS):
        return None
    return c


def read_tree(get: Getter, sha: str) -> dict | None:
    """A tree; None if absent or not a tree object."""
    return _load(get, sha)


def load_tree(get: Getter, sha: str) -> dict:
    return read_tree(get, sha) or {}


def history(get: Getter, head: str
            ) -> Iterator[tuple[str, dict]]:
    """Yield (sha, commit) from head to the root."""
    seen = set()
    while head and head not in seen:
        seen.add(head)
        c = load_commit(get, head)
        if c is None:
            return
        yield head, c
        head = c.get("parent", "")


def changes(get: Getter, head: str, stop: str = ""):
    """Yield (sha, commit, changed paths) from head down
    to stop (excluded) or the root; each commit and tree
    is read once."""
    newer = None  # (sha, commit, tree) waiting for its parent
    for sha, c in history(get, head):
        tree = newer[2] if newer and \
            newer[1]["tree"] == c["tree"] \
            else load_tree(get, c["tree"])
        if newer:
            yield newer[0], newer[1], {
                p for p, _ in newer[2].items() ^ tree.items()}
        if sha == stop:
            return
        newer = (sha, c, tree)
    if newer:  # root, or its parent is missing (gc N)
        yield newer[0], newer[1], set(newer[2])


def commit_info(sha: str, c: dict) -> dict:
    return {"hash": sha, "author": c.get("author", ""),
            "timestamp": c.get("timestamp", ""),
            "message": c.get("message", "")}


def build_index(get: Getter, head: str, base: str = "",
                base_index: dict | None = None,
                base_count: int = 0) -> tuple[dict, int]:
    """(path -> commits that changed it, newest first;
    number of commits in the history of head).
    base_index, base_count: the index and count of an
    older head base; if head descends from it, only the
    newer commits are walked."""
    index: dict[str, list[dict]] = {}
    last, count = None, 0
    for sha, c, changed in changes(get, head, base):
        info = commit_info(sha, c)
        for path in changed:
            index.setdefault(path, []).append(info)
        last, count = c, count + 1
    if base_index is None or not base or last is None or \
            last.get("parent") != base:
        return index, count
    merged = dict(base_index)
    for path, infos in index.items():
        merged[path] = infos + base_index.get(path, [])
    return merged, count + base_count


def history_index(get: Getter, head: str, base: str = "",
                  base_index: dict | None = None
                  ) -> dict[str, list[dict]]:
    """The index of build_index()."""
    return build_index(get, head, base, base_index)[0]


def _lines(blocks, sha: str | None):
    """Blob lines ([] if absent) or a note why there is
    no diff. Reads at most DIFF_MAX_BYTES + 1 bytes."""
    if sha is None:
        return []
    raw = blocks(sha)
    if raw is None:
        return "object is missing"
    try:
        data, more = peek(raw, DIFF_MAX_BYTES)
    except zlib.error:
        return "object is corrupted"
    if more:
        return ("file too large for diff (over "
                f"{DIFF_MAX_BYTES} bytes)")
    try:
        return data.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError:
        return "binary file"


def commit_diff(get: Getter, sha: str,
                blocks=None) -> dict | None:
    """Commit info, parent and changed files with diff
    lines; None if sha is not a commit. At most
    DIFF_MAX_LINES diff lines are kept in total.
    blocks(sha): the object by blocks (vcsstore.blocks);
    default: get(sha) as one block."""
    if blocks is None:
        def blocks(s):
            raw = get(s)
            return None if raw is None else iter((raw,))
    c = load_commit(get, sha)
    if c is None or "tree" not in c:
        return None
    parent = load_commit(get, c.get("parent", "")) or {}
    new = load_tree(get, c["tree"])
    old = load_tree(get, parent.get("tree", ""))
    files, budget = [], DIFF_MAX_LINES
    for path in sorted(new.keys() | old.keys()):
        a, b = old.get(path), new.get(path)
        if a == b:
            continue
        f = {"path": path, "add": 0, "del": 0, "lines": [],
             "status": "A" if a is None else
             "D" if b is None else "M", "note": ""}
        x, y = _lines(blocks, a), _lines(blocks, b)
        note = next((n for n in (x, y) if isinstance(n, str)),
                    "")
        if note:
            f["note"] = note
        else:
            lines = list(difflib.unified_diff(x, y, n=3))[2:]
            f["add"] = sum(ln[:1] == "+" for ln in lines)
            f["del"] = sum(ln[:1] == "-" for ln in lines)
            f["lines"] = [ln.rstrip("\r\n")
                          for ln in lines[:budget]]
            if len(lines) > budget:
                f["note"] = "diff truncated"
            budget = max(0, budget - len(lines))
        files.append(f)
    return {"commit": commit_info(sha, c),
            "parent": c.get("parent", ""), "files": files}
