"""
The Oberon port: the built client and the Oberon sources.
Build first: python tools/BUILD.PY
Run: python -m unittest tests.test_ob7
"""
import datetime
import fnmatch
import hashlib
import importlib.machinery
import importlib.util
import http.server
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"
sys.path.insert(0, str(TESTS))

import fixlib  # noqa: E402
from clicmd import client  # noqa: E402
from srvutil import server  # noqa: E402
EXE = client()[0]
OSTYLE = Path(os.environ.get("OSTYLE")
              or r"C:\dev\tp2c\bin\OSTYLE.EXE")
NOWINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _load_cfg():
    loader = importlib.machinery.SourceFileLoader(
        "CFG", str(ROOT / "tools" / "CFG.PY"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


CFG = _load_cfg()


def run(*cmd, timeout=60, **kw):
    return subprocess.run(
        [str(a) for a in cmd],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=timeout,
        creationflags=NOWINDOW,
        **kw)


def _out(r):
    return (r.stdout + r.stderr).decode("utf-8", "replace")


def lines(data):
    return data.replace(b"\r\n", b"\n")


# holds the working copy of the current folder until a line
_HOLD = """import sys
sys.path.insert(0, sys.argv[1])
import fixlib
assert fixlib.lock_repo()
print("held", flush=True)
sys.stdin.readline()
"""


class Client(unittest.TestCase):
    def check(self, args, code, out, err):
        r = run(EXE, *args)
        self.assertEqual(
            (r.returncode, lines(r.stdout), lines(r.stderr)),
            (code, out, err))

    def test_version(self):
        for arg in ("version", "--version"):
            self.check([arg], 0, b"vcs 0.4.0\n", b"")

    def test_version_while_locked(self):
        """version takes no lock of the working copy, and
        neither migrates nor checks objects."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self.assertEqual(
                run(EXE, "init", cwd=repo).returncode, 0)
            meta = repo / ".myvcs"
            flat = meta / "objects" / ("a" * 64)
            flat.write_bytes(b"old layout")
            holder = subprocess.Popen(
                [sys.executable, "-c", _HOLD, str(TESTS)],
                cwd=repo, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, creationflags=NOWINDOW)
            try:
                self.assertEqual(
                    holder.stdout.readline().strip(), b"held")
                r = run(EXE, "status", cwd=repo)
                self.assertEqual(r.returncode, 1, _out(r))
                self.assertIn("another vcs command", _out(r))
                for arg in ("version", "--version"):
                    r = run(EXE, arg, cwd=repo)
                    self.assertEqual(
                        (r.returncode, lines(r.stdout),
                         r.stderr),
                        (0, b"vcs 0.4.0\n", b""))
            finally:
                holder.communicate(b"\n", timeout=30)
            for arg in ("version", "--version"):
                self.assertEqual(
                    run(EXE, arg, cwd=repo).returncode, 0)
            self.assertTrue(flat.is_file())

    def test_no_command(self):
        r = run(EXE)
        self.assertEqual(r.returncode, 0)
        self.assertIn(b"Usage:", lines(r.stdout))
        self.assertEqual(r.stderr, b"")

    def test_unknown(self):
        self.check(["bogus"], 1,
                   b"Error: unknown command 'bogus'. Run 'vcs help'.\n",
                   b"")

    def test_progress(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps({"head": head}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0"))
                if n:
                    self.rfile.read(n)
                time.sleep(0.7)
                body = json.dumps({"objects": []}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self.assertEqual(run(EXE, "init", cwd=repo).returncode, 0)
            (repo / "a.txt").write_text("hi\n", encoding="utf-8")
            self.assertEqual(
                run(EXE, "commit", "-m", "init", cwd=repo).returncode, 0)
            head = (repo / ".myvcs" / "HEAD").read_text(
                encoding="utf-8").strip()
            srv = http.server.ThreadingHTTPServer(
                ("127.0.0.1", 0), Handler)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://127.0.0.1:{srv.server_address[1]}/r"
                self.assertEqual(
                    run(EXE, "remote", url, cwd=repo).returncode, 0)

                env_on = dict(os.environ, VCS_PROGRESS="1")
                r_on = run(EXE, "pull", cwd=repo, env=env_on)
                self.assertEqual(r_on.returncode, 0, _out(r_on))
                self.assertIn(b"\rasking the server", r_on.stderr)
                self.assertTrue(
                    r_on.stderr.endswith(b" \r"), r_on.stderr)
                self.assertNotIn(b"\n", r_on.stderr)

                env_off = dict(os.environ, VCS_PROGRESS="0")
                r_off = run(EXE, "pull", cwd=repo, env=env_off)
                self.assertEqual(r_off.returncode, 0, _out(r_off))
                self.assertEqual(r_off.stderr, b"")
            finally:
                srv.shutdown()
                srv.server_close()


class Sources(unittest.TestCase):
    mods = sorted((ROOT / "src").rglob("*.MOD"))

    def test_layout(self):
        for p in self.mods:
            with self.subTest(p.name):
                data = p.read_bytes()
                crlf = data.count(b"\r\n")
                self.assertEqual(
                    (data.count(b"\r"), data.count(b"\n")),
                    (crlf, crlf), "line ends are not CR+LF")
                for line in data.decode("utf-8").splitlines():
                    self.assertLessEqual(len(line), 65, line)

    @unittest.skipUnless(OSTYLE.is_file(), "OSTYLE.EXE missing")
    def test_ostyle(self):
        for p in self.mods:
            data = p.read_bytes()
            # OSTYLE cannot parse foreign modules
            if data.startswith(b"MODULE ["):
                continue
            with self.subTest(p.name):
                r = run(OSTYLE, "-std", p)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(r.stdout, data)


_PROBE_MOD = """MODULE Probe;

IMPORT GO, Files, Hash, Flate, Strings, Json, Arc, Http, Time,
  Os, Term, Regexp, Out;

PROCEDURE Fail(msg: STRING);
BEGIN
  Os.WriteStderr("PROBE FAIL: " + msg);
  Os.WriteStderr(0AX);
  Os.Exit(1)
END Fail;

PROCEDURE CheckErr(err: GO.Error; ctx: STRING);
BEGIN
  IF err # NIL THEN
    Fail(ctx + ": " + GO.Text(err))
  END
END CheckErr;

PROCEDURE CharStr(c: CHAR): STRING;
VAR b: Strings.Builder;
BEGIN
  b := Strings.NewBuilder();
  Strings.AddChar(b, c);
  RETURN Strings.Text(b)
END CharStr;

PROCEDURE AddEmoji(b: Strings.Builder);
BEGIN
  (* U+1F600 = F0 9F 98 80 *)
  Strings.AddChar(b, CHR(0F0H));
  Strings.AddChar(b, CHR(09FH));
  Strings.AddChar(b, CHR(098H));
  Strings.AddChar(b, CHR(080H))
END AddEmoji;

PROCEDURE AddCyrillic(b: Strings.Builder);
BEGIN
  (* "Привет" *)
  Strings.AddChar(b, CHR(0D0H)); Strings.AddChar(b, CHR(09FH));
  Strings.AddChar(b, CHR(0D1H)); Strings.AddChar(b, CHR(080H));
  Strings.AddChar(b, CHR(0D0H)); Strings.AddChar(b, CHR(0B8H));
  Strings.AddChar(b, CHR(0D0H)); Strings.AddChar(b, CHR(0B2H));
  Strings.AddChar(b, CHR(0D0H)); Strings.AddChar(b, CHR(0B5H));
  Strings.AddChar(b, CHR(0D1H)); Strings.AddChar(b, CHR(082H))
END AddCyrillic;

PROCEDURE BuildTreeStr(): STRING;
VAR b: Strings.Builder;
BEGIN
  b := Strings.NewBuilder();
  Strings.Add(b, "ascii ");
  AddCyrillic(b);
  Strings.Add(b, " ");
  AddEmoji(b);
  Strings.AddChar(b, CHR(34));
  Strings.AddChar(b, CHR(92));
  Strings.Add(b, "<>&/");
  Strings.AddChar(b, 0X);
  Strings.AddChar(b, 08X);
  Strings.AddChar(b, 0CX);
  Strings.AddChar(b, 0DX);
  Strings.AddChar(b, 1FX);
  Strings.AddChar(b, 0AX);
  Strings.AddChar(b, 09X);
  RETURN Strings.Text(b)
END BuildTreeStr;

PROCEDURE RunProbe(outDir: STRING);
VAR
  err: GO.Error;
  tree, nested, arr, commit, idx, cfg, parsed, rebase: Json.Node;
  b: Strings.Builder;
  s, c, e, sha, tsStr, pat, nm, lines, zCtrl, j0, j2: STRING;
  h: Hash.Hash;
  buf: ARRAY 64 OF BYTE;
  i, k, n, expLen, mtime, ts: INTEGER;
  ok: BOOLEAN;
  w: Arc.Writer;
  r: Arc.Reader;
  ent: Arc.Entry;
  req: Http.Request;
  lst: Strings.List;
BEGIN
  req := Http.NewRequest("GET", "http://127.0.0.1:0/", err);
  CheckErr(err, "Http.NewRequest");
  IF req = NIL THEN Fail("req nil") END;
  Http.SetHeader(req, "X-Probe", "1");
  IF Http.IsTimeout(err) OR Http.IsNetwork(err) THEN
    Fail("unexpected err")
  END;
  IF Term.Width(1) <= 0 THEN Fail("term width") END;
  ok := Term.IsTerminal(0);

  (* a) Json.Text 5 modes *)
  tree := Json.NewObj();
  zCtrl := BuildTreeStr();
  Json.Set(tree, "z_ctrl", Json.NewStr(zCtrl));
  b := Strings.NewBuilder();
  AddCyrillic(b);
  Strings.Add(b, " ");
  AddEmoji(b);
  s := Strings.Text(b);
  Json.Set(tree, "a_text", Json.NewStr(s));
  nested := Json.NewObj();
  Json.Set(nested, "k2", Json.NewStr("<>&/"));
  b := Strings.NewBuilder();
  AddEmoji(b);
  Strings.AddChar(b, 0X);
  Strings.AddChar(b, 1FX);
  Json.Set(nested, "k1", Json.NewStr(Strings.Text(b)));
  Json.Set(tree, "b_nested", nested);
  b := Strings.NewBuilder();
  AddEmoji(b);
  Json.Set(tree, Strings.Text(b), Json.NewStr("emoji-key"));
  b := Strings.NewBuilder();
  AddCyrillic(b);
  Json.Set(tree, Strings.Text(b), Json.NewStr("cyr-key"));
  arr := Json.NewArr();
  Json.Add(arr, Json.NewInt(1));
  Json.Add(arr, Json.NewBool(TRUE));
  Json.Add(arr, Json.NewNull());
  Json.Add(arr, Json.NewStr(s));
  Json.Set(tree, "m_arr", arr);
  j0 := Json.Text(tree, {0});
  CheckErr(Files.WriteText(
    Files.Join(outDir, "json_0.txt"), j0), "write json_0");
  parsed := Json.Parse(j0, err);
  CheckErr(err, "Json.Parse tree");
  IF Json.Str(Json.Get(parsed, "a_text"), ok) # s THEN
    Fail("Json.Parse a_text mismatch")
  END;
  IF ~ok THEN Fail("Json.Parse a_text ok false") END;
  IF Json.Str(Json.Get(parsed, "z_ctrl"), ok) # zCtrl THEN
    Fail("Json.Parse z_ctrl mismatch")
  END;
  IF ~ok THEN Fail("Json.Parse z_ctrl ok false") END;

  commit := Json.NewObj();
  Json.Set(commit, "tree", Json.NewStr("0123456789abcdef"));
  Json.Set(commit, "parent", Json.NewNull());
  Json.Set(commit, "author", Json.NewStr(s));
  Json.Set(commit, "timestamp", Json.NewInt(1735241234));
  Json.Set(commit, "message",
    Json.NewStr("msg: " + s + CharStr(0AX) + "line2"));
  CheckErr(Files.WriteText(
    Files.Join(outDir, "json_1.txt"), Json.Text(commit, {1})),
    "write json_1");

  arr := Json.NewArr();
  Json.Add(arr, Json.NewInt(123456));
  mtime := 1735241234567890123;
  Json.Add(arr, Json.NewInt(mtime));
  Json.Add(arr, Json.NewStr(Hash.Sha256Hex("index-blob")));
  idx := Json.NewObj();
  Json.Set(idx, "a/b.py", arr);
  j2 := Json.Text(idx, {2});
  CheckErr(Files.WriteText(
    Files.Join(outDir, "json_2.txt"), j2), "write json_2");
  parsed := Json.Parse(j2, err);
  CheckErr(err, "Json.Parse idx");
  IF Json.Int(Json.At(Json.Get(parsed, "a/b.py"), 1), ok) # mtime THEN
    Fail("Json.Parse 64-bit mtime_ns mismatch")
  END;
  IF ~ok THEN Fail("Json.Parse idx int ok false") END;

  cfg := Json.NewObj();
  Json.Set(cfg, "remote", Json.NewStr("https://example.com/repo"));
  Json.Set(cfg, "verify", Json.NewBool(TRUE));
  Json.Set(cfg, "empty_obj", Json.NewObj());
  Json.Set(cfg, "empty_arr", Json.NewArr());
  arr := Json.NewArr();
  Json.Add(arr, Json.NewStr("*.tmp"));
  Json.Add(arr, Json.NewStr("build/"));
  Json.Set(cfg, "ignore", arr);
  c := Json.Text(cfg, {3});
  CheckErr(Files.WriteText(
    Files.Join(outDir, "json_3.txt"), c), "write json_3");
  parsed := Json.Parse(c, err);
  CheckErr(err, "Json.Parse");
  IF Json.Text(parsed, {3}) # c THEN
    Fail("Json.Parse roundtrip mismatch")
  END;
  IF Json.Str(Json.Get(parsed, "remote"), ok)
      # "https://example.com/repo" THEN
    Fail("Json.Str mismatch")
  END;
  IF ~ok THEN Fail("Json.Str ok false") END;
  IF ~Json.Bool(Json.Get(parsed, "verify"), ok) OR ~ok THEN
    Fail("Json.Bool mismatch")
  END;
  IF Json.Kind(Json.Get(parsed, "empty_obj")) # 5 THEN
    Fail("Json.Kind empty_obj")
  END;

  rebase := Json.NewObj();
  Json.Set(rebase, "onto", Json.NewStr("deadbeef"));
  Json.Set(rebase, "head", Json.NewStr("cafebabe"));
  Json.Set(rebase, "step", Json.NewInt(2));
  Json.Set(rebase, "active", Json.NewBool(FALSE));
  CheckErr(Files.WriteText(
    Files.Join(outDir, "json_def.txt"), Json.Text(rebase, {})),
    "write json_def");

  (* b) Hash.Sha256 streaming & Sha256Hex *)
  h := Hash.Sha256();
  Hash.WriteString(h, "hello ");
  buf[0] := ORD("w"); buf[1] := ORD("o"); buf[2] := ORD("r");
  buf[3] := ORD("l"); buf[4] := ORD("d"); buf[5] := 0;
  Hash.Write(h, buf, 6);
  sha := Hash.SumHex(h);
  IF sha # Hash.Sha256Hex("hello world" + CharStr(0X)) THEN
    Fail("Hash mismatch")
  END;
  Hash.WriteString(h, "!");
  b := Strings.NewBuilder();
  Strings.Add(b, sha);
  Strings.AddChar(b, 0AX);
  Strings.Add(b, Hash.SumHex(h));
  CheckErr(Files.WriteText(
    Files.Join(outDir, "hash.txt"), Strings.Text(b)), "write hash");

  (* c) Flate zlib *)
  s := "The quick brown fox jumps over the lazy dog. "
    + Strings.Repeat("ABCD1234", 32);
  c := Flate.Compress(s, -1, err);
  CheckErr(err, "Flate.Compress");
  CheckErr(Files.WriteText(
    Files.Join(outDir, "flate_ob.zlib"), c), "write flate_ob.zlib");
  CheckErr(Files.WriteText(
    Files.Join(outDir, "flate_src.txt"), s), "write flate_src.txt");
  CheckErr(Flate.CompressFile(
    Files.Join(outDir, "flate_src.txt"),
    Files.Join(outDir, "flate_ob_file.zlib"), 6),
    "Flate.CompressFile");

  c := Files.ReadText(Files.Join(outDir, "flate_py.zlib"), err);
  CheckErr(err, "read flate_py.zlib");
  e := Flate.Expand(c, 10000, err);
  CheckErr(err, "Flate.Expand");
  CheckErr(Files.WriteText(
    Files.Join(outDir, "flate_py_exp.txt"), e),
    "write flate_py_exp.txt");

  expLen := LEN(e);
  e := Flate.Expand(c, expLen, err);
  CheckErr(err, "Flate.Expand exact max");
  e := Flate.Expand(c, expLen - 1, err);
  IF err = NIL THEN
    Fail("Flate.Expand did not reject exceeding max")
  END;
  e := Flate.Expand("not-zlib-data", 100, err);
  IF err = NIL THEN
    Fail("Flate.Expand did not reject corrupt data")
  END;
  n := Flate.ExpandFile(
    Files.Join(outDir, "flate_py.zlib"),
    Files.Join(outDir, "flate_py_exp_file.txt"), expLen, err);
  CheckErr(err, "Flate.ExpandFile exact max");
  IF n # expLen THEN Fail("Flate.ExpandFile count mismatch") END;
  n := Flate.ExpandFile(
    Files.Join(outDir, "flate_py.zlib"),
    Files.Join(outDir, "flate_too_big.txt"), expLen - 1, err);
  IF err = NIL THEN
    Fail("Flate.ExpandFile did not reject exceeding max")
  END;
  IF Files.Exists(Files.Join(outDir, "flate_too_big.txt")) THEN
    Fail("Flate.ExpandFile left dst on error")
  END;

  (* d) Arc zip *)
  w := Arc.Create(Files.Join(outDir, "arc_ob.zip"), err);
  CheckErr(err, "Arc.Create");
  buf[0] := 65; buf[1] := 66; buf[2] := 67; buf[3] := 68;
  CheckErr(Arc.AddBlock(w, "stored.bin", buf, 4, TRUE),
    "Arc.AddBlock stored");
  CheckErr(Arc.AddFile(
    w, "sub/deflated.txt", Files.Join(outDir, "flate_src.txt"),
    FALSE, 1700000000), "Arc.AddFile deflated");
  CheckErr(Arc.Close(w), "Arc.Close");

  r := Arc.Open(Files.Join(outDir, "arc_py.zip"), err);
  CheckErr(err, "Arc.Open arc_py.zip");
  IF Arc.Count(r) # 2 THEN Fail("Arc.Count mismatch") END;
  IF Arc.Name(r, 0) # "hello.txt" THEN Fail("Arc.Name mismatch") END;
  IF Arc.Size(r, 0) # 25 THEN Fail("Arc.Size mismatch") END;
  i := Arc.Find(r, "hello.txt");
  IF i < 0 THEN Fail("Arc.Find hello.txt failed") END;
  CheckErr(Arc.Extract(
    r, i, Files.Join(outDir, "arc_py_extracted.txt")),
    "Arc.Extract");
  i := Arc.Find(r, "sub/data.bin");
  IF i < 0 THEN Fail("Arc.Find sub/data.bin failed") END;
  ent := Arc.OpenEntry(r, i, err);
  CheckErr(err, "Arc.OpenEntry");
  b := Strings.NewBuilder();
  REPEAT
    CheckErr(Arc.ReadBlock(ent, buf, n), "Arc.ReadBlock");
    IF n > 0 THEN Strings.Add(b, Strings.FromBytes(buf, n)) END
  UNTIL n = 0;
  CheckErr(Arc.CloseEntry(ent), "Arc.CloseEntry");
  CheckErr(Arc.CloseReader(r), "Arc.CloseReader");
  CheckErr(Files.WriteText(
    Files.Join(outDir, "arc_py_streamed.txt"), Strings.Text(b)),
    "write arc_py_streamed");

  r := Arc.Open(Files.Join(outDir, "arc_trunc.zip"), err);
  IF err = NIL THEN
    ok := (Arc.CloseReader(r) = NIL);
    Fail("Arc.Open did not reject truncated zip")
  END;
  r := Arc.Open(Files.Join(outDir, "arc_badcrc.zip"), err);
  IF err = NIL THEN
    ent := Arc.OpenEntry(r, 0, err);
    IF err = NIL THEN
      REPEAT
        err := Arc.ReadBlock(ent, buf, n)
      UNTIL (n = 0) OR (err # NIL);
      IF err = NIL THEN
        err := Arc.CloseEntry(ent)
      ELSE
        ok := (Arc.CloseEntry(ent) = NIL)
      END;
      IF err = NIL THEN Fail("Arc did not reject corrupt CRC") END
    END;
    ok := (Arc.CloseReader(r) = NIL)
  END;

  (* e) Time.Format(ts, Time.CommitLayout()) *)
  tsStr := Files.ReadText(Files.Join(outDir, "ts_in.txt"), err);
  CheckErr(err, "read ts_in.txt");
  lst := Strings.Split(tsStr, CharStr(0AX));
  b := Strings.NewBuilder();
  FOR k := 0 TO Strings.Count(lst) - 1 DO
    s := Strings.TrimSpace(Strings.Item(lst, k));
    IF s # "" THEN
      ts := Strings.StrToInt(s, err);
      CheckErr(err, "StrToInt ts");
      Strings.Add(b, Time.Format(ts, Time.CommitLayout()));
      Strings.AddChar(b, 0AX)
    END
  END;
  CheckErr(Files.WriteText(
    Files.Join(outDir, "time_out.txt"), Strings.Text(b)),
    "write time_out");

  (* f) Regexp.Match *)
  lines := Files.ReadText(Files.Join(outDir, "match_in.txt"), err);
  CheckErr(err, "read match_in.txt");
  lst := Strings.Split(lines, CharStr(0AX));
  b := Strings.NewBuilder();
  FOR k := 0 TO Strings.Count(lst) - 1 DO
    s := Strings.Trim(Strings.Item(lst, k), CharStr(0DX));
    IF s # "" THEN
      i := Strings.Find(s, CharStr(09X), 0);
      IF i < 0 THEN Fail("bad match_in line") END;
      pat := Strings.Slice(s, 0, i);
      nm := Strings.Slice(s, i + 1, LEN(s));
      IF Regexp.Match(pat, nm) THEN
        Strings.Add(b, "1")
      ELSE
        Strings.Add(b, "0")
      END;
      Strings.AddChar(b, 0AX)
    END
  END;
  CheckErr(Files.WriteText(
    Files.Join(outDir, "match_out.txt"), Strings.Text(b)),
    "write match_out");

  Out.String("PROBE OK"); Out.Ln
