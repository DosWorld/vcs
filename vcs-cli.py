#!/usr/bin/env python3

#
# MIT License
#
# (c) 2026 Viacheslav Komenda

from __future__ import annotations

if __name__ == "__main__":  # Ctrl+C while modules load
    import vcsstart
    vcsstart.guard()

import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import urllib.error
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

import vcsprog
import vcssig
from vcshist import DIFF_MAX_BYTES
from vcsrebase import rebase_resume, rebase_start
from vcsrepo import (check_token, HEAD_FILE, OBJECTS_DIR, REBASE_FILE,
                     TAGS_DIR, TARGET_FILE, VCS_DIR, atomic_write_text,
                     cleanup_empty_dirs, commit_tree,
                     fetch_objects, get, get_head, get_remote,
                     get_user, http_read, is_ancestor, is_commit_obj,
                     load_commit, load_config, load_tree,
                     lock_repo,
                     local_objects, make_request, materialize,
                     check_unsynced, migrate_objects, obj_path,
                     object_exists, file_blocks, packs, post,
                     read_small, iter_object, CorruptObject,
                     repo_problem,
                     remote_info, require_clean,
                     require_no_rebase, resolve_commit_prefix,
                     resume_materialize, to_pull, to_push,
                     save_config, scan_workspace,
                     snapshot_tree, store_commit, store_tree,
                     warn_insecure_http)
from vcsvalid import CASE_INSENSITIVE, is_safe_path, tree_problem


def fail(msg: str) -> None:
    """Print an error and exit 1."""
    print(msg)
    sys.exit(1)


TAG_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,99}")

# command -> (flags, max positional arguments)
COMMANDS = {
    "version": (set(), 0), "init": (set(), 0),
    "remote": (set(), 1), "user": (set(), 1),
    "token": ({"--clear"}, 1), "repos": (set(), 1),
    "clone": (set(), 2), "status": ({"-s", "--short"}, 0),
    "diff": (set(), 1), "commit": ({"-m"}, 1),
    "log": ({"--oneline", "--stat", "--reverse"}, 0),
    "show": (set(), 1),
    "reset": ({"--soft", "--mixed", "--hard"}, 1),
    "checkout": ({"-f", "--force"}, 1),
    "undo": ({"-f", "--force"}, 0),
    "tag": ({"-f", "--force"}, 2),
    "push": ({"-f", "--force", "--dry-run"}, 0),
    "pull": ({"--dry-run", "--continue", "--abort"}, 0),
    "gc": ({"-f", "--force", "--dry-run"}, 1),
    "fsck": (set(), 0), "clean": ({"-f", "--force"}, 0),
}


def parse_args(cmd: str, args: list[str]):
    """(positional args, flags, clone token or None);
    exits on an unknown flag or too many arguments: a
    mistyped flag must not run the command without it
    (push --dryrun)."""
    allowed, most = COMMANDS[cmd]
    pos, flags, token = [], set(), None
    it = iter(args)
    for a in it:
        if a == "-m" and cmd == "commit":
            msg = next(it, None)
            if msg is None:
                fail("Error: -m needs a message.")
            pos.append(msg)
        elif cmd == "clone" and \
                a.partition("=")[0] == "--token":
            token = a.partition("=")[2] if "=" in a \
                else next(it, None)
            if not token:
                fail("Error: --token needs a value.")
        elif a.startswith("-") and len(a) > 1:
            if a not in allowed:
                # a mistyped option may hold a token
                name = "" if cmd == "token" else \
                    f" '{a.partition('=')[0]}'" \
                    if cmd == "clone" else f" '{a}'"
                fail(f"Error: unknown option{name} for "
                     f"'{cmd}'. Run 'vcs help'.")
            flags.add(a)
        else:
            pos.append(a)
    if len(pos) > most:
        fail(f"Error: too many arguments for '{cmd}'. "
             "Run 'vcs help'.")
    return pos, flags, token


HELP_TEXT = """vcs — Lightweight cross-platform version control system

Usage:
  vcs <command> [arguments]

Setup & Remote:
  init                      Initialize a new repository in the current directory
  remote [<url>]            Show or set repository server URL
  token [<secret>|--clear]  Show, set, or clear authentication token
  user [<name>]             Show or set commit author name
  repos <server_url>        List all repositories available on the server
  clone [--token <t>] <url> [dir]
                            Clone into a new directory.
                            A --token stays in the shell
                            history; VCS_TOKEN avoids it.

Daily Workflow:
  status [-s]               Show new, modified, and deleted files (-s: short)
  diff [<commit>]           Show differences vs HEAD or vs a specific commit
  commit [-m] "<message>"   Save current workspace snapshot as a new commit
  log [--oneline] [--stat] [--reverse]
                            Show commit history oldest first (--reverse: newest first)
  show <commit>             Show commit metadata and file list

History & Rollback:
  reset [--soft|--mixed|--hard] [<commit>]   Reset to <commit>; none: HEAD
                            (--hard: the server HEAD)
  checkout [-f] <commit>    Restore workspace files to a commit
                            (<commit>: a tag or 4+ hash chars)
  undo [-f]                 Revert the last commit and restore previous files
  tag [-f] [<name> [<commit>]]  List or create tags (-f: move)

Sync & Maintenance:
  push [--force] [--dry-run]   Upload missing objects in a single batch
  pull [--dry-run]             Download objects, rebase local commits on remote
  pull --continue|--abort      Finish or cancel a pull with conflicts
  gc [N] [-f] [--dry-run]      Prune unreachable objects or keep last N commits
  fsck                         Verify local repository integrity
  clean [-f]                   Remove untracked files from working copy

General:
  help                      Show this help message
  version                   Show client version
"""

