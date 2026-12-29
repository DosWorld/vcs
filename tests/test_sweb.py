"""
Tests of the Oberon web pages (Smd, Spage, Srepo, Sweb): a
driver program built from src/ renders Markdown texts and
repositories; the pages are compared with the answers kept in
sweb.dat. Where the port deviates on purpose (docs/PORT.MD,
"Python bugs not to port") the expected text is derived from
the kept one.
Run: python -m unittest tests.test_sweb
"""
import hashlib
import html
import json
import sys
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fixlib  # noqa: E402

gold = fixlib.Gold("sweb")
from drvutil import build_driver, obj, out  # noqa: E402
from test_ob7 import CFG, run  # noqa: E402

BASE = "http://host:8000"
MB = 1 << 20

_DRIVER = """MODULE SwebTest;

IMPORT Files, GO, Json, Os, Smd, Sops, Strings, Sweb, Time;

CONST
  Workers = 8;
  Rounds = 3;

TYPE
  Job = POINTER TO JobDesc;
  JobDesc = RECORD
    script: Json.Node;
    want: STRING;
    done: GO.Chan
  END;
  Churn = POINTER TO ChurnDesc;
  ChurnDesc = RECORD
    path: STRING;
    done: GO.Chan
  END;

VAR
  mu: GO.Mutex;
  stop: BOOLEAN;

PROCEDURE Arg(cmd: Json.Node; i: INTEGER): STRING;
VAR s: STRING; ok: BOOLEAN;
BEGIN
  s := Json.Str(Json.At(cmd, i), ok);
  RETURN s
END Arg;

PROCEDURE Result(text, nf: STRING; err: GO.Error): Json.Node;
VAR res: Json.Node;
BEGIN
  res := Json.NewObj();
  Json.SetStr(res, "html", text);
  Json.SetStr(res, "nf", nf);
  IF err # NIL THEN
    Json.SetStr(res, "err", GO.Text(err))
  ELSE
    Json.SetStr(res, "err", "")
  END;
  RETURN res
END Result;

PROCEDURE Run(cmd: Json.Node): Json.Node;
VAR
  op, text, nf: STRING;
  res: Json.Node;
  err, nerr: GO.Error;
  t, inCache, open: INTEGER;
BEGIN
  op := Arg(cmd, 0);
  nf := "";
  text := "";
  err := NIL;
  IF op = "md" THEN
    text := Smd.ToHtml(Arg(cmd, 1))
  ELSIF op = "index" THEN
    text := Sweb.IndexPage(Arg(cmd, 1), Arg(cmd, 2), err)
  ELSIF op = "manual" THEN
    text := Sweb.ManualPage(Arg(cmd, 1), err)
  ELSIF op = "repo" THEN
    text := Sweb.RepoPage(Arg(cmd, 1), Arg(cmd, 2), Arg(cmd, 3),
      Arg(cmd, 4), nf, err)
  ELSIF op = "blob" THEN
    text := Sweb.BlobPage(Arg(cmd, 1), Arg(cmd, 2), Arg(cmd, 3),
      nf, err)
  ELSIF op = "commit" THEN
    text := Sweb.CommitPage(Arg(cmd, 1), Arg(cmd, 2),
      Arg(cmd, 3), nf, err)
  ELSIF op = "history" THEN
    text := Sweb.HistoryPage(Arg(cmd, 1), Arg(cmd, 2),
      Arg(cmd, 3), Arg(cmd, 4), nf, err)
  ELSIF op = "snapshot" THEN
    text := Sweb.Snapshot(Arg(cmd, 1), Arg(cmd, 2), nf, err)
  ELSIF op = "size" THEN
    t := Strings.StrToInt(Arg(cmd, 1), nerr);
    text := Sweb.FmtSize(t)
  ELSIF op = "drop" THEN
    Sops.DropArchive(Arg(cmd, 1));
    err := Files.Remove(Arg(cmd, 1))
  ELSIF op = "state" THEN
    Sops.CacheState(inCache, open);
    text := Strings.IntToStr(inCache) + " " +
      Strings.IntToStr(open)
  END;
  res := Result(text, nf, err);
  IF op = "time" THEN
    t := Time.Mono();
    text := Smd.ToHtml(Arg(cmd, 1));
    Json.SetInt(res, "ns", Time.Mono() - t)
  END;
  RETURN res
END Run;

PROCEDURE RunAll(script: Json.Node): Json.Node;
VAR res: Json.Node; i: INTEGER;
BEGIN
  res := Json.NewArr();
  FOR i := 0 TO Json.Len(script) - 1 DO
    Json.Add(res, Run(Json.At(script, i)))
  END;
  RETURN res
END RunAll;

PROCEDURE Worker(job: Job);
VAR i: INTEGER; bad: STRING;
BEGIN
  bad := "";
  FOR i := 1 TO Rounds DO
    IF Json.Text(RunAll(job.script), {1}) # job.want THEN
      bad := "differs"
    END
  END;
  GO.Send(job.done, bad)
END Worker;

PROCEDURE Start(script: Json.Node; want: STRING; done: GO.Chan);
VAR job: Job; i: INTEGER;
BEGIN
  FOR i := 1 TO Workers DO
    NEW(job);
    job.script := script;
    job.want := want;
    job.done := done;
    GO.Spawn1(Worker, job)
  END
END Start;

(* Many threads on cold caches, then, against the result of one
   thread, on warm ones. *)
PROCEDURE Parallel(script: Json.Node): Json.Node;
VAR
  done: GO.Chan;
  res: Json.Node;
  i: INTEGER;
  bad, want: STRING;
  ok: BOOLEAN;
BEGIN
  GO.Open(done, Workers);
  Start(script, "", done);
  res := RunAll(script);
  want := Json.Text(res, {1});
  FOR i := 1 TO Workers DO
    ok := GO.Receive(done, bad)
  END;
  Start(script, want, done);
  FOR i := 1 TO Workers DO
    ok := GO.Receive(done, bad);
    IF bad # "" THEN
      Json.Add(res, Result(bad, "", NIL))
    END
  END;
  RETURN res
END Parallel;

PROCEDURE Stopped(): BOOLEAN;
VAR s: BOOLEAN;
BEGIN
  GO.Lock(mu);
  s := stop;
  GO.Unlock(mu);
  RETURN s
END Stopped;

(* Take the file away and put it back, again and again. *)
PROCEDURE Toggle(c: Churn);
VAR err: GO.Error; off: STRING;
BEGIN
  off := c.path + ".off";
  WHILE ~Stopped() DO
    err := Files.Rename(c.path, off);
    err := Files.Rename(off, c.path)
  END;
  GO.Send(c.done, "")
END Toggle;

(* Dashboards while a repository comes and goes. *)
PROCEDURE ChurnIndex(storage, path: STRING; n: INTEGER): Json.Node;
VAR
  c: Churn;
  res: Json.Node;
  i: INTEGER;
  text, s: STRING;
  err: GO.Error;
  ok: BOOLEAN;
BEGIN
  NEW(c);
  c.path := path;
  GO.Open(c.done, 1);
  GO.Spawn1(Toggle, c);
  res := Json.NewArr();
  FOR i := 1 TO n DO
    text := Sweb.IndexPage(storage, "b", err);
    Json.Add(res, Result(text, "", err))
  END;
  GO.Lock(mu);
  stop := TRUE;
  GO.Unlock(mu);
  ok := GO.Receive(c.done, s);
  RETURN res
END ChurnIndex;

PROCEDURE Main;
VAR
  script, res: Json.Node;
  text: STRING;
  err: GO.Error;
  n: INTEGER;
BEGIN
  text := Files.ReadText(Os.Arg(1), err);
  script := Json.Parse(text, err);
  ASSERT(err = NIL);
  IF Os.Arg(3) = "par" THEN
    res := Parallel(script)
  ELSIF Os.Arg(3) = "churn" THEN
    n := Strings.StrToInt(Arg(script, 2), err);
    res := ChurnIndex(Arg(script, 0), Arg(script, 1), n)
  ELSE
    res := RunAll(script)
  END;
  err := Files.WriteText(Os.Arg(2), Json.Text(res, {1}));
  ASSERT(err = NIL)
END Main;

BEGIN
  Main
END SwebTest.
"""