END RunProbe;

BEGIN
  IF Os.ArgCount() < 1 THEN
    Fail("need dir arg")
  END;
  RunProbe(Os.Arg(1))
END Probe.
"""


@unittest.skipUnless(
    Path(CFG.OGO).is_file() and Path(CFG.GO).is_file(),
    "OGO or GO missing")
class Runtime(unittest.TestCase):
    _tmp = None
    _gosrc = None
    _built = None
    _probed = False
    _work = None
    _flate_payload = None
    _timestamps = None
    _match_cases = None

    @classmethod
    def _reset(cls):
        cls._gosrc = None
        cls._built = {}
        cls._probed = False
        cls._work = None
        cls._flate_payload = None
        cls._timestamps = None
        cls._match_cases = None

    @classmethod
    def setUpClass(cls):
        cls._reset()
        cls._tmp = tempfile.TemporaryDirectory()
        cls._dir = Path(cls._tmp.name)

    @classmethod
    def tearDownClass(cls):
        if cls._tmp is not None:
            cls._tmp.cleanup()
            cls._tmp = None
        cls._reset()

    def _build_target(self, folder, goos, goarch, suffix):
        if folder in self._built:
            return self._built[folder]
        mod = self._dir / "Probe.MOD"
        if not mod.is_file():
            mod.write_bytes(
                _PROBE_MOD.replace("\n", "\r\n").encode("utf-8"))
        out = self._dir / "bin" / folder / ("probe" + suffix)
        out.parent.mkdir(parents=True, exist_ok=True)
        env = CFG.go_env()
        go_dir = str(Path(CFG.GO).parent)
        env["PATH"] = go_dir + os.pathsep + env.get("PATH", "")
        r = run(CFG.OGO, "build", mod, "-o", out,
                "-GOOS", goos, "-GOARCH", goarch,
                "-CGO_ENABLED", "0", env=env, timeout=120)
        self.assertEqual(r.returncode, 0, _out(r))
        self.assertTrue(out.is_file(), f"missing built binary {out}")
        self._built[folder] = out
        return out

    def _run_probe(self):
        if self._probed:
            return self._work
        host_goos = {
            "win32": "windows",
            "darwin": "darwin",
            "linux": "linux",
        }.get(sys.platform)
        matches = [t for t in CFG.TARGETS if t[1] == host_goos]
        if not matches:
            self.skipTest(f"no target for host {sys.platform}")
        exe = self._build_target(*matches[0])
        work = self._dir / "work"
        work.mkdir(parents=True, exist_ok=True)

        flate_payload = (
            b"Python -> Oberon zlib test " + b"0123456789ABCDEF" * 20)
        (work / "flate_py.zlib").write_bytes(
            zlib.compress(flate_payload, 6))

        with zipfile.ZipFile(work / "arc_py.zip", "w") as z:
            z.writestr("hello.txt", b"hello from python zipfile",
                       compress_type=zipfile.ZIP_STORED)
            z.writestr("sub/data.bin", b"deflated payload " * 100,
                       compress_type=zipfile.ZIP_DEFLATED)

        raw_zip = (work / "arc_py.zip").read_bytes()
        (work / "arc_trunc.zip").write_bytes(
            raw_zip[:len(raw_zip) // 2])

        with zipfile.ZipFile(work / "arc_badcrc.zip", "w") as z:
            z.writestr("bad.txt", b"abcdefghij1234567890",
                       compress_type=zipfile.ZIP_STORED)
        bad = bytearray((work / "arc_badcrc.zip").read_bytes())
        pos = bad.find(b"abcdefghij1234567890")
        self.assertGreaterEqual(pos, 0)
        bad[pos] ^= 0xFF
        (work / "arc_badcrc.zip").write_bytes(bytes(bad))

        timestamps = [int(time.time()), 1700000000, 1720000000]
        (work / "ts_in.txt").write_text(
            "\n".join(str(t) for t in timestamps) + "\n", encoding="utf-8")

        match_cases = [
            ("*", ""),
            ("*", "a/b/c"),
            ("a/*", "a/b/c"),
            ("a/*/c", "a/x/y/c"),
            ("a/*/c", "a/x/y/d"),
            ("*.py", "dir/sub/file.py"),
            ("*.py", "dir/sub/file.pyc"),
            ("a?c", "abc"),
            ("a?c", "a/c"),
            ("a?c", "abbc"),
            ("?", "\u0436"),
            ("?", "\U0001f600"),
            ("[a-z]", "m"),
            ("[a-z]", "a"),
            ("[a-z]", "z"),
            ("[a-z]", "M"),
            ("[a-z]", "0"),
            ("[!a-z]", "M"),
            ("[!a-z]", "/"),
            ("[!a-z]", "m"),
            ("[]a]", "]"),
            ("[]a]", "a"),
            ("[]a]", "b"),
            ("[abc", "[abc"),
            ("[!]", "[!]"),
            ("src/[a-z]*/[0-9]?.MOD", "src/core/1a.MOD"),
            ("src/[a-z]*/[0-9]?.MOD", "src/core/a1.MOD"),
        ]
        (work / "match_in.txt").write_text(
            "\n".join(f"{p}\t{n}" for p, n in match_cases) + "\n",
            encoding="utf-8")

        r = run(exe, work)
        self.assertEqual(
            (r.returncode, lines(r.stdout), lines(r.stderr)),
            (0, b"PROBE OK\n", b""))

        cls = type(self)
        cls._work = work
        cls._flate_payload = flate_payload
        cls._timestamps = timestamps
        cls._match_cases = match_cases
        cls._probed = True
        return work

    def test_cross_compile(self):
        for target in CFG.TARGETS:
            with self.subTest(target=target[0]):
                self._build_target(*target)

    def test_json(self):
        work = self._run_probe()
        s_cyr_emo = "\u041f\u0440\u0438\u0432\u0435\u0442 \U0001f600"
        tree_py = {
            "z_ctrl": (
                f"ascii {s_cyr_emo}\"\\<>&/"
                "\x00\x08\x0c\r\x1f\n\t"),
            "a_text": s_cyr_emo,
            "b_nested": {"k2": "<>&/", "k1": "\U0001f600\x00\x1f"},
            "\U0001f600": "emoji-key",
            "\u041f\u0440\u0438\u0432\u0435\u0442": "cyr-key",
            "m_arr": [1, True, None, s_cyr_emo],
        }
        self.assertEqual(
            (work / "json_0.txt").read_bytes(),
            json.dumps(tree_py, sort_keys=True).encode("utf-8"))

        commit_py = {
            "tree": "0123456789abcdef",
            "parent": None,
            "author": s_cyr_emo,
            "timestamp": 1735241234,
            "message": "msg: " + s_cyr_emo + "\nline2",
        }
        self.assertEqual(
            (work / "json_1.txt").read_bytes(),
            json.dumps(commit_py, ensure_ascii=False).encode("utf-8"))

        idx_py = {
            "a/b.py": [
                123456,
                1735241234567890123,
                hashlib.sha256(b"index-blob").hexdigest(),
            ],
        }
        self.assertEqual(
            (work / "json_2.txt").read_bytes(),
            json.dumps(idx_py, separators=(",", ":")).encode("utf-8"))

        cfg_py = {
            "remote": "https://example.com/repo",
            "verify": True,
            "empty_obj": {},
            "empty_arr": [],
            "ignore": ["*.tmp", "build/"],
        }
        self.assertEqual(
            (work / "json_3.txt").read_bytes(),
            json.dumps(cfg_py, indent=2).encode("utf-8"))

        rebase_py = {
            "onto": "deadbeef",
            "head": "cafebabe",
            "step": 2,
            "active": False,
        }
        self.assertEqual(
            (work / "json_def.txt").read_bytes(),
            json.dumps(rebase_py).encode("utf-8"))

    def test_hash(self):
        work = self._run_probe()
        got = (work / "hash.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(got, [
            hashlib.sha256(b"hello world\x00").hexdigest(),
            hashlib.sha256(b"hello world\x00!").hexdigest(),
        ])

    def test_flate(self):
        work = self._run_probe()
        src = (work / "flate_src.txt").read_bytes()
        self.assertEqual(
            zlib.decompress((work / "flate_ob.zlib").read_bytes()), src)
        self.assertEqual(
            zlib.decompress((work / "flate_ob_file.zlib").read_bytes()), src)
        self.assertEqual(
            (work / "flate_py_exp.txt").read_bytes(), self._flate_payload)
        self.assertEqual(
            (work / "flate_py_exp_file.txt").read_bytes(),
            self._flate_payload)

    def test_arc(self):
        work = self._run_probe()
        src = (work / "flate_src.txt").read_bytes()
        with zipfile.ZipFile(work / "arc_ob.zip", "r") as z:
            self.assertIsNone(z.testzip())
            infos = z.infolist()
            self.assertEqual(
                [i.filename for i in infos],
                ["stored.bin", "sub/deflated.txt"])
            self.assertEqual(infos[0].compress_type, zipfile.ZIP_STORED)
            self.assertEqual(infos[1].compress_type, zipfile.ZIP_DEFLATED)
            self.assertEqual(z.read("stored.bin"), b"ABCD")
            self.assertEqual(z.read("sub/deflated.txt"), src)

        self.assertEqual(
            (work / "arc_py_extracted.txt").read_bytes(),
            b"hello from python zipfile")
        self.assertEqual(
            (work / "arc_py_streamed.txt").read_bytes(),
            b"deflated payload " * 100)

    def test_time(self):
        work = self._run_probe()
        got = (work / "time_out.txt").read_text(
            encoding="utf-8").splitlines()
        exp = [
            datetime.datetime.fromtimestamp(t).astimezone().strftime(
                "%Y-%m-%d %H:%M:%S %z")
            for t in self._timestamps
        ]
        self.assertEqual(got, exp)

    def test_regexp_match(self):
        work = self._run_probe()
        got = [
            line == "1"
            for line in (work / "match_out.txt").read_text(
                encoding="utf-8").splitlines()
        ]
        exp = [
            fnmatch.fnmatchcase(name, pat)
            for pat, name in self._match_cases
        ]
        self.assertEqual(got, exp)


_CORE_MOD = """MODULE CoreTest;