VERSION = "0.4.0"


# ---------------------------------------------------------------------------
# Help / version
# ---------------------------------------------------------------------------

def cmd_help():
    print(HELP_TEXT.strip())


def cmd_version():
    print(f"vcs {VERSION}")


# ---------------------------------------------------------------------------
# Setup & remote
# ---------------------------------------------------------------------------

def cmd_init():
    """Create .myvcs, or repair one without objects/ and
    without commits (config and other files are kept)."""
    new = not VCS_DIR.exists()
    if not new:
        problem = repo_problem()
        if not problem:
            print("Repository is already initialized.")
            return
        if any(p.exists() and not p.is_dir() for p in
               (VCS_DIR, OBJECTS_DIR, TAGS_DIR)) or get_head():
            fail(problem)
    made = []
    for d in (OBJECTS_DIR, TAGS_DIR):
        if not d.is_dir():
            d.mkdir(parents=True, exist_ok=True)
            made.append(f"{d.name}/")
    if not HEAD_FILE.exists():
        atomic_write_text(HEAD_FILE, "")
        made.append(HEAD_FILE.name)
    if new:
        print("Initialized empty repository in .myvcs/")
    else:
        print(f"Repaired .myvcs (created {', '.join(made)}).")


def cmd_remote(url: str | None = None):
    cfg = load_config()
    if url is None:
        if "remote" in cfg:
            print(cfg["remote"])
        else:
            print("No remote configured. Use 'vcs remote <url>'.")
        return
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        print(f"Error: invalid remote URL '{url}'. Expected http(s)://host[:port]/path.")
        sys.exit(1)
    cfg["remote"] = url.rstrip("/")
    save_config(cfg)
    print(f"Remote set to: {cfg['remote']}")


def cmd_token(secret: str | None = None):
    if secret is not None and secret != "--clear":
        save_token(secret)
        return
    cfg = load_config()
    if secret is None:
        if cfg.get("token"):
            print("Token is set.")
        elif os.environ.get("VCS_TOKEN"):
            print("Token is set via VCS_TOKEN environment variable.")
        else:
            print("No token configured.")
        return
    cfg.pop("token", None)
    save_config(cfg)
    print("Token cleared.")


def save_token(secret: str) -> None:
    """Check a token and save it as it is in the config."""
    check_token(secret)
    cfg = load_config()
    cfg["token"] = secret
    save_config(cfg)
    print("Authentication token saved to .myvcs/config.json")


def cmd_user(name: str | None = None):
    if name is None:
        print(get_user())
        return
    cfg = load_config()
    cfg["user"] = name.strip()
    save_config(cfg)
    print(f"Commit author set to: {cfg['user']}")


def server_error(e: urllib.error.HTTPError) -> str:
    """Message for an HTTP error answer of the server."""
    body = e.read().decode("utf-8", errors="replace")
    msg = f"Server error ({e.code}): {body or e.reason}"
    if e.code == 401:
        msg += ("\nHint: set VCS_TOKEN, or 'vcs token <token>' "
                "in a working copy (it wins); clone: "
                "--token <token>.")
    return msg


def network_reason(e: urllib.error.URLError) -> str:
    """Why a request failed, in a few words."""
    import http.client
    reason = e.reason
    if isinstance(reason, http.client.RemoteDisconnected):
        return ("server closed the connection (check the "
                "server log)")
    return str(reason) or type(reason).__name__


