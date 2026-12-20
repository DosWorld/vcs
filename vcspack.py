
#
# MIT License
#
# (c) 2026 Viacheslav Komenda
"""
Pack negotiation shared by vcs and vcs-server.

objects_since() walks history from head back to the
first commit the other side already has and returns
the objects of the newer commits, minus the tree and
blobs of that base commit. A blob that only existed
in older history may be sent again; the receiver
skips objects it already stores.
"""
from __future__ import annotations

from typing import Callable

Loader = Callable[[str], "dict | None"]


def objects_since(load_commit: Loader, load_tree: Loader,
                  head: str, have: set[str]
                  ) -> tuple[set[str], str]:
    """Return (objects, base); base is '' if none."""
    objs: set[str] = set()
    seen: set[str] = set()
    curr = head
    while curr and curr not in have and curr not in seen:
        seen.add(curr)
        commit = load_commit(curr)
        if commit is None:
            break
        tree_sha = commit.get("tree", "")
        objs.add(curr)
        objs.add(tree_sha)
        objs.update((load_tree(tree_sha) or {}).values())
        curr = commit.get("parent", "")
    base = curr if curr in have else ""
    if base:
        commit = load_commit(base) or {}
        tree_sha = commit.get("tree", "")
        objs.discard(tree_sha)
        objs -= set((load_tree(tree_sha) or {}).values())
    objs.discard("")
    return objs, base