IMPORT Files, GO, Hash, Json, Os, Regexp, Strings, Time, Utf8,
  Vcfg, Vcol, Vdiff, Vmerge, Vnet, Vpack, Vprog, Vrebase, Vscan,
  Vsig, Vstore, Vvalid, Vwork, Vfetch;

VAR
  cmd: STRING;

PROCEDURE Fail(msg: STRING);
BEGIN
  Os.WriteStderr("CORE FAIL: " + msg);
  Os.WriteStderr(0AX);
  Os.Exit(1)
END Fail;

PROCEDURE CheckErr(err: GO.Error; ctx: STRING);
BEGIN
  IF err # NIL THEN Fail(ctx + ": " + GO.Text(err)) END
END CheckErr;

PROCEDURE Must(cond: BOOLEAN; msg: STRING);
BEGIN
  IF ~cond THEN Fail(msg) END
END Must;

PROCEDURE Chdir(dir: STRING);
BEGIN
  CheckErr(Files.Chdir(dir), "Chdir")
END Chdir;

PROCEDURE TestVcol;
VAR m, m2: Vcol.Map; i, sz, mt, cnt: INTEGER;
  k, v, sha: STRING; lst: Vcol.StrList; c: Vcol.Cursor;
  buf: Vcol.IoBuf; ok: BOOLEAN;
BEGIN
  buf := Vcol.NewBuf();
  Must(LEN(buf.b) = 65536, "IoBuf len");
  m := Vcol.NewMap();
  FOR i := 0 TO 2499 DO
    k := "k" + Strings.IntToStr(i);
    Vcol.Put(m, k, "v" + Strings.IntToStr(i))
  END;
  Must(Vcol.MapLen(m) = 2500, "MapLen 2500");
  FOR i := 0 TO 2499 DO
    k := "k" + Strings.IntToStr(i);
    Must(Vcol.Has(m, k), "Has " + k);
    Must(Vcol.Get(m, k, v) & (v = "v" + Strings.IntToStr(i)),
      "Get " + k)
  END;
  Must(Vcol.GetOr(m, "missing", "def") = "def", "GetOr");
  FOR i := 0 TO 499 DO
    k := "k" + Strings.IntToStr(i * 4);
    Must(Vcol.Delete(m, k), "Delete " + k);
    Must(~Vcol.Has(m, k), "Deleted Has")
  END;
  Must(~Vcol.Delete(m, "nonexistent"), "Delete missing");
  Must(Vcol.MapLen(m) = 2000, "MapLen 2000");
  FOR i := 2500 TO 2799 DO
    k := "k" + Strings.IntToStr(i);
    Vcol.Put(m, k, "v" + Strings.IntToStr(i))
  END;
  Must(Vcol.MapLen(m) = 2300, "MapLen 2300");
  cnt := 0;
  IF Vcol.First(m, c) THEN
    REPEAT INC(cnt) UNTIL ~Vcol.Next(c)
  END;
  Must(cnt = 2300, "Cursor count");
  lst := Vcol.SortedKeys(m);
  Must(Vcol.ListLen(lst) = 2300, "SortedKeys len");
  FOR i := 1 TO Vcol.ListLen(lst) - 1 DO
    Must(Vcol.ListGet(lst, i - 1) < Vcol.ListGet(lst, i),
      "SortedKeys order")
  END;
  Vcol.PutInt(m, "intk", 42);
  Must(Vcol.GetInt(m, "intk", sz) & (sz = 42), "GetInt");
  m := Vcol.NewMap();
  m2 := Vcol.NewMap();
  Vcol.PutStat(m, "a/b", "abc", 10, 999);
  Vcol.PutStat(m, "c", "def", 20, 888);
  Vcol.PutStat(m2, "c", "def", 20, 888);
  Vcol.PutStat(m2, "a/b", "abc", 10, 999);
  Must(Vcol.EqualStat(m, m2), "EqualStat true");
  Vcol.PutStat(m2, "c", "def", 21, 888);
  Must(~Vcol.EqualStat(m, m2), "EqualStat diff size");
  Must(Vcol.GetStat(m, "a/b", sha, sz, mt) &
    (sha = "abc") & (sz = 10) & (mt = 999), "GetStat");
  lst := Vcol.NewList();
  Vcol.ListAdd(lst, "a");
  Vcol.ListAdd(lst, "a/b/c");
  Vcol.ListAdd(lst, "b/c");
  Vcol.ListAdd(lst, "a/b");
  Vcol.SortDepthDesc(lst);
  Must((Vcol.ListGet(lst, 0) = "a/b/c") &
    (Vcol.ListGet(lst, 1) = "a/b") &
    (Vcol.ListGet(lst, 2) = "b/c") &
    (Vcol.ListGet(lst, 3) = "a"), "SortDepthDesc");
  Vcol.PrintLn("VCOL OK")
END TestVcol;

PROCEDURE TestVvalid(dir: STRING);
VAR sha, badSha, data, s1, s2: STRING; m: Vcol.Map;
  f: Files.File; err: GO.Error; tooBig, tooLarge: BOOLEAN;
  dataLen, crc, used: INTEGER;
  b: Vvalid.Budget; n: INTEGER;