def cmd_repos(server_url: str):
    base = server_url.rstrip("/")
    req = make_request(f"{base}/repos")
    try:
        data = json.loads(get(req, 30).decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        data = None
    repos = data.get("repos") if isinstance(data, dict) else None
    if not isinstance(repos, list) or not all(
            isinstance(r, dict) and isinstance(r.get("name"), str)
            and isinstance(r.get("head"), str) for r in repos):
        fail("Error: unexpected answer from the server "
             "(check the URL and token).")
    if not repos:
        print("No repositories found on the server.")
        return
    print("Repositories on server:")
    for r in repos:
        print(f"  - {r['name']} (HEAD: {r['head']})")


def cmd_clone(repo_url: str, target_dir: str | None = None,
              token: str | None = None):
    """token: saved in the clone's config, used by it."""
    if token is not None:
        check_token(token)  # before anything is created
    parsed = urlparse(repo_url.rstrip("/"))
    repo_name = parsed.path.rstrip("/").split("/")[-1] if parsed.path else repo_url.rstrip("/").split("/")[-1]
    if not repo_name:
        print("Error: cannot determine repository name from URL.")
        sys.exit(1)
    dest = Path(target_dir or repo_name)

    if dest.exists() and not dest.is_dir():
        fail(f"Error: '{dest}' exists and is not a "
             "directory.")
    if dest.exists() and any(dest.iterdir()):
        print(f"Error: directory '{dest}' already exists and is not empty.")
        sys.exit(1)

    orig_cwd = Path.cwd()
    made = not dest.exists()
    try:
        dest.mkdir(parents=True, exist_ok=True)
        os.chdir(dest)
        cmd_init()
        cmd_remote(repo_url)
        if token is not None:
            save_token(token)
        cmd_pull()
        print(f"Cloned '{repo_name}' into '{dest}'.")
    except BaseException as e:  # also Ctrl+C, sys.exit
        os.chdir(orig_cwd)
        _rollback_clone(dest, made)
        if isinstance(e, Exception):
            why = server_error(e) \
                if isinstance(e, urllib.error.HTTPError) else e
            fail(f"Error during clone: {why}")
        raise
    os.chdir(orig_cwd)


def _rollback_clone(dest: Path, made: bool) -> None:
    """Remove everything the clone wrote: dest was empty
    or missing before it."""
    def force(func, path, _exc):
        os.chmod(path, stat.S_IWRITE)  # read-only file
        func(path)
    # onexc is new in 3.12, where onerror is deprecated
    hook = {"onexc" if sys.version_info >= (3, 12)
            else "onerror": force}
    if made:
        shutil.rmtree(dest, **hook)
        return
    for item in dest.iterdir():
        if item.is_dir() and not item.is_symlink():
            shutil.rmtree(item, **hook)
        else:
            item.unlink()


# ---------------------------------------------------------------------------
# Status / diff
# ---------------------------------------------------------------------------

def _get_head_tree() -> dict:
    return commit_tree(get_head())


def cmd_status(short: bool = False):
    head = get_head()
    if head and not is_commit_obj(head):
        fail("Error: HEAD is corrupted (run 'vcs fsck' or 'vcs undo').")
    if REBASE_FILE.exists():
        print("Pull rebase in progress: fix conflicts, "
              "then 'vcs pull --continue' or '--abort'.")
    last_tree = _get_head_tree()
    current = scan_workspace()

    counts = {"new": 0, "modified": 0, "deleted": 0}
    lines = []

    for path, h in sorted(current.items()):
        if path not in last_tree:
            counts["new"] += 1
            lines.append(("new", path))
        elif last_tree[path] != h:
            counts["modified"] += 1
            lines.append(("modified", path))

    for path in sorted(last_tree):
        if path not in current:
            counts["deleted"] += 1
            lines.append(("deleted", path))

    if not lines:
        print("Working directory clean, nothing to commit.")
        return

    if short:
        prefix = {"new": "A", "modified": "M", "deleted": "D"}
        for kind, path in lines:
            print(f"{prefix[kind]} {path}")
    else:
        use_color = sys.stdout.isatty()
        colors = {
            "new": "\033[32m" if use_color else "",
            "modified": "\033[33m" if use_color else "",
            "deleted": "\033[31m" if use_color else "",
        }
        reset = "\033[0m" if use_color else ""
        for kind, path in lines:
            c = colors[kind]
            print(f"  {c}[{kind}]{reset}  {path}")
        print(f"\n{counts['new']} new, {counts['modified']} modified, {counts['deleted']} deleted")


def cmd_diff(commit_prefix: str | None = None):
    head = get_head()
    if commit_prefix:
        base_sha = resolve_commit_prefix(commit_prefix)
        if not base_sha:
            fail(f"Error: commit '{commit_prefix}' not found or ambiguous.")
        last_tree = commit_tree(base_sha)
        label = base_sha[:12]
    else:
        if head and not is_commit_obj(head):
            fail("Error: HEAD is corrupted.")
        last_tree = _get_head_tree()
        label = "HEAD"
    current = scan_workspace()

    use_color = sys.stdout.isatty()
    RED = "\033[31m" if use_color else ""
    GREEN = "\033[32m" if use_color else ""
    CYAN = "\033[36m" if use_color else ""
    RESET = "\033[0m" if use_color else ""

    all_paths = sorted(set(last_tree.keys()) | set(current.keys()))
    any_diff = False

    for path in all_paths:
        old_hash = last_tree.get(path)
        new_hash = current.get(path)
        if old_hash == new_hash:
            continue

        any_diff = True
        old_bytes = read_small(old_hash, DIFF_MAX_BYTES) \
            if old_hash else b""
        new_bytes = _read_small_file(path) if new_hash else b""
        if old_bytes is None or new_bytes is None:
            print(f"{CYAN}Large file {path} differs{RESET}")
            continue

        try:
            old_lines = old_bytes.decode("utf-8").splitlines(keepends=True)
            new_lines = new_bytes.decode("utf-8").splitlines(keepends=True)
        except UnicodeDecodeError:
            print(f"{CYAN}Binary file {path} differs{RESET}")
            continue

        import difflib  # loaded on use: faster start
        diff_lines = list(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=f"a/{path}",
                tofile=f"b/{path}",
            )
        )
        for line in diff_lines:
            if line.startswith("+++") or line.startswith("---"):
                print(f"{CYAN}{line}{RESET}", end="")
            elif line.startswith("+"):
                print(f"{GREEN}{line}{RESET}", end="")
            elif line.startswith("-"):
                print(f"{RED}{line}{RESET}", end="")
            else:
                print(line, end="")
        if diff_lines and not diff_lines[-1].endswith("\n"):
            print()

    if not any_diff:
        print(f"No differences between {label} and working copy.")


