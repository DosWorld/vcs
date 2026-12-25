
#
# MIT License
#
# (c) 2026 Viacheslav Komenda
"""
Repository archive storage for vcs-server.

A repo is one ZIP: "objects/<sha256>" entries (stored,
already zlib-compressed) and HEAD in the archive
comment as "HEAD:<sha>". Old archives keep HEAD in a
"HEAD" entry; it is read when the comment is absent.

append() adds objects in place. Before it overwrites
the central directory it saves the old tail (central
directory + end record) to "<zip>.journal" (written
to a temp file and renamed: complete or absent);
recover() puts that tail back after a crash. A journal
whose tail does not end with a ZIP end record is
ignored. rewrite() builds a
new archive in a temp file and replaces atomically.
open_readonly() reads an archive without a server and
without changes, honoring a journal left by a crash.
"""
from __future__ import annotations

import contextlib
import os
import shutil
import struct
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Iterable, Iterator

from vcsvalid import BLOCK, META_MAX

PREFIX = "objects/"
JOURNAL = ".journal"


def read_head(zf: zipfile.ZipFile) -> str:
    comment = zf.comment.decode("utf-8", "replace")
    if comment.startswith("HEAD:"):
        return comment[5:].strip()
    if "HEAD" in zf.NameToInfo:
        return zf.read("HEAD").decode("utf-8").strip()
    return ""


def object_names(zf: zipfile.ZipFile) -> set[str]:
    return {n[len(PREFIX):] for n in zf.NameToInfo
            if n.startswith(PREFIX) and len(n) > len(PREFIX)}


def has(zf: zipfile.ZipFile | None):
    """has(sha) -> the object is stored in zf (False
    for zf None); looks it up in the central directory,
    no set of all names is built."""
    if zf is None:
        return lambda sha: False
    names = zf.NameToInfo
    return lambda sha: PREFIX + sha in names


def getter(zf: zipfile.ZipFile):
    """get(sha) -> raw object bytes, or None if absent
    or larger than META_MAX (read only for commits and
    trees: a big blob is never read whole)."""
    def get(sha: str) -> bytes | None:
        info = zf.NameToInfo.get(PREFIX + sha)
        if info is None or info.file_size > META_MAX:
            return None
        return zf.read(info)
    return get


def blocks(zf: zipfile.ZipFile):
    """blocks(sha) -> iterator of the raw (zlib) object
    by BLOCK pieces, or None if absent: big objects are
    never read whole."""
    def get(sha: str):
        arc = PREFIX + sha
        if arc not in zf.NameToInfo:
            return None

        def gen():
            with zf.open(arc) as f:
                while chunk := f.read(BLOCK):
                    yield chunk
        return gen()
    return get


def _fsync(path: Path) -> None:
    """Flush a file to disk; Windows needs write access."""
    fd = os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def put(zout: zipfile.ZipFile, sha: str, src) -> None:
    """Store object sha in zout; src is raw bytes or
    (zipfile, entry name) to copy by blocks (zip64 is
    used when the size needs it)."""
    if isinstance(src, bytes):
        zout.writestr(PREFIX + sha, src)
        return
    zin, arc = src
    info = zipfile.ZipInfo(PREFIX + sha,
                           time.localtime()[:6])
    info.file_size = zin.getinfo(arc).file_size
    with zin.open(arc) as r, zout.open(info, "w") as w:
        shutil.copyfileobj(r, w, BLOCK)


def read_objects(path: Path, names: Iterable[str]
                 ) -> Iterator[tuple[str, tuple]]:
    """Yield (sha, (zipfile, entry)) sources for put();
    the file is closed when the generator is exhausted,
    so it can be passed to rewrite() of the same path."""
    with zipfile.ZipFile(path, "r") as zf:
        for sha in names:
            yield sha, (zf, PREFIX + sha)


