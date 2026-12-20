
#
# MIT License
#
# (c) 2026 Viacheslav Komenda
"""
Replace or remove a working file keeping the old file's
attributes. Windows: ReplaceFileW keeps hidden, system,
compressed, creation time, ACL, owner and alternate data
streams; read-only is cleared for the change and set
back. POSIX: owner (when allowed) and mode bits are
copied. A missing target or a symlink is a plain rename.
"""
from __future__ import annotations

import os
import stat
from contextlib import contextmanager

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _K32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ReplaceFileW = _K32.ReplaceFileW
    _ReplaceFileW.argtypes = [wintypes.LPCWSTR] * 3 + [
        wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID]
    _ReplaceFileW.restype = wintypes.BOOL
    _SetFileAttributesW = _K32.SetFileAttributesW
    _SetFileAttributesW.argtypes = [wintypes.LPCWSTR,
                                    wintypes.DWORD]
    _SetFileAttributesW.restype = wintypes.BOOL

_IGNORE_MERGE_ERRORS = 2
_RO = 0x1  # FILE_ATTRIBUTE_READONLY
_KEEP = 0x2 | 0x4 | 0x2000  # hidden, system, not indexed


def _old(target) -> os.stat_result | None:
    """Stat of a regular file to keep, else None."""
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return None
    return st if stat.S_ISREG(st.st_mode) else None


@contextmanager
def _writable(target, ro: bool):
    """Read-only cleared inside, set back after."""
    if ro:
        os.chmod(target, stat.S_IWRITE)
    try:
        yield
    finally:
        if ro and os.path.exists(target):
            os.chmod(target, stat.S_IREAD)


def _replace_nt(tmp, target, st) -> None:
    if _ReplaceFileW(str(target), str(tmp), None,
                     _IGNORE_MERGE_ERRORS, None, None):
        return
    err = ctypes.get_last_error()
    if not os.path.exists(tmp):  # done after all
        return
    # Not supported here (some network or FAT drives),
    # or failed before the swap: a plain rename with the
    # simple attributes copied. A locked target fails
    # again and the error is raised.
    try:
        os.replace(tmp, target)
    except OSError:
        raise ctypes.WinError(err)
    _SetFileAttributesW(str(target),
                        st.st_file_attributes & _KEEP)


def _replace_posix(tmp, target, st) -> None:
    try:  # before chmod: chown clears setuid bits
        os.chown(tmp, st.st_uid, st.st_gid)
    except OSError:  # only root gives files away
        pass
    os.chmod(tmp, stat.S_IMODE(st.st_mode))
    os.replace(tmp, target)


def replace(tmp, target) -> None:
    """Rename tmp over target keeping target's attributes."""
    st = _old(target)
    if st is None:
        os.replace(tmp, target)
    elif os.name == "nt":
        with _writable(target, bool(st.st_file_attributes & _RO)):
            _replace_nt(tmp, target, st)
    else:
        _replace_posix(tmp, target, st)


def remove(path) -> None:
    """Delete a file, also a read-only one."""
    try:
        os.unlink(path)
    except PermissionError:
        if os.name != "nt" or not os.stat(path).st_file_attributes & _RO:
            raise
        os.chmod(path, stat.S_IWRITE)
        os.unlink(path)
