
#
# MIT License
#
# (c) 2026 Viacheslav Komenda
"""
Repository core for the vcs client: object store,
config, workspace scan/materialize, history walks and
batch object transfer. All paths are relative to the
current directory (the working copy root).
"""
from __future__ import annotations

import atexit
import fnmatch
import getpass
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import threading
import time
import urllib.error
import zipfile
import zlib
from pathlib import Path, PurePosixPath

import vcsfile
import vcsprog
import vcssig
from vcspack import objects_since
from vcsvalid import (BLOCK, CASE_INSENSITIVE, META_MAX,
                      CorruptObject, SharedZip, is_sha, peek,
                      tree_problem, unpacked)

VCS_DIR = Path(".myvcs")
OBJECTS_DIR = VCS_DIR / "objects"
HEAD_FILE = VCS_DIR / "HEAD"
CONFIG_FILE = VCS_DIR / "config.json"
TAGS_DIR = VCS_DIR / "tags"
REBASE_FILE = VCS_DIR / "REBASE"
INDEX_FILE = VCS_DIR / "INDEX"
TARGET_FILE = VCS_DIR / "TARGET"
UNSYNCED_FILE = VCS_DIR / "UNSYNCED"
WORKERS = min(8, os.cpu_count() or 1)  # zlib, I/O drop the GIL

DEFAULT_IGNORE = {
    ".myvcs",
    ".git",
    "__pycache__",
    ".DS_Store",
    "Thumbs.db",
    "dist",
    "build",
    "node_modules",
    ".venv",
    "venv",
    ".idea",
    ".vscode",
    "*.pyc",
    "*.pyo",
    "*.log",
    "*.tmp",  # also hides vcs's own temp files
}

def get_ignore_set() -> set[str]:
    ignores = set(DEFAULT_IGNORE)
    ignore_file = Path(".myvcsignore")
    if ignore_file.exists():
        for line in ignore_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                ignores.add(line.rstrip("/"))
    return ignores


def _glob_rx(patterns):
    """One regex for glob patterns (case-insensitive on
    Windows, like fnmatch); None if there are none."""
    return re.compile("|".join(map(fnmatch.translate,
                                   sorted(patterns))),
                      re.IGNORECASE if os.name == "nt" else 0) \
        if patterns else None


def ignore_matcher():
    """ignored(name, rel) -> bool for a file or dir: a
    pattern without '/' is matched against its name
    (exact or glob), one with '/' against its path from
    the working copy root (rel, a leading '/' dropped:
    docs/build, src/*.gen)."""
    ignores = get_ignore_set()
    paths = {p.lstrip("/") for p in ignores if "/" in p}
    names = ignores - {p for p in ignores if "/" in p}
    exact = {p for p in names if not any(c in p for c in "*?[]")}
    name_rx, path_rx = _glob_rx(names - exact), _glob_rx(paths)

    def ignored(name: str, rel: str = "") -> bool:
        return name in exact or bool(
            name_rx and name_rx.match(name)) or bool(
            path_rx and path_rx.match(rel or name))
    return ignored


def iter_workspace_files():
    """Walk the working copy: yield (rel_posix, path);
    plain strings (pathlib is slow for 100k files).
    Ignore rules skip untracked files only: a file of
    HEAD stays tracked (else a commit would delete it
    for everyone)."""
    ignored = ignore_matcher()
    try:
        tracked = set(commit_tree(get_head()))
    except CorruptObject:
        tracked = set()  # reset --hard must still work
    tracked_dirs = {d for rel in tracked for d in _parents(rel)}

    inside = set()  # ignored dirs walked for tracked files

    def join(base, name):
        return f"{base}/{name}" if base else name
    def unreadable(e: OSError):
        # skipping it would make a commit delete its files
        vcsprog.clear()
        print(f"Error: cannot read directory "
              f"'{e.filename}': {e.strerror or e}. Fix the "
              "access rights or add it to .myvcsignore.")
        sys.exit(1)
    for root, dirs, filenames in os.walk(".", onerror=unreadable):
        base = root[2:].replace(os.sep, "/")  # "./a/b"
        keep = []
        for d in dirs:
            rel = join(base, d)
            if base in inside or ignored(d, rel):
                if rel not in tracked_dirs:
                    continue
                inside.add(rel)
            keep.append(d)
        dirs[:] = keep
        for name in filenames:
            rel = join(base, name)
            skip = base in inside or ignored(name, rel)
            if not skip or rel in tracked:
                yield rel, os.path.join(root, name)


def file_blocks(path: Path):
    """Yield the content of a file in BLOCK pieces."""
    with open(path, "rb") as f:
        while chunk := f.read(BLOCK):
            yield chunk


def _read_working(path: Path):
    """file_blocks() of a working file, shown in the
    progress bar."""
    return vcsprog.counted(file_blocks(path))


def _tag() -> str:
    """Temp file tag unique per process and thread."""
    return f"{os.getpid()}.{threading.get_ident()}"