# ---------------------------------------------------------------------------
# Commit / log / show
# ---------------------------------------------------------------------------

def _read_small_file(path: str) -> bytes | None:
    """Working file data; None if over DIFF_MAX_BYTES,
    b"" if it vanished."""
    try:
        with open(Path(PurePosixPath(path)), "rb") as f:
            data = f.read(DIFF_MAX_BYTES + 1)
    except FileNotFoundError:
        return b""
    return None if len(data) > DIFF_MAX_BYTES else data


def cmd_commit(message: str):
    require_no_rebase()
    if not message.strip():
        message = "Update"

    t0 = time.time()
    tree = snapshot_tree()
    tree_hash = store_tree(tree)
    parent = get_head()

    if parent:
        if not is_commit_obj(parent):
            print("Error: HEAD is corrupted. Run 'vcs fsck' or 'vcs undo'.")
            sys.exit(1)
        parent_commit = load_commit(parent)
        if parent_commit["tree"] == tree_hash:
            print("Nothing to commit: no changes detected.")
            return

    commit_hash = store_commit({
        "tree": tree_hash,
        "parent": parent,
        "author": get_user(),
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S %z"),
        "message": message,
    })
    atomic_write_text(HEAD_FILE, commit_hash)
    elapsed = time.time() - t0
    print(f"[{commit_hash[:8]}] {message} ({len(tree)} files, {elapsed:.2f}s)")


def cmd_log(oneline: bool = False, stat: bool = False,
            reverse: bool = False):
    """History oldest first; reverse: newest first."""
    curr = get_head()
    if not curr:
        print("Commit history is empty.")
        return
    entries, seen = [], set()
    while curr and curr not in seen:
        seen.add(curr)
        commit = load_commit(curr)
        entries.append((curr, commit))
        if not commit:
            break
        curr = commit.get("parent", "")
    if not reverse:
        entries.reverse()
    for sha, commit in entries:
        if not commit:
            print(f"commit {sha[:12]} | <corrupted>")
        elif oneline:
            print(f"{sha[:8]} {commit.get('message', '')}")
        else:
            print(f"commit {sha[:12]} | "
                  f"{commit.get('timestamp', '')} | "
                  f"{commit.get('author', '?')} | "
                  f"{commit.get('message', '')}")
            if stat:
                tree = load_tree(commit.get("tree", "")) or {}
                print(f"         {len(tree)} files")


def cmd_show(commit_prefix: str):
    sha = resolve_commit_prefix(commit_prefix)
    if not sha:
        fail(f"Error: commit '{commit_prefix}' not found or ambiguous.")
    commit = load_commit(sha)
    if not commit:
        fail("Error: not a commit.")
    tree = commit_tree(sha)
    print(f"commit  {sha}")
    print(f"parent  {commit.get('parent', '') or '(none)'}")
    print(f"author  {commit.get('author', '?')}")
    print(f"date    {commit.get('timestamp', '')}")
    print(f"message {commit.get('message', '')}")
    print(f"files   {len(tree)}")
    for path in sorted(tree):
        print(f"  {path}")


# ---------------------------------------------------------------------------
# Reset
# ---------------------------------------------------------------------------

def cmd_reset(mode: str = "mixed",
              target: str | None = None) -> None:
    """vcs reset [--soft|--mixed|--hard] [<commit>]
    Without <commit>: --hard resets to the server HEAD
    (the local HEAD if no remote), others to HEAD."""
    require_no_rebase()

    if target is None and mode != "hard" and TARGET_FILE.exists():
        TARGET_FILE.unlink()  # files stay as they are
        print("Dropped the interrupted checkout; files kept, "
              f"HEAD {get_head()[:12] or '(empty)'}.")
        return
    if target is None:
        target_sha = server_target() if mode == "hard" \
            else get_head()
        if not target_sha:
            print("reset: HEAD is empty, nothing to reset to", file=sys.stderr)
            sys.exit(1)
    else:
        target_sha = resolve_commit_prefix(target)
        if not target_sha:
            print(f"reset: commit '{target}' not found or ambiguous", file=sys.stderr)
            sys.exit(1)

    target_commit = load_commit(target_sha)
    if not target_commit:
        print(f"reset: '{target_sha[:12]}' is not a valid commit", file=sys.stderr)
        sys.exit(1)

    old_sha = get_head()
    if mode in ("soft", "mixed"):
        TARGET_FILE.unlink(missing_ok=True)
        if old_sha != target_sha:
            atomic_write_text(HEAD_FILE, target_sha)
        if old_sha == target_sha:
            print(f"HEAD is already at {target_sha[:12]}")
        else:
            print(f"HEAD reset to {target_sha[:12]}")
        return

    materialize(commit_tree(target_sha), target_sha,
                overwrite=True)
    print(f"HEAD reset to {target_sha[:12]} (working tree updated)")


