"""
Tests of the Oberon server modules Sops, Sauth and Sntfy:
a driver program built from src/ works on repositories,
users files and packs; the results are compared with the
answers kept in sops.dat.
Run: python -m unittest tests.test_sops
"""
import contextlib
import hashlib
import json
import os
import random
import queue
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings
import zipfile
import zlib
from http.server import (BaseHTTPRequestHandler,
                         ThreadingHTTPServer)
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fixlib  # noqa: E402
from drvutil import build_driver, obj, out  # noqa: E402
from srvutil import free_port  # noqa: E402
from test_ob7 import CFG, NOWINDOW, lines, run  # noqa: E402

WINDOWS = sys.platform == "win32"
gold = fixlib.Gold("sops")

_SOPS_MOD = """MODULE SopsTest;

IMPORT Files, GO, Json, Os, Sauth, Sblob, Shist, Sidx, Sntfy,
  Sops, Sstore, Strings, Vcol, Vvalid;

TYPE
  Worker = POINTER TO WorkerDesc;
  WorkerDesc = RECORD
    id: INTEGER;
    name, path, head, want: STRING;
    have: Vcol.StrList;
    done, go, fin: GO.Chan
  END;

VAR
  cmd: STRING;
  mu: GO.Mutex;
  inReaders, inWriters: ARRAY 3 OF INTEGER;
  maxReaders: INTEGER;
  flag: BOOLEAN;

PROCEDURE PrintLn(s: STRING);
VAR line: STRING;
BEGIN
  line := s + 0AX;
  Os.WriteStdout(line)
END PrintLn;

PROCEDURE Fail(msg: STRING);
BEGIN
  PrintLn("FAIL: " + msg);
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

PROCEDURE Int(s: STRING): INTEGER;
VAR n: INTEGER; err: GO.Error;
BEGIN
  n := Strings.StrToInt(s, err);
  CheckErr(err, "number " + s);
  RETURN n
END Int;

PROCEDURE Lines(path: STRING): Vcol.StrList;
VAR
  data, s, nl: STRING;
  lst: Strings.List;
  res: Vcol.StrList;
  i: INTEGER;
  err: GO.Error;
BEGIN
  data := Files.ReadText(path, err);
  CheckErr(err, "read " + path);
  nl := ""; nl := nl + 0AX;
  lst := Strings.Split(data, nl);
  res := Vcol.NewList();
  FOR i := 0 TO Strings.Count(lst) - 1 DO
    s := Strings.Item(lst, i);
    IF s # "" THEN Vcol.ListAdd(res, s) END
  END;
  RETURN res
END Lines;

PROCEDURE Join(l: Vcol.StrList): STRING;
VAR sb: Strings.Builder; i: INTEGER;
BEGIN
  sb := Strings.NewBuilder();
  FOR i := 0 TO Vcol.ListLen(l) - 1 DO
    Strings.Add(sb, Vcol.ListGet(l, i));
    Strings.Add(sb, ",")
  END;
  RETURN Strings.Text(sb)
END Join;

PROCEDURE Open(path: STRING): Sops.Archive;
VAR a: Sops.Archive; err: GO.Error;
BEGIN
  Sops.Acquire(path, a, err);
  CheckErr(err, "Acquire " + path);
  RETURN a
END Open;

(* ---- negotiation ---- *)

PROCEDURE SinceWorker(w: Worker);
VAR a: Sops.Archive; res: STRING; err: GO.Error;
  l: Vcol.StrList; i: INTEGER;
BEGIN
  res := "";
  FOR i := 0 TO 20 DO
    a := Open(w.path);
    l := Sops.Since(a, w.head, w.have, err);
    Sops.Release(a);
    IF (err # NIL) OR (Join(l) # w.want) THEN res := "bad" END
  END;
  GO.Send(w.done, res)
END SinceWorker;

PROCEDURE CmdNegotiate(path, namesFile, head: STRING);
VAR
  a: Sops.Archive;
  names, l: Vcol.StrList;
  w: Worker;
  done: GO.Chan;
  i: INTEGER;
  want, res: STRING;
  err: GO.Error;
BEGIN
  names := Lines(namesFile);
  a := Open(path);
  PrintLn("M " + Join(Sops.Missing(a, names)));
  l := Sops.Since(a, head, names, err);
  CheckErr(err, "Since");
  want := Join(l);
  PrintLn("S " + want);
  Sops.Release(a);
  (* parallel requests with different arguments *)
  GO.Open(done, 16);
  FOR i := 0 TO 15 DO
    NEW(w);
    w.path := path; w.done := done; w.head := head;
    w.have := Vcol.NewList(); w.want := "";
    a := Open(path);
    IF ODD(i) THEN w.have := Lines(namesFile) END;
    w.want := Join(Sops.Since(a, head, w.have, err));
    Sops.Release(a);
    GO.Spawn1(SinceWorker, w)
  END;
  FOR i := 0 TO 15 DO
    Must(GO.Receive(done, res) & (res = ""), "parallel since")
  END
END CmdNegotiate;

(* ---- push, as the server push ---- *)

PROCEDURE Reply(status: INTEGER; msg: STRING);
BEGIN
  PrintLn("E " + Strings.IntToStr(status) + " " + msg)
END Reply;

PROCEDURE Append(zip, newHead, oldHead: STRING; p: Sops.Pack;
  fresh: Vcol.StrList);
VAR sl: Sstore.SourceList; i: INTEGER;
BEGIN
  Sops.DropArchive(zip);
  IF (Vcol.ListLen(fresh) > 0) OR (newHead # oldHead) THEN
    sl := Sstore.NewSources();
    FOR i := 0 TO Vcol.ListLen(fresh) - 1 DO
      Sops.AddSource(p, Vcol.ListGet(fresh, i), sl)
    END;
    CheckErr(Sstore.Append(zip, sl, newHead), "Append")
  END
END Append;

PROCEDURE Push(zip: STRING; p: Sops.Pack; maxUnpacked: INTEGER;
  force: BOOLEAN; user, role: STRING; authorCheck, objOnly:
  BOOLEAN);
VAR
  b: Vvalid.Budget;
  bad, problem, newHead, oldHead, msg: STRING;
  tooLarge: BOOLEAN;
  a: Sops.Archive;
  ctx: Sops.PackCtx;
  fresh: Vcol.StrList;
  status: INTEGER;
  err: GO.Error;
BEGIN
  Vvalid.BudgetInit(b, maxUnpacked);
  Sops.CheckObjects(p, b, bad, tooLarge, err);
  IF err # NIL THEN
    Must(Sidx.IsBadZip(err), "pack error " + GO.Text(err));
    PrintLn("BADZIP")
  ELSIF tooLarge THEN
    Reply(413, "Objects unpack to more than " +
      Strings.IntToStr(maxUnpacked DIV 1048576) + " MB")
  ELSIF bad # "" THEN
    msg := "Invalid object '";
    msg := msg + bad;
    Reply(400, msg + "': bad name or hash")
  ELSE
    problem := Sops.PackHead(p, newHead, err);
    CheckErr(err, "PackHead");
    IF problem # "" THEN
      Reply(400, problem)
    ELSE
      a := Open(zip);
      oldHead := "";
      IF a # NIL THEN oldHead := a.head END;
      ctx := Sops.NewPackCtx(p, a);
      status := 0;
      IF objOnly THEN
        newHead := oldHead
      ELSE
        status := Sops.CheckPush(ctx, newHead, oldHead, force,
          user, role, authorCheck, msg)
      END;
      fresh := Sops.Fresh(p, a);
      Sops.Release(a);
      IF status # 0 THEN
        Reply(status, msg)
      ELSE
        Append(zip, newHead, oldHead, p, fresh);
        PrintLn("OK " + Strings.IntToStr(Vcol.ListLen(fresh))
          + " " + newHead)
      END
    END
  END
END Push;

PROCEDURE CmdPush;
VAR
  p: Sops.Pack;
  problem: STRING;
  info: Files.Info;
  err: GO.Error;
BEGIN
  p := Sops.OpenPack(Os.Arg(3), err);
  IF err # NIL THEN
    Must(Sidx.IsBadZip(err), "open error " + GO.Text(err));
    PrintLn("BADZIP")
  ELSE
    CheckErr(Files.Stat(Os.Arg(3), info), "stat pack");
    problem := Sops.PackProblem(p, info.Size);
    IF problem # "" THEN
      Reply(413, problem)
    ELSE
      Push(Os.Arg(2), p, Int(Os.Arg(4)), Os.Arg(5) = "1",
        Os.Arg(6), Os.Arg(7), Os.Arg(8) = "1", Os.Arg(9) = "1")
    END;
    Sops.ClosePack(p)
  END
END CmdPush;

PROCEDURE CmdGc(zip: STRING; keep: INTEGER);
VAR removed, kept, inCache, open: INTEGER; head: STRING;
  err: GO.Error; a: Sops.Archive;
BEGIN
  (* a cached archive must not stop the replace *)
  Sops.Acquire(zip, a, err);
  Sops.Release(a);
  err := Sops.CollectGarbage(zip, keep, removed, kept, head);
  IF err # NIL THEN
    PrintLn("ERR " + GO.Text(err))
  ELSE
    PrintLn("OK " + Strings.IntToStr(removed) + " " +
      Strings.IntToStr(kept) + " " + head)
  END;
  Sops.CacheState(inCache, open);
  Must((inCache = 0) & (open = 0), "gc leaves archives open")
END CmdGc;

(* ---- locks ---- *)

PROCEDURE WaitState(name: STRING; readers, waiting: INTEGER;
  writer: BOOLEAN);
VAR r, w, i: INTEGER; o, ok: BOOLEAN;
BEGIN
  i := 0;
  REPEAT
    ok := Sops.LockState(name, r, w, o) & (r = readers) &
      (w = waiting) & (o = writer);
    IF ~ok THEN GO.Sleep(1); INC(i) END
  UNTIL ok OR (i > 5000);
  Must(ok, "lock state " + name + ": " + Strings.IntToStr(r) +
    " " + Strings.IntToStr(w))
END WaitState;

PROCEDURE Writer(w: Worker);
VAR l: Sops.RepoLock; x: INTEGER; ok: BOOLEAN;
BEGIN
  Must(Sops.LockWrite(w.name, l), "LockWrite refused");
  GO.Send(w.done, "w");
  ok := GO.Receive(w.go, x);
  Sops.UnlockWrite(l)
END Writer;

PROCEDURE Reader(w: Worker);
VAR l: Sops.RepoLock;
BEGIN
  l := Sops.LockRead(w.name);
  GO.Send(w.done, "r");
  Sops.UnlockRead(l)
END Reader;

PROCEDURE Priority;
VAR
  a, b: Sops.RepoLock;
  w, r: Worker;
  got: STRING;
  n, q: INTEGER;
  o: BOOLEAN;
BEGIN
  a := Sops.LockRead("prio");
  b := Sops.LockRead("prio");
  WaitState("prio", 2, 0, FALSE);
  NEW(w); w.name := "prio";
  GO.Open(w.done, 4); GO.Open(w.go, 4);
  GO.Spawn1(Writer, w);
  WaitState("prio", 2, 1, FALSE);
  NEW(r); r.name := "prio"; r.done := w.done;
  GO.Spawn1(Reader, r);
  GO.Sleep(200);
  (* the new reader waits behind the waiting writer *)
  WaitState("prio", 2, 1, FALSE);
  Sops.UnlockRead(a);
  WaitState("prio", 1, 1, FALSE);
  Sops.UnlockRead(b);
  Must(GO.Receive(w.done, got) & (got = "w"), "writer first");
  GO.Sleep(100);
  WaitState("prio", 0, 0, TRUE);
  GO.Send(w.go, 1);
  Must(GO.Receive(w.done, got) & (got = "r"), "reader after");
  n := 0;
  WHILE Sops.LockState("prio", n, q, o) DO GO.Sleep(1) END;
  PrintLn("PRIORITY")
END Priority;

PROCEDURE Stress(w: Worker);
VAR
  i, k, x: INTEGER;
  l: Sops.RepoLock;
  write: BOOLEAN;
  name: STRING;
BEGIN
  FOR i := 0 TO 29 DO
    k := (w.id + i) MOD 3;
    name := "repo" + Strings.IntToStr(k);
    write := (w.id + i DIV 3) MOD 4 = 0;
    IF write THEN
      Must(Sops.LockWrite(name, l), "refused")
    ELSE
      l := Sops.LockRead(name)
    END;
    GO.Lock(mu);
    IF write THEN
      Must((inReaders[k] = 0) & (inWriters[k] = 0),
        "writer not alone");
      INC(inWriters[k])
    ELSE
      Must(inWriters[k] = 0, "reader with writer");
      INC(inReaders[k]);
      IF inReaders[k] > maxReaders THEN
        maxReaders := inReaders[k]
      END
    END;
    GO.Unlock(mu);
    GO.Sleep(1);
    GO.Lock(mu);
    IF write THEN
      Must((inReaders[k] = 0) & (inWriters[k] = 1),
        "writer not alone at end");
      DEC(inWriters[k])
    ELSE
      DEC(inReaders[k])
    END;
    GO.Unlock(mu);
    IF write THEN Sops.UnlockWrite(l)
    ELSE Sops.UnlockRead(l)
    END
  END;
  GO.Send(w.done, "")
END Stress;

PROCEDURE CmdLocks;
VAR
  w: Worker;
  done: GO.Chan;
  i, r, q: INTEGER;
  s: STRING;
  l: Sops.RepoLock;
  o: BOOLEAN;
BEGIN
  Priority;
  GO.Open(done, 32);
  FOR i := 0 TO 31 DO
    NEW(w); w.id := i; w.done := done;
    GO.Spawn1(Stress, w)
  END;
  FOR i := 0 TO 31 DO
    Must(GO.Receive(done, s), "stress")
  END;
  FOR i := 0 TO 2 DO
    Must(~Sops.LockState("repo" + Strings.IntToStr(i), r, q, o),
      "entry left")
  END;
  Must(maxReaders > 1, "readers never shared");
  Must(Sops.ActiveWrites() = 0, "active writes left");
  Must(Sops.LockWrite("Name", l), "refused");
  Must(Sops.LockState("name", r, q, o) = Vvalid.CaseInsensitive(
    ), "one lock per file");
  Sops.UnlockWrite(l);
  PrintLn("STRESS")
END CmdLocks;

PROCEDURE Drainer(w: Worker);
BEGIN
  Sops.DrainWrites;
  GO.Lock(mu); flag := TRUE; GO.Unlock(mu);
  GO.Send(w.done, "drained")
END Drainer;

PROCEDURE Drained(): BOOLEAN;
VAR b: BOOLEAN;
BEGIN
  GO.Lock(mu); b := flag; GO.Unlock(mu);
  RETURN b
END Drained;

PROCEDURE CmdDrain;
VAR
  a, b, r: Sops.RepoLock;
  w: Worker;
  s: STRING;
  refused: BOOLEAN;
  i: INTEGER;
BEGIN
  Must(Sops.LockWrite("a", a), "first write");
  NEW(w); GO.Open(w.done, 1);
  GO.Spawn1(Drainer, w);
  i := 0;
  refused := FALSE;
  WHILE ~refused & (i < 5000) DO
    IF Sops.LockWrite("b", b) THEN
      Sops.UnlockWrite(b); GO.Sleep(1); INC(i)
    ELSE
      refused := TRUE
    END
  END;
  Must(refused & (b = NIL), "write accepted while draining");
  GO.Sleep(100);
  Must(~Drained(), "drain did not wait");
  Must(Sops.ActiveWrites() = 1, "one active write");
  Sops.UnlockWrite(a);
  Must(GO.Receive(w.done, s) & Drained(), "drained");
  Must(Sops.ActiveWrites() = 0, "none active");
  Must(~Sops.LockWrite("a", a), "accepted after drain");
  r := Sops.LockRead("a");
  Sops.UnlockRead(r);
  PrintLn("DRAIN")
END CmdDrain;

(* ---- archive cache ---- *)

PROCEDURE State(inCache, open: INTEGER; msg: STRING);
VAR c, o: INTEGER;
BEGIN
  Sops.CacheState(c, o);
  Must((c = inCache) & (o = open), msg + ": " +
    Strings.IntToStr(c) + " cached, " + Strings.IntToStr(o) +
    " open")
END State;

PROCEDURE Readable(a: Sops.Archive; msg: STRING);
VAR data: STRING; found: BOOLEAN; err: GO.Error;
  names: Vcol.StrList;
BEGIN
  names := Sidx.ObjectNames(a.z);
  Sblob.ReadObjectSmall(a.z, Vcol.ListGet(names, 0), 1000000,
    data, found, err);
  Must((err = NIL) & found, msg)
END Readable;

PROCEDURE Opener(w: Worker);
VAR a: Sops.Archive; x: INTEGER; ok: BOOLEAN;
BEGIN
  ok := GO.Receive(w.go, x);
  a := Open(w.path);
  Readable(a, "parallel open");
  GO.Send(w.done, "");
  ok := GO.Receive(w.fin, x);
  Sops.Release(a);
  GO.Send(w.done, "")
END Opener;

PROCEDURE Parallel(path: STRING);
VAR
  w: Worker;
  done, start, finish: GO.Chan;
  i, round: INTEGER;
  s: STRING;
  c, o: INTEGER;
BEGIN
  FOR round := 0 TO 9 DO
    Sops.DropArchive(path);
    Sops.CacheState(c, o);
    GO.Open(done, 16); GO.Open(start, 0); GO.Open(finish, 0);
    FOR i := 0 TO 15 DO
      NEW(w); w.path := path; w.done := done; w.go := start;
      w.fin := finish;
      GO.Spawn1(Opener, w)
    END;
    GO.Close(start);
    FOR i := 0 TO 15 DO
      Must(GO.Receive(done, s), "opened")
    END;
    (* one shared archive stays, the others are closed *)
    Sops.CacheState(c, o);
    Must(o = c, "extra archives open: " + Strings.IntToStr(o));
    GO.Close(finish);
    FOR i := 0 TO 15 DO
      Must(GO.Receive(done, s), "released")
    END
  END
END Parallel;

PROCEDURE Repo(dir: STRING; i: INTEGER): STRING;
  RETURN Files.Join(dir, "r" + Strings.IntToStr(i) + ".zip")
END Repo;

PROCEDURE CmdCache(dir: STRING);
VAR
  a0, b, h, n: Sops.Archive;
  i: INTEGER;
  err: GO.Error;
  info: Files.Info;
  path: STRING;
BEGIN
  State(0, 0, "start");
  Sops.Acquire(Files.Join(dir, "none.zip"), a0, err);
  Must((a0 = NIL) & (err = NIL), "absent");
  Sops.Acquire(Files.Join(dir, "bad.zip"), a0, err);
  Must((a0 = NIL) & Sidx.IsBadZip(err), "damaged");
  State(0, 0, "after damaged");
  a0 := Open(Repo(dir, 0));
  b := Open(Repo(dir, 0));
  Must(a0 = b, "reused");
  Sops.Release(b);
  Sops.MemoPut(a0, "k", Json.NewInt(7));
  Must(Json.Raw(Sops.MemoGet(a0, "k"), flag) = "7", "memo");
  Must(Sops.MemoGet(a0, "other") = NIL, "memo absent");
  FOR i := 1 TO 7 DO
    Sops.Release(Open(Repo(dir, i)))
  END;
  State(8, 8, "full");
  (* r0 is used again, so r1 is the oldest *)
  b := Open(Repo(dir, 0));
  Sops.Release(b);
  Sops.Release(Open(Repo(dir, 8)));
  State(8, 8, "one out");
  b := Open(Repo(dir, 0));
  Must(a0 = b, "recently used stays");
  Sops.Release(b);
  FOR i := 1 TO 9 DO
    Sops.Release(Open(Repo(dir, i)))
  END;
  State(8, 9, "evicted while in use");
  Readable(a0, "evicted archive");
  err := Files.Remove(Repo(dir, 0));
  IF err # NIL THEN PrintLn("HELD") END;
  Sops.Release(a0);
  State(8, 8, "closed by its last user");
  IF err # NIL THEN
    CheckErr(Files.Remove(Repo(dir, 0)), "remove released")
  END;
  h := Open(Repo(dir, 9));
  Sops.DropArchive(Repo(dir, 9));
  State(7, 8, "dropped while in use");
  Readable(h, "dropped archive");
  Sops.Release(h);
  State(7, 7, "dropped and released");
  CheckErr(Files.Remove(Repo(dir, 9)), "remove dropped");
  (* a new mtime: replaced *)
  path := Repo(dir, 8);
  h := Open(path);
  CheckErr(Files.Stat(path, info), "stat");
  CheckErr(Files.SetTimeNs(path, info.MtimeNs + 2000000000),
    "touch");
  n := Open(path);
  Must(n # h, "reopened");
  State(7, 8, "replaced while in use");
  Readable(h, "replaced archive");
  Sops.Release(h);
  State(7, 7, "replaced and released");
  Sops.Release(n);
  Parallel(Repo(dir, 10));
  FOR i := 1 TO 10 DO
    Sops.DropArchive(Repo(dir, i))
  END;
  State(0, 0, "all dropped");
  FOR i := 1 TO 8 DO
    CheckErr(Files.Remove(Repo(dir, i)), "remove")
  END;
  CheckErr(Files.Remove(Repo(dir, 10)), "remove parallel");
  CheckErr(Files.Remove(Files.Join(dir, "bad.zip")),
    "remove bad");
  PrintLn("CACHE")
END CmdCache;

(* ---- users ---- *)

PROCEDURE Field(l: Strings.List; i: INTEGER): STRING;
VAR s: STRING;
BEGIN
  s := "";
  IF i < Strings.Count(l) THEN s := Strings.Item(l, i) END;
  RETURN s
END Field;

PROCEDURE CmdAuth(path, legacy: STRING);
VAR
  u: Sauth.Users;
  line, name, role, tok, digest, op, problem: STRING;
  l: Strings.List;
  err: GO.Error;
BEGIN
  IF path = "-" THEN path := "" END;
  IF legacy = "-" THEN legacy := "" END;
  u := Sauth.NewUsers(path, legacy, problem);
  IF problem # "" THEN
    Must(u = NIL, "users on error");
    PrintLn("= NEWERR")
  ELSE
    PrintLn("= READY " + Strings.IntToStr(ORD(Sauth.OpenMode(u)
      )));
    WHILE Os.ReadLine(line) DO
      l := Strings.Split(line, "|");
      op := Field(l, 0);
      IF op = "lookup" THEN
        IF Sauth.Lookup(u, Field(l, 1), name, role) THEN
          PrintLn("= " + name + "|" + role)
        ELSE
          PrintLn("= none")
        END
      ELSIF op = "gen" THEN
        Sauth.GenToken(tok, digest, err);
        CheckErr(err, "gen");
        PrintLn("= " + tok + "|" + digest)
      ELSIF op = "role" THEN
        PrintLn("= " + Strings.IntToStr(ORD(Sauth.RoleOk(
          Field(l, 1), Field(l, 2)))))
      END
    END
  END
END CmdAuth;

(* ---- notifications ---- *)

PROCEDURE Settings(path: STRING);
VAR data, msg: STRING; doc: Json.Node; c: Sntfy.Config;
  err: GO.Error;
BEGIN
  data := Files.ReadText(path, err);
  CheckErr(err, "read settings");
  doc := Json.Parse(data, err);
  CheckErr(err, "parse settings");
  c := Sntfy.ParseSettings(doc, msg);
  IF msg # "" THEN
    Must(c = NIL, "settings with msg");
    PrintLn("= ERR " + msg)
  ELSIF c = NIL THEN
    PrintLn("= OFF")
  ELSE
    PrintLn("= ON " + c.url + "|" + c.prefix + "|" + c.token +
      "|" + c.webUrl)
  END
END Settings;

PROCEDURE CmdNotify(settings: STRING);
VAR
  n: Sntfy.Notifier;
  line, op: STRING;
  l: Strings.List;
  a: Sops.Archive;
  job: Sntfy.Job;
  i: INTEGER;
BEGIN
  IF settings = "-" THEN settings := "" END;
  n := Sntfy.NewNotifier(settings);
  job := NIL;
  WHILE Os.ReadLine(line) DO
    l := Strings.Split(line, "|");
    op := Field(l, 0);
    IF op = "status" THEN
      PrintLn("= " + Sntfy.Status(n))
    ELSIF op = "topic" THEN
      PrintLn("= " + Sntfy.TopicName(Field(l, 1)))
    ELSIF op = "settings" THEN
      Settings(Field(l, 1))
    ELSIF op = "prepare" THEN
      a := Open(Field(l, 1));
      job := Sntfy.Prepare(n, Shist.NewArchCtx(a.z),
        Shist.ArchGet, Field(l, 2), Field(l, 3), Field(l, 4),
        Field(l, 5), Field(l, 6) = "1");
      Sops.Release(a);
      IF job # NIL THEN
        FOR i := 0 TO Json.Len(job.bodies) - 1 DO
          PrintLn("B " + Sntfy.BodyText(Json.At(job.bodies, i)))
        END
      END;
      PrintLn("= " + Strings.IntToStr(ORD(job # NIL)))
    ELSIF op = "send" THEN
      Sntfy.Send(job);
      PrintLn("= sent")
    ELSIF op = "post" THEN
      Sntfy.Post(job);
      PrintLn("= posted")
    END
  END
END CmdNotify;

BEGIN
  cmd := Os.Arg(1);
  IF cmd = "negotiate" THEN
    CmdNegotiate(Os.Arg(2), Os.Arg(3), Os.Arg(4))
  ELSIF cmd = "push" THEN CmdPush
  ELSIF cmd = "gc" THEN CmdGc(Os.Arg(2), Int(Os.Arg(3)))
  ELSIF cmd = "locks" THEN CmdLocks
  ELSIF cmd = "drain" THEN CmdDrain
  ELSIF cmd = "cache" THEN CmdCache(Os.Arg(2))
  ELSIF cmd = "auth" THEN CmdAuth(Os.Arg(2), Os.Arg(3))
  ELSIF cmd = "notify" THEN CmdNotify(Os.Arg(2))
  ELSE Fail("unknown command")
  END
END SopsTest.
"""


