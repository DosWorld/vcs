#
# MIT License
#
# (c) 2026 Viacheslav Komenda
"""
History index cache of vcs-server: path -> commits
that changed it (vcshist.history_index), kept for
REPO_CACHE_MAX repos in memory (LRU) and in the file
"<repo>.zip.idx" next to the archive, so a restart or
an eviction does not walk the whole history again.

The file is a cache: absent, damaged or of a rewritten
history (gc, force push) -> the index is rebuilt; of
an older HEAD that is an ancestor -> only the newer
commits are walked. It is written to a temp file and
renamed (no fsync: a file lost in a crash is rebuilt).
Format: a line "VCSIDX1 {"head": sha, "count": number
of commits}" (read alone for the dashboard), then zlib
JSON {"commits": [[hash, author, timestamp, message],
...], "paths": {path: [commit numbers, newest first]}}.
"""
from __future__ import annotations

import json
import os
import threading
import zipfile
import zlib
from collections import OrderedDict
from pathlib import Path

import vcsstore
from vcshist import build_index
from vcsops import name_key
from vcsvalid import is_sha

IDX = ".idx"
MAGIC = b"VCSIDX1 "
HEADER_MAX = 200
REPO_CACHE_MAX = 8  # repos whose index stays in memory
IDX_MAX = 256 << 20  # largest index file, packed and not
FIELDS = ("hash", "author", "timestamp", "message")
_CACHE: OrderedDict[str, tuple] = OrderedDict()  # head, index, count
_LOCK = threading.Lock()


def idx_path(zpath: Path) -> Path:
    return zpath.with_name(zpath.name + IDX)


def encode(head: str, index: dict, count: int) -> bytes:
    """The file bytes of index; each commit once."""
    numbers: dict[str, int] = {}
    commits, paths = [], {}
    for path, infos in index.items():
        row = []
        for info in infos:
            n = numbers.get(info["hash"])
            if n is None:
                n = numbers[info["hash"]] = len(commits)
                commits.append([info[k] for k in FIELDS])
            row.append(n)
        paths[path] = row
    return MAGIC + json.dumps({"head": head, "count": count}
                              ).encode() + b"\n" + zlib.compress(
        json.dumps({"commits": commits, "paths": paths},
                   ensure_ascii=False).encode("utf-8"))


def _number(n, count: int) -> bool:
    return type(n) is int and 0 <= n < count


def _header(line: bytes) -> tuple[str, int] | None:
    """(head, count) of a header line, or None."""
    try:
        doc = json.loads(line[len(MAGIC):])
        head, count = doc["head"], doc["count"]
    except (ValueError, KeyError, TypeError):
        return None
    if not line.startswith(MAGIC) or not is_sha(head) or \
            type(count) is not int or count < 0:
        return None
    return head, count


def decode(data: bytes) -> tuple[str, dict, int] | None:
    """(head, index, count) of file bytes; None if not
    valid. Commit dicts are shared by the paths, as in
    build_index()."""
    line, _, body = data.partition(b"\n")
    header = _header(line)
    if header is None:
        return None
    try:
        z = zlib.decompressobj()
        raw = z.decompress(body, IDX_MAX)
        if not z.eof:
            return None
        doc = json.loads(raw.decode("utf-8"))
        commits, paths = doc["commits"], doc["paths"]
    except (zlib.error, ValueError, KeyError, TypeError,
            RecursionError):
        return None
    if not isinstance(commits, list) or \
            not isinstance(paths, dict) or not all(
                isinstance(c, list) and len(c) == len(FIELDS)
                and all(isinstance(v, str) for v in c)
                for c in commits):
        return None
    infos = [dict(zip(FIELDS, c)) for c in commits]
    if not all(isinstance(row, list) and
               all(_number(n, len(infos)) for n in row)
               for row in paths.values()):
        return None
    return header[0], {path: [infos[n] for n in row]
                       for path, row in paths.items()}, header[1]


def load(zpath: Path) -> tuple[str, dict, int] | None:
    """The index file of zpath, or None."""
    try:
        f = idx_path(zpath)
        if f.stat().st_size > IDX_MAX:
            return None
        return decode(f.read_bytes())
    except OSError:
        return None


def count_of(zpath: Path, head: str) -> int | None:
    """Commit count of head from the memory cache or the
    index file header only; None if not known."""
    with _LOCK:
        entry = _CACHE.get(name_key(zpath))
    if entry and entry[0] == head:
        return entry[2]
    try:
        with idx_path(zpath).open("rb") as f:
            header = _header(f.readline(HEADER_MAX).rstrip(b"\n"))
    except OSError:
        return None
    return header[1] if header and header[0] == head else None


def save(zpath: Path, head: str, index: dict, count: int) -> None:
    """Write the index file; a failure (disk full,
    read-only storage) only leaves it out of date."""
    f = idx_path(zpath)
    tmp = f.with_name(f".{f.name}.{os.getpid()}."
                      f"{threading.get_ident()}.tmp")
    try:
        tmp.write_bytes(encode(head, index, count))
        os.replace(tmp, f)
    except OSError:
        tmp.unlink(missing_ok=True)


def _entry(zpath: Path, zf: zipfile.ZipFile, head: str):
    """(head, index, count) of the archive zpath at head
    (zf open on it). Call under the repo lock."""
    key = name_key(zpath)
    with _LOCK:
        entry = _CACHE.get(key)
        if entry:
            _CACHE.move_to_end(key)
    if entry and entry[0] == head:
        return entry
    base = entry or load(zpath)
    if base and base[0] == head:
        entry = base
    else:
        entry = (head, *build_index(vcsstore.getter(zf), head,
                                    *(base or ("", None, 0))))
        if head:
            save(zpath, *entry)
    with _LOCK:
        _CACHE[key] = entry
        _CACHE.move_to_end(key)
        while len(_CACHE) > REPO_CACHE_MAX:
            _CACHE.popitem(last=False)
    return entry


def repo_index(zpath: Path, zf: zipfile.ZipFile,
               head: str) -> dict[str, list[dict]]:
    """History index of zpath at head (see _entry)."""
    return _entry(zpath, zf, head)[1]


def repo_count(zpath: Path, zf: zipfile.ZipFile, head: str) -> int:
    """Commit count of zpath at head (see _entry)."""
    return _entry(zpath, zf, head)[2]
