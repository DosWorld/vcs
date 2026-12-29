"""
Unit tests for Oberon server ZIP/diff/history/index modules:
Vdiff.UnifiedLines, Sidx, Sstore, Shist, and Shidx.
Run: python -m unittest tests.test_obs
"""
import difflib
import hashlib
import json
import os
import random
import struct
import subprocess
import sys
import tempfile
import unittest
import warnings
import zipfile
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixlib  # noqa: E402
from test_ob7 import CFG, NOWINDOW, lines, run  # noqa: E402
from drvutil import build_driver  # noqa: E402
from drvutil import obj as _obj, out as _out  # noqa: E402


_OBS_MOD = """MODULE ObsTest;

IMPORT Arc, Files, Flate, GO, Hash, Json, Os, Sblob, Shidx,
  Shist, Sidx, Sstore, Strings, Vcol, Vdiff, Vvalid;

TYPE
  WorkerArg = POINTER TO WorkerArgDesc;
  WorkerArgDesc = RECORD
    z: Sidx.Archive;
    names: Vcol.StrList;
    start, step: INTEGER;
    done: GO.Chan
  END;
  SpyCtx = POINTER TO SpyCtxDesc;
  SpyCtxDesc = RECORD (Shist.GetterCtxDesc)
    z: Sidx.Archive;
    gets: Json.Node
  END;

VAR
  cmd: STRING;

PROCEDURE Nl(): STRING;
VAR s: STRING;
BEGIN
  s := ""; s := s + 0AX;
  RETURN s
END Nl;

PROCEDURE PrintLn(s: STRING);
BEGIN
  Os.WriteStdout(s + Nl())
END PrintLn;

PROCEDURE Fail(msg: STRING);
BEGIN
  Os.WriteStderr("OBS FAIL: " + msg + Nl());
  Os.Exit(1)
END Fail;

PROCEDURE Must(cond: BOOLEAN; msg: STRING);
BEGIN
  IF ~cond THEN Fail(msg) END
END Must;

PROCEDURE CheckErr(err: GO.Error; ctx: STRING);
BEGIN
  IF err # NIL THEN Fail(ctx + ": " + GO.Text(err)) END
END CheckErr;

PROCEDURE CmdUnified(oldPath, newPath, bStr, outPath: STRING);
VAR
  oldData, newData, nl: STRING;
  budget, addCnt, delCnt, i: INTEGER;
  truncated, ok: BOOLEAN;
  outLines: Vcol.StrList;
  sb: Strings.Builder;
  err: GO.Error;
BEGIN
  oldData := Files.ReadText(oldPath, err);
  CheckErr(err, "read old");
  newData := Files.ReadText(newPath, err);
  CheckErr(err, "read new");
  budget := Strings.StrToInt(bStr, err);
  CheckErr(err, "parse budget");
  outLines := Vcol.NewList();
  ok := Vdiff.UnifiedLines(oldData, newData, budget, outLines,
    addCnt, delCnt, truncated);
  nl := ""; nl := nl + 0AX;
  sb := Strings.NewBuilder();
  IF ok THEN Strings.Add(sb, "1") ELSE Strings.Add(sb, "0") END;
  Strings.Add(sb, nl);
  Strings.AddInt(sb, budget); Strings.Add(sb, nl);
  Strings.AddInt(sb, addCnt); Strings.Add(sb, nl);
  Strings.AddInt(sb, delCnt); Strings.Add(sb, nl);
  IF truncated THEN Strings.Add(sb, "1")
  ELSE Strings.Add(sb, "0")
  END;
  Strings.Add(sb, nl);
  FOR i := 0 TO Vcol.ListLen(outLines) - 1 DO
    Strings.Add(sb, Vcol.ListGet(outLines, i));
    Strings.Add(sb, nl)
  END;
  CheckErr(Files.WriteText(outPath, Strings.Text(sb)), "write")
END CmdUnified;

PROCEDURE CmdSidxDump(zipPath, outDir: STRING);
VAR
  z: Sidx.Archive;
  err: GO.Error;
  head, sha, data, nl: STRING;
  names: Vcol.StrList;
  i, csize, crc: INTEGER;
  stopped: BOOLEAN;
  found: BOOLEAN;
  sb: Strings.Builder;
  dst: Files.File;
BEGIN
  z := Sidx.Open(zipPath, err);
  CheckErr(err, "Sidx.Open");
  head := Sidx.ReadHead(z, err);
  CheckErr(err, "Sidx.ReadHead");
  nl := ""; nl := nl + 0AX;
  sb := Strings.NewBuilder();
  Strings.Add(sb, head); Strings.Add(sb, nl);
  Strings.AddInt(sb, Sidx.ObjectCount(z)); Strings.Add(sb, nl);
  names := Sidx.ObjectNames(z);
  FOR i := 0 TO Vcol.ListLen(names) - 1 DO
    sha := Vcol.ListGet(names, i);
    Must(Sidx.HasObject(z, sha), "HasObject");
    Must(Sidx.Has(z, Sidx.Prefix + sha), "Has");
    Sblob.ReadObjectSmall(z, sha, 1048576, data, found, err);
    CheckErr(err, "ReadObjectSmall " + sha);
    Must(found, "found " + sha);
    Strings.Add(sb, sha + ":" + Hash.Sha256Hex(data));
    Strings.Add(sb, nl)
  END;
  Must(~Sidx.HasObject(z, "bad"), "HasObject bad");
  Must(~Sidx.HasObject(z, Strings.Repeat("0", 64)),
    "HasObject missing");
  IF Vcol.ListLen(names) > 0 THEN
    sha := Vcol.ListGet(names, 0);
    dst := Files.Create(Files.Join(outDir, "raw.bin"), err);
    CheckErr(err, "create raw.bin");
    Sblob.CopyData(z, sha, dst, NIL,
      csize, crc, stopped, err);
    CheckErr(err, "CopyData");
    CheckErr(Files.Close(dst), "close raw.bin");
    Strings.Add(sb, "RAW:" + sha + ":" +
      Strings.IntToStr(csize));
    Strings.Add(sb, nl)
  END;
  IF Sidx.Has(z, "deflated.txt") THEN
    Sidx.ReadEntrySmall(z, "deflated.txt", 1048576, data, found,
      err);
    CheckErr(err, "ReadEntrySmall deflated");
    Must(found, "deflated found");
    Strings.Add(sb, "DEF:" + data); Strings.Add(sb, nl)
  END;
  IF Sidx.Has(z, "HEAD") THEN
    Sidx.ReadEntrySmall(z, "HEAD", 4096, data, found, err);
    CheckErr(err, "ReadEntrySmall HEAD");
    Must(found, "HEAD found");
    Strings.Add(sb, "HEADENT:" + Strings.TrimSpace(data));
    Strings.Add(sb, nl)
  END;
  CheckErr(Sidx.Close(z), "Sidx.Close");
  CheckErr(Files.WriteText(Files.Join(outDir, "dump.txt"),
    Strings.Text(sb)), "write dump")
END CmdSidxDump;

PROCEDURE ReadWorker(arg: WorkerArg);
VAR
  i: INTEGER;
  sha, data, outSha, msg: STRING;
  found: BOOLEAN;
  err: GO.Error;
BEGIN
  msg := "OK";
  i := arg.start;
  WHILE (msg = "OK") & (i < Vcol.ListLen(arg.names)) DO
    sha := Vcol.ListGet(arg.names, i);
    Sblob.ReadObjectSmall(arg.z, sha, 1048576, data, found, err);
    IF (err # NIL) OR ~found THEN
      msg := "err:" + sha
    ELSE
      outSha := Hash.Sha256Hex(data);
      IF outSha = "" THEN
        msg := "empty:" + sha
      END
    END;
    i := i + arg.step
  END;
  GO.Send(arg.done, msg)
END ReadWorker;

PROCEDURE CmdSidxConc(zipPath: STRING);
VAR
  z: Sidx.Archive;
  names: Vcol.StrList;
  done: GO.Chan;
  arg: WorkerArg;
  i: INTEGER;
  res: STRING;
  err: GO.Error;
BEGIN
  z := Sidx.Open(zipPath, err);
  CheckErr(err, "Open conc");
  names := Sidx.ObjectNames(z);
  IF Vcol.ListLen(names) > 0 THEN
    res := Vcol.ListGet(names, 0)
  END;
  GO.Open(done, 8);
  FOR i := 0 TO 7 DO
    NEW(arg);
    arg.z := z;
    arg.names := names;
    arg.start := i;
    arg.step := 8;
    arg.done := done;
    GO.Spawn1(ReadWorker, arg)
  END;
  FOR i := 0 TO 7 DO
    Must(GO.Receive(done, res) & (res = "OK"), "worker " + res)
  END;
  CheckErr(Sidx.Close(z), "Close conc");
  PrintLn("CONC OK")
END CmdSidxConc;

PROCEDURE CmdSidxBad(zipPath: STRING);
VAR
  z: Sidx.Archive;
  err: GO.Error;
  names: Vcol.StrList;
  data: STRING;
  found, ok: BOOLEAN;
  dst: Files.File;
  csize, crc: INTEGER;
  stopped: BOOLEAN;
BEGIN
  ok := FALSE;
  z := Sidx.Open(zipPath, err);
  IF err # NIL THEN
    Must(Sidx.IsBadZip(err), "expected IsBadZip on Open: " +
      GO.Text(err));
    ok := TRUE
  ELSE
    names := Sidx.ObjectNames(z);
    IF Vcol.ListLen(names) > 0 THEN
      Sblob.ReadObjectSmall(z, Vcol.ListGet(names, 0), 1048576,
        data, found, err);
      IF err # NIL THEN
        Must(Sidx.IsBadZip(err), "expected IsBadZip on Read");
        CheckErr(Sidx.Close(z), "Close bad read");
        ok := TRUE
      ELSE
        dst := Files.Create(zipPath + ".tmpout", err);
        CheckErr(err, "create tmpout");
        Sblob.CopyData(z, Vcol.ListGet(names, 0), dst, NIL,
      csize, crc, stopped, err);
        CheckErr(Files.Close(dst), "close tmpout");
        IF err # NIL THEN
          Must(Sidx.IsBadZip(err), "expected IsBadZip on Copy");
          CheckErr(Sidx.Close(z), "Close bad copy");
          ok := TRUE
        END
      END
    ELSIF Sidx.Has(z, "deflated.txt") THEN
      Sidx.ReadEntrySmall(z, "deflated.txt", 1048576, data,
        found, err);
      IF err # NIL THEN
        Must(Sidx.IsBadZip(err), "expected IsBadZip on defl");
        CheckErr(Sidx.Close(z), "Close bad defl");
        ok := TRUE
      END
    END;
    IF ~ok THEN
      CheckErr(Sidx.Close(z), "Close unexpected ok")
    END
  END;
  Must(ok, "expected bad zip error");
  PrintLn("BADZIP OK")
END CmdSidxBad;

PROCEDURE CmdSidxBig(zipPath, expCountStr: STRING);
VAR
  z: Sidx.Archive;
  err: GO.Error;
  expCount, i: INTEGER;
  names: Vcol.StrList;
  data: STRING;
  found: BOOLEAN;
BEGIN
  expCount := Strings.StrToInt(expCountStr, err);
  CheckErr(err, "parse expCount");
  z := Sidx.Open(zipPath, err);
  CheckErr(err, "Open big");
  Must(Sidx.ObjectCount(z) = expCount, "big ObjectCount");
  names := Sidx.ObjectNames(z);
  Must(Vcol.ListLen(names) = expCount, "big ObjectNames len");
  FOR i := 0 TO 2 DO
    Sblob.ReadObjectSmall(z, Vcol.ListGet(names, i * 10000),
      1024, data, found, err);
    CheckErr(err, "ReadObjectSmall big");
    Must(found, "big found")
  END;
  Sblob.ReadObjectSmall(z, Vcol.ListGet(names, expCount - 1),
    1024, data, found, err);
  CheckErr(err, "ReadObjectSmall big last");
  Must(found, "big last found");
  CheckErr(Sidx.Close(z), "Close big");
  PrintLn("BIG OK")
END CmdSidxBig;

PROCEDURE CmdSstoreBuild(zipPath, mode, head, specFile,
  packZip, srcZip: STRING);
VAR
  spec, line, kind, sha, arg: STRING;
  lst: Strings.List;
  sl: Sstore.SourceList;
  ar: Arc.Reader;
  sz: Sidx.Archive;
  i, p1, p2, idx: INTEGER;
  err: GO.Error;
BEGIN
  spec := Files.ReadText(specFile, err);
  CheckErr(err, "read spec");
  sl := Sstore.NewSources();
  ar := NIL;
  sz := NIL;
  IF packZip # "-" THEN
    ar := Arc.Open(packZip, err);
    CheckErr(err, "Arc.Open")
  END;
  IF srcZip # "-" THEN
    sz := Sidx.Open(srcZip, err);
    CheckErr(err, "Sidx.Open src");
    Sstore.OwnArchive(sl, sz)
  END;
  lst := Strings.Split(spec, Nl());
  FOR i := 0 TO Strings.Count(lst) - 1 DO
    line := Strings.TrimSpace(Strings.Item(lst, i));
    IF line # "" THEN
      p1 := Strings.Find(line, "|", 0);
      p2 := Strings.Find(line, "|", p1 + 1);
      kind := Strings.Slice(line, 0, p1);
      sha := Strings.Slice(line, p1 + 1, p2);
      arg := Strings.Slice(line, p2 + 1, LEN(line));
      IF kind = "bytes" THEN
        Sstore.AddBytes(sl, sha, Files.ReadText(arg, err));
        CheckErr(err, "read bytes file")
      ELSIF kind = "file" THEN
        Sstore.AddBytes(sl, sha, Files.ReadText(arg, err));
        CheckErr(err, "read file")
      ELSIF kind = "arc" THEN
        idx := Arc.Find(ar, arg);
        Must(idx >= 0, "Arc.Find " + arg);
        Sstore.AddArcEntry(sl, sha, ar, idx)
      ELSIF kind = "idx" THEN
        Sstore.AddFromArchive(sl, sha, sz)
      ELSE
        Fail("unknown spec kind: " + kind)
      END
    END
  END;
  IF mode = "rewrite" THEN
    err := Sstore.Rewrite(zipPath, sl, head)
  ELSE
    err := Sstore.Append(zipPath, sl, head)
  END;
  CheckErr(err, "Sstore." + mode);
  PrintLn("STORE OK")
END CmdSstoreBuild;

PROCEDURE CmdSstoreBig(zipPath, countStr, head: STRING);
VAR
  sl: Sstore.SourceList;
  i, cnt: INTEGER;
  sha: STRING;
  err: GO.Error;
BEGIN
  cnt := Strings.StrToInt(countStr, err);
  CheckErr(err, "parse cnt");
  sl := Sstore.NewSources();
  FOR i := 0 TO cnt - 1 DO
    sha := Hash.Sha256Hex("big-" + Strings.IntToStr(i));
    Sstore.AddBytes(sl, sha, Flate.Compress("big-" +
      Strings.IntToStr(i), -1, err));
    CheckErr(err, "Compress")
  END;
  CheckErr(Sstore.Rewrite(zipPath, sl, head), "Rewrite big");
  PrintLn("STOREBIG OK")
END CmdSstoreBig;

PROCEDURE CmdSstoreFailAppend(zipPath, badPath, sha1,
  sha2: STRING);
VAR
  sl: Sstore.SourceList;
  err: GO.Error;
BEGIN
  sl := Sstore.NewSources();
  Sstore.AddBytes(sl, sha1, Flate.Compress("new1", -1, err));
  CheckErr(err, "Compress");
  Sstore.AddBytes(sl, sha2, Files.ReadText(badPath, err));
  CheckErr(err, "read bad");
  err := Sstore.Append(zipPath, sl, "bad-head");
  Must(err # NIL, "expected Append failure");
  PrintLn("ROLLBACK OK")
END CmdSstoreFailAppend;

PROCEDURE CmdSstoreRO(zipPath, sha, outHead, outData: STRING);
VAR
  z: Sidx.Archive;
  err: GO.Error;
  head, data: STRING;
  found: BOOLEAN;
BEGIN
  z := Sstore.OpenReadOnly(zipPath, err);
  CheckErr(err, "OpenReadOnly");
  head := Sidx.ReadHead(z, err);
  CheckErr(err, "RO ReadHead");
  Sblob.ReadObjectSmall(z, sha, 1048576, data, found, err);
  CheckErr(err, "RO ReadObjectSmall");
  Must(found, "RO found");
  CheckErr(Sidx.Close(z), "RO Close");
  CheckErr(Files.WriteText(outHead, head), "write head");
  CheckErr(Files.WriteText(outData, data), "write data")
END CmdSstoreRO;

PROCEDURE CmdRecover(zipPath: STRING);
VAR
  repaired: BOOLEAN;
  err: GO.Error;
BEGIN
  err := Sstore.Recover(zipPath, repaired);
  CheckErr(err, "Recover");
  IF repaired THEN PrintLn("1")
  ELSE PrintLn("0")
  END
END CmdRecover;

PROCEDURE CmdRecoverAll(dir: STRING);
VAR
  lst: Vcol.StrList;
  err: GO.Error;
  i: INTEGER;
BEGIN
  lst := Sstore.RecoverAll(dir, err);
  CheckErr(err, "RecoverAll");
  FOR i := 0 TO Vcol.ListLen(lst) - 1 DO
    PrintLn(Vcol.ListGet(lst, i))
  END
END CmdRecoverAll;

PROCEDURE SpyGet(ctx: Shist.GetterCtx; sha: STRING; VAR raw:
  STRING): BOOLEAN;
VAR
  sc: SpyCtx;
  found: BOOLEAN;
  err: GO.Error;
BEGIN
  raw := "";
  found := FALSE;
  IF (ctx # NIL) & (ctx IS SpyCtx) THEN
    sc := ctx(SpyCtx);
    Json.Add(sc.gets, Json.NewStr(sha));
    IF (sc.z # NIL) & (sha # "") THEN
      Sblob.ReadObjectSmall(sc.z, sha, Vvalid.MetaMax, raw,
        found, err);
      IF err # NIL THEN
        raw := "";
        found := FALSE
      END
    END
  END;
  RETURN found
END SpyGet;

PROCEDURE CmdShistValidate(zipPath, specFile, outPath: STRING);
VAR
  z: Sidx.Archive;
  ctx: Shist.ArchCtx;
  spec, line, kind, sha, msg: STRING;
  lst: Strings.List;
  i, p: INTEGER;
  c: Shist.Commit;
  rawTree: Json.Node;
  tm: Vcol.Map;
  sb: Strings.Builder;
  err: GO.Error;
BEGIN
  z := Sidx.Open(zipPath, err);
  CheckErr(err, "Open shist val");
  ctx := Shist.NewArchCtx(z);
  spec := Files.ReadText(specFile, err);
  CheckErr(err, "read spec");
  lst := Strings.Split(spec, Nl());
  sb := Strings.NewBuilder();
  FOR i := 0 TO Strings.Count(lst) - 1 DO
    line := Strings.TrimSpace(Strings.Item(lst, i));
    IF line # "" THEN
      p := Strings.Find(line, "|", 0);
      kind := Strings.Slice(line, 0, p);
      sha := Strings.Slice(line, p + 1, LEN(line));
      IF kind = "commit" THEN
        IF Shist.LoadCommit(ctx, Shist.ArchGet, sha, c) THEN
          Strings.Add(sb, "1|" + c.tree + "|" + c.parent + "|"
            + c.author + "|" + c.timestamp + "|" + c.message)
        ELSE
          Strings.Add(sb, "0")
        END
      ELSIF kind = "tree" THEN
        IF Shist.ReadTree(ctx, Shist.ArchGet, sha, rawTree) THEN
          tm := Shist.ReadTreeMap(ctx, Shist.ArchGet, sha);
          msg := Vvalid.TreeProblem(tm, TRUE);
          Strings.Add(sb, "1|" + msg)
        ELSE
          Strings.Add(sb, "0")
        END
      ELSE
        Fail("bad val kind: " + kind)
      END;
      Strings.Add(sb, Nl())
    END
  END;
  CheckErr(Sidx.Close(z), "Close shist val");
  CheckErr(Files.WriteText(outPath, Strings.Text(sb)), "write")
END CmdShistValidate;

PROCEDURE CmdShistHistory(zipPath, head, limStr, outPath: STRING);
VAR
  z: Sidx.Archive;
  ctx: Shist.ArchCtx;
  lst, cur: Shist.CommitList;
  lim: INTEGER;
  sb: Strings.Builder;
  err: GO.Error;
BEGIN
  lim := Strings.StrToInt(limStr, err);
  CheckErr(err, "parse lim");
  z := Sidx.Open(zipPath, err);
  CheckErr(err, "Open shist hist");
  ctx := Shist.NewArchCtx(z);
  lst := Shist.History(ctx, Shist.ArchGet, head, lim);
  sb := Strings.NewBuilder();
  cur := lst;
  WHILE cur # NIL DO
    Strings.Add(sb, cur.c.hash + ":" + cur.c.message + Nl());
    cur := cur.next
  END;
  CheckErr(Sidx.Close(z), "Close shist hist");
  CheckErr(Files.WriteText(outPath, Strings.Text(sb)), "write")
END CmdShistHistory;

PROCEDURE CmdShistBuildIndex(zipPath, head, base, basePath,
  baseCntStr, outPath: STRING);
VAR
  z: Sidx.Archive;
  sc: SpyCtx;
  baseIdx, outIdx, res: Json.Node;
  baseCnt, outCnt: INTEGER;
  err: GO.Error;
BEGIN
  IF base = "-" THEN base := "" END;
  baseCnt := Strings.StrToInt(baseCntStr, err);
  CheckErr(err, "parse baseCnt");
  baseIdx := NIL;
  IF basePath # "-" THEN
    baseIdx := Json.Parse(Files.ReadText(basePath, err), err);
    CheckErr(err, "parse baseIdx")
  END;
  z := Sidx.Open(zipPath, err);
  CheckErr(err, "Open shist idx");
  NEW(sc);
  sc.z := z;
  sc.gets := Json.NewArr();
  Shist.BuildIndex(sc, SpyGet, head, base, baseIdx, baseCnt,
    outIdx, outCnt);
  CheckErr(Sidx.Close(z), "Close shist idx");
  res := Json.NewObj();
  Json.SetInt(res, "count", outCnt);
  Json.Set(res, "gets", sc.gets);
  Json.Set(res, "index", outIdx);
  CheckErr(Files.WriteText(outPath, Json.Text(res, {1})), "w")
END CmdShistBuildIndex;

PROCEDURE CmdShistDiff(zipPath, sha, usePeekStr, outPath: STRING);
VAR
  z: Sidx.Archive;
  ctx: Shist.ArchCtx;
  d: Json.Node;
  pk: Shist.Peeker;
  err: GO.Error;
  outText: STRING;
BEGIN
  z := Sidx.Open(zipPath, err);
  CheckErr(err, "Open shist diff");
  ctx := Shist.NewArchCtx(z);
  IF usePeekStr = "1" THEN pk := Shist.ArchPeek
  ELSE pk := NIL
  END;
  d := Shist.CommitDiff(ctx, Shist.ArchGet, pk, sha);
  CheckErr(Sidx.Close(z), "Close shist diff");
  IF d = NIL THEN outText := "NULL"
  ELSE outText := Json.Text(d, {1})
  END;
  CheckErr(Files.WriteText(outPath, outText), "write diff")
END CmdShistDiff;

PROCEDURE CmdShidxOps(scriptPath, outPath: STRING);
VAR
  script, line, op, a1, a2, a3, h: STRING;
  lst: Strings.List;
  i, p1, p2, p3, cnt: INTEGER;
  z: Sidx.Archive;
  idx: Json.Node;
  ok: BOOLEAN;
  sb: Strings.Builder;
  err: GO.Error;
BEGIN
  Shidx.ClearCache();
  script := Files.ReadText(scriptPath, err);
  CheckErr(err, "read script");
  lst := Strings.Split(script, Nl());
  sb := Strings.NewBuilder();
  FOR i := 0 TO Strings.Count(lst) - 1 DO
    line := Strings.TrimSpace(Strings.Item(lst, i));
    IF line # "" THEN
      p1 := Strings.Find(line, "|", 0);
      IF p1 < 0 THEN
        op := line; a1 := ""; a2 := ""; a3 := ""
      ELSE
        op := Strings.Slice(line, 0, p1);
        p2 := Strings.Find(line, "|", p1 + 1);
        IF p2 < 0 THEN
          a1 := Strings.Slice(line, p1 + 1, LEN(line));
          a2 := ""; a3 := ""
        ELSE
          a1 := Strings.Slice(line, p1 + 1, p2);
          p3 := Strings.Find(line, "|", p2 + 1);
          IF p3 < 0 THEN
            a2 := Strings.Slice(line, p2 + 1, LEN(line));
            a3 := ""
          ELSE
            a2 := Strings.Slice(line, p2 + 1, p3);
            a3 := Strings.Slice(line, p3 + 1, LEN(line))
          END
        END
      END;
      IF op = "clear" THEN
        Shidx.ClearCache();
        Strings.Add(sb, "CLEAR" + Nl())
      ELSIF op = "index" THEN
        z := Sidx.Open(a1, err);
        CheckErr(err, "Open idx " + a1);
        idx := Shidx.RepoIndex(a1, z, a2, err);
        CheckErr(err, "RepoIndex " + a1);
        CheckErr(Sidx.Close(z), "Close idx");
        IF a3 # "-" THEN
          CheckErr(Files.WriteText(a3, Json.Text(idx, {1})),
            "write idx")
        END;
        Strings.Add(sb, "INDEX|" +
          Strings.IntToStr(Json.KeyCount(idx)) + Nl())
      ELSIF op = "count" THEN
        z := Sidx.Open(a1, err);
        CheckErr(err, "Open cnt " + a1);
        cnt := Shidx.RepoCount(a1, z, a2, err);
        CheckErr(err, "RepoCount " + a1);
        CheckErr(Sidx.Close(z), "Close cnt");
        Strings.Add(sb, "COUNT|" + Strings.IntToStr(cnt) + Nl())
      ELSIF op = "count_of" THEN
        ok := Shidx.CountOf(a1, a2, cnt);
        IF ok THEN
          Strings.Add(sb, "COUNTOF|1|" +
            Strings.IntToStr(cnt) + Nl())
        ELSE
          Strings.Add(sb, "COUNTOF|0|0" + Nl())
        END
      ELSIF op = "load" THEN
        ok := Shidx.Load(a1, h, idx, cnt);
        IF ok THEN
          IF a2 # "-" THEN
            CheckErr(Files.WriteText(a2, Json.Text(idx, {1})),
              "write load")
          END;
          Strings.Add(sb, "LOAD|1|" + h + "|" +
            Strings.IntToStr(cnt) + Nl())
        ELSE
          Strings.Add(sb, "LOAD|0||0" + Nl())
        END
      ELSIF op = "save" THEN
        idx := Json.Parse(Files.ReadText(a3, err), err);
        CheckErr(err, "parse save idx");
        cnt := 0;
        Shidx.Save(a1, a2, idx, cnt);
        Strings.Add(sb, "SAVE" + Nl())
      ELSE
        Fail("bad shidx op: " + op)
      END
    END
  END;
  CheckErr(Files.WriteText(outPath, Strings.Text(sb)), "w")
END CmdShidxOps;

BEGIN
  IF Os.ArgCount() < 1 THEN Fail("missing cmd") END;
  cmd := Os.Arg(1);
  IF cmd = "unified" THEN
    CmdUnified(Os.Arg(2), Os.Arg(3), Os.Arg(4), Os.Arg(5))
  ELSIF cmd = "sidx_dump" THEN
    CmdSidxDump(Os.Arg(2), Os.Arg(3))
  ELSIF cmd = "sidx_conc" THEN
    CmdSidxConc(Os.Arg(2))
  ELSIF cmd = "sidx_bad" THEN
    CmdSidxBad(Os.Arg(2))
  ELSIF cmd = "sidx_big" THEN
    CmdSidxBig(Os.Arg(2), Os.Arg(3))
  ELSIF cmd = "sstore_build" THEN
    CmdSstoreBuild(Os.Arg(2), Os.Arg(3), Os.Arg(4), Os.Arg(5),
      Os.Arg(6), Os.Arg(7))
  ELSIF cmd = "sstore_big" THEN
    CmdSstoreBig(Os.Arg(2), Os.Arg(3), Os.Arg(4))
  ELSIF cmd = "sstore_fail_append" THEN
    CmdSstoreFailAppend(Os.Arg(2), Os.Arg(3), Os.Arg(4),
      Os.Arg(5))
  ELSIF cmd = "sstore_ro" THEN
    CmdSstoreRO(Os.Arg(2), Os.Arg(3), Os.Arg(4), Os.Arg(5))
  ELSIF cmd = "recover" THEN
    CmdRecover(Os.Arg(2))
  ELSIF cmd = "recover_all" THEN
    CmdRecoverAll(Os.Arg(2))
  ELSIF cmd = "shist_validate" THEN
    CmdShistValidate(Os.Arg(2), Os.Arg(3), Os.Arg(4))
  ELSIF cmd = "shist_history" THEN
    CmdShistHistory(Os.Arg(2), Os.Arg(3), Os.Arg(4), Os.Arg(5))
  ELSIF cmd = "shist_build_index" THEN
    CmdShistBuildIndex(Os.Arg(2), Os.Arg(3), Os.Arg(4),
      Os.Arg(5), Os.Arg(6), Os.Arg(7))
  ELSIF cmd = "shist_diff" THEN
    CmdShistDiff(Os.Arg(2), Os.Arg(3), Os.Arg(4), Os.Arg(5))
  ELSIF cmd = "shidx_ops" THEN
    CmdShidxOps(Os.Arg(2), Os.Arg(3))
  ELSE
    Fail("unknown cmd: " + cmd)
  END
END ObsTest.
"""