# ---------------------------------------------------------------------------
# Checkout / undo / tags
# ---------------------------------------------------------------------------

def cmd_checkout(commit_hash: str, force: bool = False):
    require_no_rebase()
    full_hash = resolve_commit_prefix(commit_hash)
    if not full_hash:
        fail("Error: commit not found or hash is ambiguous.")
    tree = commit_tree(full_hash)
    current = require_clean("checkout", force)
    materialize(tree, full_hash, current, overwrite=force)
    print(f"Checked out {full_hash[:8]}: "
          f"{load_commit(full_hash).get('message', '')}")


def cmd_undo(force: bool = False):
    require_no_rebase()
    current = require_clean("undo", force)
    head = get_head()
    if not head:
        print("Nothing to undo: commit history is empty.")
        return

    commit = load_commit(head)
    if not commit:
        fail("Error: HEAD is corrupted.")
    parent = commit.get("parent", "")

    msg = commit.get("message", "")
    materialize(commit_tree(parent), parent, current,
                overwrite=force)
    if not parent:
        print(f"Undid initial commit {head[:8]} ('{msg}'). "
              "History is now empty.")
    else:
        print(f"Undid commit {head[:8]} ('{msg}'); HEAD -> "
              f"{parent[:8]}.")


def _tags() -> dict[str, str]:
    result = {}
    if TAGS_DIR.exists():
        for f in TAGS_DIR.iterdir():
            if f.is_file():
                result[f.name] = f.read_text(encoding="utf-8").strip()
    return result


def cmd_tag(name: str | None = None, target: str | None = None,
            force: bool = False):
    if name is None:
        tags = _tags()
        if not tags:
            print("No tags.")
            return
        for t, sha in sorted(tags.items()):
            print(f"{t} -> {sha[:12]}")
        return
    if not TAG_NAME.fullmatch(name) or not is_safe_path(name):
        fail(f"Error: bad tag name '{name}': use letters, "
             "digits, '.', '_', '-'.")
    sha = resolve_commit_prefix(target) if target else get_head()
    if not sha:
        fail(f"Error: commit '{target}' not found or ambiguous."
             if target else "Error: HEAD is empty, nothing to tag.")
    path = TAGS_DIR / name
    if path.exists() and not force:
        fail(f"Error: tag {name} exists; pass -f to move it.")
    atomic_write_text(path, sha + "\n")
    print(f"Tagged {name} -> {sha[:12]}")


# ---------------------------------------------------------------------------
# Push / pull / gc / fsck / clean
# ---------------------------------------------------------------------------

def cmd_push(force: bool = False, dry_run: bool = False):
    remote = get_remote()
    require_no_rebase()
    local_head = get_head()
    t0 = time.time()

    if not local_head:
        print("Nothing to push: no commits.")
        return

    warn_insecure_http()
    info = remote_info(remote)
    remote_head = info["head"]

    if not force and remote_head and not is_ancestor(remote_head, local_head):
        print(
            f"Error: remote HEAD ({remote_head[:8]}) has commits not present locally.\n"
            f"Run 'vcs pull' first (it rebases your commits), or use 'vcs push --force' to overwrite remote history."
        )
        sys.exit(1)

    missing = to_push(remote, local_head, remote_head)
    if missing is None:
        print("Error: local history is corrupted (missing objects). Run 'vcs fsck'.")
        sys.exit(1)

    if not missing and remote_head == local_head:
        print("Everything up to date.")
        return
    if dry_run:
        print(f"Would push {len(missing)} objects, HEAD -> {local_head[:8]}")
        return

    url = f"{remote}/push?force=1" if force else f"{remote}/push"
    sizes = {o: obj_path(o).stat().st_size for o in missing}
    groups = packs(sizes)
    try:
        resp_body = _upload(remote, url, groups, sizes,
                            local_head)
    except urllib.error.HTTPError as e:
        if e.code == 404 and len(groups) > 1:
            print("Old server (no /objects): sending one "
                  "pack.")
            resp_body = _upload(remote, url, [missing],
                                sizes, local_head)
        elif e.code == 409:
            print("Error: remote HEAD moved while pushing "
                  "(another user pushed).\n"
                  "Run 'vcs pull', then 'vcs push' again.")
            sys.exit(1)
        else:
            raise

    try:
        resp_json = json.loads(resp_body.decode("utf-8"))
        server_head = resp_json.get("head", "")
    except Exception:
        server_head = ""

    if server_head and server_head != local_head:
        print(f"Warning: server HEAD ({server_head[:8]}) differs from local ({local_head[:8]}).")

    elapsed = time.time() - t0
    size_kb = sum(sizes.values()) / 1024
    print(
        f"Push complete: {len(missing)} objects ({size_kb:.1f} KB) uploaded in {elapsed:.2f}s, "
        f"HEAD -> {local_head[:8]}"
    )


