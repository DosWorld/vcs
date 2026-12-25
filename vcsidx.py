#
# MIT License
#
# (c) 2026 Viacheslav Komenda
"""
Compact object index of a repo ZIP for vcs-server.

IndexedZip keeps each "objects/<sha>" entry in about
63 bytes (zipfile keeps a ZipInfo of ~590): digests
sorted in one bytes object, offsets, sizes, CRC,
method and flags in arrays. It reads the central
directory itself, by blocks, without a ZipInfo per
entry; an unusual archive (data before it, an entry
that is not a stored object, e.g. HEAD of old
archives) is parsed by zipfile and then indexed.
NameToInfo is a read-only Mapping over the index; a
ZipInfo is built only for an entry being read.
"""
from __future__ import annotations

import struct
import zipfile
from array import array
from collections.abc import Mapping

from vcsstore import PREFIX
from vcsvalid import BLOCK, SharedZip, is_sha

DIGEST = 32


class _Index(Mapping):
    """Entry name -> ZipInfo, for names of a ZipFile."""

    def __init__(self, rows: list, other: dict):
        """rows: (digest, offset, packed size, size, CRC,
        method, flags) of object entries, in directory
        order; a repeated name keeps its last entry, as
        in zipfile. other: name -> ZipInfo."""
        rows.sort(key=lambda r: r[0])  # stable: last wins
        rows = [r for i, r in enumerate(rows)
                if i + 1 == len(rows) or rows[i + 1][0] != r[0]]
        self._other = other
        self._keys = b"".join(r[0] for r in rows)
        self._n = len(rows)
        self._off = array("Q", (r[1] for r in rows))
        self._csize = array("Q", (r[2] for r in rows))
        self._size = array("Q", (r[3] for r in rows))
        self._crc = array("L", (r[4] for r in rows))
        self._method = array("B", (r[5] for r in rows))
        self._flags = array("H", (r[6] for r in rows))

    @classmethod
    def of_infos(cls, infos: dict) -> "_Index":
        """The index of a NameToInfo built by zipfile."""
        rows, other = [], {}
        for name, i in infos.items():
            sha = name[len(PREFIX):]
            if name.startswith(PREFIX) and is_sha(sha):
                rows.append((bytes.fromhex(sha), i.header_offset,
                             i.compress_size, i.file_size, i.CRC,
                             i.compress_type, i.flag_bits))
            else:
                other[name] = i
        return cls(rows, other)

    def _find(self, name) -> int:
        """Row of an object entry name, or -1."""
        if not isinstance(name, str) or \
                not name.startswith(PREFIX) or \
                not is_sha(name[len(PREFIX):]):
            return -1
        key, keys = bytes.fromhex(name[len(PREFIX):]), self._keys
        lo, hi = 0, self._n
        while lo < hi:
            mid = (lo + hi) // 2
            if keys[mid * DIGEST:(mid + 1) * DIGEST] < key:
                lo = mid + 1
            else:
                hi = mid
        found = lo < self._n and \
            keys[lo * DIGEST:(lo + 1) * DIGEST] == key
        return lo if found else -1

    def __getitem__(self, name) -> zipfile.ZipInfo:
        i = self._find(name)
        if i < 0:
            return self._other[name]
        info = zipfile.ZipInfo(name)
        info.header_offset = self._off[i]
        info.compress_size = self._csize[i]
        info.file_size = self._size[i]
        info.CRC = self._crc[i]
        info.compress_type = self._method[i]
        info.flag_bits = self._flags[i]
        return info

    def __contains__(self, name) -> bool:
        return self._find(name) >= 0 or name in self._other

    def __iter__(self):
        yield from self._other
        keys = self._keys
        for i in range(self._n):
            yield PREFIX + keys[i * DIGEST:
                                (i + 1) * DIGEST].hex()

    def __len__(self) -> int:
        return self._n + len(self._other)


class _Unusual(Exception):
    """The archive needs the full zipfile parse."""


_CD = struct.Struct(zipfile.structCentralDir)
_EXTRA = struct.Struct("<HH")
_U32 = 0xFFFFFFFF
_NAME = len(PREFIX) + 2 * DIGEST
_HEX = frozenset(b"0123456789abcdef")