class Repo:
    """A repository built in memory."""

    def __init__(self):
        self.objs: dict[str, bytes] = {}
        self.head = ""

    def put(self, data: bytes) -> str:
        sha, raw = obj(data)
        self.objs[sha] = raw
        return sha

    def commit(self, files: dict, msg: str = "m",
               author: str = "u", when: str | None = "t"
               ) -> str:
        """files: path -> bytes, or a str: an object name
        put into the tree as it is."""
        tree = self.put(json.dumps(
            {p: d if isinstance(d, str) else self.put(d)
             for p, d in files.items()},
            ensure_ascii=False).encode())
        c = {"tree": tree, "parent": self.head,
             "message": msg, "author": author}
        if when is not None:
            c["timestamp"] = when
        self.head = self.put(json.dumps(
            c, ensure_ascii=False).encode())
        return self.head

    def write(self, path: Path) -> None:
        fixlib.write_zip(path, sorted(self.objs.items()),
                         self.head)


def spoil_crc(path: Path, sha: str) -> None:
    """A wrong CRC of one object in the central directory:
    the archive opens, reading the object fails."""
    data = bytearray(path.read_bytes())
    with zipfile.ZipFile(path) as zf:
        start = zf.start_dir
    at = data.find((fixlib.PREFIX + sha).encode(), start) - 46
    assert data[at:at + 4] == b"PK\x01\x02"
    data[at + 16] ^= 0xFF
    path.write_bytes(bytes(data))


