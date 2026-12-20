
#
# MIT License
#
# (c) 2026 Viacheslav Komenda
"""
Three-way merge for vcs (no I/O).

merge_lines() merges line lists against a common base;
merge_trees() merges {path: blob_hash} trees, calling a
loader for blob bytes. "ours" is the upstream (remote)
side, "theirs" is the local commit being replayed.
Changes that touch or overlap the same base region on
both sides and differ are conflicts.
"""
from __future__ import annotations

from collections import deque
from typing import Callable

MARK_OURS = "<<<<<<< remote\n"
MARK_SEP = "=======\n"
MARK_THEIRS = ">>>>>>> local\n"
MERGE_MAX_BYTES = 8 << 20  # larger files merge as binary
MAX_EDITS = 2000  # beyond: the changed middle is one hunk


def _hunks(base: list[str], other: list[str]) -> list:
    """Changed regions: (base_start, base_end, lines).
    Myers diff of the part between the common prefix and
    suffix: O((N+M) * D) for D changed lines; over
    MAX_EDITS that part is one hunk (bounded time)."""
    end = min(len(base), len(other))
    p = 0
    while p < end and base[p] == other[p]:
        p += 1
    s = 0
    while s < end - p and base[-1 - s] == other[-1 - s]:
        s += 1
    a, b = base[p:len(base) - s], other[p:len(other) - s]
    if not a and not b:
        return []
    ids: dict[str, int] = {}
    pairs = _myers([ids.setdefault(x, len(ids)) for x in a],
                   [ids.setdefault(x, len(ids)) for x in b])
    if pairs is None:
        return [(p, p + len(a), b)]
    hunks, x, y = [], 0, 0
    for mx, my in pairs + [(len(a), len(b))]:
        if mx > x or my > y:
            hunks.append((p + x, p + mx, b[y:my]))
        x, y = mx + 1, my + 1
    return hunks


def _myers(a: list[int], b: list[int]):
    """Matching (x, y) pairs of a shortest edit script,
    in order; None if it needs more than MAX_EDITS."""
    n, m = len(a), len(b)
    limit = min(n + m, MAX_EDITS)
    off = limit + 1
    v = [0] * (2 * off + 1)  # v[off + k]: furthest x on k
    trace = []  # trace[d]: v for k in -d-1..d+1 before d
    for d in range(limit + 1):
        trace.append(v[off - d - 1:off + d + 2])
        for k in range(-d, d + 1, 2):
            if k == -d or (k != d and
                           v[off + k - 1] < v[off + k + 1]):
                x = v[off + k + 1]  # down: insertion
            else:
                x = v[off + k - 1] + 1  # right: deletion
            y = x - k
            while x < n and y < m and a[x] == b[y]:
                x, y = x + 1, y + 1
            v[off + k] = x
            if x >= n and y >= m:
                return _backtrack(trace, x, y)
    return None


def _backtrack(trace, x: int, y: int) -> list[tuple[int, int]]:
    pairs = []
    for d in range(len(trace) - 1, -1, -1):
        t, k = trace[d], x - y

        def at(i):
            return t[i + d + 1]
        prev = k + 1 if k == -d or (k != d and at(k - 1) < at(k + 1)) \
            else k - 1
        px = at(prev)
        py = px - prev
        while x > px and y > py:  # the snake: matches
            x, y = x - 1, y - 1
            pairs.append((x, y))
        x, y = px, py
    pairs.reverse()
    return pairs


def _apply(base, hunks, lo, hi) -> list[str]:
    out, pos = [], lo
    for i1, i2, lines in hunks:
        out += base[pos:i1] + lines
        pos = i2
    return out + base[pos:hi]


def _eol(lines: list[str]) -> list[str]:
    """Ensure the block ends with a newline."""
    if lines and not lines[-1].endswith("\n"):
        return lines[:-1] + [lines[-1] + "\n"]
    return lines