def _drop(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _write_temp(tmp: Path, chunks, sync: bool) -> None:
    with open(tmp, "wb") as f:
        for chunk in chunks:
            f.write(chunk)
        if sync:
            f.flush()
            os.fsync(f.fileno())


_LOCK: list[int] = []  # fd held while the process runs


def lock_repo() -> bool:
    """Take .myvcs/LOCK for this process; False if
    another vcs command holds it. An OS file lock: freed
    by the OS when the process ends, even on a crash."""
    if _LOCK:
        return True
    fd = os.open(VCS_DIR / "LOCK", os.O_RDWR | os.O_CREAT)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return False
    _LOCK.append(fd)
    return True


def parallel(fn, items) -> list:
    """[fn(x) for x in items] in WORKERS threads. On an
    error or Ctrl+C the queued items are dropped, not
    run (a plain pool would finish all of them)."""
    from concurrent.futures import ThreadPoolExecutor
    pool = ThreadPoolExecutor(WORKERS)
    try:
        return list(pool.map(fn, items))
    except BaseException:
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    finally:
        pool.shutdown(wait=True)


_UNSYNCED: list[str] = []  # objects not yet on disk
_UNSYNCED_LOCK = threading.Lock()
_MARKER: list[str] = []  # UNSYNCED_FILE made by us


def _unsynced(path: Path) -> None:
    """Note an object before it is renamed into place.
    The first one creates UNSYNCED_FILE (on disk before
    the object): a run that dies before sync_objects()
    leaves it for check_unsynced()."""
    path = os.path.abspath(path)  # clone changes the cwd
    with _UNSYNCED_LOCK:
        if not _MARKER:
            marker = os.path.abspath(UNSYNCED_FILE)
            with open(marker, "wb") as f:
                os.fsync(f.fileno())
            _MARKER.append(marker)
        _UNSYNCED.append(path)


def _fsync_path(path: str) -> None:
    try:
        fd = os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0))
    except FileNotFoundError:  # removed (gc): nothing to keep
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sync_objects(threads: bool = True) -> None:
    """Flush objects written since the last call. Runs
    before every synced write (HEAD, TARGET, tags...),
    so nothing durable refers to an object that is not;
    one sync per commit instead of one per object.
    POSIX: one os.sync(); Windows has no unprivileged
    flush-all: every file, in WORKERS threads."""
    with _UNSYNCED_LOCK:
        paths = _UNSYNCED[:]
        _UNSYNCED.clear()
        marker = _MARKER[:]
        _MARKER.clear()
    _flush(paths, threads)
    with _UNSYNCED_LOCK:
        if not _MARKER:  # else: a new run of objects began
            for m in marker:
                _drop(Path(m))


def _flush(paths: list[str], threads: bool) -> None:
    flush_all = getattr(os, "sync", None)
    if not paths:
        return
    if not threads:  # at exit: no new threads, no bar
        for path in [] if flush_all else paths:
            _fsync_path(path)
        if flush_all:
            flush_all()
        return
    with vcsprog.Progress("saving objects to disk",
                          0 if flush_all else len(paths),
                          "" if flush_all else "obj") as bar:
        def one(path):
            _fsync_path(path)
            bar.add()
        if flush_all:
            flush_all()
        else:
            parallel(one, paths)


def check_unsynced() -> int:
    """After a run died before sync_objects() (power
    loss, kill): objects written since UNSYNCED_FILE
    may hold garbage. Check their hashes, remove bad
    ones (a later commit or pull stores them again);
    return the number removed."""
    if not UNSYNCED_FILE.exists():
        return 0
    since = UNSYNCED_FILE.stat().st_mtime_ns - StatCache.RACY_NS
    bad = 0
    for d in OBJECTS_DIR.iterdir():
        for f in d.iterdir() if d.is_dir() else ():
            if not is_sha(f.name) or f.stat().st_mtime_ns < since:
                continue
            try:
                for _ in iter_object(f.name):
                    pass
                continue
            except (CorruptObject, zlib.error, OSError):
                pass  # its traceback keeps the file open
            _drop(f)
            bad += 1
    UNSYNCED_FILE.unlink()
    return bad


# At exit (e.g. commit refused) no new threads can start.
atexit.register(sync_objects, threads=False)


def atomic_write_stream(target: Path, chunks,
                        sync: bool = True) -> None:
    """Write chunks to a temp file next to target, then
    rename it over target. If chunks raises, target is
    untouched. sync: pending objects, then the data
    reach the disk before the rename (off for data
    that can be rebuilt: working files, INDEX; objects
    are flushed by sync_objects)."""
    if sync:
        sync_objects()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{_tag()}.tmp")
    try:
        _write_temp(tmp, chunks, sync)
        vcsfile.replace(tmp, target)
    finally:
        if tmp.exists():
            _drop(tmp)


def atomic_write_bytes(target: Path, data: bytes,
                       sync: bool = True):
    atomic_write_stream(target, (data,), sync)


