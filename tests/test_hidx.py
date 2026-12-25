"""
vcshist.history_index (task 106): one pass gives the
index of the old per-path algorithm, also for a
history cut by gc, deleted files and empty commits;
the incremental index equals the full one.
Run: python -m unittest discover -s tests
"""
import hashlib
import json
import random
import sys
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import vcshist  # noqa: E402


def old_index(get, head):
    """The algorithm before task 106 (reference)."""
    index, cur = {}, None
    for sha, c in vcshist.history(get, head):
        if cur is None:
            cur = vcshist.load_tree(get, c.get("tree", ""))
        parent = vcshist.load_commit(get, c.get("parent", "")) or {}
        prev = vcshist.load_tree(get, parent.get("tree", ""))
        info = vcshist.commit_info(sha, c)
        for p in {p for p in cur.keys() | prev.keys()
                  if cur.get(p) != prev.get(p)}:
            index.setdefault(p, []).append(info)
        cur = prev
    return index


class History:
    def __init__(self, seed: int):
        self.objs, self.rnd = {}, random.Random(seed)
        self.files, self.heads = {}, []

    def put(self, data: bytes) -> str:
        sha = hashlib.sha256(data).hexdigest()
        self.objs[sha] = zlib.compress(data)
        return sha

    def step(self, n: int) -> str:
        """Change, add or delete some files (or none)."""
        for _ in range(self.rnd.randrange(4)):
            path = f"d{self.rnd.randrange(3)}/f{self.rnd.randrange(12)}"
            if path in self.files and self.rnd.random() < 0.3:
                del self.files[path]
            else:
                self.files[path] = self.put(f"{path} {n}".encode())
        tree = self.put(json.dumps(self.files,
                                   sort_keys=True).encode())
        head = self.put(json.dumps({
            "tree": tree, "parent": self.heads[-1] if self.heads
            else "", "author": "u", "timestamp": str(n),
            "message": f"m{n}"}).encode())
        self.heads.append(head)
        return head


class Index(unittest.TestCase):
    def test_same_as_old(self):
        for seed in range(20):
            h = History(seed)
            for n in range(40):
                h.step(n)
            head = h.heads[-1]
            self.assertEqual(
                vcshist.history_index(h.objs.get, head),
                old_index(h.objs.get, head), seed)
            # gc N: the oldest kept commit's parent is gone
            for gone in h.heads[:15]:
                del h.objs[gone]
            self.assertEqual(
                vcshist.history_index(h.objs.get, head),
                old_index(h.objs.get, head), seed)

    def test_incremental_equals_full(self):
        for seed in range(20):
            h = History(seed)
            for n in range(30):
                h.step(n)
            base = h.heads[-1]
            base_index = vcshist.history_index(h.objs.get, base)
            for n in range(30, 30 + 1 + seed % 5):
                h.step(n)
            head = h.heads[-1]
            self.assertEqual(
                vcshist.history_index(h.objs.get, head, base,
                                      base_index),
                vcshist.history_index(h.objs.get, head), seed)

    def test_rewritten_history_is_full(self):
        """base not an ancestor (force push, gc): the
        base index is not used."""
        a, b = History(1), History(2)
        for n in range(10):
            a.step(n)
            b.step(n + 100)
        objs = {**a.objs, **b.objs}
        base_index = vcshist.history_index(objs.get, a.heads[-1])
        self.assertEqual(
            vcshist.history_index(objs.get, b.heads[-1],
                                  a.heads[-1], base_index),
            vcshist.history_index(objs.get, b.heads[-1]))


if __name__ == "__main__":
    unittest.main()
