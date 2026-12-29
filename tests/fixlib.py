"""
Test fixtures, written here without any product code:
objects and repository archives in the formats of
MANUAL.md, a working copy (.myvcs), and the expected
answers kept in tests/*.dat (recorded once from the
former Python implementation).
"""
import atexit
import hashlib
import json
import os
import secrets
import sys
import tempfile
import zipfile
import zlib
from pathlib import Path

TESTS = Path(__file__).resolve().parent
# vcs must not find the working copy that holds TMP
os.environ["VCS_CEILING"] = tempfile.gettempdir()
PREFIX = "objects/"
JOURNAL = ".journal"
IDX_MAGIC = b"VCSIDX1 "
CASE_INSENSITIVE = os.name == "nt" or sys.platform == "darwin"


def binary(variable: str, name: str) -> str:
    """The program to test: the one the variable names
    (relative to the project root) or that of bin/ for
    this platform."""
    path = os.environ.get(variable, "")
    if not path:
        target, suffix = {"win32": ("win64", ".exe"),
                          "linux": ("linux64", ""),
                          "darwin": ("macos64", "")}[sys.platform]
        path = f"bin/{target}/{name}{suffix}"
    return str(TESTS.parent / path)


def sha_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def token_hash(token: str) -> str:
    return sha_of(token.encode("utf-8"))


def gen_token() -> tuple:
    """(token, its hash) of a users file."""
    token = secrets.token_urlsafe(24)
    return token, token_hash(token)


# ---- repository archives ----


def write_zip(path: Path, objects, head: str) -> None:
    """An archive of (name, stored bytes) pairs."""
    with zipfile.ZipFile(path, "w") as z:
        for sha, raw in objects:
            z.writestr(PREFIX + sha, raw)
        z.comment = f"HEAD:{head}".encode("utf-8")


def read_head(z: zipfile.ZipFile) -> str:
    text = z.comment.decode("utf-8", "replace")
    if text.startswith("HEAD:"):
        return text[5:].strip()
    if "HEAD" in z.namelist():
        return z.read("HEAD").decode("utf-8").strip()
    return ""


def object_names(z: zipfile.ZipFile) -> set:
    return {n[len(PREFIX):] for n in z.namelist()
            if n.startswith(PREFIX) and len(n) > len(PREFIX)}


def idx_path(zpath: Path) -> Path:
    """The history index file beside an archive."""
    return zpath.with_name(zpath.name + ".idx")


def idx_read(zpath: Path) -> tuple:
    """(head, {path: [commits]}, count) of that file."""
    top, body = idx_path(zpath).read_bytes().split(b"\n", 1)
    head = json.loads(top[len(IDX_MAGIC):])
    data = json.loads(zlib.decompress(body))
    infos = [dict(zip(("hash", "author", "timestamp",
                       "message"), c))
             for c in data["commits"]]
    index = {p: [infos[i] for i in n]
             for p, n in data["paths"].items()}
    return head["head"], index, head["count"]


class Repo:
    """In-memory history builder."""

    def __init__(self):
        self.objs = {}
        self.head = ""

    def put(self, data: bytes) -> str:
        sha = sha_of(data)
        self.objs[sha] = zlib.compress(data)
        return sha

    def commit(self, files: dict, who: str, when: str) -> str:
        tree = self.put(json.dumps(
            {p: self.put(d) for p, d in files.items()},
            sort_keys=True).encode())
        self.head = self.put(json.dumps(
            {"tree": tree, "parent": self.head,
             "author": who, "timestamp": when,
             "message": "m"}).encode())
        return self.head

    def get(self, sha):
        return self.objs.get(sha)


# ---- a working copy in the current folder ----

META = Path(".myvcs")
OBJECTS_DIR = META / "objects"
HEAD_FILE = META / "HEAD"
TARGET_FILE = META / "TARGET"
UNSYNCED_FILE = META / "UNSYNCED"
CONFIG_FILE = META / "config.json"
_LOCKS = []


