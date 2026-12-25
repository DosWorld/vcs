
#
# MIT License
#
# (c) 2026 Viacheslav Komenda
"""
Pull rebase: replay local commits onto the remote HEAD.

State in .myvcs/REBASE: orig (HEAD before pull), cur
(last rebuilt commit), todo (commits left, oldest
first), conflicts (paths of todo[0] being resolved).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path, PurePosixPath

from vcsmerge import MERGE_MAX_BYTES, has_markers, merge_trees
from vcsrepo import (REBASE_FILE, atomic_write_text,
                     chain, commit_tree, get_head,
                     hash_and_store, load_commit, load_tree,
                     materialize, read_small, snapshot_tree,
                     store_commit, store_tree)
from vcsvalid import CASE_INSENSITIVE, tree_problem


def _save_rebase(state: dict) -> None:
    atomic_write_text(REBASE_FILE, json.dumps(state))


def _same(c: dict | None) -> tuple:
    """A commit without its parent: equal for a commit
    and its copy re-parented by server 'gc N'."""
    c = c or {}
    return (c.get("tree"), c.get("author"),
            c.get("timestamp"), c.get("message"))


def _local_only(local: str, upstream: str) -> list[str] | None:
    """Local commits after the newest one the upstream
    has (same hash, or same content after 'gc N'),
    oldest first; None if there is no such commit."""
    ups = chain(upstream)
    by_hash = set(ups)
    by_content = {_same(load_commit(h)) for h in ups}
    mine = []
    for h in chain(local):
        if h in by_hash or _same(load_commit(h)) in by_content:
            return mine[::-1]
        mine.append(h)
    return None


def rebase_start(local: str, upstream: str) -> None:
    mine = _local_only(local, upstream)
    if mine is None:
        print("Error: local and remote histories have no "
              "common commit.\n"
              "'vcs reset --hard' switches to the server "
              f"HEAD {upstream[:8]} (local commits and "
              "changes are dropped); an admin can keep the "
              "local history with 'vcs push --force'.")
        sys.exit(1)
    if not mine:  # remote history rewritten by 'gc N'
        materialize(commit_tree(upstream), upstream)
        print(f"Remote history was rewritten (gc); HEAD -> "
              f"{upstream[:8]}, no local commits to replay.")
        return
    print(f"Rebasing {len(mine)} local commit(s) onto "
          f"{upstream[:8]}...")
    state = {"orig": local, "cur": upstream,
             "todo": mine, "conflicts": []}
    _save_rebase(state)
    _rebase_run(state)


def _rebase_commit(state: dict, commit: dict,
                   tree_hash: str) -> None:
    """Rebuild todo[0] on top of cur; drop it if empty."""
    old = state["todo"].pop(0)
    if commit_tree(state["cur"]) == load_tree(tree_hash):
        print(f"  skipped {old[:8]} (no changes left)")
    else:
        state["cur"] = store_commit(
            {**commit, "parent": state["cur"],
             "tree": tree_hash})
        print(f"  {old[:8]} -> {state['cur'][:8]} "
              f"{commit.get('message', '')}")
    state["conflicts"] = []
    _save_rebase(state)


def _rebase_run(state: dict) -> None:
    while state["todo"]:
        commit = load_commit(state["todo"][0])
        tree, conflicts = merge_trees(
            commit_tree(commit.get("parent", "")),
            commit_tree(state["cur"]),
            load_tree(commit["tree"]) or {},
            lambda h: read_small(h, MERGE_MAX_BYTES),
            hash_and_store)
        problem = tree_problem(tree, CASE_INSENSITIVE)
        if problem:
            print(f"Error: commit {state['todo'][0][:8]} "
                  f"cannot be replayed: {problem}.")
            _abort(state)
            print("Rename or remove the file locally, commit, "
                  "then pull again.")
            sys.exit(1)
        if conflicts:
            tree = {p: hash_and_store(v) if isinstance(v, bytes)
                    else v for p, v in tree.items()}
            state["conflicts"] = conflicts
            state["merged"] = store_tree(tree)
            _save_rebase(state)
            materialize(tree, state["cur"])
            print(f"Conflict in {state['todo'][0][:8]} "
                  f"'{commit.get('message', '')}':")
            for path in conflicts:
                print(f"  {path}")
            print("Fix the files (remove <<<<<<< ======= "
                  ">>>>>>> markers), then run\n"
                  "'vcs pull --continue', or 'vcs pull "
                  "--abort' to undo the pull.")
            sys.exit(1)
        _rebase_commit(state, commit, store_tree(tree))
    head = state["cur"]
    materialize(commit_tree(head), head)
    REBASE_FILE.unlink()
    print(f"Rebase complete, HEAD -> {head[:8]}. "
          "Run 'vcs push' to publish.")


def _abort(state: dict) -> None:
    """Back to the state before the pull."""
    materialize(commit_tree(state["orig"]), state["orig"],
                overwrite=True)
    REBASE_FILE.unlink()
    print(f"Pull aborted, HEAD -> {state['orig'][:8]}.")


def _has_markers_file(rel: str) -> bool:
    try:
        text = Path(PurePosixPath(rel)).read_text(
            encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return has_markers(text)


def _resolved(state: dict) -> dict:
    """The files of the conflict checkout as the user
    left them; untracked files are not swept in (an old
    REBASE without "merged": every file)."""
    files = snapshot_tree()
    merged = load_tree(state.get("merged", ""))
    if merged is None:
        return files
    return {p: sha for p, sha in files.items()
            if p in merged}


def _load_rebase() -> dict:
    """The REBASE state; exits if it is damaged."""
    try:
        state = json.loads(REBASE_FILE.read_text(
            encoding="utf-8"))
        ok = isinstance(state["orig"], str) and \
            isinstance(state["cur"], str) and \
            isinstance(state["todo"], list) and \
            isinstance(state["conflicts"], list)
    except (OSError, ValueError, KeyError, TypeError):
        ok = False
    if not ok:
        print(f"Error: {REBASE_FILE} is damaged. Delete it, "
              "then 'vcs reset --hard <commit>' to the commit "
              f"you want (HEAD is {get_head()[:12] or 'empty'}"
              ").")
        sys.exit(1)
    return state


def rebase_resume(abort: bool) -> None:
    if not REBASE_FILE.exists():
        print("No pull rebase in progress.")
        return
    state = _load_rebase()
    if abort:
        _abort(state)
        return
    if state["conflicts"] and get_head() != state["cur"]:
        print("Error: the conflict checkout did not finish "
              "(interrupted). Run 'vcs pull --abort', then "
              "pull again.")
        sys.exit(1)
    left = [p for p in state["conflicts"]
            if _has_markers_file(p)]
    if left:
        print("Error: conflict markers remain in:")
        for path in left:
            print(f"  {path}")
        sys.exit(1)
    if state["conflicts"]:
        commit = load_commit(state["todo"][0])
        _rebase_commit(state, commit,
                       store_tree(_resolved(state)))
    _rebase_run(state)