@unittest.skipUnless(
    Path(CFG.OGO).is_file() and Path(CFG.GO).is_file(),
    "OGO or GO missing")
class Driver(unittest.TestCase):
    """Builds the driver once; a folder per test."""
    exe = None
    build = None

    @classmethod
    def setUpClass(cls):
        if Driver.exe is None:
            Driver.build = tempfile.TemporaryDirectory()
            unittest.addModuleCleanup(Driver.build.cleanup)

    def setUp(self):
        if Driver.exe is None:
            Driver.exe = build_driver(
                self, Path(Driver.build.name), "SopsTest",
                _SOPS_MOD)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def drv(self, *args, timeout=120):
        r = run(self.exe, *args, timeout=timeout)
        self.assertEqual(r.returncode, 0, out(r))
        return lines(r.stdout).decode("utf-8").splitlines()


class Session:
    """An interactive driver: a command line in, lines up
    to the one starting with "= " out."""

    def __init__(self, test, *args):
        self.test = test
        self.p = subprocess.Popen(
            [str(test.exe), *map(str, args)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, creationflags=NOWINDOW)
        self.lines = queue.Queue()
        self.errors = queue.Queue()
        for pipe, q in ((self.p.stdout, self.lines),
                        (self.p.stderr, self.errors)):
            threading.Thread(target=self._pump, args=(pipe, q),
                             daemon=True).start()
        test.addCleanup(self.close)

    @staticmethod
    def _pump(pipe, q):
        for line in pipe:
            q.put(line.decode("utf-8").rstrip("\r\n"))
        pipe.close()

    def close(self):
        with contextlib.suppress(OSError):
            self.p.stdin.close()
        self.p.wait(30)

    def answer(self):
        """(lines before, the "= " line without it)."""
        before = []
        while True:
            line = self.lines.get(timeout=30)
            if line.startswith("= "):
                return before, line[2:]
            before.append(line)

    def ask(self, *fields):
        self.p.stdin.write(
            ("|".join(map(str, fields)) + "\n").encode("utf-8"))
        self.p.stdin.flush()
        return self.answer()


class Store:
    """Objects of a test history."""

    def __init__(self):
        self.objs = {}

    def put(self, data: bytes) -> str:
        sha, raw = obj(data)
        self.objs[sha] = raw
        return sha

    def json(self, value) -> str:
        return self.put(json.dumps(
            value, ensure_ascii=False).encode("utf-8"))

    def commit(self, files, parent="", message="m",
               author="alice", **extra) -> str:
        tree = self.json({p: self.put(d)
                          for p, d in files.items()})
        return self.json(dict(
            tree=tree, parent=parent, message=message,
            author=author, timestamp="t", **extra))

    def write(self, path, head, names=None):
        fixlib.write_zip(path, [
            (n, self.objs[n])
            for n in (names or sorted(self.objs))], head)
        return path


def content(path):
    """(HEAD, {name: data}, number of entries) of a repo,
    or None."""
    if not path.exists():
        return None
    if not zipfile.is_zipfile(path):
        return path.read_bytes()
    with zipfile.ZipFile(path) as z:
        objs = {}
        for name in fixlib.object_names(z):
            raw = z.read(fixlib.PREFIX + name)
            try:
                raw = zlib.decompress(raw)
            except zlib.error:
                pass
            objs[name] = raw
        return fixlib.read_head(z), objs, len(z.infolist())


class Negotiate(Driver):
    def test_missing_and_since(self):
        s = Store()
        heads = [""]
        for i in range(6):
            heads.append(s.commit(
                {"a": f"v{i}".encode(), "b": b"same",
                 f"f{i // 2}": b"x%d" % (i // 3)}, heads[-1],
                f"message {i} \u044f"))
        path = s.write(self.dir / "r.zip", heads[-1])
        partial = s.write(
            self.dir / "p.zip", heads[-1],
            [n for n in sorted(s.objs) if n != heads[2]])
        unknown = "0" * 64
        cases = [
            [], [heads[3]], [heads[1], unknown, heads[1]],
            [heads[6]], sorted(s.objs)[::2] + ["zz", unknown]]
        names_file = self.dir / "names"
        for zpath in (path, partial, self.dir / "absent.zip"):
            for names in cases:
                for head in (heads[6], heads[4], unknown, "-"):
                    names_file.write_bytes(
                        "".join(n + "\n" for n in names).encode())
                    miss, since = gold.of(self)
                    got = self.drv("negotiate", zpath,
                                   names_file, head)
                    self.assertEqual(got, [
                        "M " + "".join(n + "," for n in miss),
                        "S " + "".join(n + "," for n in since)],
                        (zpath.name, names, head))


class Push(Driver):
    ADMIN = ("root", "admin")
    ALICE = ("alice", "write")

    def pack(self, entries, head=None,
             method=zipfile.ZIP_STORED):
        """A pack file of (entry name, data) pairs."""
        self.count = getattr(self, "count", 0) + 1
        path = self.dir / f"pack{self.count}.zip"
        with zipfile.ZipFile(path, "w", method) as z, \
                warnings.catch_warnings():
            warnings.simplefilter("ignore")  # duplicates
            for name, data in entries:
                z.writestr(name, data)
            if head is not None:
                z.writestr("HEAD", head)
        return path

    def objects(self, store, names=None):
        return [(fixlib.PREFIX + n, store.objs[n])
                for n in sorted(names or store.objs)]

    def check(self, base, pack, user=None, force=False,
              author=True, objects_only=False, limit=16 << 30,
              want=None):
        """Push pack to a copy of base (None: new repo) and
        compare with the kept answer, which is returned."""
        user = user or self.ALICE
        self.n = getattr(self, "n", 0) + 1
        folder = self.dir / f"ob{self.n}"
        folder.mkdir()
        path = folder / "r.zip"
        if base is not None:
            shutil.copy(base, path)
        expected, kept, listed = gold.of(self)
        got = self.drv(
            "push", path, pack, str(limit),
            "1" if force else "0", user[0], user[1],
            "1" if author else "0",
            "1" if objects_only else "0")
        self.assertEqual(got, expected)
        self.assertEqual(content(path), kept)
        self.assertEqual(sorted(os.listdir(folder)), listed)
        if want is not None:
            self.assertTrue(expected[0].startswith(want),
                            expected)
        return expected[0]

    def history(self):
        s = Store()
        c1 = s.commit({"a": b"1"})
        c2 = s.commit({"a": b"2"}, c1, author="bob")
        base = s.write(self.dir / "base.zip", c2)
        return s, c1, c2, base

    def test_accept_and_history_rules(self):
        s, c1, c2, base = self.history()
        everything = self.objects(s)
        self.check(None, self.pack(everything, c2 + "\n"),
                   self.ADMIN, want="OK 6 ")
        self.check(None, self.pack(everything, c2),
                   want="E 403 Commit")
        self.check(None, self.pack(everything, c2),
                   author=False, want="OK")
        self.check(None, self.pack(everything, c2),
                   ("", "write"), want="E 403 Commit")
        t = Store()
        t.objs.update(s.objs)
        c3 = t.commit({"a": b"3", "d/e": b"4"}, c2)
        new = sorted(set(t.objs) - set(s.objs))
        pack = self.pack(self.objects(t, new), c3)
        self.check(base, pack, want="OK 4 ")
        self.check(base, self.pack(everything, c2), want="OK 0")
        side = t.commit({"a": b"side"}, c1, message="side")
        new = sorted(set(t.objs) - set(s.objs))
        pack = self.pack(self.objects(t, new), side)
        self.check(base, pack, want="E 409 Conflict")
        self.check(base, pack, force=True,
                   want="E 403 Forbidden")
        # only the commits after the common one are checked:
        # c1 by alice, not bob's c2
        self.check(base, pack, self.ADMIN, True, want="OK")
        self.check(base, self.pack([], ""),
                   want="E 409 Conflict")
        self.check(base, self.pack([], ""), self.ADMIN, True,
                   want="OK 0")
        self.check(base, self.pack([], c1), self.ADMIN, True,
                   want="OK 0")
        self.check(base, self.pack(self.objects(t, new), side),
                   objects_only=True, want="OK")
        self.check(None, self.pack([]), want="OK 0")

    def test_bad_commits(self):
        s, c1, c2, base = self.history()

        def refused(head_of, want):
            t = Store()
            t.objs.update(s.objs)
            head = head_of(t)
            new = sorted(set(t.objs) - set(s.objs))
            self.check(base, self.pack(
                self.objects(t, new) if new else [], head),
                want=want)

        def raw(tree, parent=c2, **extra):
            return lambda t: t.json(dict(
                tree=tree(t), parent=parent, message="m",
                author="alice", **extra))

        def tree(value):
            return raw(lambda t: t.json(value))

        ok = obj(b"1")[0]
        missing = "E 400 Commit"
        refused(lambda t: "f" * 64, "E 400 Invalid push")
        refused(lambda t: t.put(b"not json"),
                "E 400 Invalid push")
        refused(lambda t: t.json({"tree": "x"}),
                "E 400 Invalid push")
        refused(lambda t: t.json(
            {"tree": "x", "message": 1}), "E 400 Invalid")
        refused(raw(lambda t: "e" * 64), missing)
        refused(raw(lambda t: "\u044f\u044f"), missing)
        refused(raw(lambda t: ""), missing)
        refused(raw(lambda t: t.put(b"[]")), missing)
        refused(tree({"a": "d" * 64}), missing)
        refused(tree({"a": "zz"}), missing)
        refused(tree({"a": 5}), missing)
        for name in ("../x", ".myvcs/x", "a/CON", "b."):
            refused(tree({name: ok}), missing)
        refused(tree({"A": ok, "a": ok}), missing)
        refused(tree({"a": ok, "a/b": ok}), missing)
        # a parent that is no commit (a new repo: the walk
        # need not reach an old head)
        t = Store()
        head = t.json(dict(
            tree=t.json({"a": t.put(b"1")}),
            parent=t.json({"x": 1}), message="m",
            author="alice"))
        answer = self.check(None, self.pack(
            self.objects(t), head), want=missing)
        self.assertIn("parent is not a valid commit", answer)
        # the parent may be absent (shallow history)
        t = Store()
        t.objs.update(s.objs)
        head = raw(lambda t: t.json({"a": ok}), "9" * 64)(t)
        self.check(base, self.pack(self.objects(
            t, set(t.objs) - set(s.objs)), head),
            self.ADMIN, True, want="OK")

    def test_pack_problems(self):
        s, c1, c2, base = self.history()
        prefix = fixlib.PREFIX
        a_sha, a_raw = obj(b"payload")
        big, big_raw = obj(b"\0" * 100000)
        # deflated entry claiming more than the pack holds
        self.check(base, self.pack(
            [(prefix + "1" * 64, b"\0" * 100000)],
            method=zipfile.ZIP_DEFLATED), want="E 413 Pack")
        # the sizes of all entries count, duplicates too
        rnd = random.Random(1)
        stored = rnd.randbytes(20000)
        self.check(base, self.pack(
            [(prefix + a_sha, stored * 8)] * 2,
            method=zipfile.ZIP_DEFLATED), want="E 413 Pack")
        # accepted deflated entries are stored as such
        noise = [obj(rnd.randbytes(3000)) for _ in range(3)]
        entries = [(prefix + n, r) for n, r in noise]
        self.check(base, self.pack(
            entries, c2, zipfile.ZIP_DEFLATED), want="OK 3")
        self.check(None, self.pack(
            entries, method=zipfile.ZIP_DEFLATED),
            want="OK 3")
        # a name stored twice means its last entry
        self.check(base, self.pack(
            [(prefix + a_sha, b"junk"), (prefix + a_sha, a_raw)],
            c2), want="OK 1")
        self.check(base, self.pack(
            [(prefix + a_sha, a_raw), (prefix + a_sha, b"junk")],
            c2), want="E 400 Invalid object")
        self.check(base, self.pack(
            [(prefix + a_sha, big_raw)], c2),
            want="E 400 Invalid object")
        self.check(base, self.pack(
            [(prefix + a_sha, a_raw[:-3])], c2),
            want="E 400 Invalid object")
        for name in ("x", a_sha.upper(), "d/" + a_sha,
                     "\u044f" * 70):
            self.check(base, self.pack(
                [(prefix + name, a_raw)], c2),
                want="E 400 Invalid object")
        self.check(base, self.pack(
            [("other", b"x"), (prefix, b"")], c2), want="OK 0")
        self.check(base, self.pack(
            [(prefix + big, big_raw)], c2), limit=99999,
            want="E 413 Objects")
        self.check(base, self.pack(
            [(prefix + big, big_raw)], c2), limit=100000,
            want="OK 1")
        self.check(base, self.pack([], "a" * 257),
                   want="E 400 Invalid HEAD")
        junk = self.dir / "junk.zip"
        junk.write_bytes(b"no zip at all" * 10)
        self.check(base, junk, want="BADZIP")
        # a CRC of the central directory that does not match
        pack = self.pack([(prefix + a_sha, a_raw)], c2)
        data = bytearray(pack.read_bytes())
        data[data.index(b"PK\x01\x02") + 16] ^= 1
        pack.write_bytes(data)
        self.check(base, pack, want="BADZIP")

    def test_damaged_archive(self):
        s, c1, c2, base = self.history()
        data = bytearray(base.read_bytes())
        data[data.index(s.objs[c2]) + 4] ^= 1
        base.write_bytes(data)
        pack = self.pack([], c1)
        got = self.drv("push", base, pack, "1000000", "1",
                       "root", "admin", "1", "0")
        self.assertEqual(got, [
            "E 500 Repository archive is damaged; the "
            "administrator must restore it."])
        self.assertEqual(base.read_bytes(), data)


class Gc(Driver):
    def both(self, path, keep):
        """Collect a copy; compare with the kept answer."""
        self.n = getattr(self, "n", 0) + 1
        folder = self.dir / f"ob{self.n}"
        folder.mkdir()
        copy = folder / "r.zip"
        if path.exists():
            shutil.copy(path, copy)
        want, kept, listed = gold.of(self)
        got = self.drv("gc", copy, str(keep))
        self.assertEqual(got, ["OK %d %d %s" % want], keep)
        self.assertEqual(content(copy), kept, keep)
        self.assertEqual(os.listdir(folder), listed)
        return want, copy

    def store(self):
        s = Store()
        heads = [""]
        texts = ["first", "\u043f\u0440\u0438\u0432\u0435\u0442 "
                 "\U0001f600 \u2028 \x7f \x01 \"q\" \\ /",
                 "third\n\ttab", "fourth", "fifth"]
        for i, msg in enumerate(texts):
            heads.append(s.commit(
                {"a": b"%d" % i, f"k{i}": b"k"}, heads[-1], msg,
                "\u0430\u0432\u0442\u043e\u0440"))
        # unknown keys, their order, numbers
        tree = s.json({"a": s.put(b"odd")})
        raw = (
            '{"z": 1, "tree": "%s", "parent": "%s", "extra": '
            '{"b": [1.50, 1e5, 1E-7, -0.0, -0, 1e16, 1e15, '
            '100000000000000000.0, 0.0001, 0.00001, -2.5e-8, '
            '123456789012345678901234567890, true, null, []], '
            '"\\u044f": {}}, "message": "m\\u0001", "z": 2, '
            '"author": "a"}' % (tree, heads[-1]))
        heads.append(s.put(raw.encode()))
        heads.append(s.commit({"a": b"last"}, heads[-1], n=1.5))
        s.put(b"unreachable")
        s.commit({"x": b"side"}, heads[2], "abandoned")
        return s, heads[1:]

    def test_keep(self):
        s, heads = self.store()
        path = s.write(self.dir / "r.zip", heads[-1])
        for keep in (0, 1, 2, 3, 6, len(heads), 100):
            want, result = self.both(path, keep)
            # again on its own result: nothing left to do
            self.both(result, keep)
            if keep == 1:
                self.assertNotEqual(want[2], heads[-1])

    def test_special_histories(self):
        s, heads = self.store()
        w = self.dir
        # a lost commit in the middle, lost tree and blob
        lost = {heads[1], obj(b"k")[0]}
        self.both(s.write(w / "lost.zip", heads[-1],
                          sorted(set(s.objs) - lost)), 0)
        # corrupted head: nothing is touched
        bad = s.put(b"not a commit")
        want, _ = self.both(s.write(w / "bad.zip", bad), 0)
        self.assertEqual((want[0], want[2]), (0, bad))
        self.both(s.write(w / "gone.zip", "e" * 64), 1)
        # no head: everything goes
        want, _ = self.both(s.write(w / "empty.zip", ""), 0)
        self.assertEqual(want[1:], (0, ""))
        # HEAD in an entry (old archives)
        with zipfile.ZipFile(w / "old.zip", "w") as z:
            for name, raw in s.objs.items():
                z.writestr(fixlib.PREFIX + name, raw)
            z.writestr("HEAD", heads[2] + "\n")
            z.writestr(fixlib.PREFIX + "stray", b"x")
        self.both(w / "old.zip", 0)
        (w / "junk.zip").write_bytes(b"not a zip" * 20)
        self.assertEqual(
            self.both(w / "junk.zip", 0)[0], (0, 0, ""))
        self.both(w / "absent.zip", 0)

    def assert_intact(self, path, keep=1):
        data = path.read_bytes()
        got = self.drv("gc", path, str(keep))
        self.assertTrue(got[0].startswith("ERR "), got)
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(
            [p.name for p in path.parent.iterdir()
             if p.suffix == ".tmp"], [])

    def test_errors_leave_archive(self):
        s, heads = self.store()
        for name in (heads[2], obj(b"odd")[0]):
            path = s.write(self.dir / "r.zip", heads[-1])
            data = bytearray(path.read_bytes())
            data[data.index(s.objs[name]) + 2] ^= 1
            path.write_bytes(data)
            self.assert_intact(path, 0)

    def test_unreadable_history_kept(self):
        """A stored parent or tree that cannot be parsed:
        gc refuses, it does not drop what lies behind."""
        s, heads = self.store()
        w = self.dir
        odd = s.put(('{"tree": "%s", "message": "m", "parent": '
                     '"%s", "x": NaN}' % (
                         s.json({}), heads[-1])).encode())
        top = s.commit({"a": b"top"}, odd)
        self.assert_intact(s.write(w / "parent.zip", top), 0)
        self.assert_intact(s.write(w / "parent.zip", top), 2)
        # the limit ends the walk before it
        self.both(w / "parent.zip", 1)
        blob = s.put(b"no tree")
        head = s.put(json.dumps(
            {"tree": blob, "message": "m"}).encode())
        self.assert_intact(s.write(w / "tree.zip", head), 0)

    def test_leftover_journal(self):
        """It is applied before gc and is gone after it."""
        s, heads = self.store()
        path = s.write(self.dir / "r.zip", heads[-1])
        data = path.read_bytes()
        with zipfile.ZipFile(path) as z:
            start = z.start_dir
        journal = path.with_name(path.name + fixlib.JOURNAL)
        journal.write_bytes(
            struct.pack("<Q", start) + data[start:])
        path.write_bytes(data[:start] + b"cut append")
        got = self.drv("gc", path, "0")
        self.assertTrue(got[0].startswith("OK "), got)
        self.assertFalse(journal.exists())
        with zipfile.ZipFile(path) as z:
            self.assertEqual(fixlib.read_head(z), heads[-1])
            self.assertIsNone(z.testzip())

    @unittest.skipUnless(WINDOWS, "open files can be replaced")
    def test_replace_error(self):
        s, heads = self.store()
        path = s.write(self.dir / "r.zip", heads[-1])
        with open(path, "rb"):
            self.assert_intact(path)


class Locks(Driver):
    def test_exclusion_and_priority(self):
        self.assertEqual(self.drv("locks"),
                         ["PRIORITY", "STRESS"])

    def test_drain(self):
        self.assertEqual(self.drv("drain"), ["DRAIN"])


class Cache(Driver):
    def test_lru_and_close(self):
        s = Store()
        head = s.commit({"a": b"1"})
        first = s.write(self.dir / "r0.zip", head)
        for i in range(1, 11):
            shutil.copy(first, self.dir / f"r{i}.zip")
        (self.dir / "bad.zip").write_bytes(b"PK junk" * 9)
        got = self.drv("cache", self.dir)
        self.assertEqual(got, ["HELD", "CACHE"] if WINDOWS
                         else ["CACHE"])
        self.assertEqual(os.listdir(self.dir), [])


class Auth(Driver):
    """One session on a users file that changes; the answers
    are compared with the kept ones."""

    def setUp(self):
        super().setUp()
        self.path = self.dir / "users.json"
        self.stamp = 1_700_000_000

    def write(self, data, keep_stamp=False):
        if not isinstance(data, (str, bytes)):
            data = json.dumps(data, ensure_ascii=False)
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.path.write_bytes(data)
        if not keep_stamp:
            self.stamp += 2
        os.utime(self.path, (self.stamp, self.stamp))

    def start(self, legacy="old"):
        printed = gold.of(self,
                          subs=[(str(self.dir), "<D>")])
        self.ob = Session(self, "auth", self.path, legacy)
        before, ready = self.ob.answer()
        self.assertEqual(ready, "READY 0")
        self.assertEqual(before, printed)

    def same(self, *tokens):
        for token in tokens:
            user, want = gold.of(
                self,
                subs=[(str(self.dir), "<D>")])
            before, got = self.ob.ask("lookup", token)
            self.assertEqual(got, user, token)
            # the text of a reload error is the library's
            # the text of a parser or system error is the
            # library's
            cut = "users file not reloaded: "
            own = "users file: object expected"
            def key(x):
                return x if own in x or not \
                    x.startswith(cut) else cut
            self.assertEqual(list(map(key, before)),
                             list(map(key, want)), token)

    def test_reload_cases(self):
        h = fixlib.token_hash
        rec = {"token_sha256": h("tA"), "role": "read"}
        self.write({
            "alice": rec, "bob": "write",
            "eve": {"role": ["x"]},
            "max": {"role": "read", "token_sha256": 5},
            "short": {"role": "read", "token_sha256": "ab"},
            "root": {"role": "god", "token_sha256": h("g")},
            "\u044f": {"role": "write",
                       "token_sha256": h("tB").upper()}})
        self.start()
        tokens = ("tA", "tB", "old", "g", "no", "")
        self.same(*tokens)
        # same time, new size: reloaded
        rec["role"] = "admin"
        self.write({"alice": rec}, keep_stamp=True)
        self.same("tA", "tB")
        self.write("{broken")
        self.same("tA", "tA", "old")
        self.write(b"\xff\xfe{}")
        self.same("tA")
        self.write("[]")
        self.same("tA", "tA")
        self.path.unlink()
        self.same("tA", "tA", "old")
        self.write({"carol": {"token_sha256": h("tC"),
                              "role": "write"}, "x": 1})
        self.same("tC", "tA", "tC")
        self.path.unlink()
        self.same("tC")

    def test_start(self):
        for content_ in (None, "[1]", "{", "\ufeff{}"):
            if content_ is not None:
                self.write(content_)
            self.assertEqual(
                Session(self, "auth", self.path, "-").answer(),
                ([], "NEWERR"))
        ob = Session(self, "auth", "-", "-")
        self.assertEqual(ob.answer(), ([], "READY 1"))
        self.assertEqual(ob.ask("lookup", "")[1], "|admin")
        ob = Session(self, "auth", "-", "tk")
        self.assertEqual(ob.answer(), ([], "READY 0"))
        self.assertEqual(ob.ask("lookup", "tk")[1],
                         "admin|admin")
        self.assertEqual(ob.ask("lookup", "no")[1], "none")
        token, digest = ob.ask("gen")[1].split("|")
        self.assertRegex(token, r"^[A-Za-z0-9_-]{32}$")
        self.assertEqual(digest, fixlib.token_hash(token))
        self.assertNotEqual(ob.ask("gen")[1].split("|")[0],
                            token)
        for role in ("read", "write", "admin", "x"):
            for need in ("read", "write", "admin"):
                self.assertEqual(
                    ob.ask("role", role, need)[1],
                    gold.of(self))


class Receiver(BaseHTTPRequestHandler):
    """Records POSTs; server.status and server.hold say
    how to answer."""

    def log_message(self, *args):
        pass

    def do_POST(self):
        size = int(self.headers["Content-Length"])
        body = self.rfile.read(size)
        self.server.posts.put((self.path, body, self.headers))
        self.server.hold.wait(60)
        self.send_response(self.server.status)
        self.send_header("Location", "/elsewhere")
        self.send_header("Content-Length", "0")
        with contextlib.suppress(OSError):
            self.end_headers()

    def do_GET(self):
        self.server.posts.put(("GET", b"", self.headers))
        self.send_response(200)
        self.end_headers()


class Notify(Driver):
    def serve(self, status=200):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        srv.daemon_threads = True
        srv.posts = queue.Queue()
        srv.status = status
        srv.hold = threading.Event()
        srv.hold.set()
        threading.Thread(target=srv.serve_forever,
                         args=(0.05,), daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.hold.set)
        srv.url = f"http://127.0.0.1:{srv.server_port}"
        return srv

    def configure(self, url, **changes):
        data = {"enabled": True, "url": url, "prefix": "dev",
                "token": "tk_secret",
                "web_url": "https://example.test:1//"}
        data.update(changes)
        self.stamp = getattr(self, "stamp", 1_700_000_000) + 2
        path = self.dir / "notify.json"
        path.write_text("\ufeff" + json.dumps(data), "utf-8")
        os.utime(path, (self.stamp, self.stamp))
        return path

    def history(self, count=25):
        s = Store()
        heads = [""]
        long = "\u044f\U0001f600" * 60
        msgs = ["  \n\u3000 subject  \nbody", "   ", "",
                long, "a\u2028b", "trail   \n\n  ",
                "trail2   \nmore", "tab\there\x7f\x01\x1cz"]
        for i in range(count):
            heads.append(s.commit(
                {"a": b"%d" % i}, heads[-1],
                msgs[i % len(msgs)],
                ["alice", "bob", long, ""][i % 4]))
        side = s.commit({"a": b"side"}, heads[count // 2], "side")
        return s, heads, side, s.write(
            self.dir / "r.zip", heads[-1])

    def test_bodies(self):
        s, heads, side, path = self.history()
        url = "http://127.0.0.1:1"
        for web in ("https://example.test:1//", ""):
            cfg_path = self.configure(url, web_url=web)
            ob = Session(self, "notify", cfg_path)
            for new, old, force, user in (
                    (heads[-1], "", False, "alice"),
                    (heads[-1], heads[-3], True, "bob"),
                    (heads[8], "", False, ""),
                    (heads[4], "", False, "\u044f"),
                    (heads[3], "", False, "x"),
                    (side, heads[-1], True, "alice"),
                    (heads[5], heads[-1], True, "alice"),
                    (heads[5], heads[5], False, "alice"),
                    ("", heads[5], True, "alice"),
                    (heads[21], heads[1], False, "alice")):
                before, done = ob.ask(
                    "prepare", path, "my.repo-" + "r" * 60,
                    user, new, old, int(force))
                self.assertEqual(done, "1")
                self.assertEqual(before, gold.of(self),
                                 (new, old, user))

    def test_walk_cap(self):
        s = Store()
        heads = [""]
        for i in range(1003):
            heads.append(s.commit({}, heads[-1], f"m{i}"))
        path = s.write(self.dir / "r.zip", heads[-1])
        cfg_path = self.configure("http://127.0.0.1:1")
        ob = Session(self, "notify", cfg_path)
        for new, old in ((1000, 0), (1001, 0), (1001, 1),
                         (1003, 3), (1003, 2)):
            args = ("r", "u", heads[new], heads[old])
            before, _ = ob.ask("prepare", path, *args, 0)
            self.assertEqual(before, gold.of(self),
                             (new, old))

    def test_settings(self):
        good = {"enabled": True, "url": "https://x/a//",
                "prefix": "p_-1"}
        cases = [
            [], 5, {}, {"enabled": False}, {"enabled": "yes"},
            {"enabled": None}, {"enabled": True, "url": 5},
            {"enabled": True, "url": "http://x"},
            {"enabled": True, "prefix": "p"},
            dict(good, url="ftp://x"), dict(good, prefix="a.b"),
            dict(good, prefix="p" * 33),
            dict(good, prefix=""), dict(good, token="t\n"),
            dict(good, token="a b"), dict(good, token="\u044f"),
            dict(good, web_url=None), good,
            dict(good, token="tk~!", web_url="h//")]
        ob = Session(self, "notify", "-")
        path = self.dir / "s.json"
        for data in cases:
            path.write_text(json.dumps(data), "utf-8")
            want = gold.of(self)
            self.assertEqual(ob.ask("settings", path)[1], want)
        self.assertEqual(ob.ask("status")[1], "off (: missing)")
        for name in ("a.b c/d-E_1\u044f\U0001f600", "x" * 80):
            self.assertEqual(ob.ask("topic", name)[1],
                             gold.of(self))

    def test_status_and_reload(self):
        path = self.dir / "notify.json"
        ob = Session(self, "notify", path)
        self.assertEqual(ob.ask("status")[1],
                         f"off ({path}: missing)")
        path.write_text("{bad")
        for _ in range(2):
            self.assertEqual(ob.ask("status")[1],
                             f"off ({path}: invalid)")
        self.configure("http://x", enabled=False)
        self.assertEqual(ob.ask("status")[1],
                         f"off ({path}: disabled)")
        self.configure("http://x")
        self.assertEqual(ob.ask("status")[1], f"on ({path})")
        self.configure("nourl")
        self.assertEqual(ob.ask("status")[1],
                         f"off ({path}: invalid)")
        path.unlink()
        self.assertEqual(ob.ask("status")[1],
                         f"off ({path}: missing)")
        ob.close()
        errors = []
        while not ob.errors.empty():
            errors.append(ob.errors.get())
        self.assertEqual(len(errors), 2, errors)
        for line in errors:
            self.assertTrue(
                line.startswith(f"notify: {path}: "), line)

    def prepare(self, url, **changes):
        s, heads, side, path = self.history(3)
        cfg_path = self.configure(url, **changes)
        ob = Session(self, "notify", cfg_path)
        before, done = ob.ask(
            "prepare", path, "proj", "alice", heads[-1], "", 0)
        self.assertEqual(done, "1")
        return ob, [x[2:].encode() for x in before]

    def errors(self, ob, count):
        got = [ob.errors.get(timeout=30) for _ in range(count)]
        ob.close()
        self.assertTrue(ob.errors.empty())
        return got

    def test_send_without_waiting(self):
        srv = self.serve()
        srv.hold.clear()
        ob, bodies = self.prepare(srv.url + "/base/")
        # answered while the server still holds the POST
        self.assertEqual(ob.ask("send")[1], "sent")
        for i in range(2):
            path, body, headers = srv.posts.get(timeout=30)
            self.assertEqual(path, "/base/")
            self.assertEqual(body, bodies[i])
            self.assertEqual(headers["Authorization"],
                             "Bearer tk_secret")
            self.assertEqual(headers["Content-Type"],
                             "application/json")
            srv.hold.set()
        ob.close()
        self.assertTrue(ob.errors.empty())

    def test_no_token(self):
        srv = self.serve(204)
        ob, bodies = self.prepare(srv.url, token="")
        self.assertEqual(ob.ask("post")[1], "posted")
        self.assertIsNone(
            srv.posts.get(timeout=30)[2]["Authorization"])
        ob.close()
        self.assertTrue(ob.errors.empty())

    def test_redirect_and_error_status(self):
        for status in (302, 307, 404, 500):
            srv = self.serve(status)
            ob, _ = self.prepare(srv.url)
            self.assertEqual(ob.ask("post")[1], "posted")
            self.assertEqual(self.errors(ob, 2), [
                f"notify: dev_vcs_alert_proj: HTTP Error "
                f"{status}",
                f"notify: dev_vcs_alerts: HTTP Error {status}"])
            got = [srv.posts.get_nowait()[0] for _ in range(2)]
            self.assertEqual(got, ["/", "/"])
            self.assertTrue(srv.posts.empty(), "followed")

    def test_token_hidden(self):
        url = f"http://127.0.0.1:{free_port()}/tk_secret"
        ob, _ = self.prepare(url)
        self.assertEqual(ob.ask("post")[1], "posted")
        for line in self.errors(ob, 2):
            self.assertIn("***", line)
            self.assertNotIn("tk_secret", line)

    def test_timeout(self):
        srv = self.serve()
        srv.hold.clear()
        ob, _ = self.prepare(srv.url)
        start = time.monotonic()
        self.assertEqual(ob.ask("post")[1], "posted")
        took = time.monotonic() - start
        self.assertTrue(18 < took < 29, took)  # 10 s each
        self.assertEqual(len(self.errors(ob, 2)), 2)


if __name__ == "__main__":
    unittest.main()