def merge_lines(base: list[str], ours: list[str],
                theirs: list[str]) -> tuple[list[str], int]:
    """Return (merged_lines, conflict_count)."""
    ho, ht = deque(_hunks(base, ours)), deque(_hunks(base, theirs))
    out, pos, conflicts = [], 0, 0
    while ho or ht:
        first = min(h[0][0] for h in (ho, ht) if h)
        lo, hi = first, first
        go, gt = [], []
        grew = True
        while grew:
            grew = False
            for src, grp in ((ho, go), (ht, gt)):
                while src and src[0][0] <= hi:
                    h = src.popleft()
                    grp.append(h)
                    hi = max(hi, h[1])
                    grew = True
        out += base[pos:lo]
        a = _apply(base, go, lo, hi)
        b = _apply(base, gt, lo, hi)
        if not gt or a == b:
            out += a
        elif not go:
            out += b
        else:
            conflicts += 1
            out += [MARK_OURS] + _eol(a) + [MARK_SEP] \
                + _eol(b) + [MARK_THEIRS]
        pos = hi
    return out + base[pos:], conflicts


def has_markers(text: str) -> bool:
    """True if opening/closing conflict markers remain;
    a lone "=======" line is ordinary text."""
    ends = (MARK_OURS.rstrip(), MARK_THEIRS.rstrip())
    return any(ln.rstrip("\r\n") in ends
               for ln in text.splitlines())


def _split(data: bytes | None) -> list[str] | None:
    """Text lines; None for binary or too large (None)
    data."""
    if data is None:
        return None
    try:
        return data.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError:
        return None


def merge_trees(base: dict, ours: dict, theirs: dict,
                load: Callable[[str], "bytes | None"],
                store: Callable[[bytes], str]):
    """Merge trees of blob hashes.

    Returns (result, conflicts): result maps path to a
    blob hash; merged files are passed to store() at
    once (only one is in memory); conflicts lists
    conflicted paths.
    """
    result: dict[str, str | bytes] = {}
    conflicts: list[str] = []
    for path in sorted(set(base) | set(ours) | set(theirs)):
        b, o, t = base.get(path), ours.get(path), \
            theirs.get(path)
        if o == t or b == t:
            pick = o
        elif b == o:
            pick = t
        else:
            pick = _merge_blob(b, o, t, load)
            if isinstance(pick, tuple):
                conflicts.append(path)
                pick = pick[0]
            if isinstance(pick, bytes):
                pick = store(pick)
        if pick is not None:
            result[path] = pick
    _split_file_dir(result, conflicts)
    return result, conflicts


def _split_file_dir(result: dict, conflicts: list) -> None:
    """A path that became both a file and a directory
    (one side added a/b, the other a file a): move the
    file to 'a~conflict' and report it, so both are
    kept and the user decides."""
    dirs = {path.rsplit("/", 1)[0] for path in result
            if "/" in path}
    dirs = {d for path in dirs for d in _prefixes(path)}
    for path in sorted(p for p in result if p in dirs):
        new = f"{path}~conflict"
        while new in result or new in dirs:
            new += "~"
        result[new] = result.pop(path)
        if path in conflicts:
            conflicts.remove(path)
        conflicts.append(new)


def _prefixes(path: str):
    """'a/b/c' -> 'a/b/c', 'a/b', 'a'."""
    while True:
        yield path
        if "/" not in path:
            return
        path = path.rsplit("/", 1)[0]


def _merge_blob(b, o, t, load):
    """Merged bytes, or (fallback, ) tuple on conflict."""
    if o is None or t is None:
        return (o or t,)  # modify/delete: keep the file
    parts = [_split(load(h)) if h else [] for h in (b, o, t)]
    if any(p is None for p in parts):
        return (t,)  # binary: keep the local version
    merged, n = merge_lines(*parts)
    data = "".join(merged).encode("utf-8")
    return (data,) if n else data