gold = fixlib.Gold("obs")


@unittest.skipUnless(
    Path(CFG.OGO).is_file() and Path(CFG.GO).is_file(),
    "OGO or GO missing")
class ServerModules(unittest.TestCase):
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
        type(self)._exe = build_driver(
            self, self._dir, "ObsTest", _OBS_MOD)
        return type(self)._exe

    def _run_drv(self, *args):
        r = run(self._driver(), *args)
        self.assertEqual(r.returncode, 0, _out(r))
        return lines(r.stdout).decode("utf-8")

    def test_unified_lines(self):
        w = self._dir / "u"
        w.mkdir(exist_ok=True)
        old_p, new_p, out_p = w / "old", w / "new", w / "out"

        def run_diff(old_b: bytes, new_b: bytes, budget: int):
            old_p.write_bytes(old_b)
            new_p.write_bytes(new_b)
            self._run_drv("unified", old_p, new_p, str(budget), out_p)
            parts = out_p.read_bytes().decode("utf-8", "replace").split("\n")
            if parts and parts[-1] == "":
                parts = parts[:-1]
            return (parts[0] == "1", int(parts[1]), int(parts[2]),
                    int(parts[3]), parts[4] == "1", parts[5:])

        # Non-UTF-8 rejected
        self.assertEqual(
            run_diff(b"\xff\xfe", b"ok\n", 100),
            (False, 100, 0, 0, False, []))
        self.assertEqual(
            run_diff(b"ok\n", b"\x80", 100),
            (False, 100, 0, 0, False, []))

        # Identical
        self.assertEqual(
            run_diff(b"a\nb\n", b"a\nb\n", 50),
            (True, 50, 0, 0, False, []))

        # Multi-hunk with CRLF and LF and truncation budgets
        old_lines = [f"line {i}\r\n" for i in range(25)]
        new_lines = list(old_lines)
        new_lines[2] = "LINE 2\r\n"
        new_lines[20] = "LINE 20\r\n"
        new_lines.insert(21, "added 21\n")
        py_lines = list(difflib.unified_diff(
            old_lines, new_lines, n=3))[2:]
        exp_add = sum(ln[:1] == "+" for ln in py_lines)
        exp_del = sum(ln[:1] == "-" for ln in py_lines)
        exp_stripped = [ln.rstrip("\r\n") for ln in py_lines]

        ok, b_left, adds, dels, trunc, got = run_diff(
            "".join(old_lines).encode("utf-8"),
            "".join(new_lines).encode("utf-8"),
            100)
        self.assertEqual(
            (ok, b_left, adds, dels, trunc, got),
            (True, 100 - len(py_lines), exp_add, exp_del, False,
             exp_stripped))

        # Exact budget: not truncated
        ok, b_left, adds, dels, trunc, got = run_diff(
            "".join(old_lines).encode("utf-8"),
            "".join(new_lines).encode("utf-8"),
            len(py_lines))
        self.assertEqual(
            (ok, b_left, adds, dels, trunc, got),
            (True, 0, exp_add, exp_del, False, exp_stripped))

        # Truncated budget: full add/del counts preserved, budget clamped 0
        ok, b_left, adds, dels, trunc, got = run_diff(
            "".join(old_lines).encode("utf-8"),
            "".join(new_lines).encode("utf-8"),
            4)
        self.assertEqual(
            (ok, b_left, adds, dels, trunc, got),
            (True, 0, exp_add, exp_del, True, exp_stripped[:4]))

        # compare with the diff of a real commit
        b1, r1 = _obj(b"a\nb\nc\n")
        b2, r2 = _obj(b"a\nB\nc\nd\n")
        t1_sha, t1_raw = _obj(b'{"f.txt":"' + b1.encode() + b'"}')
        t2_sha, t2_raw = _obj(b'{"f.txt":"' + b2.encode() + b'"}')
        c1_sha, c1_raw = _obj(
            b'{"tree":"' + t1_sha.encode() +
            b'","parent":"","author":"u","timestamp":"1","message":"m1"}')
        c2_sha, c2_raw = _obj(
            b'{"tree":"' + t2_sha.encode() +
            b'","parent":"' + c1_sha.encode() +
            b'","author":"u","timestamp":"2","message":"m2"}')
        store = {b1: r1, b2: r2, t1_sha: t1_raw, t2_sha: t2_raw,
                 c1_sha: c1_raw, c2_sha: c2_raw}
        f0 = gold.of(self)
        ok, b_left, adds, dels, trunc, got = run_diff(
            b"a\nb\nc\n", b"a\nB\nc\nd\n", 1000)
        self.assertTrue(ok)
        self.assertEqual((adds, dels, got),
                         (f0["add"], f0["del"], f0["lines"]))

    def test_sidx_interop(self):
        w = self._dir / "sidx"
        w.mkdir(exist_ok=True)
        objs = dict(_obj(f"obj-{i}".encode() * (i + 1)) for i in range(40))
        zpath = w / "repo.zip"
        fixlib.write_zip(zpath, sorted(objs.items()), next(iter(objs)))

        # Add legacy HEAD, duplicate object (last wins), deflated entry
        dup_sha = sorted(objs)[0]
        dup_raw = zlib.compress(b"dup-new-value")
        objs[dup_sha] = dup_raw
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(zpath, "a") as zf:
                zf.writestr("HEAD", "legacy-head\n")
                zf.writestr(fixlib.PREFIX + dup_sha, dup_raw)
                zf.writestr("deflated.txt", b"deflate-me-" * 50,
                            compress_type=zipfile.ZIP_DEFLATED)

        out_dir = w / "out1"
        out_dir.mkdir()
        self._run_drv("sidx_dump", zpath, out_dir)
        dump = (out_dir / "dump.txt").read_text("utf-8").splitlines()
        self.assertEqual(dump[0], next(iter(objs)))
        self.assertEqual(int(dump[1]), len(objs))
        got_map = {}
        for ln in dump[2:]:
            if ln.startswith("RAW:"):
                _, rsha, rsz = ln.split(":")
                self.assertEqual(
                    (out_dir / "raw.bin").read_bytes(), objs[rsha])
                self.assertEqual(int(rsz), len(objs[rsha]))
            elif ln.startswith("DEF:"):
                self.assertEqual(ln[4:], "deflate-me-" * 50)
            elif ln.startswith("HEADENT:"):
                self.assertEqual(ln[8:], "legacy-head")
            else:
                s, h = ln.split(":")
                got_map[s] = h
        self.assertEqual(
            got_map,
            {s: hashlib.sha256(v).hexdigest() for s, v in objs.items()})

        # Concurrent goroutine reads
        self.assertEqual(self._run_drv("sidx_conc", zpath), "CONC OK\n")

        # Legacy HEAD-only archive (no comment)
        leg_p = w / "legacy.zip"
        with zipfile.ZipFile(leg_p, "w") as zf:
            zf.writestr("HEAD", "  leg-sha \n")
            zf.writestr(fixlib.PREFIX + dup_sha, dup_raw)
        leg_out = w / "out_leg"
        leg_out.mkdir()
        self._run_drv("sidx_dump", leg_p, leg_out)
        self.assertEqual(
            (leg_out / "dump.txt").read_text("utf-8").splitlines()[0],
            "leg-sha")

        # Prepended data + ZIP64 extra field archive
        z64_p = w / "z64.zip"
        limit = zipfile.ZIP64_LIMIT
        zipfile.ZIP64_LIMIT = 16
        try:
            with zipfile.ZipFile(z64_p, "w") as zf:
                for s, v in list(objs.items())[:10]:
                    zf.writestr(fixlib.PREFIX + s, v)
                zf.comment = b"HEAD:z64head"
        finally:
            zipfile.ZIP64_LIMIT = limit
        z64_pre = w / "z64_pre.zip"
        z64_pre.write_bytes(b"PREPENDED_DATA" + z64_p.read_bytes())
        z64_out = w / "out_z64"
        z64_out.mkdir()
        self._run_drv("sidx_dump", z64_pre, z64_out)
        z64_dump = (z64_out / "dump.txt").read_text("utf-8").splitlines()
        self.assertEqual((z64_dump[0], int(z64_dump[1])), ("z64head", 10))

        # >65535 entries ZIP64 archive read by Sidx
        big_p = w / "many.zip"
        n_many = 65538
        with zipfile.ZipFile(big_p, "w") as zf:
            for i in range(n_many):
                sha = hashlib.sha256(f"m{i}".encode()).hexdigest()
                zf.writestr(fixlib.PREFIX + sha, b"x")
            zf.comment = b"HEAD:many"
        self.assertEqual(
            self._run_drv("sidx_big", big_p, str(n_many)),
            "BIG OK\n")

        # Corrupt / unsupported archives rejected with IsBadZip
        bad_plain = w / "bad_base.zip"
        s0, v0 = _obj(b"corrupt-test-payload")
        fixlib.write_zip(bad_plain, [(s0, v0)], s0)
        raw = bad_plain.read_bytes()
        with zipfile.ZipFile(bad_plain) as zf:
            start = zf.start_dir
        bad_cases = [
            b"not a zip at all",
            raw[:start] + b"XX" + raw[start + 2:],
            raw[:start + 20] + raw[-22:],
        ]
        # Corrupt local data -> bad CRC
        pos = raw.find(v0)
        self.assertGreaterEqual(pos, 0)
        crc_bad = bytearray(raw)
        crc_bad[pos] ^= 0xFF
        bad_cases.append(bytes(crc_bad))
        # Encrypted flag bit set in CD
        enc_bad = bytearray(raw)
        cd_pos = raw.find(b"PK\x01\x02", start)
        enc_bad[cd_pos + 8] |= 1
        bad_cases.append(bytes(enc_bad))
        # Unsupported method 99 in CD
        meth_bad = bytearray(raw)
        meth_bad[cd_pos + 10] = 99
        bad_cases.append(bytes(meth_bad))

        # Truncated deflated entry -> ReadDeflated fails with IsBadZip
        def_p = w / "def_trunc.zip"
        with zipfile.ZipFile(def_p, "w") as zf:
            zf.writestr(fixlib.PREFIX + s0, b"hello deflate " * 40,
                        compress_type=zipfile.ZIP_DEFLATED)
        def_raw = bytearray(def_p.read_bytes())
        def_cd = def_raw.rfind(b"PK\x01\x02")
        csize_orig = struct.unpack_from("<I", def_raw, def_cd + 20)[0]
        self.assertGreater(csize_orig, 6)
        struct.pack_into("<I", def_raw, def_cd + 20, 4)
        bad_cases.append(bytes(def_raw))

        for i, data in enumerate(bad_cases):
            bp = w / f"bad_{i}.zip"
            bp.write_bytes(data)
            self.assertEqual(self._run_drv("sidx_bad", bp), "BADZIP OK\n")

    def test_sstore_interop(self):
        w = self._dir / "sstore"
        w.mkdir(exist_ok=True)
        zpath = w / "repo.zip"
        s1, v1 = _obj(b"bytes-obj")
        s2, v2 = _obj(b"file-obj-" * 5000)
        s3, v3 = _obj(b"arc-obj-" * 3000)
        s4, v4 = _obj(b"idx-obj-" * 2000)

        (w / "b1.bin").write_bytes(v1)
        (w / "f2.bin").write_bytes(v2)
        pack_p = w / "pack.zip"
        with zipfile.ZipFile(pack_p, "w") as zf:
            zf.writestr(fixlib.PREFIX + s3, v3)
        src_p = w / "src.zip"
        fixlib.write_zip(src_p, [(s4, v4)], s4)

        spec1 = w / "spec1.txt"
        spec1.write_text(
            f"bytes|{s1}|{w / 'b1.bin'}\n"
            f"file|{s2}|{w / 'f2.bin'}\n",
            encoding="utf-8")
        # Append onto non-existent path -> calls Rewrite
        self.assertEqual(
            self._run_drv("sstore_build", zpath, "append", s2,
                          spec1, "-", "-"),
            "STORE OK\n")
        with zipfile.ZipFile(zpath) as zf:
            self.assertIsNone(zf.testzip())
            self.assertEqual(fixlib.read_head(zf), s2)
            self.assertEqual(zf.read(fixlib.PREFIX + s1),
                             zlib.decompress(v1))
            self.assertEqual(zf.read(fixlib.PREFIX + s2),
                             zlib.decompress(v2))
            start_before = zf.start_dir
        prefix_before = zpath.read_bytes()[:start_before]
        ino_before = os.stat(zpath).st_ino

        # In-place append from Arc + Sidx
        spec2 = w / "spec2.txt"
        spec2.write_text(
            f"arc|{s3}|{fixlib.PREFIX + s3}\n"
            f"idx|{s4}|-\n",
            encoding="utf-8")
        self.assertEqual(
            self._run_drv("sstore_build", zpath, "append", "h2",
                          spec2, pack_p, src_p),
            "STORE OK\n")
        self.assertEqual(os.stat(zpath).st_ino, ino_before)
        self.assertEqual(zpath.read_bytes()[:start_before], prefix_before)
        with zipfile.ZipFile(zpath) as zf, zipfile.ZipFile(zpath) as iz:
            self.assertIsNone(zf.testzip())
            self.assertEqual(fixlib.read_head(zf), "h2")
            self.assertEqual(fixlib.read_head(iz), "h2")
            self.assertEqual(fixlib.object_names(iz),
                             {s1, s2, s3, s4})
            self.assertEqual(iz.read(fixlib.PREFIX + s3),
                             zlib.decompress(v3))
            self.assertEqual(iz.read(fixlib.PREFIX + s4),
                             zlib.decompress(v4))

        # Rewrite reading from zpath itself (gc pattern: closes reader first)
        spec3 = w / "spec3.txt"
        spec3.write_text(f"idx|{s1}|-\nidx|{s4}|-\n", encoding="utf-8")
        self.assertEqual(
            self._run_drv("sstore_build", zpath, "rewrite", s4,
                          spec3, "-", zpath),
            "STORE OK\n")
        with zipfile.ZipFile(zpath) as zf:
            self.assertIsNone(zf.testzip())
            self.assertEqual(fixlib.read_head(zf), s4)
            self.assertEqual(fixlib.object_names(zf), {s1, s4})

        # Rollback on error mid-append
        orig = zpath.read_bytes()
        s5, _ = _obj(b"new1")
        s6, _ = _obj(b"missing")
        (w / "bad.bin").write_bytes(b"no zlib stream")
        self.assertEqual(
            self._run_drv("sstore_fail_append", zpath,
                          w / "bad.bin", s5, s6),
            "ROLLBACK OK\n")
        self.assertEqual(zpath.read_bytes(), orig)
        self.assertFalse(Path(str(zpath) + ".journal").exists())

        # >65535 entries ZIP64 written by Sstore.Rewrite
        big_z = w / "sstore_big.zip"
        self.assertEqual(
            self._run_drv("sstore_big", big_z, "65538", "bigh"),
            "STOREBIG OK\n")
        with zipfile.ZipFile(big_z) as zf, zipfile.ZipFile(big_z) as iz:
            self.assertIsNone(zf.testzip())
            self.assertEqual(fixlib.read_head(iz), "bigh")
            self.assertEqual(len(iz.namelist()), 65538)

        # Append onto archives with prepended prefix bytes (classic + ZIP64)
        for is_z64 in (False, True):
            pfx = b"PREPENDED_HDR!"
            pz = w / f"pfx_{is_z64}.zip"
            limit = zipfile.ZIP64_LIMIT
            if is_z64:
                zipfile.ZIP64_LIMIT = 16
            try:
                with zipfile.ZipFile(pz, "w") as zf:
                    zf.writestr(fixlib.PREFIX + s1, v1)
                    zf.comment = b"HEAD:" + s1.encode()
            finally:
                zipfile.ZIP64_LIMIT = limit
            pz.write_bytes(pfx + pz.read_bytes())
            pspec = w / f"pspec_{is_z64}.txt"
            pspec.write_text(f"bytes|{s2}|{w / 'f2.bin'}\n",
                             encoding="utf-8")
            self.assertEqual(
                self._run_drv("sstore_build", pz, "append", s2,
                              pspec, "-", "-"),
                "STORE OK\n")
            self.assertTrue(pz.read_bytes().startswith(pfx))
            with zipfile.ZipFile(pz) as zf:
                self.assertIsNone(zf.testzip())
                self.assertEqual(fixlib.read_head(zf), s2)
                self.assertEqual(zf.read(fixlib.PREFIX + s1), v1)
                self.assertEqual(zf.read(fixlib.PREFIX + s2),
                                 zlib.decompress(v2))
            p_out = w / f"pout_{is_z64}"
            p_out.mkdir()
            self._run_drv("sidx_dump", pz, p_out)
            pdump = (p_out / "dump.txt").read_text("utf-8").splitlines()
            self.assertEqual((pdump[0], int(pdump[1])), (s2, 2))
            got_p = dict(ln.split(":") for ln in pdump[2:4])
            self.assertEqual(got_p, {
                s1: hashlib.sha256(v1).hexdigest(),
                s2: hashlib.sha256(v2).hexdigest(),
            })

    def test_journal_recovery(self):
        w = self._dir / "rec"
        w.mkdir(exist_ok=True)
        zpath = w / "a.zip"
        s1, v1 = _obj(b"rec-1")
        fixlib.write_zip(zpath, [(s1, v1)], s1)
        orig = zpath.read_bytes()
        with zipfile.ZipFile(zpath) as zf:
            start = zf.start_dir
        whole_j = struct.pack("<Q", start) + orig[start:]
        jpath = Path(str(zpath) + ".journal")

        # Simulate mid-append crash
        jpath.write_bytes(whole_j)
        with open(zpath, "r+b") as f:
            f.seek(start)
            f.write(b"\x00" * 50)
            f.truncate()
        damaged = zpath.read_bytes()
        self.assertFalse(zipfile.is_zipfile(zpath))

        # OpenReadOnly sees pre-crash data without touching damaged zip/journal
        ro_head, ro_data = w / "ro_h", w / "ro_d"
        self._run_drv("sstore_ro", zpath, s1, ro_head, ro_data)
        self.assertEqual(ro_head.read_text("utf-8"), s1)
        self.assertEqual(ro_data.read_bytes(), v1)
        self.assertEqual(zpath.read_bytes(), damaged)
        self.assertTrue(jpath.exists())

        # Incomplete journal alongside a healthy archive is ignored & deleted
        good_z = w / "b.zip"
        s2, v2 = _obj(b"rec-2")
        fixlib.write_zip(good_z, [(s2, v2)], s2)
        good_orig = good_z.read_bytes()
        with zipfile.ZipFile(good_z) as zf:
            gstart = zf.start_dir
        gwhole_j = struct.pack("<Q", gstart) + good_orig[gstart:]
        gjpath = Path(str(good_z) + ".journal")
        for cut in (8, 20, len(gwhole_j) // 2, len(gwhole_j) - 1):
            gjpath.write_bytes(gwhole_j[:cut])
            self.assertEqual(self._run_drv("recover", good_z), "0\n")
            self.assertEqual(good_z.read_bytes(), good_orig)
            self.assertFalse(gjpath.exists())

        # RecoverAll repairs a.zip and drops partial b.zip.journal
        gjpath.write_bytes(gwhole_j[:-1])
        fixed = self._run_drv("recover_all", w).splitlines()
        self.assertEqual(fixed, [str(zpath)])
        self.assertEqual(zpath.read_bytes(), orig)
        self.assertEqual(good_z.read_bytes(), good_orig)
        self.assertFalse(jpath.exists())
        self.assertFalse(gjpath.exists())

        # A journal that cannot be read is kept, not dropped
        gjpath.mkdir()
        r = run(self._driver(), "recover", good_z)
        self.assertNotEqual(r.returncode, 0)
        self.assertTrue(gjpath.is_dir())
        gjpath.rmdir()

        # Journal whose comment contains "PK\x05\x06" still validates cleanly
        cz = w / "c.zip"
        fixlib.write_zip(cz, [(s1, v1)], "xPK\x05\x06y")
        corig = cz.read_bytes()
        cstart = corig.find(b"PK\x01\x02")
        self.assertGreater(cstart, 0)
        Path(str(cz) + ".journal").write_bytes(
            struct.pack("<Q", cstart) + corig[cstart:])
        with open(cz, "r+b") as f:
            f.seek(cstart)
            f.write(b"\x00" * 16)
            f.truncate()
        self.assertEqual(self._run_drv("recover", cz), "1\n")
        self.assertEqual(cz.read_bytes(), corig)

    def test_shist(self):
        w = self._dir / "shist"
        w.mkdir(exist_ok=True)
        objs = {}

        def put(data: bytes) -> str:
            s, r = _obj(data)
            objs[s] = r
            return s

        def mk_commit(tree, parent="", author="u", ts="1",
                      msg="m"):
            return put(json.dumps({
                "tree": tree, "parent": parent,
                "author": author, "timestamp": ts,
                "message": msg}, sort_keys=True).encode())

        # 1. LoadCommit & ReadTree validation
        b_txt = put(b"hello")
        t_good = put(json.dumps({"a.txt": b_txt}).encode())
        t_nonstr = put(json.dumps({"a.txt": 123}).encode())
        t_arr = put(b"[1,2]")
        c_good = mk_commit(t_good, msg="ok")
        c_min = put(json.dumps({"tree": t_good,
                                "message": "min"}).encode())
        c_no_tree = put(json.dumps({"message": "x"}).encode())
        c_no_msg = put(json.dumps({"tree": t_good}).encode())
        c_int_p = put(json.dumps({"tree": t_good, "parent": 1,
                                  "message": "m"}).encode())
        c_bool_a = put(json.dumps({"tree": t_good, "author": True,
                                   "message": "m"}).encode())
        c_null_t = put(json.dumps({"tree": t_good, "timestamp": None,
                                   "message": "m"}).encode())
        c_list_m = put(json.dumps({"tree": t_good,
                                   "message": ["a"]}).encode())
        c_bad_zlib = hashlib.sha256(b"corrupt").hexdigest()
        objs[c_bad_zlib] = b"not-zlib"
        c_bad_utf8 = hashlib.sha256(b"\xff\xfe").hexdigest()
        objs[c_bad_utf8] = zlib.compress(b'{"tree":"' +
                                         t_good.encode() +
                                         b'","message":"\xff"}')

        zval = w / "val.zip"
        fixlib.write_zip(zval, sorted(objs.items()), c_good)
        spec_val = w / "val_spec.txt"
        missing_sha = "0" * 64
        spec_val.write_text("\n".join([
            f"commit|{c_good}",
            f"commit|{c_min}",
            f"commit|{c_no_tree}",
            f"commit|{c_no_msg}",
            f"commit|{c_int_p}",
            f"commit|{c_bool_a}",
            f"commit|{c_null_t}",
            f"commit|{c_list_m}",
            f"commit|{t_arr}",
            f"commit|{b_txt}",
            f"commit|{c_bad_zlib}",
            f"commit|{c_bad_utf8}",
            f"commit|{missing_sha}",
            f"tree|{t_good}",
            f"tree|{t_nonstr}",
            f"tree|{t_arr}",
            f"tree|{b_txt}",
            f"tree|{missing_sha}",
        ]) + "\n", encoding="utf-8")
        val_out = w / "val_out.txt"
        self._run_drv("shist_validate", zval, spec_val, val_out)
        got_val = val_out.read_text("utf-8").splitlines()
        self.assertEqual(got_val, [
            f"1|{t_good}||u|1|ok",
            f"1|{t_good}||||min",
            "0", "0", "0", "0", "0", "0", "0", "0", "0", "0", "0",
            "1|",
            "1|bad object name for 'a.txt'",
            "0", "0", "0",
        ])

        # 2. History limit & cycle guard
        cyc_a = hashlib.sha256(b"cyc_a").hexdigest()
        cyc_b = hashlib.sha256(b"cyc_b").hexdigest()
        # Craft cyclic commits by referencing each other
        h_objs = dict(objs)
        ca_sha = put(json.dumps({"tree": t_good, "parent": "",
                                 "message": "c1"}).encode())
        cb_sha = put(json.dumps({"tree": t_good, "parent": ca_sha,
                                 "message": "c2"}).encode())
        cc_sha = put(json.dumps({"tree": t_good, "parent": cb_sha,
                                 "message": "c3"}).encode())
        h_objs = dict(objs)
        # Self-cycle commit (sha won't match content, which is valid)
        h_objs[cyc_a] = zlib.compress(json.dumps({
            "tree": t_good, "parent": cyc_b,
            "message": "ca"}).encode())
        h_objs[cyc_b] = zlib.compress(json.dumps({
            "tree": t_good, "parent": cyc_a,
            "message": "cb"}).encode())
        zhist = w / "hist.zip"
        fixlib.write_zip(zhist, sorted(h_objs.items()), cc_sha)
        hout = w / "hist_out.txt"
        self._run_drv("shist_history", zhist, cc_sha, "0", hout)
        self.assertEqual(hout.read_text("utf-8").splitlines(), [
            f"{cc_sha}:c3", f"{cb_sha}:c2", f"{ca_sha}:c1"])
        self._run_drv("shist_history", zhist, cc_sha, "2", hout)
        self.assertEqual(hout.read_text("utf-8").splitlines(), [
            f"{cc_sha}:c3", f"{cb_sha}:c2"])
        self._run_drv("shist_history", zhist, cyc_a, "0", hout)
        self.assertEqual(hout.read_text("utf-8").splitlines(), [
            f"{cyc_a}:ca", f"{cyc_b}:cb"])

        # 3. Incremental BuildIndex (randomized + fast-forward + force + gc)
        rnd = random.Random(42)
        b_objs = {}
        files = {}
        heads = []
        for n in range(18):
            if n % 4 != 3:
                for _ in range(rnd.randrange(1, 4)):
                    p = f"d{rnd.randrange(2)}/f{rnd.randrange(6)}"
                    if p in files and rnd.random() < 0.3:
                        del files[p]
                    else:
                        d = f"{p} {n}".encode()
                        s, r = _obj(d)
                        b_objs[s] = r
                        files[p] = s
            ts_raw = json.dumps(files, sort_keys=True).encode()
            tsha, traw = _obj(ts_raw)
            b_objs[tsha] = traw
            cs_raw = json.dumps({
                "tree": tsha,
                "parent": heads[-1] if heads else "",
                "author": "u", "timestamp": str(n),
                "message": f"m{n}"}).encode()
            csha, craw = _obj(cs_raw)
            b_objs[csha] = craw
            heads.append(csha)

        zidx = w / "bidx.zip"
        fixlib.write_zip(zidx, sorted(b_objs.items()), heads[-1])
        base_head = heads[11]
        base_index, base_count = gold.of(
            self)
        base_p = w / "base_idx.json"
        base_p.write_text(json.dumps(base_index), encoding="utf-8")
        idx_out = w / "idx_out.json"
        self._run_drv("shist_build_index", zidx, heads[-1],
                      base_head, base_p, str(base_count), idx_out)
        got = json.loads(idx_out.read_text("utf-8"))
        exp_idx, exp_cnt = gold.of(
            self)
        self.assertEqual(got["count"], exp_cnt)
        self.assertEqual(got["index"], exp_idx)
        # Only commits heads[12..17] + base_head (11) walked
        for old_h in heads[:11]:
            self.assertNotIn(old_h, got["gets"])
        for new_h in heads[11:]:
            self.assertIn(new_h, got["gets"])

        # Disjoint base (force push) -> full rebuild
        self._run_drv("shist_build_index", zidx, heads[-1],
                      c_good, base_p, str(base_count), idx_out)
        got_force = json.loads(idx_out.read_text("utf-8"))
        self.assertEqual(got_force["count"], exp_cnt)
        self.assertEqual(got_force["index"], exp_idx)

        # gc N: oldest kept commit's parent missing
        gc_objs = {k: v for k, v in b_objs.items()
                   if k not in heads[:6]}
        zgc = w / "gc.zip"
        fixlib.write_zip(zgc, sorted(gc_objs.items()), heads[-1])
        self._run_drv("shist_build_index", zgc, heads[-1],
                      "-", "-", "0", idx_out)
        got_gc = json.loads(idx_out.read_text("utf-8"))
        exp_gc_idx, exp_gc_cnt = gold.of(
            self)
        self.assertEqual(got_gc["count"], exp_gc_cnt)
        self.assertEqual(got_gc["index"], exp_gc_idx)

        # 4. CommitDiff: A/M/D, binary, >1MB blob, missing/corrupt, lines limit
        d_objs = {}

        def dput(data: bytes) -> str:
            s, r = _obj(data)
            d_objs[s] = r
            return s

        b_old = dput(b"1\n2\n3\n")
        b_new = dput(b"1\ntwo\n3\n")
        b_del = dput(b"gone\n")
        b_add = dput(b"added\n")
        b_bin1 = dput(b"\xff\x00\x01")
        b_bin2 = dput(b"\xff\x00\x02")
        # 1.2 MB blob (compressible zeros) AND 2.5 MB incompressible-ish
        b_big_z = dput(b"Z\n" * (600 * 1024))
        b_big_rand = dput(
            random.Random(1).randbytes(3 * 1024 * 1024))
        b_miss = "a" * 64
        b_corr = hashlib.sha256(b"bad-blob").hexdigest()
        d_objs[b_corr] = b"bad-zlib-stream"
        # >10,000 diff lines across files
        b_many1 = dput("".join(f"L{i}\n" for i in range(6000)).encode())
        b_many2 = dput("".join(f"X{i}\n" for i in range(6000)).encode())

        dt1 = dput(json.dumps({
            "a_mod.txt": b_old, "b_del.txt": b_del,
            "d_bin.bin": b_bin1, "e_bigz.txt": b_old,
            "f_bigrand.bin": b_old, "g_miss.txt": b_old,
            "h_corr.txt": b_old, "z_many.txt": b_many1,
        }, sort_keys=True).encode())
        dt2 = dput(json.dumps({
            "a_mod.txt": b_new, "c_add.txt": b_add,
            "d_bin.bin": b_bin2, "e_bigz.txt": b_big_z,
            "f_bigrand.bin": b_big_rand, "g_miss.txt": b_miss,
            "h_corr.txt": b_corr, "z_many.txt": b_many2,
        }, sort_keys=True).encode())
        dc1 = dput(json.dumps({
            "tree": dt1, "parent": "", "author": "a",
            "timestamp": "1", "message": "init"}).encode())
        dc2 = dput(json.dumps({
            "tree": dt2, "parent": dc1, "author": "b",
            "timestamp": "2", "message": "chg"}).encode())

        zdiff = w / "diff.zip"
        fixlib.write_zip(zdiff, sorted(d_objs.items()), dc2)
        diff_out = w / "diff.json"
        for use_pk in ("1", "0"):
            self._run_drv("shist_diff", zdiff, dc2, use_pk, diff_out)
            got_d = json.loads(diff_out.read_text("utf-8"))
            py_d = gold.of(self)
            self.assertEqual(got_d, py_d, f"use_pk={use_pk}")
        # After the last line of the page no file is read
        dt3 = dput(json.dumps({
            "a_many.txt": b_many2, "b_many.txt": b_many1,
            "c_miss.txt": b_miss}, sort_keys=True).encode())
        dc3 = dput(json.dumps({
            "tree": dt3, "parent": "", "author": "a",
            "timestamp": "3", "message": "big"}).encode())
        fixlib.write_zip(zdiff, sorted(d_objs.items()), dc3)
        self._run_drv("shist_diff", zdiff, dc3, "1", diff_out)
        a, b, c = json.loads(diff_out.read_text("utf-8"))["files"]
        self.assertEqual((a["add"], a["note"]), (6000, ""))
        self.assertEqual((b["add"], b["note"]),
                         (6000, "diff truncated"))
        self.assertEqual(c, {"path": "c_miss.txt", "lines": [],
                             "status": "A",
                             "note": "diff truncated"})
        fixlib.write_zip(zdiff, sorted(d_objs.items()), dc2)
        # Non-commit returns NULL
        self._run_drv("shist_diff", zdiff, b_old, "1", diff_out)
        self.assertEqual(diff_out.read_text("utf-8"), "NULL")
        # Valid zlib bytes with corrupted ZIP central-directory CRC-32
        raw_z = bytearray(zdiff.read_bytes())
        with zipfile.ZipFile(zdiff) as zf:
            cd_start = zf.start_dir
        nm_pos = raw_z.find(
            (fixlib.PREFIX + b_new).encode("utf-8"), cd_start)
        self.assertGreater(nm_pos, cd_start)
        cd_rec = nm_pos - 46
        self.assertEqual(raw_z[cd_rec:cd_rec + 4], b"PK\x01\x02")
        raw_z[cd_rec + 16] ^= 0xFF
        zdiff_crc = w / "diff_crc.zip"
        zdiff_crc.write_bytes(bytes(raw_z))
        self._run_drv("shist_diff", zdiff_crc, dc2, "1", diff_out)
        got_crc = json.loads(diff_out.read_text("utf-8"))
        by_path = {x["path"]: x for x in got_crc["files"]}
        self.assertEqual(by_path["a_mod.txt"]["note"],
                         "object is corrupted")

    def test_shidx(self):
        w = self._dir / "shidx"
        w.mkdir(exist_ok=True)

        class MemRepo:
            def __init__(self):
                self.objs, self.head = {}, ""

            def commit(self, files: dict, msg: str) -> str:
                t_map = {}
                for p, d in files.items():
                    s, r = _obj(d)
                    self.objs[s] = r
                    t_map[p] = s
                ts, tr = _obj(json.dumps(
                    t_map, sort_keys=True).encode())
                self.objs[ts] = tr
                cs, cr = _obj(json.dumps({
                    "tree": ts, "parent": self.head, "author": "u",
                    "timestamp": msg, "message": msg}).encode())
                self.objs[cs] = cr
                self.head = cs
                return cs

        r = MemRepo()
        heads = [r.commit({"a.txt": f"v{i}".encode(),
                           "b.txt": b"const"}, f"m{i}")
                 for i in range(5)]
        zpath = w / "repo.zip"
        fixlib.write_zip(zpath, sorted(r.objs.items()), r.head)

        # 1. a kept index file -> Oberon Shidx.RepoIndex & CountOf,
        #    then fast-forward push in Oberon, then the file is read
        py_idx, py_cnt = gold.of(self)
        fixlib.idx_path(zpath).write_bytes(gold.of(
            self))
        # Verify CountOf reads header only (even if body were invalid)
        script = w / "s1.txt"
        out1 = w / "o1.txt"
        idx1_json = w / "idx1.json"
        idx2_json = w / "idx2.json"
        script.write_text("\n".join([
            f"count_of|{zpath}|{heads[3]}",
            f"count_of|{zpath}|{'0' * 64}",
            f"load|{zpath}|{idx1_json}",
            f"index|{zpath}|{r.head}|{idx2_json}",
            f"count|{zpath}|{r.head}",
        ]) + "\n", encoding="utf-8")
        self._run_drv("shidx_ops", script, out1)
        lines1 = out1.read_text("utf-8").splitlines()
        self.assertEqual(lines1, [
            "COUNTOF|1|4",
            "COUNTOF|0|0",
            f"LOAD|1|{heads[3]}|4",
            "INDEX|2",
            "COUNT|5",
        ])
        self.assertEqual(json.loads(idx1_json.read_text("utf-8")),
                         py_idx)
        full_idx, full_cnt = gold.of(
            self)
        self.assertEqual(json.loads(idx2_json.read_text("utf-8")),
                         full_idx)
        # the Oberon-written .zip.idx
        self.assertEqual(fixlib.idx_read(zpath),
                         (r.head, full_idx, 5))

        # 2. Fast-forward proof: remove heads[0..2] from ZIP,
        #    add heads[5] on top of heads[4] (already in .idx) ->
        #    Oberon walks ONLY heads[5] and stops at heads[4]!
        h5 = r.commit({"c.txt": b"new"}, "m5")
        ff_objs = {k: v for k, v in r.objs.items()
                   if k not in heads[:3]}
        fixlib.write_zip(zpath, sorted(ff_objs.items()), h5)
        idx3_json = w / "idx3.json"
        script.write_text(f"index|{zpath}|{h5}|{idx3_json}\n",
                          encoding="utf-8")
        self._run_drv("shidx_ops", script, out1)
        exp_ff, exp_ff_cnt = gold.of(
            self)
        self.assertEqual(json.loads(idx3_json.read_text("utf-8")),
                         exp_ff)
        self.assertEqual(fixlib.idx_read(zpath),
                         (h5, exp_ff, exp_ff_cnt))

        # 3. Corrupted .zip.idx files fall back cleanly and rebuild
        #    plus CountOf header-only check
        idx_file = fixlib.idx_path(zpath)
        top = fixlib.IDX_MAGIC + json.dumps(
            {"head": h5, "count": 6}).encode() + b"\n"
        bad_ref = zlib.compress(json.dumps(
            {"commits": [], "paths": {"a": [0]}}).encode())
        bad_bool = zlib.compress(json.dumps(
            {"commits": [["h", "a", "t", "m"]],
             "paths": {"a": [True]}}).encode())
        fixlib.write_zip(zpath, sorted(r.objs.items()), h5)
        for dmg in (None, b"junk", top, top + b"junk",
                    top + zlib.compress(b"[1]"), top + bad_ref,
                    top + bad_bool,
                    top.replace(b"6", b"-6") + bad_ref,
                    top.replace(b"6", b"6.5") + bad_ref,
                    top.replace(b"6", b"true") + bad_ref,
                    zlib.compress(json.dumps({
                        "head": h5, "commits": [],
                        "paths": {}}).encode())):
            if dmg is None:
                idx_file.unlink(missing_ok=True)
            else:
                idx_file.write_bytes(dmg)
            script.write_text(
                f"load|{zpath}|-\nindex|{zpath}|{h5}|{idx3_json}\n",
                encoding="utf-8")
            self._run_drv("shidx_ops", script, out1)
            self.assertEqual(out1.read_text("utf-8").splitlines(),
                             ["LOAD|0||0", "INDEX|3"])
            self.assertEqual(
                json.loads(idx3_json.read_text("utf-8")), exp_ff)
            self.assertEqual(fixlib.idx_read(zpath)[::2], (h5, 6))

        # CountOf succeeds from header alone without zlib decode
        idx_file.write_bytes(top + b"corrupt-zlib-body")
        script.write_text(f"count_of|{zpath}|{h5}\n", encoding="utf-8")
        self._run_drv("shidx_ops", script, out1)
        self.assertEqual(out1.read_text("utf-8"), "COUNTOF|1|6\n")

        # 4. LRU eviction past 8 repos (and MRU touch behavior)
        z_data = zpath.read_bytes()
        repos = []
        for i in range(9):
            rp = w / f"lru_{i}.zip"
            rp.write_bytes(z_data)
            repos.append(rp)
        cmds2 = [f"index|{rp}|{h5}|-" for rp in repos[:8]]
        # Memory cache MRU->LRU: 7,6,5,4,3,2,1,0
        # Touch 0 -> MRU->LRU: 0,7,6,5,4,3,2,1 (1 is now LRU!)
        cmds2.append(f"index|{repos[0]}|{h5}|-")
        # Add 8 -> evicts 1! MRU->LRU: 8,0,7,6,5,4,3,2
        cmds2.append(f"index|{repos[8]}|{h5}|-")
        # Overwrite disk .idx of 0, 1, 2, 8 with stale header so disk
        # no longer matches h5; CountOf(rp, h5) tests memory cache!
        stale = w / "stale_empty.json"
        stale.write_text("{}", encoding="utf-8")
        for idx_i in (0, 1, 2, 8):
            cmds2.append(f"save|{repos[idx_i]}|{'0' * 64}|{stale}")
        for idx_i in (0, 1, 2, 8):
            cmds2.append(f"count_of|{repos[idx_i]}|{h5}")
        script.write_text("\n".join(cmds2) + "\n", encoding="utf-8")
        self._run_drv("shidx_ops", script, out1)
        got_lru = out1.read_text("utf-8").splitlines()[-4:]
        # 0, 2, 8 still in memory cache; 1 was evicted!
        self.assertEqual(got_lru, [
            "COUNTOF|1|6",
            "COUNTOF|0|0",
            "COUNTOF|1|6",
            "COUNTOF|1|6",
        ])


if __name__ == "__main__":
    unittest.main()