def _upload(remote: str, url: str, groups: list[list[str]],
            sizes: dict[str, int], head: str) -> bytes:
    """Send the packs, the last one with HEAD to url;
    return its answer."""
    count = len(groups)
    for i, group in enumerate(groups[:-1], 1):
        _send_pack(f"{remote}/objects", group, sizes,
                   f" {i}/{count}")
        if not vcsprog.shown():
            print(f"  pack {i}/{count} uploaded")
    part = f" {count}/{count}" if count > 1 else ""
    return _send_pack(url, groups[-1], sizes, part, head)


def _send_pack(url: str, objs: list[str],
               sizes: dict[str, int], part: str,
               head: str | None = None) -> bytes:
    """POST objects (and HEAD) as a ZIP built in a temp
    file: memory does not grow with the pack size."""
    size = sum(sizes[o] for o in objs)
    with tempfile.TemporaryFile(dir=VCS_DIR) as tmp:
        with vcsprog.Progress("packing" + part, size, "B"), \
                zipfile.ZipFile(tmp, "w",
                                zipfile.ZIP_STORED) as zf:
            if head is not None:
                zf.writestr("HEAD", head.encode("utf-8"))
            for obj in objs:
                _zip_object(zf, obj)
        note = "server stores the objects" if head is None \
            else "server checks the pack and updates HEAD"
        with vcsprog.Progress("upload" + part, size,
                              "B") as bar:
            body = bar.reader(tmp, size, note)
            return post(url, body, "application/zip")


def _zip_object(zf: zipfile.ZipFile, obj: str) -> None:
    """zf.write() of an object by counted blocks."""
    path = obj_path(obj)
    info = zipfile.ZipInfo.from_file(path, f"objects/{obj}")
    with zf.open(info, "w") as dst:
        for chunk in vcsprog.counted(file_blocks(path)):
            dst.write(chunk)


def remote_head(remote: str) -> tuple[str, list[str]]:
    """Server HEAD and its objects missing here."""
    warn_insecure_http()
    head = remote_info(remote)["head"]
    return head, (to_pull(remote, head) if head else [])


def fetch_head(remote: str, head: str,
               missing: list[str]) -> None:
    """Fetch missing (from remote_head()); exit if the
    server HEAD is not a valid commit."""
    fetch_objects(remote, missing)
    if head and not is_commit_obj(head):
        print(f"Error: remote HEAD ({head[:8]}) is not a "
              "valid commit. HEAD not updated.")
        sys.exit(1)


def server_target() -> str:
    """Server HEAD for 'reset --hard' without a commit,
    fetched; the local HEAD if no remote is set."""
    remote = load_config().get("remote")
    if not remote:
        return get_head()
    try:
        head, missing = remote_head(remote)
        fetch_head(remote, head, missing)
    except urllib.error.HTTPError:
        raise
    except urllib.error.URLError as e:
        fail(f"Network error: {network_reason(e)}\n"
             "reset --hard resets to the server HEAD; offline,"
             " pass a commit: 'vcs reset --hard <hash>'.")
    if not head:
        fail("reset: the server HEAD is empty; pass a "
             "commit to reset to.")
    return head


def cmd_pull(dry_run: bool = False, mode: str = ""):
    """Fetch remote HEAD; fast-forward or rebase local
    commits on top of it. mode: "", continue, abort."""
    if mode:
        rebase_resume(mode == "abort")
        return
    remote = get_remote()
    require_no_rebase()
    t0 = time.time()
    new_head, missing = remote_head(remote)
    short = new_head[:8] if new_head else "empty"

    if dry_run:
        print(f"Would pull {len(missing)} objects, "
              f"HEAD -> {short}")
        return

    current = require_clean("pull")
    fetch_head(remote, new_head, missing)
    print(f"Fetched {len(missing)} objects in "
          f"{time.time() - t0:.2f}s, remote HEAD -> {short}")

    local = get_head()
    if new_head == local:
        print("Already up to date.")
    elif is_ancestor(local, new_head):
        materialize(commit_tree(new_head), new_head, current)
        print(f"Fast-forward to {short}.")
    elif is_ancestor(new_head, local):
        print("Local history is ahead of remote; "
              "run 'vcs push'.")
    else:
        rebase_start(local, new_head)