BEGIN
  sha := Hash.Sha256Hex("hello valid");
  Must(Vvalid.IsSha(sha), "IsSha good");
  Must(~Vvalid.IsSha(Strings.Upper(sha)), "IsSha upper");
  Must(~Vvalid.IsSha(Strings.Slice(sha, 0, 63)), "IsSha 63");
  badSha := Strings.Slice(sha, 0, 63) + "g";
  Must(~Vvalid.IsSha(badSha), "IsSha g");

  Must(Vvalid.IsSafeRepoName("my_repo-1.2"), "repo good");
  Must(~Vvalid.IsSafeRepoName("repo"), "repo reserved");
  Must(~Vvalid.IsSafeRepoName("Repo"), "repo reserved case");
  Must(~Vvalid.IsSafeRepoName("blob"), "blob reserved");
  Must(~Vvalid.IsSafeRepoName("history"), "history reserved");
  Must(~Vvalid.IsSafeRepoName("snapshot"), "snap reserved");
  Must(~Vvalid.IsSafeRepoName("commit"), "commit reserved");
  Must(~Vvalid.IsSafeRepoName("a..b"), "repo ..");
  Must(~Vvalid.IsSafeRepoName("-bad"), "repo -bad");
  Must(~Vvalid.IsSafeRepoName(""), "repo empty");

  Must(Vvalid.IsSafePath("src/main.c"), "path good");
  Must(Vvalid.IsSafePath("dir/con2/file.txt"), "con2 good");
  Must(~Vvalid.IsSafePath(""), "path empty");
  Must(~Vvalid.IsSafePath("/abs"), "path /");
  Must(~Vvalid.IsSafePath(".myvcs/HEAD"), "path .myvcs");
  Must(~Vvalid.IsSafePath(".MYVCS/x"), "path .MYVCS");
  Must(~Vvalid.IsSafePath("MYVCS~1/x"), "path MYVCS~1");
  Must(~Vvalid.IsSafePath("myvcs~12"), "path myvcs~12");
  Must(~Vvalid.IsSafePath("a//b"), "path //");
  Must(~Vvalid.IsSafePath("a/./b"), "path /./");
  Must(~Vvalid.IsSafePath("a/../b"), "path /../");
  Must(~Vvalid.IsSafePath("con"), "path con");
  Must(~Vvalid.IsSafePath("CON.txt"), "path CON.txt");
  Must(~Vvalid.IsSafePath("lpt1.log"), "path lpt1");
  Must(~Vvalid.IsSafePath("com9"), "path com9");
  Must(~Vvalid.IsSafePath("a."), "path dot");
  Must(~Vvalid.IsSafePath("a "), "path space");
  Must(~Vvalid.IsSafePath("a<b"), "path <");
  Must(~Vvalid.IsSafePath("a:b"), "path :");
  s1 := "a"; s1 := s1 + 5CX + "b";
  Must(~Vvalid.IsSafePath(s1), "path backslash");
  s1 := "a"; s1 := s1 + 01X + "b";
  Must(~Vvalid.IsSafePath(s1), "path ctrl");

  m := Vcol.NewMap();
  Vcol.Put(m, "a/b.txt", sha);
  Must(Vvalid.TreeProblem(m, TRUE) = "", "tree valid");
  Vcol.Put(m, "A/B.txt", sha);
  Must(Vvalid.TreeProblem(m, TRUE) # "", "tree case clash");
  Must(Vvalid.TreeProblem(m, FALSE) = "", "tree no fold");
  m := Vcol.NewMap();
  Vcol.Put(m, "a", sha);
  Vcol.Put(m, "a/b", sha);
  Must(Vvalid.TreeProblem(m, TRUE) # "", "tree file/dir");

  f := Files.Open(Files.Join(dir, "ok.zlib"), err);
  CheckErr(err, "open ok.zlib");
  Must(Vvalid.StreamOk(sha, f), "StreamOk good");
  CheckErr(Files.Close(f), "close ok");

  f := Files.Open(Files.Join(dir, "ok.zlib"), err);
  CheckErr(err, "open ok.zlib 2");
  Must(~Vvalid.StreamOk(Hash.Sha256Hex("other"), f),
    "StreamOk wrong sha");
  CheckErr(Files.Close(f), "close ok 2");

  f := Files.Open(Files.Join(dir, "bad.zlib"), err);
  CheckErr(err, "open bad.zlib");
  Must(~Vvalid.StreamOk(sha, f), "StreamOk bad");
  CheckErr(Files.Close(f), "close bad");

  f := Files.Open(Files.Join(dir, "trunc.zlib"), err);
  CheckErr(err, "open trunc.zlib");
  Must(~Vvalid.StreamOk(sha, f), "StreamOk trunc");
  CheckErr(Files.Close(f), "close trunc");

  f := Files.Open(Files.Join(dir, "ok.zlib"), err);
  CheckErr(err, "open ok.zlib budget");
  Vvalid.BudgetInit(b, 11);
  Must(Vvalid.VerifyFile(sha, f, b, TRUE, tooLarge, dataLen,
    crc, used) & ~tooLarge & (dataLen = 11), "Budget exact");
  CheckErr(Files.Close(f), "close ok budget");

  f := Files.Open(Files.Join(dir, "ok.zlib"), err);
  CheckErr(err, "open ok.zlib budget 2");
  Vvalid.BudgetInit(b, 10);
  Must(~Vvalid.VerifyFile(sha, f, b, TRUE, tooLarge, dataLen,
    crc, used) & tooLarge, "Budget over");
  CheckErr(Files.Close(f), "close ok budget 2");

  f := Files.Open(Files.Join(dir, "ok.zlib"), err);
  CheckErr(err, "open ok.zlib readsmall");
  Vvalid.ReadSmallFile(f, 11, data, tooBig, err);
  CheckErr(err, "ReadSmallFile exact");
  Must(~tooBig & (data = "hello valid"), "ReadSmall exact");
  CheckErr(Files.Close(f), "close rs");

  f := Files.Open(Files.Join(dir, "ok.zlib"), err);
  CheckErr(err, "open ok.zlib readsmall 2");
  Vvalid.ReadSmallFile(f, 5, data, tooBig, err);
  CheckErr(err, "ReadSmallFile over");
  Must(tooBig & (data = "hello"), "ReadSmall over");
  CheckErr(Files.Close(f), "close rs 2");

  f := Files.Open(Files.Join(dir, "ok.zlib"), err);
  CheckErr(err, "open ok.zlib size");
  n := Vvalid.UnpackedSize(f, err);
  CheckErr(err, "UnpackedSize");
  Must(n = 11, "UnpackedSize 11");
  CheckErr(Files.Close(f), "close size");

  Vcol.PrintLn("VVALID OK")
END TestVvalid;

PROCEDURE PackLoadCommit(ctx: Vpack.Ctx; sha: STRING;
  VAR treeSha, parentSha: STRING): BOOLEAN;
VAR c: Vstore.Commit; ok: BOOLEAN;
BEGIN
  ok := Vstore.LoadCommit(sha, c);
  IF ok THEN treeSha := c.tree; parentSha := c.parent
  ELSE treeSha := ""; parentSha := ""
  END;
  RETURN ok
END PackLoadCommit;

PROCEDURE PackLoadTree(ctx: Vpack.Ctx; sha: STRING): Vcol.Map;
  RETURN Vstore.LoadTree(sha)
END PackLoadTree;

PROCEDURE TestVpack(dir, head, haveCsv: STRING);
VAR have, objs: Vcol.Map; lst: Strings.List; i: INTEGER;
  s, base: STRING; sl: Vcol.StrList;
BEGIN
  Chdir(dir);
  have := Vcol.NewMap();
  IF haveCsv # "" THEN
    lst := Strings.Split(haveCsv, ",");
    FOR i := 0 TO Strings.Count(lst) - 1 DO
      s := Strings.Item(lst, i);
      IF s # "" THEN Vcol.PutSet(have, s) END
    END
  END;
  Vpack.ObjectsSince(NIL, PackLoadCommit, PackLoadTree,
    head, have, objs, base);
  Vcol.PrintLn("BASE=" + base);
  sl := Vcol.SortedKeys(objs);
  FOR i := 0 TO Vcol.ListLen(sl) - 1 DO
    Vcol.PrintLn(Vcol.ListGet(sl, i))
  END
END TestVpack;

PROCEDURE BuildSpecialStr(): STRING;
VAR b: Strings.Builder;
BEGIN
  b := Strings.NewBuilder();
  Strings.Add(b, "a ");
  Strings.AddChar(b, CHR(0D0H)); Strings.AddChar(b, CHR(09FH));
  Strings.AddChar(b, CHR(0D1H)); Strings.AddChar(b, CHR(080H));
  Strings.AddChar(b, CHR(0D0H)); Strings.AddChar(b, CHR(0B8H));
  Strings.AddChar(b, CHR(0D0H)); Strings.AddChar(b, CHR(0B2H));
  Strings.AddChar(b, CHR(0D0H)); Strings.AddChar(b, CHR(0B5H));
  Strings.AddChar(b, CHR(0D1H)); Strings.AddChar(b, CHR(082H));
  Strings.Add(b, " ");
  Strings.AddChar(b, CHR(0F0H)); Strings.AddChar(b, CHR(09FH));
  Strings.AddChar(b, CHR(098H)); Strings.AddChar(b, CHR(080H));
  Strings.AddChar(b, 7FX);
  Strings.AddChar(b, 0AX);
  Strings.Add(b, "<>&/");
  RETURN Strings.Text(b)
END BuildSpecialStr;

PROCEDURE TestVstoreWrite(dir: STRING);
VAR bsha, bsha2, tsha, csha, special, path1: STRING;
  tree: Vcol.Map; c: Vstore.Commit; err: GO.Error;
BEGIN
  Chdir(dir);
  special := BuildSpecialStr();
  bsha := Vstore.HashAndStore(special);
  CheckErr(Files.WriteText("src.bin", special), "write src");
  bsha2 := Vstore.StoreFile("src.bin", err);
  CheckErr(err, "StoreFile");
  Must(bsha = bsha2, "HashAndStore = StoreFile");
  tree := Vcol.NewMap();
  path1 := "dir/f_" + Strings.Slice(special, 2, 14) + ".txt";
  Vcol.Put(tree, path1, bsha);
  path1 := "ctrl_"; path1 := path1 + 01X;
  Vcol.Put(tree, path1, bsha);
  path1 := "del";
  path1 := path1 + 7FX + ".txt";
  Vcol.Put(tree, path1, bsha);
  tsha := Vstore.StoreTree(tree);
  c.tree := tsha;
  c.parent := "";
  c.author := "tester";
  c.timestamp := "2026-12-26 20:00:00 +0000";
  c.message := "msg " + special;
  csha := Vstore.StoreCommit(c);
  CheckErr(Vstore.AtomicWriteText(Vstore.HeadFile, csha),
    "write HEAD");
  Vstore.SyncObjects(TRUE);
  Vcol.PrintLn(csha);
  Vcol.PrintLn(tsha);
  Vcol.PrintLn(bsha)
END TestVstoreWrite;

PROCEDURE TestVstoreRead(dir, csha, outFile: STRING);
VAR c: Vstore.Commit; tree: Vcol.Map; keys: Vcol.StrList;
  sha: STRING; corrupt, ok: BOOLEAN; err: GO.Error;
BEGIN
  Chdir(dir);
  Must(Vstore.LoadCommit(csha, c), "LoadCommit");
  Must(Vstore.VerifyObject(csha), "VerifyObject commit");
  Must(Vstore.VerifyObject(c.tree), "VerifyObject tree");
  tree := Vstore.LoadTree(c.tree);
  Must(tree # NIL, "LoadTree");
  keys := Vcol.SortedKeys(tree);
  Must(Vcol.ListLen(keys) >= 1, "tree non-empty");
  ok := Vcol.Get(tree, Vcol.ListGet(keys, 0), sha);
  Vstore.CheckoutObject(sha, outFile, corrupt, err);
  CheckErr(err, "CheckoutObject");
  Must(~corrupt, "CheckoutObject not corrupt");
  Vcol.PrintLn(c.tree);
  Vcol.PrintLn(c.parent);
  Vcol.PrintLn(c.author);
  Vcol.PrintLn(c.timestamp);
  Vcol.PrintLn(c.message);
  Vcol.PrintLn(Strings.IntToStr(Vcol.MapLen(tree)))
END TestVstoreRead;

PROCEDURE TestVstorePrefix(dir, prefix: STRING);
BEGIN
  Chdir(dir);
  Vcol.PrintLn(Vstore.ResolveCommitPrefix(prefix))
END TestVstorePrefix;

PROCEDURE TestVstoreMigrate(dir: STRING);
BEGIN
  Chdir(dir);
  Vcol.PrintLn(Strings.IntToStr(Vstore.MigrateObjects()))
END TestVstoreMigrate;

PROCEDURE TestVstoreUnsynced(dir: STRING);
BEGIN
  Chdir(dir);
  Vcol.PrintLn(Strings.IntToStr(Vstore.CheckUnsynced()))
END TestVstoreUnsynced;

PROCEDURE TestVstoreLock(dir, readyFile: STRING);
VAR line: STRING; ok: BOOLEAN;
BEGIN
  Chdir(dir);
  IF Vstore.LockRepo() THEN
    Vcol.PrintLn("LOCKED");
    IF readyFile # "" THEN
      CheckErr(Files.WriteText(readyFile, "ok"), "ready");
      ok := Os.ReadLine(line)
    END
  ELSE
    Vcol.PrintLn("BUSY")
  END
END TestVstoreLock;

PROCEDURE TestVcfgWrite(dir: STRING);
VAR cfg: Json.Node;
BEGIN
  Chdir(dir);
  cfg := Json.NewObj();
  Json.Set(cfg, "remote", Json.NewStr("http://127.0.0.1:9999/r"));
  Json.Set(cfg, "token", Json.NewStr("sec_tok_123"));
  Json.Set(cfg, "user", Json.NewStr("ob_user"));
  Vcfg.SaveConfig(cfg);
  Vstore.SyncObjects(FALSE);
  Vcol.PrintLn("VCFG WRITE OK")
END TestVcfgWrite;

PROCEDURE TestVcfgRead(dir: STRING);
BEGIN
  Chdir(dir);
  Vcol.PrintLn(Vcfg.GetRemote());
  Vcol.PrintLn(Vcfg.Token(Vcfg.GetRemote()));
  Vcol.PrintLn(Vcfg.GetUser())
END TestVcfgRead;

PROCEDURE TestVscan(dir, storeFlag: STRING);
VAR res: Vcol.Map; err: GO.Error; keys: Vcol.StrList;
  i: INTEGER; k, v: STRING; ok: BOOLEAN;
BEGIN
  Chdir(dir);
  res := Vscan.ScanWorkspace(storeFlag = "1", err);
  CheckErr(err, "ScanWorkspace");
  Vstore.SyncObjects(FALSE);
  keys := Vcol.SortedKeys(res);
  FOR i := 0 TO Vcol.ListLen(keys) - 1 DO
    k := Vcol.ListGet(keys, i);
    ok := Vcol.Get(res, k, v);
    Vcol.PrintLn(k + "=" + v)
  END
END TestVscan;

PROCEDURE TestVworkMat(dir, tsha, head, hasH, ow: STRING);
VAR tree: Vcol.Map;
BEGIN
  Chdir(dir);
  tree := Vstore.LoadTree(tsha);
  Must(tree # NIL, "LoadTree mat");
  Vwork.Materialize(tree, head, hasH = "1", NIL, ow = "1");
  Vstore.SyncObjects(FALSE);
  Vcol.PrintLn("MAT OK")
END TestVworkMat;

PROCEDURE TestVworkResume(dir: STRING);
BEGIN
  Chdir(dir);
  Vwork.ResumeMaterialize();
  Vstore.SyncObjects(FALSE);
  Vcol.PrintLn("RESUME OK")
END TestVworkResume;

PROCEDURE TestVnetPull(dir, remote: STRING);
VAR rhead, body: STRING; objs, tree: Vcol.Map;
  status: INTEGER; err: GO.Error; wanted: Vcol.StrList;
  ok: BOOLEAN;
BEGIN
  Chdir(dir);
  Vnet.RemoteInfo(remote, FALSE, rhead, objs, status, body, err);
  CheckErr(err, "RemoteInfo");
  Must(status = 200, "RemoteInfo status");
  Vnet.ToPull(remote, rhead, wanted, status, body, err);
  CheckErr(err, "ToPull");
  Must(status = 200, "ToPull status");
  Vfetch.FetchObjects(remote, wanted, status, body, err);
  CheckErr(err, "FetchObjects");
  Must(status = 200, "FetchObjects status");
  tree := Vstore.CommitTree(rhead, ok);
  Must(ok, "CommitTree pulled");
  Vwork.Materialize(tree, rhead, TRUE, NIL, TRUE);
  Vstore.SyncObjects(TRUE);
  Vcol.PrintLn("PULLED " + rhead + " " +
    Strings.IntToStr(Vcol.ListLen(wanted)))
END TestVnetPull;

PROCEDURE TestVnetToPush(dir, remote, head, rhead: STRING);
VAR missing: Vcol.StrList; ok: BOOLEAN;
  status, i: INTEGER; body: STRING; err: GO.Error;
BEGIN
  Chdir(dir);
  Vnet.ToPush(remote, head, rhead, missing, ok, status,
    body, err);
  CheckErr(err, "ToPush");
  Must(ok & (status = 200), "ToPush ok");
  FOR i := 0 TO Vcol.ListLen(missing) - 1 DO
    Vcol.PrintLn(Vcol.ListGet(missing, i))
  END
END TestVnetToPush;

PROCEDURE TestVstoreCheckoutCorrupt(dir, sha, target: STRING);
VAR corrupt: BOOLEAN; err: GO.Error;
BEGIN
  Chdir(dir);
  Vstore.CheckoutObject(sha, target, corrupt, err);
  Must(corrupt & (err = NIL), "expected corrupt=TRUE err=NIL");
  Vcol.PrintLn("CORRUPT OK")
END TestVstoreCheckoutCorrupt;

PROCEDURE TestVscanFnmatch;
BEGIN
  Must(Regexp.Match("[!a-z]", "M"), "fnmatch [!a-z] M");
  Must(~Regexp.Match("[!a-z]", "m"), "fnmatch [!a-z] m");
  Must(Regexp.Match("*.py", "dir/sub/file.py"), "fnmatch *.py");
  Must(~Regexp.Match("*.py", "dir/sub/file.pyc"), "fnmatch !pyc");
  Must(Regexp.Match("a?c", "abc"), "fnmatch a?c");
  Must(~Regexp.Match("a?c", "abbc"), "fnmatch !a?c");
  Must(Regexp.Match("docs/*/out", "docs/a/b/out"), "fnmatch /");
  Must(Regexp.Match("[]a]", "]"), "fnmatch []a] ]");
  Must(Regexp.Match("[abc", "[abc"), "fnmatch [abc");
  Vcol.PrintLn("FNMATCH OK")
END TestVscanFnmatch;

PROCEDURE TestVnetFetchDup(dir, remote, sha1, sha2: STRING);
VAR w: Vcol.StrList; status: INTEGER; body: STRING; err: GO.Error;
BEGIN
  Chdir(dir);
  w := Vcol.NewList();
  Vcol.ListAdd(w, sha1);
  Vcol.ListAdd(w, sha1);
  Vcol.ListAdd(w, sha2);
  Vcol.ListAdd(w, sha1);
  Vfetch.FetchObjects(remote, w, status, body, err);
  CheckErr(err, "FetchObjects dup");
  Must(status = 200, "FetchObjects dup status");
  Vstore.SyncObjects(FALSE);
  Vcol.PrintLn("FETCHDUP OK")
END TestVnetFetchDup;

PROCEDURE TestVmergeLines;
VAR base, ours, theirs, out: Vcol.StrList; conf: INTEGER;
  nl, crlf: STRING; sb: Strings.Builder; i: INTEGER;
BEGIN
  nl := ""; nl := nl + 0AX;
  crlf := ""; crlf := crlf + 0DX + 0AX;

  base := Vdiff.SplitLinesList("1" + nl + "2" + nl + "3" + nl +
    "4" + nl + "5" + nl);
  ours := Vdiff.SplitLinesList("1" + nl + "two" + nl + "3" + nl +
    "4" + nl + "5" + nl);
  theirs := Vdiff.SplitLinesList("1" + nl + "2" + nl + "3" + nl +
    "4" + nl + "five" + nl);
  Vmerge.MergeLines(base, ours, theirs, out, conf);
  Must(conf = 0, "disjoint conf");
  Must(Vcol.ListLen(out) = 5, "disjoint len");
  Must((Vcol.ListGet(out, 1) = "two" + nl) &
    (Vcol.ListGet(out, 4) = "five" + nl), "disjoint vals");

  base := Vdiff.SplitLinesList("a" + nl + "b" + nl);
  ours := Vdiff.SplitLinesList("a" + nl + "X" + nl);
  Vmerge.MergeLines(base, ours, ours, out, conf);
  Must((conf = 0) & (Vcol.ListLen(out) = 2) &
    (Vcol.ListGet(out, 1) = "X" + nl), "same edit");

  base := Vdiff.SplitLinesList("a" + nl + "b" + nl + "c" + nl);
  ours := Vdiff.SplitLinesList("a" + nl + "R" + nl + "c" + nl);
  theirs := Vdiff.SplitLinesList("a" + nl + "T" + nl + "c" + nl);
  Vmerge.MergeLines(base, ours, theirs, out, conf);
  Must(conf = 1, "conflict count");
  Must(Vcol.ListLen(out) = 7, "conflict lines");
  Must(Vcol.ListGet(out, 0) = "a" + nl, "conflict pre");
  Must(Vcol.ListGet(out, 1) = Vmerge.MarkOurs + nl, "mark ours");
  Must(Vcol.ListGet(out, 2) = "R" + nl, "ours body");
  Must(Vcol.ListGet(out, 3) = Vmerge.MarkSep + nl, "mark sep");
  Must(Vcol.ListGet(out, 4) = "T" + nl, "theirs body");
  Must(Vcol.ListGet(out, 5) = Vmerge.MarkTheirs + nl, "mark th");
  Must(Vcol.ListGet(out, 6) = "c" + nl, "conflict post");
  sb := Strings.NewBuilder();
  FOR i := 0 TO Vcol.ListLen(out) - 1 DO
    Strings.Add(sb, Vcol.ListGet(out, i))
  END;
  Must(Vmerge.HasMarkers(Strings.Text(sb)), "HasMarkers true");

  Must(~Vmerge.HasMarkers("Title" + nl + Vmerge.MarkSep + nl),
    "lone === is text");
  Must(Vmerge.HasMarkers("x" + crlf + Vmerge.MarkTheirs + crlf),
    "crlf marker");

  base := Vdiff.SplitLinesList("a");
  ours := Vdiff.SplitLinesList("b");
  theirs := Vdiff.SplitLinesList("c");
  Vmerge.MergeLines(base, ours, theirs, out, conf);
  Must(conf = 1, "no eol conf");
  FOR i := 0 TO Vcol.ListLen(out) - 1 DO
    Must(Strings.HasSuffix(Vcol.ListGet(out, i), nl),
      "no eol suffix")
  END;

  base := Vdiff.SplitLinesList("a" + crlf + "b" + crlf + "c" +
    crlf);
  ours := Vdiff.SplitLinesList("A" + crlf + "b" + crlf + "c" +
    crlf);
  theirs := Vdiff.SplitLinesList("a" + crlf + "b" + crlf + "C" +
    crlf);
  Vmerge.MergeLines(base, ours, theirs, out, conf);
  Must((conf = 0) & (Vcol.ListGet(out, 0) = "A" + crlf) &
    (Vcol.ListGet(out, 2) = "C" + crlf), "crlf kept");

  Vcol.PrintLn("VMERGE LINES OK")
END TestVmergeLines;

PROCEDURE TestVmergeTrees(dir: STRING);
VAR b1, o1, t1, bin1, bin2, nulB, nulO, nulT: STRING;
  base, ours, theirs, res: Vcol.Map;
  conf: Vcol.StrList; nl, data: STRING;
  tooBig: BOOLEAN; err: GO.Error;
BEGIN
  Chdir(dir);
  nl := ""; nl := nl + 0AX;
  b1 := Vstore.HashAndStore("1" + nl + "2" + nl + "3" + nl);
  o1 := Vstore.HashAndStore("one" + nl + "2" + nl + "3" + nl);
  t1 := Vstore.HashAndStore("1" + nl + "2" + nl + "three" + nl);
  bin1 := ""; bin1 := bin1 + CHR(0FFH) + 0X;
  bin1 := Vstore.HashAndStore(bin1);
  bin2 := ""; bin2 := bin2 + CHR(0FEH) + 1X;
  bin2 := Vstore.HashAndStore(bin2);
  nulB := "a"; nulB := nulB + 0X + "1" + nl + "2" + nl + "3" + nl;
  nulO := "A"; nulO := nulO + 0X + "1" + nl + "2" + nl + "3" + nl;
  nulT := "a"; nulT := nulT + 0X + "1" + nl + "2" + nl + "X" + nl;
  nulB := Vstore.HashAndStore(nulB);
  nulO := Vstore.HashAndStore(nulO);
  nulT := Vstore.HashAndStore(nulT);

  base := Vcol.NewMap();
  Vcol.Put(base, "f", b1); Vcol.Put(base, "gone", b1);
  Vcol.Put(base, "keep", b1); Vcol.Put(base, "nul", nulB);
  ours := Vcol.NewMap();
  Vcol.Put(ours, "f", o1); Vcol.Put(ours, "keep", b1);
  Vcol.Put(ours, "new_r", o1); Vcol.Put(ours, "nul", nulO);
  theirs := Vcol.NewMap();
  Vcol.Put(theirs, "f", t1); Vcol.Put(theirs, "gone", b1);
  Vcol.Put(theirs, "keep", b1); Vcol.Put(theirs, "new_l", t1);
  Vcol.Put(theirs, "nul", nulT);
  Vmerge.MergeTrees(base, ours, theirs, res, conf);
  Must(Vcol.ListLen(conf) = 0, "trees clean conf");
  Must(~Vcol.Has(res, "gone"), "trees gone");
  Must(Vcol.GetOr(res, "new_r", "") = o1, "trees new_r");
  Must(Vcol.GetOr(res, "new_l", "") = t1, "trees new_l");
  Vstore.ReadSmall(Vcol.GetOr(res, "f", ""), 1024, data, tooBig,
    err);
  CheckErr(err, "read merged f");
  Must(data = "one" + nl + "2" + nl + "three" + nl, "merged f");
  Vstore.ReadSmall(Vcol.GetOr(res, "nul", ""), 1024, data,
    tooBig, err);
  CheckErr(err, "read merged nul");
  Must(Strings.HasPrefix(data, "A") & Strings.HasSuffix(data,
    "X" + nl), "nul utf8 merged");

  (* Modify/delete conflict *)
  base := Vcol.NewMap(); Vcol.Put(base, "f", b1);
  ours := Vcol.NewMap();
  theirs := Vcol.NewMap(); Vcol.Put(theirs, "f", t1);
  Vmerge.MergeTrees(base, ours, theirs, res, conf);
  Must((Vcol.ListLen(conf) = 1) & (Vcol.ListGet(conf, 0) = "f")
    & (Vcol.GetOr(res, "f", "") = t1), "mod/del keeps t1");

  (* Binary conflict keeps theirs (local) *)
  base := Vcol.NewMap(); Vcol.Put(base, "x", bin1);
  ours := Vcol.NewMap(); Vcol.Put(ours, "x", bin2);
  theirs := Vcol.NewMap(); Vcol.Put(theirs, "x", b1);
  Vmerge.MergeTrees(base, ours, theirs, res, conf);
  Must((Vcol.ListLen(conf) = 1) & (Vcol.ListGet(conf, 0) = "x")
    & (Vcol.GetOr(res, "x", "") = b1), "bin keeps local");

  (* ~conflict~ chaining *)
  base := Vcol.NewMap();
  ours := Vcol.NewMap();
  Vcol.Put(ours, "a/b", o1); Vcol.Put(ours, "a~conflict", o1);
  theirs := Vcol.NewMap(); Vcol.Put(theirs, "a", t1);
  Vmerge.MergeTrees(base, ours, theirs, res, conf);
  Must((Vcol.ListLen(conf) = 1) &
    (Vcol.ListGet(conf, 0) = "a~conflict~") &
    (Vcol.GetOr(res, "a~conflict~", "") = t1) &
    ~Vcol.Has(res, "a"), "~conflict~ chain");

  Vstore.SyncObjects(FALSE);
  Vcol.PrintLn("VMERGE TREES OK")
END TestVmergeTrees;

PROCEDURE TestVmergeLarge(dir: STRING);
VAR big, sb, b1, o1: STRING;
  base, ours, theirs, res: Vcol.Map; conf: Vcol.StrList;
BEGIN
  Chdir(dir);
  big := Strings.Repeat("x", Vmerge.MergeMaxBytes + 1);
  sb := Vstore.HashAndStore(big);
  b1 := Vstore.HashAndStore("base");
  o1 := Vstore.HashAndStore("ours");
  base := Vcol.NewMap(); Vcol.Put(base, "big", b1);
  ours := Vcol.NewMap(); Vcol.Put(ours, "big", o1);
  theirs := Vcol.NewMap(); Vcol.Put(theirs, "big", sb);
  Vmerge.MergeTrees(base, ours, theirs, res, conf);
  Must((Vcol.ListLen(conf) = 1) & (Vcol.ListGet(conf, 0) = "big")
    & (Vcol.GetOr(res, "big", "") = sb), "large keeps local");
  Vstore.SyncObjects(FALSE);
  Vcol.PrintLn("VMERGE LARGE OK")
END TestVmergeLarge;

PROCEDURE TestVmergeSpeed;
VAR base, ours, theirs, other, out: Vcol.StrList;
  i, conf: INTEGER; nl, s: STRING;
BEGIN
  nl := ""; nl := nl + 0AX;
  base := Vcol.NewList();
  ours := Vcol.NewList();
  theirs := Vcol.NewList();
  other := Vcol.NewList();
  FOR i := 0 TO 59999 DO
    IF i MOD 3 # 0 THEN s := "}" + nl
    ELSE s := "x" + Strings.IntToStr(i) + nl
    END;
    Vcol.ListAdd(base, s);
    IF i = 10 THEN Vcol.ListAdd(ours, "ours" + nl)
    ELSE Vcol.ListAdd(ours, s)
    END;
    IF i = 59990 THEN Vcol.ListAdd(theirs, "theirs" + nl)
    ELSE Vcol.ListAdd(theirs, s)
    END;
    Vcol.ListAdd(other, Strings.IntToStr(60000 + i) + nl)
  END;
  Vmerge.MergeLines(base, ours, theirs, out, conf);
  Must((conf = 0) & (Vcol.ListGet(out, 10) = "ours" + nl) &
    (Vcol.ListGet(out, 59990) = "theirs" + nl), "speed clean");
  Vmerge.MergeLines(base, other, theirs, out, conf);
  Must(conf = 1, "speed fallback conf");
  Vcol.PrintLn("VMERGE SPEED OK")
END TestVmergeSpeed;

PROCEDURE TestVnetPacks;
VAR sizes: Vcol.Map; pl: Vnet.PackList;
BEGIN
  sizes := Vcol.NewMap();
  Vcol.PutInt(sizes, "a", 600000);
  Vcol.PutInt(sizes, "b", 400000);
  Vcol.PutInt(sizes, "c", 2000000);
  Vcol.PutInt(sizes, "d", 100);
  pl := Vnet.Packs(sizes);
  Must(Vnet.PackCount(pl) = 3, "PackCount 3");
  Must(Vcol.ListLen(Vnet.PackAt(pl, 0)) = 2, "Pack 0 len 2");
  Must(Vcol.ListLen(Vnet.PackAt(pl, 1)) = 1, "Pack 1 len 1");
  Must(Vcol.ListLen(Vnet.PackAt(pl, 2)) = 1, "Pack 2 len 1");
  Vcol.PrintLn("PACKS OK")
END TestVnetPacks;

PROCEDURE TestVprog;
VAR s, barCh: STRING; disp, d, tot, b, g0, g1, g2: INTEGER;
  nt: STRING;
BEGIN
  Must(Vprog.ClockText(10.0) = "0:10", "ClockText 0:10");
  Must(Vprog.ClockText(8000.0) = "2:13:20",
    "ClockText 2:13:20");

  s := Vprog.FormatLine("push", "B", "",
    50 * 1048576, 100 * 1048576, 0, 10 * 1000000000,
    0, 0, 79, FALSE, disp);
  barCh := Utf8.Encode(2588H) + Utf8.Encode(2591H);
  Must(Strings.Contains(s, barCh), "bytes bar utf8");
  Must(Strings.Contains(s,
    " 50%  50.0/100.0 MB  5.0 MB/s  ETA 0:10"), "bytes fields");
  Must(disp = Utf8.RuneCount(s), "bytes dispLen");
  Must((disp <= 79) & (LEN(s) > disp), "utf8 bytes > disp");

  s := Vprog.FormatLine("pull", "obj", "",
    50, 200, 4 * 1048576, 4 * 1000000000,
    0, 0, 100, FALSE, disp);
  Must(Strings.Contains(s,
    " 25%  50/200 obj  4.0 MB  1.0 MB/s  ETA 0:12"),
    "items+MB+speed+ETA");

  s := Vprog.FormatLine("scanning files", "files", "",
    2100, 5000, 90 * 1048576, 3 * 1000000000,
    1, 1, 100, FALSE, disp);
  Must(Strings.Contains(s, "MB/s"), "wide has MB/s");
  s := Vprog.FormatLine("scanning files", "files", "",
    2100, 5000, 90 * 1048576, 3 * 1000000000,
    1, 1, 79, FALSE, disp);
  Must(Strings.Contains(s, "[") & ~Strings.Contains(s, "MB"),
    "width 79 drops MB");

  s := Vprog.FormatLine("push", "B", "",
    1073741824, 3 * 1073741824, 0, 4000 * 1000000000,
    0, 0, 100, FALSE, disp);
  Must(Strings.Contains(s, "ETA 2:13:20"), "3GB ETA");
  s := Vprog.FormatLine("push", "B", "",
    1073741824, 3 * 1073741824, 0, 4000 * 1000000000,
    0, 0, 70, FALSE, disp);
  Must(Strings.Contains(s, "[") & (disp <= 70), "width 70 bar");
  s := Vprog.FormatLine("push", "B", "",
    1073741824, 3 * 1073741824, 0, 4000 * 1000000000,
    0, 0, 55, FALSE, disp);
  Must(~Strings.Contains(s, "[") & (disp <= 55), "width 55 no bar");
  s := Vprog.FormatLine("push", "B", "",
    1073741824, 3 * 1073741824, 0, 4000 * 1000000000,
    0, 0, 12, FALSE, disp);
  Must(disp = 12, "width 12 clamped");

  s := Vprog.FormatLine("upload", "B", "server stores",
    50, 100, 0, 1000000000, 0, 0, 80, FALSE, disp);
  Must((s = "server stores") & (disp = 13), "note override");
  s := Vprog.FormatLine("asking the server", "", "",
    5, 0, 0, 1000000000, 0, 0, 10, FALSE, disp);
  Must((s = "asking the") & (disp = 10), "unit empty");

  CheckErr(Os.Setenv("VCS_PROGRESS", "0"), "setenv 0");
  Must(~Vprog.Shown(), "Shown 0");
  CheckErr(Os.Setenv("VCS_PROGRESS", "1"), "setenv 1");
  Must(Vprog.Shown(), "Shown 1");

  Vprog.Open("upload", 5000000000, "B");
  Vprog.BeginSlot(0, 5000000000, "server stores the objects");
  Vprog.SlotSent(0, 2500000000, 5000000000);
  Vprog.State(d, tot, b, nt);
  Must((d = 2500000000) & (nt = ""), "SlotSent >4GB half");
  Vprog.SlotSent(0, 5000000000, 5000000000);
  Vprog.State(d, tot, b, nt);
  Must((d = 5000000000) & (nt = "server stores the objects"),
    "SlotSent 100% note");
  Vprog.ResetSlot(0);
  Vprog.State(d, tot, b, nt);
  Must((d = 0) & (nt = ""), "ResetSlot");
  Vprog.Close();

  Vprog.Open("waiting", 0, "");
  g0 := Vprog.Gen();
  Vprog.Clear();
  g1 := Vprog.Gen();
  Must(g1 > g0, "Clear bumps gen");
  Vprog.Close();
  g2 := Vprog.Gen();
  Must(g2 > g1, "Close bumps gen");
  Time.Sleep(600);
  Vcol.PrintLn("VPROG OK")
END TestVprog;

PROCEDURE TestVsig(dir: STRING);
BEGIN
  Chdir(dir);
  Must(~Vsig.Stopped(), "not stopped");
  Vsig.AbortIfStopped;
  Vsig.SetOnAbort(NIL);
  Vstore.CleanupTempObjects;
  Vcol.PrintLn("VSIG OK")
END TestVsig;

BEGIN
  Vsig.Install;
  IF Os.ArgCount() < 1 THEN Fail("missing cmd") END;
  cmd := Os.Arg(1);
  IF cmd = "vcol" THEN TestVcol
  ELSIF cmd = "vvalid" THEN TestVvalid(Os.Arg(2))
  ELSIF cmd = "vpack" THEN
    TestVpack(Os.Arg(2), Os.Arg(3), Os.Arg(4))
  ELSIF cmd = "vstore_write" THEN TestVstoreWrite(Os.Arg(2))
  ELSIF cmd = "vstore_read" THEN
    TestVstoreRead(Os.Arg(2), Os.Arg(3), Os.Arg(4))
  ELSIF cmd = "vstore_prefix" THEN
    TestVstorePrefix(Os.Arg(2), Os.Arg(3))
  ELSIF cmd = "vstore_migrate" THEN TestVstoreMigrate(Os.Arg(2))
  ELSIF cmd = "vstore_unsynced" THEN
    TestVstoreUnsynced(Os.Arg(2))
  ELSIF cmd = "vstore_lock" THEN
    TestVstoreLock(Os.Arg(2), Os.Arg(3))
  ELSIF cmd = "vstore_corrupt_chk" THEN
    TestVstoreCheckoutCorrupt(Os.Arg(2), Os.Arg(3), Os.Arg(4))
  ELSIF cmd = "vcfg_write" THEN TestVcfgWrite(Os.Arg(2))
  ELSIF cmd = "vcfg_read" THEN TestVcfgRead(Os.Arg(2))
  ELSIF cmd = "vcfg_badtok" THEN
    Vcfg.CheckToken(Os.Arg(2)); Vcol.PrintLn("OK")
  ELSIF cmd = "vscan" THEN TestVscan(Os.Arg(2), Os.Arg(3))
  ELSIF cmd = "vscan_fnmatch" THEN TestVscanFnmatch
  ELSIF cmd = "vwork_mat" THEN
    TestVworkMat(Os.Arg(2), Os.Arg(3), Os.Arg(4),
      Os.Arg(5), Os.Arg(6))
  ELSIF cmd = "vwork_resume" THEN TestVworkResume(Os.Arg(2))
  ELSIF cmd = "vnet_pull" THEN
    TestVnetPull(Os.Arg(2), Os.Arg(3))
  ELSIF cmd = "vnet_topush" THEN
    TestVnetToPush(Os.Arg(2), Os.Arg(3), Os.Arg(4), Os.Arg(5))
  ELSIF cmd = "vnet_fetch_dup" THEN
    TestVnetFetchDup(Os.Arg(2), Os.Arg(3), Os.Arg(4), Os.Arg(5))
  ELSIF cmd = "vnet_packs" THEN TestVnetPacks
  ELSIF cmd = "vmerge_lines" THEN TestVmergeLines
  ELSIF cmd = "vmerge_trees" THEN TestVmergeTrees(Os.Arg(2))
  ELSIF cmd = "vmerge_large" THEN TestVmergeLarge(Os.Arg(2))
  ELSIF cmd = "vmerge_speed" THEN TestVmergeSpeed
  ELSIF cmd = "vprog" THEN TestVprog
  ELSIF cmd = "vsig" THEN TestVsig(Os.Arg(2))
  ELSE Fail("unknown cmd: " + cmd)
  END;
  Vsig.Finished
END CoreTest.
"""


@unittest.skipUnless(
    Path(CFG.OGO).is_file() and Path(CFG.GO).is_file(),
    "OGO or GO missing")
class Core(unittest.TestCase):
    _tmp = None
    _dir = None
    _exe = None

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls._dir = Path(cls._tmp.name)
        cls._exe = None

    @classmethod
    def tearDownClass(cls):
        if cls._tmp is not None:
            cls._tmp.cleanup()
            cls._tmp = None
        cls._dir = None
        cls._exe = None

    def _driver(self):
        if type(self)._exe is not None:
            return type(self)._exe
        host_goos = {
            "win32": "windows",
            "darwin": "darwin",
            "linux": "linux",
        }.get(sys.platform)
        matches = [t for t in CFG.TARGETS if t[1] == host_goos]
        if not matches:
            self.skipTest(f"no target for host {sys.platform}")
        _, goos, goarch, suffix = matches[0]
        src_dir = self._dir / "src"
        src_dir.mkdir(parents=True, exist_ok=True)
        for p in (ROOT / "src").glob("*.MOD"):
            shutil.copy2(p, src_dir / p.name)
        mod = src_dir / "CoreTest.MOD"
        mod.write_bytes(_CORE_MOD.replace("\n", "\r\n").encode("utf-8"))
        exe = self._dir / ("coretest" + suffix)
        env = CFG.go_env()
        go_dir = str(Path(CFG.GO).parent)
        env["PATH"] = go_dir + os.pathsep + env.get("PATH", "")
        r = run(CFG.OGO, "build", mod, "-o", exe,
                "-GOOS", goos, "-GOARCH", goarch,
                "-CGO_ENABLED", "0", env=env, timeout=120)
        self.assertEqual(r.returncode, 0, _out(r))
        self.assertTrue(exe.is_file(), f"missing built driver {exe}")
        type(self)._exe = exe
        return exe

    def _run_drv(self, *args, env=None):
        exe = self._driver()
        r = run(exe, *args, env=env)
        return r.returncode, lines(r.stdout), lines(r.stderr)

    def _init_repo(self, path):
        (path / ".myvcs" / "objects").mkdir(parents=True)
        (path / ".myvcs" / "tags").mkdir(parents=True)
        return path

    def test_vcol(self):
        code, out, err = self._run_drv("vcol")
        self.assertEqual((code, out, err), (0, b"VCOL OK\n", b""))

    def test_vvalid(self):
        d = self._dir / "vvalid_work"
        d.mkdir(exist_ok=True)
        payload = b"hello valid"
        comp = zlib.compress(payload)
        (d / "ok.zlib").write_bytes(comp)
        (d / "bad.zlib").write_bytes(b"not zlib at all")
        (d / "trunc.zlib").write_bytes(comp[:len(comp) // 2])
        code, out, err = self._run_drv("vvalid", d)
        self.assertEqual((code, out, err), (0, b"VVALID OK\n", b""))

    def test_vpack(self):
        repo = self._init_repo(self._dir / "pack_repo")
        old_cwd = os.getcwd()
        try:
            os.chdir(repo)
            b1 = fixlib.put_object(b"one")
            b2 = fixlib.put_object(b"two")
            b3 = fixlib.put_object(b"three")
            t1 = fixlib.put_tree({"a.txt": b1})
            c1 = fixlib.put_commit({
                "tree": t1, "parent": "", "author": "u",
                "timestamp": "1", "message": "c1"})
            t2 = fixlib.put_tree({"a.txt": b1, "b.txt": b2})
            c2 = fixlib.put_commit({
                "tree": t2, "parent": c1, "author": "u",
                "timestamp": "2", "message": "c2"})
            t3 = fixlib.put_tree({"a.txt": b1, "b.txt": b3})
            c3 = fixlib.put_commit({
                "tree": t3, "parent": c2, "author": "u",
                "timestamp": "3", "message": "c3"})
        finally:
            os.chdir(old_cwd)

        # new since c1: its blob b1 is known there
        exp_objs, exp_base = {c3, t3, b3, c2, t2, b2}, c1
        exp_all, exp_base2 = {c3, t3, b3, c2, t2, b2,
                              c1, t1, b1}, ""
        code, out, err = self._run_drv("vpack", repo, c3, c1)
        self.assertEqual((code, err), (0, b""))
        got_lines = out.decode("utf-8").splitlines()
        self.assertEqual(got_lines[0], f"BASE={exp_base}")
        self.assertEqual(got_lines[1:], sorted(exp_objs))

        code, out, err = self._run_drv("vpack", repo, c3, "")
        self.assertEqual((code, err), (0, b""))
        got_lines = out.decode("utf-8").splitlines()
        self.assertEqual(got_lines[0], f"BASE={exp_base2}")
        self.assertEqual(got_lines[1:], sorted(exp_all))

    def test_vstore_interop(self):
        repo = self._init_repo(self._dir / "store_repo")
        code, out, err = self._run_drv("vstore_write", repo)
        self.assertEqual((code, err), (0, b""))
        csha, tsha, bsha = out.decode("utf-8").splitlines()

        old_cwd = os.getcwd()
        try:
            os.chdir(repo)
            self.assertEqual(fixlib.get_head(), csha)
            c = fixlib.load_json(csha)
            self.assertIsNotNone(c)
            self.assertEqual(c["tree"], tsha)
            t = fixlib.load_json(tsha)
            self.assertIsNotNone(t)
            self.assertEqual(t["del\x7f.txt"], bsha)
            data = fixlib.read_object(bsha)
            special = (
                "a \u041f\u0440\u0438\u0432\u0435\u0442 "
                "\U0001f600\x7f\n<>&/").encode("utf-8")
            self.assertEqual(data, special)

            py_b = fixlib.put_object(b"from python \xf0\x9f\x98\x80")
            py_t = fixlib.put_tree({"py.txt": py_b})
            py_c = fixlib.put_commit({
                "tree": py_t, "parent": csha, "author": "py",
                "timestamp": "2026-12-26 21:00:00 +0000",
                "message": "from py"})
        finally:
            os.chdir(old_cwd)

        chk_out = self._dir / "checked_out.bin"
        code, out, err = self._run_drv(
            "vstore_read", repo, py_c, chk_out)
        self.assertEqual((code, err), (0, b""))
        self.assertEqual(out.decode("utf-8").splitlines(), [
            py_t, csha, "py", "2026-12-26 21:00:00 +0000",
            "from py", "1"])
        self.assertEqual(
            chk_out.read_bytes(), b"from python \xf0\x9f\x98\x80")

        # ResolveCommitPrefix: tag wins over hash prefix
        (repo / ".myvcs" / "tags" / "v1.0").write_text(
            csha, encoding="utf-8")
        for arg, exp in [
            ("v1.0", csha),
            (py_c[:4], py_c),
            (py_c[:3], ""),
            (".", ""),
        ]:
            code, out, err = self._run_drv("vstore_prefix", repo, arg)
            self.assertEqual((code, err), (0, b""))
            self.assertEqual(out.decode("utf-8").strip(), exp)

        # MigrateObjects
        flat_sha = hashlib.sha256(b"flat").hexdigest()
        (repo / ".myvcs" / "objects" / flat_sha).write_bytes(
            zlib.compress(b"flat"))
        code, out, err = self._run_drv("vstore_migrate", repo)
        self.assertEqual((code, out, err), (0, b"1\n", b""))
        self.assertTrue(
            (repo / ".myvcs" / "objects" / flat_sha[:2] / flat_sha)
            .is_file())

        # CheckUnsynced
        bad_recent = hashlib.sha256(b"bad-recent").hexdigest()
        bad_old = hashlib.sha256(b"bad-old").hexdigest()
        good_recent = hashlib.sha256(b"good-recent").hexdigest()
        for h, payload in [
            (bad_recent, b"corrupt"),
            (bad_old, b"corrupt"),
            (good_recent, zlib.compress(b"good-recent")),
        ]:
            p = repo / ".myvcs" / "objects" / h[:2] / h
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(payload)
        old_ns = time.time_ns() - 10_000_000_000
        os.utime(repo / ".myvcs" / "objects" / bad_old[:2] / bad_old,
                 ns=(old_ns, old_ns))
        (repo / ".myvcs" / "UNSYNCED").write_bytes(b"")
        code, out, err = self._run_drv("vstore_unsynced", repo)
        self.assertEqual((code, out, err), (0, b"1\n", b""))
        self.assertFalse(
            (repo / ".myvcs" / "objects" / bad_recent[:2] / bad_recent)
            .exists())
        self.assertTrue(
            (repo / ".myvcs" / "objects" / bad_old[:2] / bad_old)
            .exists())
        self.assertTrue(
            (repo / ".myvcs" / "objects" / good_recent[:2] / good_recent)
            .exists())
        self.assertFalse((repo / ".myvcs" / "UNSYNCED").exists())

        # CheckoutObject leaves existing target untouched on corrupt object
        corrupt_sha = hashlib.sha256(b"corrupt-checkout").hexdigest()
        cp = repo / ".myvcs" / "objects" / corrupt_sha[:2] / corrupt_sha
        cp.parent.mkdir(parents=True, exist_ok=True)
        cp.write_bytes(b"not-zlib")
        tgt_file = repo / "existing.txt"
        tgt_file.write_bytes(b"keep-me-intact")
        code, out, err = self._run_drv(
            "vstore_corrupt_chk", repo, corrupt_sha, "existing.txt")
        self.assertEqual((code, out, err), (0, b"CORRUPT OK\n", b""))
        self.assertEqual(tgt_file.read_bytes(), b"keep-me-intact")

    def test_vstore_lock(self):
        repo = self._init_repo(self._dir / "lock_repo")
        ready = self._dir / "lock_ready"
        exe = self._driver()
        # 1) the driver holds the lock: another process gets False
        p = subprocess.Popen(
            [str(exe), "vstore_lock", str(repo), str(ready)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, creationflags=NOWINDOW)
        try:
            for _ in range(100):
                if ready.is_file():
                    break
                time.sleep(0.05)
            self.assertTrue(ready.is_file())
            r = run(sys.executable, "-c",
                    "import os, sys; sys.path.insert(0, sys.argv[1]); "
                    "import fixlib; os.chdir(sys.argv[2]); "
                    "print(fixlib.lock_repo())",
                    str(TESTS), str(repo))
            self.assertEqual(r.returncode, 0, _out(r))
            self.assertEqual(lines(r.stdout), b"False\n")
        finally:
            p.communicate(b"\n", timeout=10)
        self.assertEqual(p.returncode, 0)

        # 2) another process holds it: the driver sees BUSY
        py_ready = self._dir / "py_ready"
        py_p = subprocess.Popen(
            [sys.executable, "-c",
             "import os, sys; sys.path.insert(0, sys.argv[1]); "
             "import fixlib; os.chdir(sys.argv[2]); "
             "ok = fixlib.lock_repo(); "
             "open(sys.argv[3], 'w').write(str(ok)); "
             "sys.stdin.readline()",
             str(TESTS), str(repo), str(py_ready)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, creationflags=NOWINDOW)
        try:
            for _ in range(100):
                if py_ready.is_file():
                    break
                time.sleep(0.05)
            self.assertEqual(py_ready.read_text(), "True")
            code, out, err = self._run_drv("vstore_lock", repo, "")
            self.assertEqual((code, out, err), (0, b"BUSY\n", b""))
        finally:
            py_p.communicate(b"\n", timeout=10)

    def test_vcfg(self):
        repo = self._init_repo(self._dir / "cfg_repo")
        code, out, err = self._run_drv("vcfg_write", repo)
        self.assertEqual((code, out, err), (0, b"VCFG WRITE OK\n", b""))

        old_cwd = os.getcwd()
        try:
            os.chdir(repo)
            cfg = json.loads(fixlib.CONFIG_FILE.read_bytes())
            self.assertEqual(cfg, {
                "remote": "http://127.0.0.1:9999/r",
                "token": "sec_tok_123",
                "user": "ob_user",
            })
            fixlib.CONFIG_FILE.write_text(json.dumps({
                "remote": "https://example.com/repo",
                "token": "py_tok",
            }), encoding="utf-8")
        finally:
            os.chdir(old_cwd)

        env = dict(os.environ, VCS_USER="env_user")
        code, out, err = self._run_drv("vcfg_read", repo, env=env)
        self.assertEqual((code, err), (0, b""))
        self.assertEqual(out.decode("utf-8").splitlines(), [
            "https://example.com/repo", "py_tok", "env_user"])

        for bad in ("", "has space", "bad\ntok"):
            code, out, err = self._run_drv("vcfg_badtok", bad)
            self.assertEqual(code, 1)
            self.assertIn(b"Error: invalid token.", out)

    def test_vscan(self):
        code, out, err = self._run_drv("vscan_fnmatch")
        self.assertEqual((code, out, err), (0, b"FNMATCH OK\n", b""))

        repo = self._init_repo(self._dir / "scan_repo")
        (repo / ".myvcsignore").write_text(
            "# comment\n*.dat\ndocs/build/\nign_dir/\n[!a]*.txt\n",
            encoding="utf-8")
        (repo / "keep.py").write_text("print(1)\n", encoding="utf-8")
        (repo / "skip.dat").write_text("junk", encoding="utf-8")
        (repo / "a_keep.txt").write_text("keep a", encoding="utf-8")
        (repo / "b_ign.txt").write_text("ign b", encoding="utf-8")
        (repo / "docs" / "build").mkdir(parents=True)
        (repo / "docs" / "build" / "out.o").write_text("o", encoding="utf-8")
        (repo / "docs" / "readme.md").write_text("hi", encoding="utf-8")
        (repo / "ign_dir").mkdir()
        (repo / "ign_dir" / "untracked.txt").write_text("u", encoding="utf-8")
        (repo / "ign_dir" / "tracked.txt").write_text("t", encoding="utf-8")
        sym_target = self._dir / "sym_outside"
        sym_target.mkdir()
        (sym_target / "secret.txt").write_text("s", encoding="utf-8")
        try:
            os.symlink(sym_target, repo / "link_dir",
                       target_is_directory=True)
        except OSError:
            pass

        # Track ign_dir/tracked.txt in HEAD
        old_cwd = os.getcwd()
        try:
            os.chdir(repo)
            tsha = fixlib.put_tree({
                "ign_dir/tracked.txt": fixlib.put_object(b"t")})
            csha = fixlib.put_commit({
                "tree": tsha, "parent": "", "author": "u",
                "timestamp": "1", "message": "init"})
            fixlib.set_head(csha)
        finally:
            os.chdir(old_cwd)

        # Backdate files so StatCache caches them cleanly
        old_ns = time.time_ns() - 5_000_000_000
        for p in repo.rglob("*"):
            if p.is_file() and ".myvcs" not in p.parts:
                os.utime(p, ns=(old_ns, old_ns))

        (repo / ".myvcs" / "INDEX").unlink(missing_ok=True)
        code, out, err = self._run_drv("vscan", repo, "0")
        self.assertEqual((code, err), (0, b""))
        got = dict(line.split("=", 1)
                   for line in out.decode("utf-8").splitlines())
        want = {n: fixlib.sha_of((repo / n).read_bytes())
                for n in (".myvcsignore", "a_keep.txt",
                          "docs/readme.md", "ign_dir/tracked.txt",
                          "keep.py")}
        self.assertEqual(got, want)
        self.assertIn("ign_dir/tracked.txt", got)
        self.assertIn("a_keep.txt", got)
        self.assertNotIn("b_ign.txt", got)
        self.assertNotIn("skip.dat", got)
        self.assertNotIn("docs/build/out.o", got)
        self.assertTrue((repo / ".myvcs" / "INDEX").is_file())

        # INDEX: path -> [size, mtime_ns, hash]
        idx_data = json.loads(
            (repo / ".myvcs" / "INDEX").read_text(encoding="utf-8"))
        for rel, sha in want.items():
            st = os.stat(repo / rel)
            self.assertEqual(
                idx_data[rel], [st.st_size, st.st_mtime_ns, sha])
        self.assertEqual(set(idx_data), set(want))

    def test_vwork(self):
        repo = self._init_repo(self._dir / "work_repo")
        old_cwd = os.getcwd()
        try:
            os.chdir(repo)
            b_keep = fixlib.put_object(b"v1")
            b_del = fixlib.put_object(b"del")
            b_ro = fixlib.put_object(b"ro1")
            b_ro2 = fixlib.put_object(b"ro2")
            b_dirfile = fixlib.put_object(b"dir-now-file")
            b_sub = fixlib.put_object(b"in-sub")
            t1 = fixlib.put_tree({
                "keep.txt": b_keep,
                "gone/old.txt": b_del,
                "ro.txt": b_ro,
                "morph/item.txt": b_sub,
            })
            c1 = fixlib.put_commit({
                "tree": t1, "parent": "", "author": "u",
                "timestamp": "1", "message": "c1"})
            t2 = fixlib.put_tree({
                "keep.txt": b_keep,
                "ro.txt": b_ro2,
                "morph": b_dirfile,
                "clash.txt": b_sub,
            })
            c2 = fixlib.put_commit({
                "tree": t2, "parent": c1, "author": "u",
                "timestamp": "2", "message": "c2"})
        finally:
            os.chdir(old_cwd)

        # Materialize t1
        code, out, err = self._run_drv(
            "vwork_mat", repo, t1, c1, "1", "0")
        self.assertEqual((code, out, err), (0, b"MAT OK\n", b""))
        self.assertEqual((repo / "keep.txt").read_bytes(), b"v1")
        self.assertEqual((repo / "gone" / "old.txt").read_bytes(), b"del")

        # Make ro.txt read-only + create untracked clash.txt
        self.addCleanup(
            lambda p=repo / "ro.txt":
            os.chmod(p, stat.S_IWRITE) if p.exists() else None)
        os.chmod(repo / "ro.txt", stat.S_IREAD)
        (repo / "clash.txt").write_bytes(b"untracked")

        # Without overwrite -> refused
        code, out, err = self._run_drv(
            "vwork_mat", repo, t2, c2, "1", "0")
        self.assertEqual(code, 1)
        self.assertIn(b"untracked files would be overwritten", out)
        self.assertTrue((repo / "gone" / "old.txt").is_file())

        # With overwrite -> succeeds (updates ro.txt, removes gone/, morph->file)
        code, out, err = self._run_drv(
            "vwork_mat", repo, t2, c2, "1", "1")
        self.assertEqual((code, out, err), (0, b"MAT OK\n", b""))
        self.assertEqual((repo / "ro.txt").read_bytes(), b"ro2")
        self.assertFalse((repo / "gone").exists())
        self.assertTrue((repo / "morph").is_file())
        self.assertEqual((repo / "morph").read_bytes(), b"dir-now-file")
        self.assertEqual((repo / ".myvcs" / "HEAD").read_text(), c2)
        os.chmod(repo / "ro.txt", stat.S_IWRITE)

        # ResumeMaterialize from a TARGET written here
        (repo / ".myvcs" / "TARGET").write_text(
            json.dumps({"tree": t1, "head": c1}), encoding="utf-8")
        code, out, err = self._run_drv("vwork_resume", repo)
        self.assertEqual(
            (code, out, err),
            (0, b"Finishing an interrupted checkout...\nRESUME OK\n", b""))
        self.assertFalse((repo / ".myvcs" / "TARGET").exists())
        self.assertEqual((repo / ".myvcs" / "HEAD").read_text(), c1)
        self.assertEqual((repo / "gone" / "old.txt").read_bytes(), b"del")

        # ResumeMaterialize refuses when a file was modified since interruption
        (repo / ".myvcs" / "TARGET").write_text(
            json.dumps({"tree": t2, "head": c2}), encoding="utf-8")
        (repo / "keep.txt").write_bytes(b"user-edited")
        code, out, err = self._run_drv("vwork_resume", repo)
        self.assertEqual(code, 1)
        self.assertIn(b"files were changed or added since", out)
        self.assertTrue((repo / ".myvcs" / "TARGET").is_file())
        (repo / "keep.txt").write_bytes(b"v1")

        # ResumeMaterialize recovers from broken TARGET journal
        (repo / ".myvcs" / "TARGET").write_text("{broken", encoding="utf-8")
        code, out, err = self._run_drv("vwork_resume", repo)
        self.assertEqual(code, 0)
        self.assertIn(b"journal broken", out)
        self.assertFalse((repo / ".myvcs" / "TARGET").exists())

    def test_vnet_and_server(self):
        code, out, err = self._run_drv(
            "vnet_packs", env=dict(os.environ, VCS_PACK_MB="1"))
        self.assertEqual((code, out, err), (0, b"PACKS OK\n", b""))

        srv_store = self._dir / "srv_storage"
        srv_store.mkdir()
        src_repo = self._dir / "src_repo"
        src_repo.mkdir()
        port = free_port()
        proc = subprocess.Popen(
            [*server(), "-p", str(port), "-b", "127.0.0.1",
             "-s", str(srv_store), "--no-author-check"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=NOWINDOW)
        try:
            for _ in range(100):
                try:
                    socket.create_connection(
                        ("127.0.0.1", port), 0.1).close()
                    break
                except OSError:
                    time.sleep(0.05)
            remote = f"http://127.0.0.1:{port}/demo"

            for cmd in (
                ["init"],
                ["remote", remote],
                ["user", "alice"],
            ):
                r = run(*client(), *cmd, cwd=src_repo)
                self.assertEqual(r.returncode, 0, _out(r))
            (src_repo / "hello.txt").write_text(
                "Hello \u041f\u0440\u0438\u0432\u0435\u0442 \U0001f600",
                encoding="utf-8")
            (src_repo / "sub").mkdir()
            (src_repo / "sub" / "bin.dat").write_bytes(
                bytes(range(256)) * 4)
            r = run(*client(), "commit", "-m", "first",
                    cwd=src_repo)
            self.assertEqual(r.returncode, 0, _out(r))
            r = run(*client(), "push", cwd=src_repo)
            self.assertEqual(r.returncode, 0, _out(r))
            srv_head = (src_repo / ".myvcs" / "HEAD").read_text(
                encoding="utf-8").strip()

            # the driver pulls from the server and materializes
            ob_repo = self._init_repo(self._dir / "ob_clone")
            code, out, err = self._run_drv("vnet_pull", ob_repo, remote)
            self.assertEqual((code, err), (0, b""))
            self.assertIn(f"PULLED {srv_head}".encode("utf-8"), out)
            self.assertEqual(
                (ob_repo / "hello.txt").read_bytes(),
                (src_repo / "hello.txt").read_bytes())
            self.assertEqual(
                (ob_repo / "sub" / "bin.dat").read_bytes(),
                (src_repo / "sub" / "bin.dat").read_bytes())
            self.assertEqual(
                (ob_repo / ".myvcs" / "HEAD").read_text().strip(),
                srv_head)

            # Create a new commit in ob_repo and check Vnet.ToPush
            old_cwd = os.getcwd()
            try:
                os.chdir(ob_repo)
                nb = fixlib.put_object(b"next commit data")
                nt = fixlib.put_tree({
                    "hello.txt": fixlib.load_json(
                        fixlib.load_json(srv_head)["tree"])["hello.txt"],
                    "new.txt": nb,
                })
                nc = fixlib.put_commit({
                    "tree": nt, "parent": srv_head,
                    "author": "alice", "timestamp": "123",
                    "message": "second"})
            finally:
                os.chdir(old_cwd)
            code, out, err = self._run_drv(
                "vnet_topush", ob_repo, remote, nc, srv_head)
            self.assertEqual((code, err), (0, b""))
            self.assertEqual(
                out.decode("utf-8").splitlines(),
                sorted([nc, nt, nb]))

            # ToPush when head == remoteHead (0 objects, status 200)
            code, out, err = self._run_drv(
                "vnet_topush", ob_repo, remote, srv_head, srv_head)
            self.assertEqual((code, out, err), (0, b"", b""))

            # FetchObjects with duplicate SHAs in wanted
            dup_repo = self._init_repo(self._dir / "dup_fetch")
            srv_tsha = (ob_repo / ".myvcs" / "objects" /
                        srv_head[:2] / srv_head)
            self.assertTrue(srv_tsha.is_file())
            old_cwd2 = os.getcwd()
            try:
                os.chdir(ob_repo)
                t_sha = fixlib.load_json(srv_head)["tree"]
            finally:
                os.chdir(old_cwd2)
            code, out, err = self._run_drv(
                "vnet_fetch_dup", dup_repo, remote, srv_head, t_sha)
            self.assertEqual((code, out, err), (0, b"FETCHDUP OK\n", b""))
        finally:
            proc.terminate()
            proc.wait(timeout=10)

    def test_vmerge(self):
        code, out, err = self._run_drv("vmerge_lines")
        self.assertEqual(
            (code, out, err), (0, b"VMERGE LINES OK\n", b""))

        repo = self._init_repo(self._dir / "merge_repo")
        code, out, err = self._run_drv("vmerge_trees", repo)
        self.assertEqual(
            (code, out, err), (0, b"VMERGE TREES OK\n", b""))

        code, out, err = self._run_drv("vmerge_large", repo)
        self.assertEqual(
            (code, out, err), (0, b"VMERGE LARGE OK\n", b""))

        t0 = time.perf_counter()
        code, out, err = self._run_drv("vmerge_speed")
        elapsed = time.perf_counter() - t0
        self.assertEqual(
            (code, out, err), (0, b"VMERGE SPEED OK\n", b""))
        self.assertLess(elapsed, 10.0)

    def test_vprog(self):
        code, out, err = self._run_drv("vprog")
        self.assertEqual((code, out, err), (0, b"VPROG OK\n", b""))

    def test_vsig(self):
        repo = self._init_repo(self._dir / "sig_repo")
        sub = repo / ".myvcs" / "objects" / "ab"
        sub.mkdir(parents=True)
        (sub / "leftover.tmp").write_bytes(b"tmp")
        (repo / ".myvcs" / "objects" / ".in.1.tmp").write_bytes(b"tmp")
        (repo / ".myvcs" / "fetch-1.tmp").write_bytes(b"tmp")
        (repo / ".myvcs" / "push-1.tmp").write_bytes(b"tmp")
        (sub / ("a" * 64)).write_bytes(b"keep")
        code, out, err = self._run_drv("vsig", repo)
        self.assertEqual((code, out, err), (0, b"VSIG OK\n", b""))
        self.assertFalse((sub / "leftover.tmp").exists())
        self.assertFalse(
            (repo / ".myvcs" / "objects" / ".in.1.tmp").exists())
        # what a cut download left is kept for the next one
        self.assertTrue((repo / ".myvcs" / "fetch-1.tmp").exists())
        self.assertFalse((repo / ".myvcs" / "push-1.tmp").exists())
        self.assertTrue((sub / ("a" * 64)).is_file())


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


if __name__ == "__main__":
    unittest.main()