@contextlib.contextmanager
def open_readonly(path: Path) -> Iterator[zipfile.ZipFile]:
    """Open an archive for reading without changing it.
    If an interrupted append left a journal, yield the
    archive as it was before that append (a temp copy
    of the old data + the saved tail)."""
    saved = _journal(path)
    if saved is None:
        with zipfile.ZipFile(path, "r") as zf:
            yield zf
        return
    left, tail = saved
    with tempfile.TemporaryFile() as tmp:
        with open(path, "rb") as f:
            while left > 0:
                chunk = f.read(min(left, 1 << 20))
                if not chunk:
                    break
                tmp.write(chunk)
                left -= len(chunk)
        tmp.write(tail)
        tmp.seek(0)
        with zipfile.ZipFile(tmp, "r") as zf:
            yield zf


_EOCD = b"PK\x05\x06"  # ZIP end of central directory
_EOCD_SIZE = 22


def _journal(path: Path) -> tuple[int, bytes] | None:
    """(offset, tail) of a complete journal of path, or
    None (no journal, or not a whole one)."""
    jpath = path.with_name(path.name + JOURNAL)
    try:
        data = jpath.read_bytes()
        size = path.stat().st_size
    except FileNotFoundError:
        return None
    if len(data) < 8 + _EOCD_SIZE:
        return None
    (offset,) = struct.unpack("<Q", data[:8])
    tail = data[8:]
    end = tail.rfind(_EOCD, max(0, len(tail) - _EOCD_SIZE
                                - 0xFFFF))
    if offset > size or end < 0:
        return None
    (comment,) = struct.unpack("<H", tail[end + 20:end + 22])
    if end + _EOCD_SIZE + comment != len(tail):
        return None
    return offset, tail


def recover(path: Path) -> bool:
    """Undo an interrupted append; True if repaired. An
    incomplete journal is dropped: the append it belongs
    to had not started writing."""
    jpath = path.with_name(path.name + JOURNAL)
    if not jpath.exists():
        return False
    saved = _journal(path)
    if saved is not None:
        offset, tail = saved
        with open(path, "r+b") as f:
            f.truncate(offset)
            f.seek(offset)
            f.write(tail)
            f.flush()
            os.fsync(f.fileno())
    jpath.unlink()
    return saved is not None


def recover_all(storage: Path) -> list[Path]:
    fixed = []
    for jpath in storage.glob("*.zip" + JOURNAL):
        zpath = jpath.with_name(jpath.name[:-len(JOURNAL)])
        if recover(zpath):
            fixed.append(zpath)
    return fixed


def rewrite(path: Path, objects: Iterable[tuple[str, object]],
            head: str) -> None:
    """Write a fresh archive atomically."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with zipfile.ZipFile(tmp, "w",
                             zipfile.ZIP_STORED) as zf:
            for sha, src in objects:
                put(zf, sha, src)
            zf.comment = f"HEAD:{head}".encode("utf-8")
        _fsync(tmp)
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink()


def append(path: Path, objects: Iterable[tuple[str, object]],
           head: str) -> None:
    """Add objects and set HEAD without copying the file."""
    if not path.exists():
        rewrite(path, objects, head)
        return
    recover(path)
    # One parse of the central directory: mode "a" knows
    # where it starts and writes nothing before put().
    zf = zipfile.ZipFile(path, "a", zipfile.ZIP_STORED)
    jpath = path.with_name(path.name + JOURNAL)
    jtmp = path.with_name(f".{path.name}{JOURNAL}.tmp")
    try:
        with open(path, "rb") as f:
            f.seek(zf.start_dir)
            tail = f.read()
        with open(jtmp, "wb") as j:
            j.write(struct.pack("<Q", zf.start_dir) + tail)
            j.flush()
            os.fsync(j.fileno())
        jtmp.replace(jpath)
    except BaseException:
        zf.close()  # unmodified: writes nothing
        jtmp.unlink(missing_ok=True)
        raise
    try:
        with zf:
            for sha, src in objects:
                put(zf, sha, src)
            zf.comment = f"HEAD:{head}".encode("utf-8")
        _fsync(path)
    except BaseException:
        recover(path)
        raise
    jpath.unlink()