def spoil_directory(path: Path) -> None:
    """A bad central directory behind a good end record."""
    data = bytearray(path.read_bytes())
    with zipfile.ZipFile(path) as zf:
        start = zf.start_dir
    data[start] ^= 0xFF
    path.write_bytes(bytes(data))


MANUAL = ("# Manual\n\ntext *here* <b>\n\n| a | b |\n|---|---|\n"
          "| `x` | 2 |\n\n```\ncode & 'q'\n```\n")


@unittest.skipUnless(
    Path(CFG.OGO).is_file() and Path(CFG.GO).is_file(),
    "OGO or GO missing")
class Web(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.work = Path(cls._tmp.name).resolve()
        cls.exe = build_driver(cls("setUp"), cls.work,
                               "SwebTest", _DRIVER)
        cls.store = cls.work / "store"
        cls.store.mkdir()
        cls._make_repos()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    @classmethod
    def _make_repos(cls):
        big = b"".join(b"line %d\n" % i for i in range(120000))
        cut = b"a" * (MB - 1) + "\u00e9".encode() + b"tail\n"
        odd = "a&b 'c' \"d\"; #?%.txt"
        cls.main = r = Repo()
        files = {
            "README.md": b"# T<i>\n\n[a](http://x/?q=*a*) `x`\n",
            "bin.dat": b"\xff\x00\x01", "big.txt": big,
            "cut.txt": cut, "empty": b"",
            odd: b"one\r\ntwo\n",
            "d&i r/x<y>.md": b"*m*\n",
            "d&i r/Readme.TXT": b"<pre> & 'q'\r\n",
            "d&i r/\u00fc \u00e9.txt": b"u\n",
            "d&i r/sub/deep": b"deep\n",
            "src/README.md": b"\xff bad", "src/B": b"B\n",
            "src/a": b"a\n", "src/A": b"A\n",
            "bom/README.md": b"\xef\xbb\xbf# Title\n",
            "cutme/README.md": b"# R\n\n" + cut,
        }
        r.commit(dict(files, gone=b"x\n"), "first <&>", "ann",
                 None)
        files["big.txt"] = big + b"more\n"
        files[odd] = b"one\ntwo\n"
        r.commit(files, "second \u0416 'q' \"d\"", "b<o>b", "")
        for i in range(20):
            files["src/a"] = b"a %d\n" % i
            r.commit(files, f"step {i}", "cat", f"2026-{i}")
        r.write(cls.store / "main.zip")

        r = Repo()
        r.commit({"odd": b"one\r\ntwo\rthree\x0cfour\xe2\x80\xa8"
                         b"five\x1csix\xc2\x85\x0b\n\nseven\r\n"})
        r.write(cls.store / "breaks.zip")

        cls.long = r = Repo()
        for i in range(120):
            r.commit({"f": b"%d\n" % i}, f"c{i}", when=f"t{i}")
        r.write(cls.store / "Long.zip")

        r = Repo()
        r.commit({"a": b"1\n", "tree-gone": "0" * 64}, "kept")
        cls.holes = r.head
        r.write(cls.store / "holes.zip")

        r = Repo()
        first = r.commit({"a": b"1\n"}, "one")
        r.commit({"a": b"2\n"}, "two")
        del r.objs[first]
        r.write(cls.store / "cutoff.zip")

        r = Repo()
        r.head = r.put(b'{"tree": 1}')
        r.write(cls.store / "nocommit.zip")

        Repo().write(cls.store / "nothing.zip")
        (cls.store / "junk.zip").write_bytes(b"PK junk" * 100)
        (cls.store / "bad name.zip").write_bytes(b"x")
        (cls.store / "commit.zip").write_bytes(b"x")

    def drive(self, script: list, mode: str = "") -> list:
        src, dst = self.work / "in.json", self.work / "out.json"
        src.write_text(json.dumps(script, ensure_ascii=False),
                       encoding="utf-8")
        r = run(self.exe, src, dst, mode, timeout=90)
        self.assertEqual(r.returncode, 0, out(r))
        return json.loads(dst.read_bytes().decode("utf-8"))

    def compare(self, script: list, want: list) -> None:
        got = self.drive(script)
        for cmd, g, w in zip(script, got, want):
            with self.subTest(cmd[0] + " " + " ".join(
                    ascii(a)[:40] for a in cmd[2:])):
                self.assertEqual(g, w)

    def both(self, op: str, repo: str, *args) -> tuple:
        """(driver command, expected result) of a page."""
        st = self.store
        cmd = [op, str(st), repo, *args]
        if op == "repo":
            cmd.append(BASE)
        want = gold.of(self)
        return cmd, want

    def check(self, cases: list) -> None:
        script, want = zip(*cases)
        self.compare(list(script), list(want))

    # ---- Markdown ----

    def test_markdown(self):
        cases = gold.of(self)
        got = self.drive([["md", t] for t, _ in cases])
        self.assertEqual(len(got), len(cases))
        for (text, want), g in zip(cases, got):
            self.assertEqual(g["html"], want, ascii(text[:300]))

    def test_link_url_is_left_alone(self):
        got = self.drive([["md", "[*a*](http://h/**x** *y*)"],
                          ["md", "[a](http://h/*x*) *b*"]])
        self.assertEqual(
            got[1]["html"],
            '<p><a href="http://h/*x*">a</a> <em>b</em></p>')

    def test_linear_time(self):
        """Twice the text takes about twice the time."""
        cases = {
            "ticks": lambda n: "`a" * n,
            "runs": lambda n: "".join(
                "`" * k + "x" for k in range(1, int(n ** 0.5))),
            "row": lambda n: "|" + "`a|" * n + "\n|-|\n",
            "row run": lambda n: "a|b\n-|-\n" + "`" * n,
            "mixed": lambda n: "``" + "a`b" * n,
            "escaped": lambda n: "\\``x" * n,
            "brackets": lambda n: "[" * n,
            "one label": lambda n: "[" * 8 * n + "]",
            "short rows": lambda n: "|a" * (n // 9) + "\n"
            + "|-" * (n // 9) + "\n" + "|\n" * n,
            "labels": lambda n: "[a](" * n,
            "stars": lambda n: "*" * n,
            "bold": lambda n: "**a " * n,
            "italic": lambda n: "*a " * n,
            "marks": lambda n: "\\*`c`" * n,
            "links": lambda n: "[a](u) " * n,
            "lines": lambda n: "a\n" * n,
            "list": lambda n: "- a\n" * n,
            "fence": lambda n: "```\n" + "a\n" * n,
        }
        n = 60000
        script = [["time", case(size)] for case in cases.values()
                  for size in (n, 2 * n) for _ in range(3)]
        got = self.drive(script)
        for i, name in enumerate(cases):
            small, big = (min(g["ns"] for g in got[k:k + 3])
                          for k in (6 * i, 6 * i + 3))
            with self.subTest(name):
                self.assertLess(big, 3.3 * small + 5e7)

    # ---- pages ----

    def test_dashboard(self):
        want = gold.of(self)
        got = self.drive([["index", str(self.store), BASE],
                          ["state"],
                          ["index", str(self.store), BASE]])
        self.assertEqual([got[0], got[2]], [want, want])
        self.assertEqual(got[1]["html"], "0 0")
        self.assertIn("Commits: 22", want["html"])
        for name in ("none", "absent"):
            st = self.work / name
            if name == "none":
                st.mkdir(exist_ok=True)
            self.compare(
                [["index", str(st), BASE]],
                [gold.of(self)])

    def test_repo_page(self):
        cases = [self.both("repo", "main", p) for p in (
            "", "src", "/src/", "src//./..", "d&i r",
            "d&i r\\sub", "nope", "sr", "bin.dat")]
        cases += [self.both("repo", name, "") for name in (
            "Long", "nothing", "nocommit", "cutoff", "junk",
            "absent")]
        self.check(cases)

    def test_repo_page_deviations(self):
        st = str(self.store)
        # a cut README is shown, a BOM does not hide a title
        got = self.drive([["repo", st, "main", "cutme", BASE],
                          ["repo", st, "main", "bom", BASE],
                          ["repo", st, "holes", "", BASE]])
        self.assertIn('<div class="readme">', got[0]["html"])
        self.assertIn("<h1>R</h1>", got[0]["html"])
        self.assertNotIn("\u00e9", got[0]["html"])
        self.assertIn("<h1>Title</h1>", got[1]["html"])
        want = self.both("repo", "holes", "")[1]["html"]
        cell = '<td class="meta-col">0 B</td>'
        self.assertIn(cell, want)
        self.assertEqual(got[2]["html"],
                         want.replace(cell, cell.replace(
                             "0 B", "?")))
        # up to the README both pages are the usual ones
        for name, res in zip(("cutme", "bom"), got):
            page = self.both("repo", "main", name)[1]["html"]
            self.assertEqual(res["html"].split("</table>")[0],
                             page.split("</table>")[0])

    def test_blob_page(self):
        paths = [p for p in ("README.md", "bin.dat", "big.txt",
                             "empty", "src/a", "src/README.md",
                             "d&i r/x<y>.md",
                             "a&b 'c' \"d\"; #?%.txt",
                             "d&i r/\u00fc \u00e9.txt")]
        cases = [self.both("blob", "main", p) for p in paths]
        cases += [self.both("blob", "main", p) for p in
                  ("", "nope", "src", "gone")]
        cases += [self.both("blob", "breaks", "odd"),
                  self.both("blob", "cutoff", "a"),
                  self.both("blob", "Long", "f"),
                  self.both("blob", "junk", "a"),
                  self.both("blob", "nocommit", "a"),
                  self.both("blob", "absent", "a")]
        self.check(cases)
        self.assertIn("Large file", cases[2][1]["html"])
        self.assertIn("All history (21 commits)",
                      cases[4][1]["html"])

    def test_blob_page_deviations(self):
        st = str(self.store)
        got = self.drive([["blob", st, "main", "cut.txt"],
                          ["blob", st, "holes", "tree-gone"]])
        want = self.both("blob", "main", "cut.txt")[1]["html"]
        binary = "<p class='meta'>Binary file.</p>"
        self.assertIn(binary, want)
        text = "<pre><code>   1 | " + "a" * (MB - 1) + \
            "</code></pre>"
        self.assertEqual(got[0]["html"],
                         want.replace(binary, text))
        want = self.both("blob", "holes", "tree-gone")[1]["html"]
        empty = "<pre><code></code></pre>"
        self.assertEqual(got[1]["html"], want.replace(
            empty, "<p class='meta'>Object is missing.</p>"))

    def test_commit_page(self):
        def commits(repo):
            sha, seen = repo.head, []
            while sha in repo.objs:
                seen.append(sha)
                sha = json.loads(zlib.decompress(
                    repo.objs[sha]))["parent"]
            return seen

        main = commits(self.main)
        cases = [self.both("commit", "main", sha) for sha in
                 (main[0], main[-2], main[-1])]
        cases += [self.both("commit", "main", sha) for sha in (
            "0" * 64, hashlib.sha256(b"B\n").hexdigest(),
            "xyz", "")]
        cases += [self.both("commit", "holes", self.holes),
                  self.both("commit", "junk", "0" * 64),
                  self.both("commit", "absent", "0" * 64)]
        self.check(cases)
        self.assertIn("file too large", cases[1][1]["html"])
        self.assertIn("binary file", cases[2][1]["html"])

    def test_history_page(self):
        cases = [self.both("history", "Long", "f", p) for p in (
            "", "1", "2", "3", "99", "0", "-1", " +2 ", "1_0",
            "2_", "_2", "1__0", "abc", "\u00b2", "\u0662",
            "9" * 30, "2.0")]
        cases += [self.both("history", "main", p, "") for p in (
            "src/a", "d&i r/x<y>.md", "gone", "nope", "")]
        cases += [self.both("history", "nothing", "a", ""),
                  self.both("history", "junk", "a", ""),
                  self.both("history", "absent", "a", "")]
        self.check(cases)
        self.assertIn("Commits 101&ndash;120 of 120",
                      cases[3][1]["html"])

    def test_manual(self):
        manual = self.work / "manual.md"
        manual.write_bytes(MANUAL.encode("utf-8"))
        missing = self.work / "no 'such' & dir" / "MANUAL.md"
        where = [(html.escape(str(missing)), "<MISSING>")]
        self.compare(
            [["manual", str(manual)], ["manual", str(missing)]],
            gold.of(self,
                subs=where))
        bad = self.work / "bad.md"
        bad.write_bytes(b"\xff\n")
        got = self.drive([["manual", str(bad)]])[0]
        self.assertEqual(got["html"], "")
        self.assertIn("UTF-8", got["err"])

    def test_sizes(self):
        sizes = [-1, 0, 5, 1023, 1024, 1075, 1076, 1280, 1792,
                 2048, MB - 1, MB, MB + MB // 4, 3 * MB,
                 123456789012]
        self.compare(
            [["size", str(n)] for n in sizes],
            gold.of(self))

    def test_snapshot(self):
        st = str(self.store)
        got = self.drive([["snapshot", st, name] for name in (
            "main", "Long", "nothing", "junk", "absent",
            "holes", "nocommit")])
        for res, name in zip(got[:3],
                             ("main", "Long", "nothing")):
            self.assertEqual((res["nf"], res["err"]), ("", ""))
            path = Path(res["html"])
            want = gold.of(self)
            with zipfile.ZipFile(path) as have:
                self.assertIsNone(have.testzip())
                self.assertEqual(have.namelist(),
                                 [n for n, _ in want])
                for n, data in want:
                    self.assertEqual(have.read(n), data)
                    self.assertEqual(
                        have.getinfo(n).compress_type,
                        zipfile.ZIP_DEFLATED)
            path.unlink()
        self.assertEqual([g["nf"] for g in got[3:5]],
                         ["Repository not found"] * 2)
        for res in got[5:]:
            self.assertEqual(res["html"], "")
            self.assertIn("bad zip", res["err"])

    def test_snapshot_checks_the_hash(self):
        st = self.work / "snap"
        st.mkdir(exist_ok=True)
        temp = Path(tempfile.gettempdir())

        def left():
            return {p.name for p in temp.glob("vcs-snap-*")}

        r = Repo()
        sha = r.put(b"right")
        r.objs[sha] = zlib.compress(b"wrong")
        r.commit({"ok": b"ok", "f": sha})
        r.write(st / "hash.zip")
        r = Repo()
        sha = r.put(b"whole" * 100)
        r.objs[sha] = r.objs[sha][:-6]
        r.commit({"f": sha})
        r.write(st / "short.zip")
        before = left()
        got = self.drive([["snapshot", str(st), "hash"],
                          ["snapshot", str(st), "short"]])
        for res in got:
            self.assertEqual(res["html"], "")
            self.assertIn("corrupted", res["err"])
        self.assertEqual(left() - before, set())

    def test_damaged(self):
        """One bad repository leaves the dashboard up; a read
        error is reported and no index is kept."""
        st, ref = self.work / "dmg", self.work / "dmg_ref"
        st.mkdir()
        ref.mkdir()
        r = Repo()
        first = r.commit({"a": b"1\n"}, "one")
        r.commit({"a": b"2\n"}, "two")
        r.commit({"a": b"3\n"}, "three")
        for name in ("good", "crc", "dir"):
            r.write(st / f"{name}.zip")
        r.write(ref / "good.zip")
        spoil_crc(st / "crc.zip", first)
        spoil_directory(st / "dir.zip")
        for name in ("crc", "dir"):
            (ref / f"{name}.zip").write_bytes(
                b"x" * (st / f"{name}.zip").stat().st_size)
        s = str(st)
        script = [["index", s, BASE], ["index", s, BASE]]
        pages = [["history", s, "crc", "a", ""],
                 ["history", s, "crc", "a", ""],
                 ["repo", s, "crc", "", BASE],
                 ["blob", s, "crc", "a"],
                 ["snapshot", s, "crc"],
                 ["repo", s, "dir", "", BASE],
                 ["blob", s, "dir", "a"],
                 ["commit", s, "dir", first],
                 ["history", s, "dir", "a", ""],
                 ["snapshot", s, "dir"],
                 ["commit", s, "crc", first]]
        got = self.drive(script + pages)
        want = gold.of(self)
        self.assertEqual(got[:2], [want, want])
        for cmd, res in zip(pages[:-1], got[2:]):
            with self.subTest(cmd[0] + " " + cmd[2]):
                self.assertEqual((res["html"], res["nf"]),
                                 ("", ""))
                self.assertIn("bad zip", res["err"])
        self.assertEqual((got[-1]["html"], got[-1]["err"] != ""),
                         ("", True))
        self.assertFalse(fixlib.idx_path(st / "crc.zip")
                         .exists())

    def test_parallel(self):
        st = self.work / "par"
        st.mkdir()
        for name in ("main", "Long", "junk"):
            (st / f"{name}.zip").write_bytes(
                (self.store / f"{name}.zip").read_bytes())
        s = str(st)
        head = self.main.head
        script = [
            ["index", s, BASE],
            ["repo", s, "main", "", BASE],
            ["repo", s, "Long", "", BASE],
            ["repo", s, "main", "src", BASE],
            ["blob", s, "main", "src/a"],
            ["commit", s, "main", head],
            ["history", s, "Long", "f", "2"],
            ["history", s, "main", "src/a", ""],
        ]
        got = self.drive(script, "par")
        self.assertEqual(len(got), len(script), got[-1])
        self.assertEqual([g["err"] for g in got],
                         [""] * len(script))
        self.assertEqual([g["html"] for g in got],
                         [g["html"] for g in self.drive(script)])

    def test_repository_comes_and_goes(self):
        st = self.work / "churn"
        st.mkdir()
        data = (self.store / "Long.zip").read_bytes()
        for name in ("stays", "moves"):
            (st / f"{name}.zip").write_bytes(data)
        got = self.drive([str(st), str(st / "moves.zip"), "300"],
                         "churn")
        # the moving one may be there, gone, or locked at
        # that moment: the other card never changes
        for res in got:
            self.assertEqual(res["err"], "")
            card = res["html"].split('<div class="card">')[-1]
            if ">stays</a>" not in card:
                card = res["html"].split(
                    '<div class="card">')[-2]
            self.assertIn(">stays</a>", card)
            self.assertIn("Commits: 120 ", card)

    def test_no_handle_stays_open(self):
        st = self.work / "drop"
        st.mkdir()
        data = (self.store / "main.zip").read_bytes()
        paths = [st / f"{n}.zip" for n in "abc"]
        for p in paths:
            p.write_bytes(data)
        spoil_crc(paths[2], self.main.head)
        s = str(st)
        script = [["index", s, BASE]]
        for name in "abc":
            script += [["repo", s, name, "", BASE],
                       ["blob", s, name, "big.txt"],
                       ["commit", s, name, self.main.head],
                       ["history", s, name, "src/a", ""],
                       ["snapshot", s, name]]
        script += [["drop", str(p)] for p in paths]
        script.append(["state"])
        got = self.drive(script)
        for res, cmd in zip(got[-4:-1], paths):
            self.assertEqual(res["err"], "", cmd.name)
        self.assertEqual(got[-1]["html"], "0 0")
        for res, cmd in zip(got, script):
            if cmd[0] == "snapshot" and res["html"]:
                Path(res["html"]).unlink()


if __name__ == "__main__":
    unittest.main()