def cmd_gc(keep_last: int = 0, dry_run: bool = False,
           force: bool = False):
    remote = get_remote()

    if dry_run:
        print("Dry-run: local gc will sync objects with server after server-side gc.")
        return

    require_no_rebase()
    current = require_clean("gc", force)
    local_head = get_head()
    remote_head = remote_info(remote).get("head", "")
    if not force and local_head and \
            not is_ancestor(local_head, remote_head):
        print("Error: local HEAD is not on the server "
              "(unpushed commits, or remote is ahead).\n"
              "gc would delete local commits: run 'vcs "
              "pull'/'vcs push' first, or pass -f.")
        sys.exit(1)

    payload = json.dumps({"keep": keep_last}).encode("utf-8")
    req = make_request(f"{remote}/gc", data=payload, method="POST")
    req.add_header("Content-Type", "application/json")
    with vcsprog.Progress("server removes old objects",
                          unit=""):
        res = json.loads(http_read(req, 300).decode("utf-8"))

    with vcsprog.Progress("reading the server object list",
                          unit=""):
        info = remote_info(remote, objects=True)
    stale = _gc_sync(remote, info, current, force)
    print(
        f"GC complete: server removed {res.get('removed', 0)} objects (kept {res.get('kept', 0)}), "
        f"local removed {len(stale)} objects."
    )


def _gc_sync(remote: str, info: dict, current: dict,
             force: bool = False) -> set:
    """Make the local copy match the server after its gc:
    fetch, check out the new HEAD, then delete what it
    no longer has. Deleting last: if interrupted, HEAD
    and its objects are still complete."""
    valid = set(info["objects"])
    fetch_objects(remote, sorted(valid - local_objects()))
    new_head = info["head"]
    if new_head:
        materialize(commit_tree(new_head), new_head, current,
                    overwrite=force)
    else:
        atomic_write_text(HEAD_FILE, new_head)
    stale = local_objects() - valid
    with vcsprog.Progress("removing objects",
                          len(stale)) as bar:
        for name in stale:
            obj_path(name).unlink(missing_ok=True)
            bar.add()
    for tag, sha in _tags().items():
        if not object_exists(sha):
            (TAGS_DIR / tag).unlink(missing_ok=True)
            print(f"Removed tag {tag}: commit {sha[:8]} "
                  "no longer exists.")
    return stale


def cmd_fsck():
    """Check every commit, tree and blob reachable from
    HEAD and the tags: present, unpacks to its hash
    (commits and trees: load_commit/load_tree check it),
    tree paths safe. Each object is checked once."""
    starts = [("HEAD", get_head())] + [
        (f"tag {t}", sha) for t, sha in sorted(_tags().items())]
    if not any(sha for _, sha in starts):
        print("Repository is empty (no commits).")
        return
    problems: list[str] = []
    commits: set[str] = set()
    blobs: dict[str, bool] = {}  # sha -> ok
    with vcsprog.Progress("fsck") as bar:  # total unknown
        for label, curr in starts:
            while curr and curr not in commits:
                commits.add(curr)
                problems += _fsck_commit(curr, label, blobs, bar)
                commit = load_commit(curr)
                curr = commit.get("parent", "") if commit else ""
    if problems:
        print(f"fsck: {len(problems)} problem(s) found:")
        for p in problems[:50]:
            print(f"  - {p}")
        if len(problems) > 50:
            print(f"  ... and {len(problems) - 50} more")
        sys.exit(1)
    print(f"fsck: OK ({len(commits)} commits, "
          f"{sum(blobs.values())} blobs verified)")


def _fsck_commit(sha: str, label: str, blobs: dict[str, bool],
                 bar: vcsprog.Progress) -> list[str]:
    """Problems of one commit, its tree and new blobs."""
    if not object_exists(sha):
        return [f"missing commit {sha[:12]} ({label})"]
    commit = load_commit(sha)
    if not commit:
        return [f"corrupted commit {sha[:12]} ({label})"]
    tree = load_tree(commit["tree"])
    if tree is None:
        return [f"missing/corrupted tree {commit['tree'][:12]} "
                f"of commit {sha[:12]}"]
    out = []
    problem = tree_problem(tree, CASE_INSENSITIVE)
    if problem:
        out.append(f"commit {sha[:12]}: {problem}")
    for path, blob in tree.items():
        if not isinstance(blob, str) or blob in blobs:
            continue
        blobs[blob] = False
        bar.add()
        if not object_exists(blob):
            out.append(f"missing blob {blob[:12]} for {path}")
            continue
        try:
            for _ in vcsprog.counted(iter_object(blob)):
                pass
            blobs[blob] = True
        except (CorruptObject, OSError):
            out.append(f"corrupted blob {blob[:12]} for {path}")
    return out


def cmd_clean(force: bool = False):
    if force:  # files of the replayed commit look untracked
        require_no_rebase()
    tree = _get_head_tree()
    current = scan_workspace()
    untracked = [p for p in current if p not in tree]
    if not untracked:
        print("No untracked files.")
        return
    if not force:
        print("Would remove:")
        for p in sorted(untracked):
            print(f"  {p}")
        print("Run with -f to actually delete.")
        return
    for p in untracked:
        try:
            Path(PurePosixPath(p)).unlink()
        except OSError as e:
            print(f"Failed to remove {p}: {e}")
    cleanup_empty_dirs(keep_paths=set(tree.keys()))
    print(f"Removed {len(untracked)} untracked files.")


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------

