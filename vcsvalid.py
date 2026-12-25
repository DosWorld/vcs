
#
# MIT License
#
# (c) 2026 Viacheslav Komenda
"""
Validation shared by vcs and vcs-server for data that
comes from the other side: object names, object
content (whole or streamed) and tree paths; a ZipFile
safe to read from many threads.
"""
from __future__ import annotations

import hashlib
import os
import re
import sys
import threading
import zipfile
import zlib

_SHA = re.compile(r"[0-9a-f]{64}")
META_DIR = ".myvcs"


def is_sha(name) -> bool:
    return isinstance(name, str) and \
        _SHA.fullmatch(name) is not None


BLOCK = 1 << 20
META_MAX = 256 << 20  # largest commit or tree object


class CorruptObject(ValueError):
    """An object does not unpack to its hash."""


def unpacked(name: str, blocks):
    """Yield the data of an object given as zlib blocks,
    BLOCK at most at a time (bounded memory even for
    highly compressible data); raise CorruptObject at
    the end if it is not valid zlib hashing to name."""
    z = zlib.decompressobj()
    h = hashlib.sha256()
    try:
        for chunk in blocks:
            while chunk:
                out = z.decompress(chunk, BLOCK)
                h.update(out)
                yield out
                chunk = z.unconsumed_tail
        out = z.flush()
    except zlib.error as e:
        raise CorruptObject(name) from e
    h.update(out)
    yield out
    if not z.eof or h.hexdigest() != name:
        raise CorruptObject(name)


def peek(blocks, limit: int) -> tuple[bytes, bool]:
    """First limit bytes of a zlib stream and whether it
    is longer; stops reading early. Raises zlib.error."""
    z = zlib.decompressobj()
    head = b""
    for chunk in blocks:
        while chunk and len(head) <= limit:
            head += z.decompress(chunk, limit + 1 - len(head))
            chunk = z.unconsumed_tail
        if len(head) > limit:
            return head[:limit], True
    head += z.flush()
    return head[:limit], len(head) > limit


def unpacked_size(blocks) -> int:
    """Size of the data of a zlib stream, by blocks.
    Raises zlib.error."""
    z = zlib.decompressobj()
    size = 0
    for chunk in blocks:
        while chunk:
            size += len(z.decompress(chunk, BLOCK))
            chunk = z.unconsumed_tail
    return size + len(z.flush())


class TooLarge(ValueError):
    """Objects of a request unpack to more than allowed."""


class Budget:
    """Bytes left to unpack for one request; calling it
    with a count spends them, TooLarge when exhausted."""

    def __init__(self, limit: int):
        self.left = limit

    def __call__(self, n: int) -> None:
        self.left -= n
        if self.left < 0:
            raise TooLarge("objects unpack to too much data")


def stream_ok(name: str, f, spend=None) -> bool:
    """True if the zlib stream in file f is the object
    name; reads f by blocks. spend: a Budget charged
    with the unpacked bytes (it raises TooLarge)."""
    if not is_sha(name):
        return False
    try:
        for out in unpacked(name, iter(lambda: f.read(BLOCK),
                                       b"")):
            if spend:
                spend(len(out))
    except CorruptObject:
        return False
    return True


_REPO = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]*")


# First URL parts of web pages: a repo of that name
# could not be reached by the API.
RESERVED_REPOS = {"repo", "blob", "history", "snapshot",
                  "commit"}


def is_safe_repo_name(name) -> bool:
    """Repository name usable as a file name and in URLs."""
    return isinstance(name, str) and ".." not in name \
        and _REPO.fullmatch(name) is not None \
        and name.lower() not in RESERVED_REPOS


_BAD_CHARS = re.compile(r'[<>:"|?*\\\x00-\x1f]')
_DEVICE = re.compile(r"(con|prn|aux|nul|com\d|lpt\d)(\..*)?",
                     re.IGNORECASE)
_META_SHORT = re.compile(r"myvcs~\d+", re.IGNORECASE)
# Windows and macOS file systems ignore letter case
CASE_INSENSITIVE = os.name == "nt" or sys.platform == "darwin"


def _bad_part(part: str) -> bool:
    """A name Windows cannot store as given: it strips a
    trailing dot or space, treats device names and ':'
    (alternate stream) specially."""
    return part in ("", ".", "..") or part[-1] in ". " or \
        _BAD_CHARS.search(part) is not None or \
        _DEVICE.fullmatch(part) is not None


def is_safe_path(rel) -> bool:
    """Relative POSIX path that stays in the work copy,
    does not touch .myvcs (also as 'MYVCS~1', its 8.3
    name) and is a valid name on Windows too."""
    if not isinstance(rel, str) or not rel or \
            rel.startswith("/"):
        return False
    parts = rel.split("/")
    if parts[0].lower() == META_DIR or \
            _META_SHORT.fullmatch(parts[0]):
        return False
    return not any(map(_bad_part, parts))


def tree_problem(tree, fold_case: bool = True) -> str | None:
    """Why a tree cannot be checked out, or None: an
    unsafe path, a bad object name, a path that is both
    a file and a directory, or (fold_case) two paths
    that differ only in letter case."""
    if not isinstance(tree, dict):
        return "not a tree"
    seen = {}  # path or dir (folded) -> (spelling, is_dir)
    for path, sha in tree.items():
        if not is_safe_path(path):
            return f"unsafe path '{path}'"
        if not is_sha(sha):
            return f"bad object name for '{path}'"
        parts = path.split("/")
        for i in range(1, len(parts) + 1):
            sub = "/".join(parts[:i])
            is_dir = i < len(parts)
            old = seen.setdefault(
                sub.lower() if fold_case else sub, (sub, is_dir))
            if old[0] != sub:
                return (f"'{old[0]}' and '{sub}' differ only "
                        "in letter case")
            if old[1] != is_dir:
                return f"'{sub}' is both a file and a directory"
    return None


class _LockedFile:
    """A file whose seek, read and tell run under one
    lock. Before Python 3.10.14 ZipFile.open() calls the
    file's tell() outside the zip lock; racing another
    thread's read, it moves that read (Bad CRC-32).
    seekable() is given: SpooledTemporaryFile has none
    before 3.11, and ZipFile.open() needs it."""

    def __init__(self, f):
        self._f = f
        self._lock = threading.Lock()

    def seekable(self) -> bool:
        return True

    def seek(self, *args) -> int:
        with self._lock:
            return self._f.seek(*args)

    def read(self, n: int = -1) -> bytes:
        with self._lock:
            return self._f.read(n)

    def tell(self) -> int:
        with self._lock:
            return self._f.tell()


class SharedZip(zipfile.ZipFile):
    """A ZipFile for reading, also from many threads or
    a spooled file; file is a path (opened and closed
    here) or a seekable binary file (left open)."""

    def __init__(self, file):
        own = isinstance(file, (str, os.PathLike))
        self._raw = open(file, "rb") if own else None
        try:
            super().__init__(_LockedFile(self._raw or file))
        except BaseException:
            if self._raw:
                self._raw.close()
            raise

    def close(self) -> None:
        try:
            super().close()
        finally:
            if self._raw:
                self._raw.close()