def _zip64(extra: bytes, size: int, csize: int, off: int):
    """(size, csize, offset) with the zip64 extra field
    applied, as zipfile does; _Unusual for a field
    zipfile would also read (unicode path)."""
    while len(extra) >= 4:
        tp, ln = _EXTRA.unpack_from(extra)
        data, extra = extra[4:4 + ln], extra[4 + ln:]
        if ln > len(data) or tp == 0x7075:
            raise _Unusual
        if tp == 1:
            vals = [v for v, in struct.iter_unpack(
                "<Q", data[:len(data) // 8 * 8])]
            need = (size == _U32) + (csize == _U32) + (off == _U32)
            if len(vals) < need:
                raise zipfile.BadZipFile(
                    "Corrupt zip64 extra field")
            if size == _U32:
                size = vals.pop(0)
            if csize == _U32:
                csize = vals.pop(0)
            if off == _U32:
                off = vals.pop(0)
    return size, csize, off


def _blocks(fp, size: int):
    """Yield the central directory records of fp (at
    its start) by BLOCK reads: (record, name, extra)."""
    buf, pos, left = b"", 0, size

    def need(n: int) -> None:
        nonlocal buf, pos, left
        while len(buf) - pos < n and left > 0:
            chunk = fp.read(min(BLOCK, left))
            if not chunk:
                break
            buf, pos = buf[pos:] + chunk, 0
            left -= len(chunk)
        if len(buf) - pos < n:
            raise zipfile.BadZipFile(
                "Truncated central directory")
    total = 0
    while total < size:
        need(_CD.size)
        cd = _CD.unpack_from(buf, pos)
        if cd[0] != zipfile.stringCentralDir:
            raise zipfile.BadZipFile(
                "Bad magic number for central directory")
        rec = _CD.size + cd[12] + cd[13] + cd[14]
        need(rec)
        name = buf[pos + _CD.size:pos + _CD.size + cd[12]]
        extra = buf[pos + _CD.size + cd[12]:
                    pos + _CD.size + cd[12] + cd[13]]
        yield cd, name, extra
        pos += rec
        total += rec


def _read_directory(zf: zipfile.ZipFile) -> _Index:
    """Index of the central directory of zf, set its
    _comment and start_dir; _Unusual if an entry is not
    a stored object or the archive has a prefix."""
    try:
        end = zipfile._EndRecData(zf.fp)
    except OSError:
        raise zipfile.BadZipFile("File is not a zip file")
    if not end:
        raise zipfile.BadZipFile("File is not a zip file")
    size, offset = end[zipfile._ECD_SIZE], end[zipfile._ECD_OFFSET]
    prefix = end[zipfile._ECD_LOCATION] - size - offset
    if not hasattr(zipfile, "_handle_prepended_data") and \
            end[zipfile._ECD_SIGNATURE] == zipfile.stringEndArchive64:
        prefix -= zipfile.sizeEndCentDir64 + \
            zipfile.sizeEndCentDir64Locator  # older zipfile
    if prefix:
        raise _Unusual
    zf._comment = end[zipfile._ECD_COMMENT]
    zf.start_dir = offset
    zf.fp.seek(offset)
    rows = []
    for cd, name, extra in _blocks(zf.fp, size):
        if len(name) != _NAME or not name.startswith(
                b"objects/") or not _HEX.issuperset(
                name[len(PREFIX):]) or cd[6] != 0 or \
                cd[5] & 1:  # not a stored, plain object
            raise _Unusual
        fsize, csize, off = _zip64(extra, cd[11], cd[10], cd[18])
        rows.append((bytes.fromhex(name[len(PREFIX):].decode()),
                     off, csize, fsize, cd[9], cd[6], cd[5]))
    return _Index(rows, {})


class IndexedZip(SharedZip):
    """A SharedZip (read, many threads) whose directory
    is an _Index, read without a ZipInfo per entry (the
    zipfile parse when the archive is unusual);
    namelist() and infolist() are built on request."""

    def _RealGetContents(self):
        try:
            index = _read_directory(self)
        except _Unusual:
            self.NameToInfo, self.filelist = {}, []
            super()._RealGetContents()
            index = _Index.of_infos(self.NameToInfo)
        self.NameToInfo, self.filelist = index, []

    def namelist(self) -> list[str]:
        return list(self.NameToInfo)

    def infolist(self) -> list[zipfile.ZipInfo]:
        return [self.NameToInfo[n] for n in self.NameToInfo]