def atomic_write_text(target: Path, text: str):
    atomic_write_bytes(target, text.encode("utf-8"))


def hash_and_store(data: bytes) -> str:
    obj_hash = hashlib.sha256(data).hexdigest()
    target = obj_path(obj_hash)
    if not target.exists():
        _unsynced(target)
        atomic_write_bytes(target, zlib.compress(data),
                           sync=False)
    return obj_hash


def file_sha(path: Path) -> str:
    h = hashlib.sha256()
    for chunk in _read_working(path):
        h.update(chunk)
    return h.hexdigest()


def store_file(path: Path) -> str:
    """Store a file as an object by blocks; return its
    hash. The name is the hash of the data actually
    compressed, so a file changed while it is read is
    stored consistently under its new hash. One pass:
    callers pass only new or changed files."""
    h = hashlib.sha256()

    def packed():
        z = zlib.compressobj()
        for chunk in _read_working(path):
            h.update(chunk)
            yield z.compress(chunk)
        yield z.flush()

    tmp = OBJECTS_DIR / f".new.{_tag()}.tmp"
    try:
        _write_temp(tmp, packed(), False)
        sha = h.hexdigest()
        dst = obj_path(sha)
        if not dst.exists():
            dst.parent.mkdir(exist_ok=True)
            _unsynced(dst)
            try:
                tmp.replace(dst)
            except OSError:
                if not dst.exists():  # else: same data
                    raise             # stored by a thread
    finally:
        if tmp.exists():
            _drop(tmp)
    return sha


def iter_object(obj_hash: str):
    """Yield the data of an object by blocks; raise
    CorruptObject at the end if it is damaged."""
    return unpacked(obj_hash, file_blocks(obj_path(obj_hash)))


def checkout_object(obj_hash: str, target: Path) -> None:
    """Write an object to a file atomically; a corrupt
    object leaves the file as it was."""
    atomic_write_stream(
        target, vcsprog.counted(iter_object(obj_hash)),
        sync=False)


def read_small(obj_hash: str, limit: int) -> bytes | None:
    """Object data, or None if it is over limit bytes
    (reads at most limit + 1 bytes)."""
    data, more = peek(file_blocks(obj_path(obj_hash)), limit)
    return None if more else data


def obj_path(sha: str) -> Path:
    """objects/ab/abcd...: 256 subdirectories keep
    directories small for 100k+ objects."""
    return OBJECTS_DIR / sha[:2] / sha


def object_exists(obj_hash: str) -> bool:
    return is_sha(obj_hash) and obj_path(obj_hash).exists()


def get_head() -> str:
    return HEAD_FILE.read_text(encoding="utf-8").strip() if HEAD_FILE.exists() else ""


def repo_problem() -> str:
    """Empty string for a usable working copy, else the
    error text. Missing HEAD or tags/ is harmless;
    objects/ is not."""
    if not VCS_DIR.is_dir():
        if VCS_DIR.exists():
            return "Error: .myvcs is not a directory."
        return ("Error: not a vcs repository (run 'vcs init' "
                "first).")
    for d in (OBJECTS_DIR, TAGS_DIR):
        if d.exists() and not d.is_dir():
            return (f"Error: .myvcs is damaged: {d.name} is "
                    "not a directory.")
    if OBJECTS_DIR.is_dir():
        return ""
    hint = ("History is lost; clone the repository again."
            if get_head() else "Run 'vcs init' to repair it.")
    return ("Error: .myvcs is damaged: objects/ is missing. "
            + hint)