# commands that do not need a working copy
NO_COPY = {"version", "init", "clone", "repos"}
NO_RESUME = NO_COPY | {"remote", "user", "token", "reset",
                       "fsck"}


def _cleanup_leftover_temps():
    if OBJECTS_DIR.exists():
        for tmp in OBJECTS_DIR.rglob("*.tmp"):
            try:
                tmp.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    """Parse the command line and run the command."""
    vcssig.raise_on_stop()
    if len(sys.argv) < 2 or sys.argv[1] in {"help", "-h", "--help"}:
        cmd_help()
        sys.exit(0)

    cmd = "version" if sys.argv[1] == "--version" else sys.argv[1]
    if cmd not in COMMANDS:
        fail(f"Error: unknown command '{cmd}'. Run 'vcs help'.")
    pos, flags, token = parse_args(cmd, sys.argv[2:])
    arg = pos[0] if pos else None
    force_flag = bool({"-f", "--force"} & flags)
    dry = "--dry-run" in flags
    try:
        problem = repo_problem()
        if problem and cmd not in NO_COPY:
            fail(problem)
        if not problem:  # never touch a damaged .myvcs
            if not lock_repo():
                fail("Error: another vcs command is running "
                     "in this working copy; wait for it to "
                     "finish.")
            n = migrate_objects()
            if n:
                print(f"Moved {n} objects to the new layout "
                      "(.myvcs/objects/ab/<hash>).")
            n = check_unsynced()
            if n:
                print(f"Removed {n} objects damaged by an "
                      "interrupted run; they are stored again "
                      "by the next commit or pull.")
            if cmd not in NO_RESUME:
                resume_materialize()
        need = {"repos": 1, "clone": 1, "show": 1, "checkout": 1}
        if len(pos) < need.get(cmd, 0):
            fail(f"Error: '{cmd}' needs an argument. "
                 "Run 'vcs help'.")
        if cmd == "version":
            cmd_version()
        elif cmd == "init":
            cmd_init()
        elif cmd == "remote":
            cmd_remote(arg)
        elif cmd == "user":
            cmd_user(arg)
        elif cmd == "token":
            cmd_token("--clear" if "--clear" in flags else arg)
        elif cmd == "repos":
            cmd_repos(arg)
        elif cmd == "clone":
            cmd_clone(arg, pos[1] if len(pos) > 1 else None,
                      token)
        elif cmd == "status":
            cmd_status(short=bool({"-s", "--short"} & flags))
        elif cmd == "diff":
            cmd_diff(arg)
        elif cmd == "commit":
            cmd_commit(arg or "Update")
        elif cmd == "reset":
            modes = [f[2:] for f in sys.argv[2:] if f in flags]
            if len(set(modes)) > 1:
                fail("Error: reset: use one of --soft, --mixed, "
                     "--hard.")
            cmd_reset(modes[0] if modes else "mixed", arg)
        elif cmd == "log":
            cmd_log(oneline="--oneline" in flags,
                    stat="--stat" in flags,
                    reverse="--reverse" in flags)
        elif cmd == "show":
            cmd_show(arg)
        elif cmd == "checkout":
            cmd_checkout(arg, force=force_flag)
        elif cmd == "undo":
            cmd_undo(force=force_flag)
        elif cmd == "tag":
            cmd_tag(arg, pos[1] if len(pos) > 1 else None,
                    force=force_flag)
        elif cmd == "push":
            cmd_push(force=force_flag, dry_run=dry)
        elif cmd == "pull":
            mode = "continue" if "--continue" in flags \
                else "abort" if "--abort" in flags else ""
            cmd_pull(dry_run=dry, mode=mode)
        elif cmd == "gc":
            if arg is not None and not arg.isdigit():
                fail("Error: gc [N]: N must be a number.")
            cmd_gc(int(arg or 0), dry_run=dry, force=force_flag)
        elif cmd == "fsck":
            cmd_fsck()
        elif cmd == "clean":
            cmd_clean(force=force_flag)
    except CorruptObject as e:
        print(f"Error: object {e.args[0][:12]} is missing or "
              "damaged; run 'vcs fsck' (vcs pull or "
              "reset --hard to a good commit may repair it).")
        sys.exit(1)
    except KeyboardInterrupt as e:
        _cleanup_leftover_temps()
        print(f"\nOperation cancelled ({vcssig.describe(e)}). "
              "Local state preserved.")
        sys.exit(vcssig.exit_code(e))
    except urllib.error.HTTPError as e:
        fail(server_error(e))
    except urllib.error.URLError as e:
        fail(f"Network error: {network_reason(e)}")
    except OSError as e:  # disk full, access denied...
        where = f": {e.filename}" if e.filename else ""
        fail(f"Error: {e.strerror or e}{where}")


if __name__ == "__main__":
    try:
        main()
    finally:
        vcssig.finished()