def obj_path(sha: str) -> Path:
    return OBJECTS_DIR / sha[:2] / sha


def put_object(data: bytes) -> str:
    sha = sha_of(data)
    path = obj_path(sha)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(zlib.compress(data))
    return sha


def read_object(sha: str) -> bytes:
    data = zlib.decompress(obj_path(sha).read_bytes())
    assert sha_of(data) == sha, sha
    return data


def put_tree(files: dict) -> str:
    return put_object(
        json.dumps(files, sort_keys=True).encode("utf-8"))


def put_commit(commit: dict) -> str:
    return put_object(json.dumps(
        commit, ensure_ascii=False).encode("utf-8"))


def commit_of(tree: dict, parent: str = "") -> str:
    return put_commit({
        "tree": put_tree(tree), "parent": parent,
        "author": "t", "timestamp": "", "message": "m"})


def load_json(sha: str):
    return json.loads(read_object(sha))


def get_head() -> str:
    if not HEAD_FILE.exists():
        return ""
    return HEAD_FILE.read_text(encoding="utf-8").strip()


def set_head(sha: str) -> None:
    HEAD_FILE.write_text(sha, encoding="utf-8")


def lock_repo() -> bool:
    """Take .myvcs/LOCK as a vcs command does; False if
    another process holds it."""
    fd = os.open(META / "LOCK", os.O_RDWR | os.O_CREAT)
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
    _LOCKS.append(fd)
    return True


# ---- expected answers ----


def _enc(v, subs):
    if isinstance(v, str):
        for real, mark in subs:
            v = v.replace(real, mark)
        return v
    if isinstance(v, bytes):
        return {"$b": _enc(v.decode("latin-1"), subs)}
    if isinstance(v, tuple):
        return {"$t": [_enc(x, subs) for x in v]}
    if isinstance(v, (set, frozenset)):
        return {"$s": sorted(_enc(x, subs) for x in v)}
    if isinstance(v, list):
        return [_enc(x, subs) for x in v]
    if isinstance(v, dict):
        return {_enc(k, subs): _enc(x, subs)
                for k, x in v.items()}
    return v


def _dec(v, subs):
    if isinstance(v, str):
        for real, mark in subs:
            v = v.replace(mark, real)
        return v
    if isinstance(v, list):
        return [_dec(x, subs) for x in v]
    if not isinstance(v, dict):
        return v
    if list(v) == ["$b"]:
        return _dec(v["$b"], subs).encode("latin-1")
    if list(v) == ["$t"]:
        return tuple(_dec(x, subs) for x in v["$t"])
    if list(v) == ["$s"]:
        return {_dec(x, subs) for x in v["$s"]}
    return {_dec(k, subs): _dec(x, subs) for k, x in v.items()}


class Gold:
    """The answers of tests/<name>.dat: of(test) gives
    the next one of that test method. subs: (real text,
    mark) pairs for what differs from run to run."""

    def __init__(self, name: str):
        self.path = TESTS / (name + ".dat")
        self.data, self.next = None, {}

    def _load(self) -> dict:
        if self.data is None:
            self.data = json.loads(zlib.decompress(
                self.path.read_bytes())) \
                if self.path.exists() else {}
        return self.data

    def of(self, test, compute=None, subs=()):
        key = "%s.%s" % (type(test).__name__,
                         test._testMethodName)
        # a test object run again starts anew
        seen = self.next.get(key)
        at = seen[1] if seen and seen[0] is test else 0
        self.next[key] = (test, at + 1)
        values = self._load().setdefault(key, [])
        if compute is not None and os.environ.get("REC"):
            del values[at:]
            values.append(_enc(compute(), subs))
            if not getattr(self, "saving", False):
                self.saving = True
                atexit.register(self._save)
        return _dec(values[at], subs)

    def _save(self):
        self.path.write_bytes(zlib.compress(json.dumps(
            self.data, sort_keys=True,
            separators=(",", ":")).encode(), 9))