def _json_obj(sha: str) -> dict | None:
    """A commit or tree object; None if absent, damaged,
    not a JSON object or over META_MAX (a big blob is
    never read whole)."""
    if not object_exists(sha):
        return None
    try:
        data = read_small(sha, META_MAX)
        if data is None or \
                hashlib.sha256(data).hexdigest() != sha:
            return None
        obj = json.loads(data)
    except (OSError, zlib.error, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def load_commit(sha: str) -> dict | None:
    obj = _json_obj(sha)
    return obj if obj and "tree" in obj and "message" in obj \
        else None


def is_commit_obj(sha: str) -> bool:
    return load_commit(sha) is not None


def load_tree(tree_sha: str) -> dict | None:
    return _json_obj(tree_sha)


def load_config() -> dict:
    """{} if absent; exits if damaged (read as {} and
    saved again it would lose the remote and token)."""
    try:
        cfg = json.loads(CONFIG_FILE.read_bytes())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        cfg = None
    if not isinstance(cfg, dict):
        print(f"Error: {CONFIG_FILE} is damaged; fix or "
              "delete it (then set remote and token again).")
        sys.exit(1)
    return cfg


def save_config(cfg: dict):
    """Owner-only (it holds the token) from the start:
    the temp file is made under umask 077 and replace()
    keeps the old file's mode, so set that first."""
    try:
        os.chmod(CONFIG_FILE, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    old = os.umask(0o077)
    try:
        atomic_write_text(CONFIG_FILE, json.dumps(cfg, indent=2))
    finally:
        os.umask(old)


def get_remote() -> str:
    cfg = load_config()
    if "remote" not in cfg:
        print("Error: set remote first using 'vcs remote http://ip:42000/repo_name'")
        sys.exit(1)
    return cfg["remote"]


def check_token(secret: str) -> None:
    """Exit unless secret is printable ASCII without
    spaces: anything else fails later in a header, with
    the value in the error. It is never printed."""
    if not secret or any(not "!" <= c <= "~" for c in secret):
        print("Error: invalid token.")
        sys.exit(1)


def _token() -> str:
    token = str(load_config().get("token") or
                os.environ.get("VCS_TOKEN", "")).strip()
    if token:
        check_token(token)
    return token


def make_request(url: str, data: bytes | None = None,
                 method: str = "GET"):
    """A urllib Request with the token (urllib.request
    is loaded on use: a faster start)."""
    import urllib.request
    headers = {}
    token = _token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return urllib.request.Request(url, data=data, headers=headers, method=method)


def warn_insecure_http():
    remote = load_config().get("remote", "")
    if _token() and remote.startswith("http://"):
        print("Warning: sending token over plain HTTP (use https:// or --cert on server).")


class StatCache:
    """.myvcs/INDEX: path -> [size, mtime_ns, sha]. An
    entry is reused while size and mtime match. It is
    saved only if the file was last changed at least
    RACY_NS before it was read: a write within the
    timestamp granularity (FAT: 2 s) after the read
    would keep the same mtime."""
    RACY_NS = 2_000_000_000

    def __init__(self):
        try:
            data = json.loads(INDEX_FILE.read_bytes())
            self.old = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            self.old = {}
        self.new: dict[str, list] = {}

    def cached(self, rel: str, st, store: bool) -> str:
        """sha from INDEX if size and mtime match; ''."""
        entry = self.old.get(rel)
        if isinstance(entry, list) and len(entry) == 3 and \
                entry[:2] == [st.st_size, st.st_mtime_ns] and \
                is_sha(entry[2]) and \
                (not store or object_exists(entry[2])):
            self.new[rel] = entry
            return entry[2]
        return ""

    def sha(self, rel: str, path, store: bool, st) -> str:
        """Hash (and store) a file not found in INDEX."""
        start = time.time_ns()
        sha = store_file(path) if store else file_sha(path)
        self.put(rel, path, sha, start, st)
        return sha

    def put(self, rel: str, path: Path, sha: str,
            known_at: int, before) -> None:
        """Record sha of a file hashed at known_at (stat
        before: taken just before); skipped if it changed
        meanwhile or too recently."""
        st = os.stat(path)
        if (st.st_size, st.st_mtime_ns) == \
                (before.st_size, before.st_mtime_ns) \
                and st.st_mtime_ns + self.RACY_NS <= known_at:
            self.new[rel] = [st.st_size, st.st_mtime_ns, sha]

    def scan(self, store: bool = False) -> dict[str, str]:
        """Path -> sha of the working copy; files missing
        from INDEX are read in WORKERS threads."""
        out, todo = {}, []
        with vcsprog.Progress("listing files",
                              unit="files") as bar:
            for rel, path in iter_workspace_files():
                st = os.stat(path)
                out[rel] = self.cached(rel, st, store)
                if not out[rel]:
                    todo.append((rel, path, store, st))
                bar.add()
        if todo:
            label = "scanning files" if store \
                else "scanning working copy"
            with vcsprog.Progress(label, len(todo),
                                  "files") as bar:
                def one(t):
                    sha = self.sha(*t)
                    bar.add()
                    return sha
                shas = parallel(one, todo)
                for (rel, *_), sha in zip(todo, shas):
                    out[rel] = sha
        return out

    def save(self) -> None:
        if self.new == self.old or not VCS_DIR.is_dir():
            return
        try:
            atomic_write_bytes(INDEX_FILE, json.dumps(
                self.new, separators=(",", ":")).encode(),
                sync=False)
        except OSError:
            pass  # only a cache


def scan_workspace(store: bool = False) -> dict[str, str]:
    """Path -> blob hash of the working copy; only new
    or changed files are read. store: also store them
    as objects."""
    cache = StatCache()
    out = cache.scan(store)
    cache.save()
    return out


def commit_tree(sha: str) -> dict:
    """Tree of a commit ({} for no commit). A missing or
    damaged commit or tree raises CorruptObject: read as
    {} it would make every file look new or deleted."""
    if not sha:
        return {}
    commit = load_commit(sha)
    tree = load_tree(str(commit["tree"])) if commit else None
    if tree is None:
        raise CorruptObject(sha)
    return tree


def store_tree(tree: dict) -> str:
    return hash_and_store(
        json.dumps(tree, sort_keys=True).encode("utf-8"))


def snapshot_tree() -> dict[str, str]:
    """Store all workspace files, return their tree."""
    return scan_workspace(store=True)


def _blocked_dir(tree: dict, current: dict,
                 rel: str) -> bool:
    """Whether rel, a tree file that is not a file now,
    is a directory that keeps files after the files
    missing from tree are deleted (ignored or untracked
    files)."""
    top = Path(PurePosixPath(rel))
    if not top.is_dir():
        return False
    for root, _, names in os.walk(top):
        for name in names:
            sub = (Path(root) / name).as_posix()
            if sub in tree or sub not in current:
                return True
    return False


def _head_tree(current: dict) -> dict:
    """Tree of HEAD; a damaged one counts every file as
    tracked (reset --hard must still work)."""
    try:
        return commit_tree(get_head())
    except CorruptObject:
        return current


def materialize(tree: dict, head: str | None = None,
                current: dict | None = None,
                overwrite: bool = False) -> None:
    """Make the tracked files equal to tree, then set
    HEAD to head (if not None). Values are blob hashes or
    raw bytes; unchanged files are skipped. Untracked
    files (not in the HEAD tree) stay; one that tree
    has with other content is replaced only with
    overwrite (reset --hard, -f), else nothing is
    changed. current: a scan just made (require_clean),
    not repeated. All checks run
    before the first change; .myvcs/TARGET (tree +
    head) is written first and removed last, so an
    interrupted run is finished by resume_materialize().
    Empty dirs are removed before writing, so a dir can
    turn into a file of the same name."""
    tree = {p: hash_and_store(v) if isinstance(v, bytes)
            else v for p, v in tree.items()}
    problem = tree_problem(tree, CASE_INSENSITIVE)
    if problem:
        print(f"Error: cannot check out this tree: {problem}. "
              "Working copy not changed.")
        sys.exit(1)
    cache = StatCache()
    if current is None:
        current = cache.scan()
    else:  # INDEX was just saved by that scan
        cache.new = {r: e for r, e in cache.old.items()
                     if r in current}
    todo = [(rel, Path(PurePosixPath(rel)), val)
            for rel, val in tree.items()
            if current.get(rel) != val]
    old = _head_tree(current)
    clash = sorted(rel for rel, _, _ in todo
                   if rel in current and rel not in old)
    if clash and not overwrite:
        print("Error: untracked files would be overwritten:")
        for rel in clash[:10]:
            print(f"  {rel}")
        if len(clash) > 10:
            print(f"  ... and {len(clash) - 10} more")
        print("Move or commit them; or pass -f (pull: "
              "commit them first). Working copy not changed.")
        sys.exit(1)
    lost, blocked = [], []
    with vcsprog.Progress("checking working copy",
                          len(todo), "files") as bar:
        for rel, _, val in todo:
            if not object_exists(val):
                lost.append(rel)
            elif rel not in current and \
                    _blocked_dir(tree, current, rel):
                blocked.append(rel)
            bar.add()
    if lost:
        print(f"Error: object of '{min(lost)}' is missing "
              "(run 'vcs fsck'). Working copy not changed.")
        sys.exit(1)
    if blocked:
        print(f"Error: '{min(blocked)}' is a directory with "
              "untracked or ignored files; cannot replace "
              "it with a file. Working copy not changed.")
        sys.exit(1)
    atomic_write_text(TARGET_FILE, json.dumps(
        {"tree": store_tree(tree), "head": head}))
    gone = [rel for rel in current
            if rel not in tree and rel in old]

    def write(t):
        try:
            checkout_object(t[2], t[1])
        except OSError as e:
            raise _Busy(t[0], e) from None
        bar.add()
    try:
        with vcsprog.Progress("removing files", len(gone),
                              "files") as bar:
            for rel in gone:
                try:
                    vcsfile.remove(Path(PurePosixPath(rel)))
                except OSError as e:
                    raise _Busy(rel, e) from None
                cache.new.pop(rel, None)
                bar.add()
            cleanup_empty_dirs(keep_paths=tree, only=gone)
        with vcsprog.Progress("copying files", len(todo),
                              "files") as bar:
            parallel(write, todo)
    except _Busy as e:
        print(f"Error: cannot change '{e.args[0]}': "
              f"{e.args[1].strerror or e.args[1]}.\n"
              "The working copy is partly updated. Close the "
              "program using the file, then run any vcs "
              "command (e.g. 'vcs status') to finish; or "
              "'vcs reset --soft' to keep the files as they "
              "are.")
        sys.exit(1)
    except CorruptObject as e:
        TARGET_FILE.unlink()
        print(f"Error: object {e.args[0][:12]} is corrupted "
              "(run 'vcs fsck'). The working copy is partly "
              "updated, HEAD unchanged.")
        sys.exit(1)
    # Written files are not cached: they are not on disk
    # yet (no fsync), and after a power loss one could
    # hold zeros with a matching size and time. The next
    # scan reads them once.
    for rel, _, _ in todo:
        cache.new.pop(rel, None)
    cache.save()
    if head is not None:
        atomic_write_text(HEAD_FILE, head)
    TARGET_FILE.unlink()


class _Busy(Exception):
    """(rel, OSError): a working file could not be
    written or removed (locked by another program)."""


def resume_materialize() -> None:
    """Finish a checkout interrupted by a crash or
    Ctrl+C (see materialize). HEAD still names the old
    commit, so every file must be its old or its new
    version; any other was changed by the user since,
    and the checkout is not finished over it."""
    if not TARGET_FILE.exists():
        return
    try:
        state = json.loads(TARGET_FILE.read_bytes())
        tree = load_tree(state["tree"])
        head = state["head"]
    except (OSError, ValueError, KeyError, TypeError):
        tree = head = None
    if tree is None:
        TARGET_FILE.unlink()
        print("Warning: cannot finish an interrupted "
              "checkout (journal broken); check 'vcs "
              "status', 'vcs reset --hard' if needed.")
        return
    old = commit_tree(get_head())
    current = scan_workspace()
    changed = sorted(r for r, sha in current.items()
                     if (r in tree or r in old) and
                     sha != tree.get(r) and sha != old.get(r))
    if changed:
        print("Error: a checkout was interrupted and these "
              "files were changed or added since:")
        for rel in changed[:10]:
            print(f"  {rel}")
        if len(changed) > 10:
            print(f"  ... and {len(changed) - 10} more")
        print("Copy them away and run the command again to "
              "finish the checkout; or 'vcs reset --soft' to "
              "keep all files as they are (HEAD stays "
              f"{get_head()[:8]}).")
        sys.exit(1)
    print("Finishing an interrupted checkout...")
    materialize(tree, head, current, overwrite=True)


def require_clean(op: str, force: bool = False) -> dict:
    """Exit if a tracked file differs from HEAD (unless
    force); untracked files do not count. Return the
    scan for materialize()."""
    current = scan_workspace()
    old = commit_tree(get_head())
    if not force and any(current.get(r) != sha
                         for r, sha in old.items()):
        hint = "" if op == "pull" else " (or pass -f)"
        print(f"Error: uncommitted changes; {op} would "
              "overwrite them.\nCommit them, or discard with "
              f"'vcs reset --hard'{hint}.")
        sys.exit(1)
    return current


def require_no_rebase() -> None:
    if REBASE_FILE.exists():
        print("Error: pull rebase in progress. Resolve "
              "conflicts and run 'vcs pull --continue' or "
              "'vcs pull --abort'.")
        sys.exit(1)


def _parents(rel: str):
    """'a/b/c' -> 'a/b', 'a'."""
    while "/" in rel:
        rel = rel.rsplit("/", 1)[0]
        yield rel


def cleanup_empty_dirs(keep_paths=None, only=None):
    """Remove empty dirs, except parents of keep_paths
    (directories present in the target tree) and dirs
    with an ignored name. only: check just the parents
    of these paths (deleted files), not the whole
    working copy."""
    ignored = ignore_matcher()
    keep = {d for p in keep_paths or () for d in _parents(p)}
    if only is None:
        dirs = [f"{root[2:]}/{d}".lstrip("/").replace(os.sep, "/")
                for root, subs, _ in os.walk(".", topdown=False)
                for d in subs]
    else:
        dirs = sorted({d for p in only for d in _parents(p)},
                      key=lambda d: -d.count("/"))
    for rel in dirs:
        if rel in keep or ignored(rel.rsplit("/", 1)[-1], rel):
            continue
        try:
            os.rmdir(rel)  # fails if not empty
        except OSError:
            pass


MIN_PREFIX = 4  # shortest hash prefix accepted


def resolve_commit_prefix(prefix: str) -> str | None:
    """A tag name or a commit hash prefix (MIN_PREFIX+
    chars) -> the full commit sha; None if not found or
    ambiguous. A tag wins over a prefix."""
    prefix = prefix.strip()
    if not prefix:
        return None
    tag = TAGS_DIR / prefix
    if not set("/\\:") & set(prefix) and prefix not in (".", "..") \
            and tag.is_file():
        sha = tag.read_text(encoding="utf-8").strip()
        return sha if is_commit_obj(sha) else None
    if len(prefix) < MIN_PREFIX:
        return None
    if object_exists(prefix) and is_commit_obj(prefix):
        return prefix
    matches = [n for n in local_objects(prefix[:2])
               if n.startswith(prefix) and is_commit_obj(n)]
    if len(matches) == 1:
        return matches[0]
    return None


def get_user() -> str:
    """Author name: config, VCS_USER, then OS login."""
    name = load_config().get("user") \
        or os.environ.get("VCS_USER")
    if name:
        return name
    try:
        return getpass.getuser()
    except (OSError, KeyError):
        return "unknown"


def store_commit(commit: dict) -> str:
    return hash_and_store(json.dumps(
        commit, ensure_ascii=False).encode("utf-8"))


def chain(head: str) -> list[str]:
    """Commit hashes from head back to the root."""
    out, seen, curr = [], set(), head
    while curr and curr not in seen:
        seen.add(curr)
        commit = load_commit(curr)
        if not commit:
            break
        out.append(curr)
        curr = commit.get("parent", "")
    return out


def is_ancestor(ancestor_hash: str, head_hash: str) -> bool:
    return not ancestor_hash or ancestor_hash in chain(head_hash)


def local_objects(fan: str = "") -> set[str]:
    """Stored object hashes; fan: only the subdirectory
    of hashes starting with it (2 chars)."""
    dirs = [OBJECTS_DIR / fan] if len(fan) == 2 else \
        [d for d in OBJECTS_DIR.iterdir() if d.is_dir()]
    return {f.name for d in dirs if d.is_dir()
            for f in d.iterdir() if is_sha(f.name)}


def migrate_objects() -> int:
    """Move objects of the old flat layout into
    objects/ab/<sha>; each move is atomic, a rerun goes
    on. Returns the number moved."""
    moved = 0
    for f in OBJECTS_DIR.iterdir() if OBJECTS_DIR.is_dir() else ():
        if f.is_file() and is_sha(f.name):
            obj_path(f.name).parent.mkdir(exist_ok=True)
            os.replace(f, obj_path(f.name))
            moved += 1
    return moved


RETRIES = 3
PACK_BYTES = int(os.environ.get("VCS_PACK_MB", "64")) << 20


def _transient(e: Exception) -> bool:
    if isinstance(e, urllib.error.HTTPError):
        return e.code in (502, 503, 504)
    return isinstance(e, urllib.error.URLError)


def http_read(req, timeout: float, out=None) -> bytes:
    """Send req and return the answer; with out (a
    file) copy it there by blocks, counted in the
    progress bar (its total: Content-Length), and
    return b"". Runs
    vcssig.interruptible: Ctrl+C acts at once."""
    def run() -> bytes:
        import urllib.request
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if out is None:
                return resp.read()
            out.seek(0)
            out.truncate()
            vcsprog.expect(resp.length or 0)
            # read1: what has arrived, not a full block
            got = 0
            try:
                while chunk := resp.read1(BLOCK):
                    out.write(chunk)
                    vcsprog.received(len(chunk))
                    got += len(chunk)
                if resp.length:  # cut: read1 ends silently
                    raise ConnectionError(
                        f"answer cut short after {got} bytes, "
                        f"{resp.length} more expected")
            except BaseException:
                vcsprog.received(-got)  # a retry counts anew
                raise
            return b""
    import http.client
    import socket
    try:
        return vcssig.interruptible(run)
    except urllib.error.URLError:
        raise
    except (socket.timeout, TimeoutError, ConnectionError,
            http.client.HTTPException) as e:
        # raised by the answer, not wrapped by urllib:
        # a network error like the others (retried)
        raise urllib.error.URLError(e) from e


def _with_retries(send):
    """send() again on a network error or 502/503/504,
    RETRIES times in all."""
    for attempt in range(1, RETRIES + 1):
        try:
            return send()
        except Exception as e:
            if attempt == RETRIES or not _transient(e):
                raise
            if isinstance(e, urllib.error.HTTPError):
                e.close()  # its socket
            vcsprog.clear()
            print(f"Network error ({e}); retry "
                  f"{attempt}/{RETRIES - 1}...")
            time.sleep(2 ** attempt)


def get(req, timeout: float) -> bytes:
    """http_read() of a GET request, with retries."""
    return _with_retries(lambda: http_read(req, timeout))


def post(url: str, body, ctype: str, out=None) -> bytes:
    """POST bytes or a seekable file; retry network
    errors. With out (a file), the response is copied
    there by blocks and b"" is returned."""
    def send() -> bytes:
        if not isinstance(body, bytes):
            size = body.seek(0, 2)
            body.seek(0)
        else:
            size = len(body)
        req = make_request(url, data=body, method="POST")
        req.add_header("Content-Type", ctype)
        req.add_header("Content-Length", str(size))
        return http_read(req, 300, out)
    return _with_retries(send)


def packs(sizes: dict[str, int]) -> list[list[str]]:
    """Split objects (name -> stored size) into packs of about PACK_BYTES (a
    larger object gets a pack of its own); at least one
    pack, maybe empty."""
    out: list[list[str]] = [[]]
    size = 0
    for obj, n in sizes.items():
        if out[-1] and size + n > PACK_BYTES:
            out.append([])
            size = 0
        out[-1].append(obj)
        size += n
    return out


def remote_info(remote: str, objects: bool = False) -> dict:
    """{"head": ...}; objects: also the full object list
    (only gc needs it; old servers always send it)."""
    q = "" if objects else "?objects=0"
    req = make_request(f"{remote}/info{q}")
    return json.loads(get(req, 60).decode("utf-8"))


ASK_BATCH = 100_000  # names per /missing (~7 MB JSON)


def _ask(remote: str, op: str, payload: dict, key: str):
    """POST a negotiation request; None on an old server
    (404), which has only the full /info list."""
    try:
        body = post(f"{remote}/{op}", json.dumps(
            payload).encode("utf-8"), "application/json")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        return None
    val = json.loads(body.decode("utf-8")).get(key)
    return [v for v in val if is_sha(v)] \
        if isinstance(val, list) else []


def to_push(remote: str, head: str, remote_head: str
            ) -> list[str] | None:
    """Objects of head the server lacks; None if a local
    object is missing (corrupted history). Only commits
    after remote_head are walked; the server confirms
    which of their objects it lacks."""
    have = {remote_head} if object_exists(remote_head) \
        else set()
    with vcsprog.Progress("collecting commits",
                          unit="commits") as bar:
        def load(sha):
            bar.add()
            return load_commit(sha)
        objs, _ = objects_since(load, load_tree, head, have)
    with vcsprog.Progress("checking objects",
                          len(objs)) as bar:
        for name in objs:
            if not object_exists(name):
                return None
            bar.add()
    names = sorted(objs)
    missing = []
    with vcsprog.Progress("asking the server", unit=""):
        for i in range(0, len(names), ASK_BATCH):
            part = _ask(remote, "missing",
                        {"objects": names[i:i + ASK_BATCH]},
                        "missing")
            if part is None:  # old server: one full list
                missing = objs - set(
                    remote_info(remote, True)["objects"])
                break
            missing += part
    return sorted(set(missing) & objs)


def to_pull(remote: str, head: str) -> list[str]:
    """Objects of remote commits up to head that are not
    stored locally."""
    with vcsprog.Progress("asking the server", unit=""):
        wanted = _ask(remote, "since",
                      {"head": head,
                       "have": chain(get_head())}, "objects")
        if wanted is None:
            wanted = remote_info(remote, True)["objects"]
        return sorted(w for w in set(wanted)
                      if not object_exists(w))


FETCH_BATCH = 1000  # objects per /fetch request


def store_packed(sha: str, f) -> None:
    """Store an object from a zlib stream f by blocks;
    it is checked against sha before it is renamed into
    place. Raises CorruptObject."""
    tmp = OBJECTS_DIR / f".in.{_tag()}.tmp"

    def tee(out):
        while chunk := f.read(BLOCK):
            out.write(chunk)
            vcsprog.received(len(chunk))
            yield chunk
    try:
        with open(tmp, "wb") as out:
            for _ in unpacked(sha, tee(out)):
                pass
        obj_path(sha).parent.mkdir(exist_ok=True)
        _unsynced(obj_path(sha))
        tmp.replace(obj_path(sha))
    finally:
        if tmp.exists():
            _drop(tmp)


def _fetch_batch(remote: str, batch: list[str],
                 part: str) -> set[str]:
    """Download, then check and store one batch; return
    the stored hashes. The response goes to a temp
    file. part: " i/n" of several batches."""
    body = json.dumps({"objects": batch}).encode("utf-8")
    want = set(batch)
    with tempfile.TemporaryFile(dir=VCS_DIR) as tmp:
        with vcsprog.Progress("download" + part, unit="B"):
            post(f"{remote}/fetch", body, "application/json",
                 out=tmp)
        if not zipfile.is_zipfile(tmp):
            vcsprog.clear()
            print("Error: server returned invalid archive. "
                  "HEAD not updated.")
            sys.exit(1)
        with SharedZip(tmp) as zf:
            got = {n[len("objects/"):] for n in zf.namelist()
                   if n.startswith("objects/")} & want

            def store(sha):
                try:
                    with zf.open("objects/" + sha) as f:
                        store_packed(sha, f)
                except (zipfile.BadZipFile, EOFError) as e:
                    raise CorruptObject(sha) from e
                bar.add()
            with vcsprog.Progress("checking objects" + part,
                                  len(got)) as bar:
                try:
                    parallel(store, got)
                except CorruptObject as e:
                    vcsprog.clear()
                    print(f"Error: object {e.args[0][:12]} "
                          "from the server is damaged. HEAD "
                          "not updated.")
                    sys.exit(1)
    return got


def fetch_objects(remote: str, wanted: list[str]) -> None:
    """Download objects in batches of FETCH_BATCH, by
    blocks; exit on failure. Every stored object is
    checked, so a rerun resumes. Names that are not
    object hashes are skipped."""
    wanted = [w for w in wanted if is_sha(w)]
    batches = [wanted[i:i + FETCH_BATCH]
               for i in range(0, len(wanted), FETCH_BATCH)]
    lost = 0
    for i, batch in enumerate(batches, 1):
        of = f"{i}/{len(batches)}" if len(batches) > 1 else ""
        got = _fetch_batch(remote, batch, of and " " + of)
        lost += len(set(batch) - got)
        if of and not vcsprog.shown():
            print(f"  batch {of} fetched")
    if lost:
        print(f"Error: {lost} objects missing after "
              "fetch. HEAD not updated.")
        sys.exit(1)
