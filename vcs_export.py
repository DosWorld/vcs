#!/usr/bin/env python3

#
# MIT License
#
# (c) 2026 Viacheslav Komenda
"""
Export one commit of a vcs-server repository archive
as plain files (no .myvcs).

Usage: vcs_export.py <repo.zip> <dir> [commit]

commit is a full hash or a unique prefix of a commit;
the default is HEAD. dir must be absent or empty. The
files are written to a temp dir next to dir and moved
into place at the end: a failed export leaves nothing
behind. No server is needed: the archive is only
read, never changed. If a crash left an interrupted
push (<repo>.zip.journal), the state before that push
is exported.
"""
from __future__ import annotations

if __name__ == "__main__":  # Ctrl+C while modules load
    import vcsstart
    vcsstart.guard()

import os
import shutil
import sys
import tempfile
import zipfile
import zlib
from pathlib import Path, PurePosixPath

import vcsprog
import vcssig
import vcsstore
from vcshist import load_commit, load_tree
from vcsvalid import (CASE_INSENSITIVE, CorruptObject, is_sha,
                      tree_problem, unpacked)


class ExportError(Exception):
    pass


def _is_commit(get, sha: str) -> bool:
    return "tree" in (load_commit(get, sha) or {})


def resolve(zf: zipfile.ZipFile, get, ref: str) -> str:
    """Full hash of HEAD (ref empty) or of a commit
    given by a full hash or a unique prefix."""
    if not ref:
        head = vcsstore.read_head(zf)
        if not head:
            raise ExportError("repository is empty (no HEAD)")
        return head
    ref = ref.lower()
    found = [n for n in vcsstore.object_names(zf)
             if n.startswith(ref) and is_sha(n)
             and _is_commit(get, n)]
    if not found:
        raise ExportError(f"commit '{ref}' not found")
    if len(found) > 1:
        raise ExportError(f"commit prefix '{ref}' is ambiguous "
                          f"({len(found)} commits)")
    return found[0]


def _write_tree(blocks, tree: dict, root: Path) -> None:
    """Write blobs by blocks (blocks: vcsstore.blocks);
    each is checked against its hash."""
    problem = tree_problem(tree, CASE_INSENSITIVE)
    if problem:
        raise ExportError(f"cannot export this tree: {problem}")
    with vcsprog.Progress("export", len(tree), "files") as bar:
        for path, blob in sorted(tree.items()):
            _write_file(blocks, path, blob, root)
            bar.add()


def _write_file(blocks, path: str, blob, root: Path) -> None:
    raw = blocks(blob) if is_sha(blob) else None
    if raw is None:
        raise ExportError(f"object {str(blob)[:12]} of "
                          f"'{path}' is missing")
    target = root / PurePosixPath(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(target, "xb") as f:
            for chunk in vcsprog.counted(unpacked(blob, raw)):
                f.write(chunk)
    except FileExistsError:
        raise ExportError(
            f"'{path}' collides with another file "
            "(case-insensitive file system?)") from None
    except CorruptObject:
        raise ExportError(f"object {blob[:12]} of "
                          f"'{path}' is corrupted") from None


def export(zip_path: Path, dest: Path, ref: str = ""
           ) -> tuple[str, int]:
    """Write the commit's files to dest; return (commit
    hash, file count)."""
    dest = dest.resolve()
    if dest.exists() and (not dest.is_dir()
                          or any(dest.iterdir())):
        raise ExportError(
            f"'{dest}' exists and is not an empty directory")
    if not zip_path.is_file():
        raise ExportError(f"'{zip_path}' not found")
    with vcsstore.open_readonly(zip_path) as zf:
        get = vcsstore.getter(zf)
        sha = resolve(zf, get, ref)
        commit = load_commit(get, sha)
        if not commit or "tree" not in commit:
            raise ExportError(f"{sha[:12]} is not a commit")
        if get(commit["tree"]) is None:
            raise ExportError(f"tree of {sha[:12]} is missing")
        tree = load_tree(get, commit["tree"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=f".{dest.name}.",
                                    suffix=".tmp",
                                    dir=dest.parent))
        try:
            mask = os.umask(0)  # mkdtemp made it 0700
            os.umask(mask)
            os.chmod(tmp, 0o777 & ~mask)
            _write_tree(vcsstore.blocks(zf), tree, tmp)
            if dest.exists():
                dest.rmdir()
            tmp.rename(dest)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
    return sha, len(tree)


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3) or argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0 if argv[:1] in (["-h"], ["--help"]) else 1
    try:
        sha, count = export(Path(argv[0]), Path(argv[1]),
                            argv[2] if len(argv) > 2 else "")
    except (ExportError, OSError, zipfile.BadZipFile,
            zlib.error) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt as e:
        print(f"Export cancelled ({vcssig.describe(e)}); "
              "nothing was written.", file=sys.stderr)
        return vcssig.exit_code(e)
    print(f"Exported {count} files of commit {sha[:12]} "
          f"to {argv[1]}")
    return 0


if __name__ == "__main__":
    vcssig.raise_on_stop()
    try:
        sys.exit(main(sys.argv[1:]))
    finally:
        vcssig.finished()
