"""
Working copy helpers for tests that call vcsrepo
directly: a commit of a tree, and HEAD set to the
files present (so they count as tracked).
"""
import vcsrepo


def commit_of(tree: dict, parent: str = "") -> str:
    return vcsrepo.store_commit({
        "tree": vcsrepo.store_tree(tree), "parent": parent,
        "author": "t", "timestamp": "", "message": "m"})


def track() -> str:
    """Commit the files present and make it HEAD."""
    head = commit_of(vcsrepo.snapshot_tree())
    vcsrepo.atomic_write_text(vcsrepo.HEAD_FILE, head)
    return head
