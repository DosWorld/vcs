MODULE Vstore;

(* Object store, repository lock, deferred UNSYNCED fsync,
   atomic file writes, commits, trees and refs. *)

IMPORT Files, Flate, GO, Hash, Json, Os, Strings, Time, Vcol,
  Vprog, Vsig, Vvalid;

CONST
  VcsDir* = ".myvcs";
  ObjectsDir* = ".myvcs/objects";
  HeadFile* = ".myvcs/HEAD";
  ConfigFile* = ".myvcs/config.json";
  TagsDir* = ".myvcs/tags";
  RebaseFile* = ".myvcs/REBASE";
  IndexFile* = ".myvcs/INDEX";
  TargetFile* = ".myvcs/TARGET";
  UnsyncedFile* = ".myvcs/UNSYNCED";
  (* there from the start of a clone to its end *)
  CloneFile* = ".myvcs/CLONE";
  RacyNs* = 2000000000;
  MinPrefix* = 4;
  Workers* = 8;

TYPE
  Commit* = RECORD
    tree*, parent*, author*, timestamp*, message*: STRING
  END;
  BeforeExitProc* = PROCEDURE;
  SyncCtx = POINTER TO SyncCtxDesc;
  SyncCtxDesc = RECORD
    paths: Vcol.StrList;
    jobs, done: GO.Chan;
    mu: GO.Mutex;
    err: GO.Error
  END;

VAR
  repoLock: Os.Lock;
  unsyncedMu, tagMu, renameMu: GO.Mutex;
  unsyncedList: Vcol.StrList;
  hasMarker: BOOLEAN;
  markerPath: STRING;
  tagSeq: INTEGER;
  beforeExit: BeforeExitProc;

PROCEDURE SetBeforeExit*(p: BeforeExitProc);
BEGIN
  GO.Lock(unsyncedMu);
  beforeExit := p;
  GO.Unlock(unsyncedMu)
END SetBeforeExit;

PROCEDURE RunBeforeExit*;

  VAR
    p: BeforeExitProc;

BEGIN
  GO.Lock(unsyncedMu);
  p := beforeExit;
  beforeExit := NIL;
  GO.Unlock(unsyncedMu);
  IF p # NIL THEN
    p()
  END
END RunBeforeExit;

PROCEDURE DropUnsynced*;
BEGIN
  GO.Lock(unsyncedMu);
  unsyncedList := NIL;
  hasMarker := FALSE;
  markerPath := "";
  GO.Unlock(unsyncedMu)
END DropUnsynced;

PROCEDURE FormatErr*(err: GO.Error): STRING;

  VAR
    s: STRING;

BEGIN
  s := "";
  IF err # NIL THEN
    s := GO.Text(err);
    IF Strings.Contains(s, "permission denied") THEN
      s := Strings.Replace(s, "permission denied",
        "Permission denied")
    END
  END;
  RETURN s
END FormatErr;

(* Text from others for the terminal: control characters but
   tab and line feed as \xNN, so they cannot drive it. *)

PROCEDURE Plain*(s: STRING): STRING;

  CONST
    Hex = "0123456789ABCDEF";

  VAR
    sb: Strings.Builder;
    i, from, c, n: INTEGER;

BEGIN
  sb := Strings.NewBuilder();
  from := 0;
  i := 0;
  WHILE i < LEN(s) DO
    c := ORD(s[i]);
    n := 0;
    IF (c < 32) & (c # 9) & (c # 10) OR (c = 127) THEN
      n := 1
    ELSIF (c = 0C2H) & (i + 1 < LEN(s)) & (ORD(s[i + 1]) >= 128)
      & (ORD(s[i + 1]) < 160) THEN
      (* U+0080..U+009F in UTF-8 *)
      n := 2;
      c := ORD(s[i + 1])
    END;
    IF n > 0 THEN
      Strings.Add(sb, Strings.Slice(s, from, i));
      Strings.Add(sb, 5CX);
      Strings.Add(sb, "x");
      Strings.Add(sb, Strings.Slice(Hex, c DIV 16, c DIV 16 + 1))
        ;
      Strings.Add(sb, Strings.Slice(Hex, c MOD 16, c MOD 16 + 1))
        ;
      i := i + n;
      from := i
    ELSE
      INC(i)
    END
  END;
  Strings.Add(sb, Strings.Slice(s, from, LEN(s)));
  RETURN Strings.Text(sb)
END Plain;

PROCEDURE JsonEncodeAscii*(n: Json.Node; opts: SET): STRING;

  VAR
    s, del: STRING;

BEGIN
  s := Json.Text(n, opts);
  IF ~(1 IN opts) THEN
    del := 7FX;
    s := Strings.Replace(s, del, "\u007f")
  END;
  RETURN s
END JsonEncodeAscii;

PROCEDURE RemoveFile*(path: STRING): GO.Error;

  VAR
    err: GO.Error;
    info: Files.Info;

BEGIN
  err := Files.Remove(path);
  IF (err # NIL) & (Os.Goos() = "windows") THEN
    IF Files.Stat(path, info) = NIL THEN
      IF Files.Chmod(path, 1B6H) = NIL THEN
        err := Files.Remove(path)
      END
    END
  END;
  RETURN err
END RemoveFile;

(* Renames go one at a time: Windows is up to 80 times slower
   when several threads rename files of one folder at once. *)

PROCEDURE ReplaceFile(tmp, target: STRING): GO.Error;

  VAR
    err: GO.Error;

BEGIN
  GO.Lock(renameMu);
  err := Files.ReplaceFile(tmp, target);
  GO.Unlock(renameMu);
  RETURN err
END ReplaceFile;

PROCEDURE Rename*(tmp, target: STRING): GO.Error;

  VAR
    err: GO.Error;

BEGIN
  GO.Lock(renameMu);
  err := Files.Rename(tmp, target);
  GO.Unlock(renameMu);
  RETURN err
END Rename;

(* A file another program holds for a moment (an antivirus) is
   tried again; one that is gone is no error. *)

PROCEDURE FsyncPath(path: STRING): GO.Error;

  VAR
    f: Files.File;
    err, cerr: GO.Error;
    tries: INTEGER;

BEGIN
  tries := 0;
  f := Files.OpenRW(path, err);
  WHILE (err # NIL) & (tries < 20) & Files.Exists(path) DO
    Time.Sleep(50);
    INC(tries);
    f := Files.OpenRW(path, err)
  END;
  IF err = NIL THEN
    err := Files.Sync(f);
    cerr := Files.Close(f)
  ELSIF ~Files.Exists(path) THEN
    err := NIL
  END;
  RETURN err
END FsyncPath;

PROCEDURE SyncFeeder(ctx: SyncCtx);

  VAR
    i: INTEGER;

BEGIN
  FOR i := 0 TO Vcol.ListLen(ctx.paths) - 1 DO
    GO.Send(ctx.jobs, Vcol.ListGet(ctx.paths, i))
  END;
  GO.Close(ctx.jobs)
END SyncFeeder;

PROCEDURE SyncWorker(ctx: SyncCtx);

  VAR
    path: STRING;
    err: GO.Error;

BEGIN
  WHILE GO.Receive(ctx.jobs, path) DO
    err := FsyncPath(path);
    IF err # NIL THEN
      GO.Lock(ctx.mu);
      ctx.err := err;
      GO.Unlock(ctx.mu)
    END;
    Vprog.Add()
  END;
  GO.Send(ctx.done, TRUE)
END SyncWorker;

PROCEDURE FlushPaths(paths: Vcol.StrList; threads: BOOLEAN): GO.
  Error;

  VAR
    err, e: GO.Error;
    n, nw, i: INTEGER;
    ctx: SyncCtx;
    ok: BOOLEAN;

BEGIN
  err := NIL;
  n := Vcol.ListLen(paths);
  IF n > 0 THEN
    IF ~threads THEN
      FOR i := 0 TO n - 1 DO
        e := FsyncPath(Vcol.ListGet(paths, i));
        IF e # NIL THEN
          err := e
        END
      END
    ELSE
      nw := Workers;
      IF n < nw THEN
        nw := n
      END;
      NEW(ctx);
      ctx.paths := paths;
      GO.Open(ctx.jobs, nw * 2);
      GO.Open(ctx.done, nw);
      Vprog.Open("saving objects to disk", n, "obj");
      FOR i := 1 TO nw DO
        GO.Spawn1(SyncWorker, ctx)
      END;
      GO.Spawn1(SyncFeeder, ctx);
      FOR i := 1 TO nw DO
        ok := GO.Receive(ctx.done, ok)
      END;
      Vprog.Close;
      err := ctx.err
    END
  END;
  RETURN err
END FlushPaths;

(* Put the new objects on disk. After an error the marker
   stays: the next command checks them. *)

PROCEDURE TrySync*(threads: BOOLEAN): GO.Error;

  VAR
    paths: Vcol.StrList;
    mp: STRING;
    had, stillEmpty: BOOLEAN;
    err, rerr: GO.Error;

BEGIN
  GO.Lock(unsyncedMu);
  paths := unsyncedList;
  unsyncedList := NIL;
  mp := markerPath;
  had := hasMarker;
  hasMarker := FALSE;
  markerPath := "";
  GO.Unlock(unsyncedMu);
  err := FlushPaths(paths, threads);
  IF had & (err = NIL) THEN
    GO.Lock(unsyncedMu);
    stillEmpty := ~hasMarker;
    GO.Unlock(unsyncedMu);
    IF stillEmpty THEN
      rerr := Files.Remove(mp)
    END
  END;
  RETURN err
END TrySync;

PROCEDURE ExitWithSync*(code: INTEGER);

  VAR
    err: GO.Error;

BEGIN
  Vsig.Finished;
  Vprog.Abort;
  RunBeforeExit;
  err := TrySync(FALSE);
  Os.Exit(code)
END ExitWithSync;

PROCEDURE Fail*(msg: STRING);
BEGIN
  Vprog.Abort;
  Vcol.PrintLn(msg);
  ExitWithSync(1)
END Fail;

PROCEDURE SyncObjects*(threads: BOOLEAN);

  VAR
    err: GO.Error;

BEGIN
  err := TrySync(threads);
  IF err # NIL THEN
    Fail("Error: cannot save objects to disk: " + FormatErr(err))
  END
END SyncObjects;

PROCEDURE FailCorrupt*(sha: STRING);
BEGIN
  Fail("Error: object " + Strings.Slice(sha, 0, 12) +
    " is missing or damaged; run 'vcs fsck' (vcs pull or " +
    "reset --hard to a good commit may repair it).")
END FailCorrupt;

PROCEDURE MarkUnsynced*(path: STRING): GO.Error;

  VAR
    abs, mp: STRING;
    err, serr, cerr: GO.Error;
    f: Files.File;

BEGIN
  abs := Files.Abs(path, err);
  IF err # NIL THEN
    abs := path
  END;
  err := NIL;
  GO.Lock(unsyncedMu);
  IF ~hasMarker THEN
    mp := Files.Abs(UnsyncedFile, err);
    IF err # NIL THEN
      mp := UnsyncedFile
    END;
    f := Files.Create(mp, err);
    IF err = NIL THEN
      serr := Files.Sync(f);
      cerr := Files.Close(f);
      IF serr # NIL THEN
        err := serr
      ELSE
        err := cerr
      END
    END;
    IF err = NIL THEN
      markerPath := mp;
      hasMarker := TRUE
    END
  END;
  IF err = NIL THEN
    IF unsyncedList = NIL THEN
      unsyncedList := Vcol.NewList()
    END;
    Vcol.ListAdd(unsyncedList, abs)
  END;
  GO.Unlock(unsyncedMu);
  RETURN err
END MarkUnsynced;

PROCEDURE NextTag*(): STRING;

  VAR
    seq: INTEGER;

BEGIN
  GO.Lock(tagMu);
  INC(tagSeq);
  seq := tagSeq;
  GO.Unlock(tagMu);
  RETURN Strings.IntToStr(Os.Pid()) + "." + Strings.IntToStr(seq)
END NextTag;

PROCEDURE LockRepo*(): BOOLEAN;

  VAR
    err: GO.Error;
    ok: BOOLEAN;

BEGIN
  IF repoLock # NIL THEN
    ok := TRUE
  ELSE
    repoLock := Os.AcquireLock(Vcol.Cat(VcsDir, "/LOCK"), err);
    ok := (err = NIL) & (repoLock # NIL)
  END;
  RETURN ok
END LockRepo;

(* So that the folder of the copy can be removed. *)

PROCEDURE UnlockRepo*;

  VAR
    err: GO.Error;

BEGIN
  IF repoLock # NIL THEN
    err := Os.Unlock(repoLock);
    repoLock := NIL
  END
END UnlockRepo;

PROCEDURE ObjPath*(sha: STRING): STRING;
BEGIN
  RETURN Vcol.Cat(ObjectsDir, "/") + Strings.Slice(sha, 0, 2) +
    "/" + sha
END ObjPath;

PROCEDURE ObjectExists*(sha: STRING): BOOLEAN;
BEGIN
  RETURN Vvalid.IsSha(sha) & Files.Exists(ObjPath(sha))
END ObjectExists;

PROCEDURE GetHead*(): STRING;

  VAR
    s, res: STRING;
    err: GO.Error;

BEGIN
  res := "";
  IF Files.Exists(HeadFile) THEN
    s := Files.ReadText(HeadFile, err);
    IF err # NIL THEN
      Fail("Error: " + FormatErr(err))
    END;
    res := Strings.TrimSpace(s)
  END;
  RETURN res
END GetHead;

PROCEDURE MigrateObjects*(): INTEGER;

  VAR
    lst: Files.List;
    err: GO.Error;
    i, moved: INTEGER;
    name, src, dst: STRING;
    info: Files.Info;

BEGIN
  moved := 0;
  IF Files.IsDir(ObjectsDir) THEN
    lst := Files.ListDir(ObjectsDir, err);
    IF err = NIL THEN
      FOR i := 0 TO Files.Count(lst) - 1 DO
        name := Files.EntryName(lst, i);
        IF Vvalid.IsSha(name) THEN
          src := Vcol.Cat(ObjectsDir, "/") + name;
          IF (Files.Stat(src, info) = NIL) & ~info.IsDir THEN
            dst := ObjPath(name);
            IF (Files.MakeDirAll(Files.Dir(dst)) = NIL) & (Files.
              Rename(src, dst) = NIL) THEN
              INC(moved)
            END
          END
        END
      END
    END
  END;
  RETURN moved
END MigrateObjects;

PROCEDURE RepoProblem*(): STRING;

  VAR
    msg, hint: STRING;

BEGIN
  msg := "";
  IF ~Files.IsDir(VcsDir) THEN
    IF Files.Exists(VcsDir) THEN
      msg := "Error: .myvcs is not a directory."
    ELSE
      msg := Vcol.Cat("Error: not a vcs repository ",
        "(run 'vcs init' first).")
    END
  ELSIF Files.Exists(ObjectsDir) & ~Files.IsDir(ObjectsDir) THEN
    msg := Vcol.Cat("Error: .myvcs is damaged: ",
      "objects is not a directory.")
  ELSIF Files.Exists(TagsDir) & ~Files.IsDir(TagsDir) THEN
    msg := "Error: .myvcs is damaged: tags is not a directory."
  ELSIF ~Files.IsDir(ObjectsDir) THEN
    IF GetHead() # "" THEN
      hint := "History is lost; clone the repository again."
    ELSE
      hint := "Run 'vcs init' to repair it."
    END;
    msg := "Error: .myvcs is damaged: objects/ is missing. " +
      hint
  END;
  RETURN msg
END RepoProblem;

PROCEDURE AtomicWriteBytes*(target, data: STRING; sync: BOOLEAN)
  : GO.Error;

  VAR
    dir, tmp: STRING;
    err, cerr, derr: GO.Error;
    f: Files.File;

BEGIN
  IF sync THEN
    SyncObjects(TRUE)
  END;
  dir := Files.Dir(target);
  err := NIL;
  IF (dir # "") & (dir # ".") THEN
    err := Files.MakeDirAll(dir)
  END;
  IF err = NIL THEN
    tmp := Files.Join(dir, "." + Files.Base(target) + "." +
      NextTag() + ".tmp");
    f := Files.Create(tmp, err);
    IF err = NIL THEN
      err := Files.WriteString(f, data);
      IF (err = NIL) & sync THEN
        err := Files.Sync(f)
      END;
      cerr := Files.Close(f);
      IF err = NIL THEN
        err := cerr
      END;
      IF err = NIL THEN
        (* ReplaceFileW is not atomic: a killed process leaves
           no HEAD. The token keeps its access rights. *)
        IF (target = ConfigFile) OR (Os.Goos() # "windows") THEN
          err := ReplaceFile(tmp, target)
        ELSE
          err := Rename(tmp, target)
        END
      END;
      IF Files.Exists(tmp) THEN
        derr := Files.Remove(tmp)
      END
    END
  END;
  RETURN err
END AtomicWriteBytes;

PROCEDURE AtomicWriteText*(target, text: STRING): GO.Error;
BEGIN
  RETURN AtomicWriteBytes(target, text, TRUE)
END AtomicWriteText;

PROCEDURE HashAndStore*(data: STRING): STRING;

  VAR
    sha, target, packed: STRING;
    err: GO.Error;

BEGIN
  sha := Hash.Sha256Hex(data);
  target := ObjPath(sha);
  IF ~Files.Exists(target) THEN
    packed := Flate.Compress(data, -1, err);
    IF err # NIL THEN
      Fail("Error: " + FormatErr(err))
    END;
    err := MarkUnsynced(target);
    IF err = NIL THEN
      err := AtomicWriteBytes(target, packed, FALSE)
    END;
    IF err # NIL THEN
      Fail("Error: " + FormatErr(err))
    END
  END;
  RETURN sha
END HashAndStore;

PROCEDURE FileSha*(path: STRING; VAR err: GO.Error): STRING;

  VAR
    f: Files.File;
    h: Hash.Hash;
    buf: Vcol.IoBuf;
    n: INTEGER;
    sha: STRING;
    cerr: GO.Error;

BEGIN
  sha := "";
  f := Files.Open(path, err);
  IF err = NIL THEN
    h := Hash.Sha256();
    buf := Vcol.NewBuf();
    REPEAT
      Files.ReadBlock(f, buf.b, n, err);
      IF (err = NIL) & (n > 0) THEN
        Vprog.Received(n);
        Hash.Write(h, buf.b, n)
      END
    UNTIL (err # NIL) OR (n = 0);
    cerr := Files.Close(f);
    IF err = NIL THEN
      err := cerr
    END;
    IF err = NIL THEN
      sha := Hash.SumHex(h)
    END
  END;
  RETURN sha
END FileSha;

PROCEDURE StoreFile*(path: STRING; VAR err: GO.Error): STRING;

  VAR
    inF, tmpF: Files.File;
    zw: Flate.Writer;
    h: Hash.Hash;
    buf: Vcol.IoBuf;
    n: INTEGER;
    tmp, sha, dst: STRING;
    zerr, cerr, ierr, derr: GO.Error;

BEGIN
  sha := "";
  inF := Files.Open(path, err);
  IF err = NIL THEN
    err := Files.MakeDirAll(ObjectsDir);
    IF err = NIL THEN
      tmp := Vcol.Cat(ObjectsDir, "/.new.") + NextTag() + ".tmp";
      tmpF := Files.Create(tmp, err);
      IF err = NIL THEN
        zw := Flate.NewWriter(tmpF, 6, err);
        IF err = NIL THEN
          h := Hash.Sha256();
          buf := Vcol.NewBuf();
          REPEAT
            Files.ReadBlock(inF, buf.b, n, err);
            IF (err = NIL) & (n > 0) THEN
              Vprog.Received(n);
              Hash.Write(h, buf.b, n);
              err := Flate.Write(zw, buf.b, n)
            END
          UNTIL (err # NIL) OR (n = 0);
          zerr := Flate.CloseWriter(zw);
          IF err = NIL THEN
            err := zerr
          END
        END;
        cerr := Files.Close(tmpF);
        IF err = NIL THEN
          err := cerr
        END;
        IF err = NIL THEN
          sha := Hash.SumHex(h);
          dst := ObjPath(sha);
          IF ~Files.Exists(dst) THEN
            err := Files.MakeDirAll(Files.Dir(dst));
            IF err = NIL THEN
              err := MarkUnsynced(dst)
            END;
            IF err = NIL THEN
              err := Rename(tmp, dst);
              IF (err # NIL) & Files.Exists(dst) THEN
                err := NIL
              END
            END
          END
        END;
        IF Files.Exists(tmp) THEN
          derr := Files.Remove(tmp)
        END
      END
    END;
    ierr := Files.Close(inF)
  END;
  RETURN sha
END StoreFile;

PROCEDURE ReadSmall*(sha: STRING; limit: INTEGER; VAR data:
  STRING; VAR tooBig: BOOLEAN; VAR err: GO.Error);

  VAR
    f: Files.File;
    cerr: GO.Error;

BEGIN
  data := "";
  tooBig := FALSE;
  f := Files.Open(ObjPath(sha), err);
  IF err = NIL THEN
    Vvalid.ReadSmallFile(f, limit, data, tooBig, err);
    cerr := Files.Close(f)
  END
END ReadSmall;

PROCEDURE VerifyObject*(sha: STRING): BOOLEAN;

  VAR
    f: Files.File;
    err, cerr: GO.Error;
    ok: BOOLEAN;

BEGIN
  ok := FALSE;
  IF Vvalid.IsSha(sha) THEN
    f := Files.Open(ObjPath(sha), err);
    IF err = NIL THEN
      ok := Vvalid.StreamOk(sha, f);
      cerr := Files.Close(f)
    END
  END;
  RETURN ok
END VerifyObject;

PROCEDURE VerifyObjectCounted*(sha: STRING): BOOLEAN;

  VAR
    f: Files.File;
    r: Flate.Reader;
    h: Hash.Hash;
    buf: Vcol.IoBuf;
    n: INTEGER;
    err, rerr, zcerr, fcerr: GO.Error;
    ok: BOOLEAN;

BEGIN
  ok := FALSE;
  IF Vvalid.IsSha(sha) THEN
    f := Files.Open(ObjPath(sha), err);
    IF err = NIL THEN
      r := Flate.NewReader(f, err);
      IF err = NIL THEN
        h := Hash.Sha256();
        buf := Vcol.NewBuf();
        REPEAT
          rerr := Flate.Read(r, buf.b, n);
          IF (rerr = NIL) & (n > 0) THEN
            Vprog.Received(n);
            Hash.Write(h, buf.b, n)
          END
        UNTIL (rerr # NIL) OR (n = 0);
        zcerr := Flate.CloseReader(r);
        ok := (rerr = NIL) & (zcerr = NIL) & (Hash.SumHex(h) =
          sha)
      END;
      fcerr := Files.Close(f)
    END
  END;
  RETURN ok
END VerifyObjectCounted;

PROCEDURE CleanTmpDir(dir: STRING);

  VAR
    lst: Files.List;
    err, rerr: GO.Error;
    i: INTEGER;
    nm, p: STRING;

BEGIN
  lst := Files.ListDir(dir, err);
  IF err = NIL THEN
    FOR i := 0 TO Files.Count(lst) - 1 DO
      nm := Files.EntryName(lst, i);
      p := dir + "/" + nm;
      IF Files.EntryIsDir(lst, i) & ~Files.EntryIsLink(lst, i)
        THEN
        CleanTmpDir(p)
      ELSIF Strings.HasSuffix(nm, ".tmp") THEN
        rerr := Files.Remove(p)
      END
    END
  END
END CleanTmpDir;

(* Remove the temp files of .myvcs named prefix*.tmp. *)

PROCEDURE RemoveTemps*(prefix: STRING);

  VAR
    lst: Files.List;
    err, rerr: GO.Error;
    i: INTEGER;
    nm: STRING;

BEGIN
  IF Files.IsDir(VcsDir) THEN
    lst := Files.ListDir(VcsDir, err);
    IF err = NIL THEN
      FOR i := 0 TO Files.Count(lst) - 1 DO
        nm := Files.EntryName(lst, i);
        IF ~Files.EntryIsDir(lst, i) & Strings.HasSuffix(nm,
          ".tmp") & Strings.HasPrefix(nm, prefix) THEN
          rerr := Files.Remove(Vcol.Cat(VcsDir, "/") + nm)
        END
      END
    END
  END
END RemoveTemps;

PROCEDURE CleanupTempObjects*;
BEGIN
  IF Files.IsDir(ObjectsDir) THEN
    CleanTmpDir(ObjectsDir)
  END;
  RemoveTemps("push-");
  RemoveTemps(".")
END CleanupTempObjects;

PROCEDURE CheckUnsynced*(): INTEGER;

  VAR
    info, finfo: Files.Info;
    lst, sub: Files.List;
    err, serr, rerr: GO.Error;
    since, i, j, bad: INTEGER;
    dname, dpath, fname, fpath: STRING;

BEGIN
  bad := 0;
  IF Files.Exists(UnsyncedFile) & (Files.Stat(UnsyncedFile, info
    ) = NIL) THEN
    since := info.MtimeNs - RacyNs;
    IF Files.IsDir(ObjectsDir) THEN
      lst := Files.ListDir(ObjectsDir, err);
      IF err = NIL THEN
        FOR i := 0 TO Files.Count(lst) - 1 DO
          IF Files.EntryIsDir(lst, i) THEN
            dname := Files.EntryName(lst, i);
            dpath := Vcol.Cat(ObjectsDir, "/") + dname;
            sub := Files.ListDir(dpath, serr);
            IF serr = NIL THEN
              FOR j := 0 TO Files.Count(sub) - 1 DO
                fname := Files.EntryName(sub, j);
                IF Vvalid.IsSha(fname) THEN
                  fpath := dpath + "/" + fname;
                  IF (Files.Stat(fpath, finfo) = NIL) & (finfo.
                    MtimeNs >= since) THEN
                    IF ~VerifyObject(fname) THEN
                      rerr := Files.Remove(fpath);
                      INC(bad)
                    END
                  END
                END
              END
            END
          END
        END
      END
    END;
    rerr := Files.Remove(UnsyncedFile)
  END;
  RETURN bad
END CheckUnsynced;

PROCEDURE CheckoutObject*(sha, target: STRING; VAR corrupt:
  BOOLEAN; VAR err: GO.Error);

  VAR
    inF, tmpF: Files.File;
    zr: Flate.Reader;
    h: Hash.Hash;
    buf: Vcol.IoBuf;
    n: INTEGER;
    dir, tmp: STRING;
    rerr, zerr, zcerr, tcerr, icerr, derr: GO.Error;

BEGIN
  corrupt := FALSE;
  err := NIL;
  IF ~Vvalid.IsSha(sha) THEN
    corrupt := TRUE
  ELSE
    inF := Files.Open(ObjPath(sha), err);
    IF err = NIL THEN
      zr := Flate.NewReader(inF, zerr);
      IF zerr # NIL THEN
        corrupt := TRUE
      ELSE
        dir := Files.Dir(target);
        IF (dir # "") & (dir # ".") THEN
          err := Files.MakeDirAll(dir)
        END;
        IF err = NIL THEN
          tmp := Files.Join(dir, "." + Files.Base(target) + "."
            + NextTag() + ".tmp");
          tmpF := Files.Create(tmp, err);
          IF err = NIL THEN
            h := Hash.Sha256();
            buf := Vcol.NewBuf();
            rerr := NIL;
            REPEAT
              rerr := Flate.Read(zr, buf.b, n);
              IF (rerr = NIL) & (n > 0) THEN
                Vprog.Received(n);
                Hash.Write(h, buf.b, n);
                err := Files.WriteBlock(tmpF, buf.b, n)
              END
            UNTIL (rerr # NIL) OR (err # NIL) OR (n = 0);
            tcerr := Files.Close(tmpF);
            IF err = NIL THEN
              err := tcerr
            END
          END
        END;
        zcerr := Flate.CloseReader(zr);
        IF (err = NIL) & ((rerr # NIL) OR (zcerr # NIL) OR (Hash.
          SumHex(h) # sha)) THEN
          corrupt := TRUE
        END;
        IF (err = NIL) & ~corrupt THEN
          err := ReplaceFile(tmp, target)
        END;
        IF (tmp # "") & Files.Exists(tmp) THEN
          derr := Files.Remove(tmp)
        END
      END;
      icerr := Files.Close(inF)
    END
  END
END CheckoutObject;

PROCEDURE JsonObj(sha: STRING): Json.Node;

  VAR
    data: STRING;
    tooBig: BOOLEAN;
    err, jerr: GO.Error;
    n, res: Json.Node;

BEGIN
  res := NIL;
  IF ObjectExists(sha) THEN
    ReadSmall(sha, Vvalid.MetaMax, data, tooBig, err);
    IF (err = NIL) & ~tooBig & (Hash.Sha256Hex(data) = sha) THEN
      n := Json.Parse(data, jerr);
      IF (jerr = NIL) & (Json.Kind(n) = 5) THEN
        res := n
      END
    END
  END;
  RETURN res
END JsonObj;

PROCEDURE StrField(n: Json.Node; key: STRING): STRING;

  VAR
    v: Json.Node;
    s: STRING;
    ok: BOOLEAN;

BEGIN
  s := "";
  v := Json.Get(n, key);
  IF Json.Kind(v) = 3 THEN
    s := Json.Str(v, ok)
  ELSIF Json.Kind(v) = 2 THEN
    s := Json.Raw(v, ok)
  END;
  RETURN s
END StrField;

PROCEDURE LoadCommit*(sha: STRING; VAR c: Commit): BOOLEAN;

  VAR
    n: Json.Node;
    ok: BOOLEAN;

BEGIN
  ok := FALSE;
  n := JsonObj(sha);
  IF (n # NIL) & Json.Has(n, "tree") & Json.Has(n, "message")
    THEN
    c.tree := StrField(n, "tree");
    c.parent := StrField(n, "parent");
    c.author := StrField(n, "author");
    c.timestamp := StrField(n, "timestamp");
    c.message := StrField(n, "message");
    ok := TRUE
  ELSE
    c.tree := "";
    c.parent := "";
    c.author := "";
    c.timestamp := "";
    c.message := ""
  END;
  RETURN ok
END LoadCommit;

PROCEDURE IsCommitObj*(sha: STRING): BOOLEAN;

  VAR
    c: Commit;

BEGIN
  RETURN LoadCommit(sha, c)
END IsCommitObj;

PROCEDURE LoadTree*(treeSha: STRING): Vcol.Map;

  VAR
    n, v: Json.Node;
    m: Vcol.Map;
    i: INTEGER;
    k, sv: STRING;
    ok, good: BOOLEAN;

BEGIN
  m := NIL;
  n := JsonObj(treeSha);
  IF n # NIL THEN
    m := Vcol.NewMap();
    good := TRUE;
    i := 0;
    WHILE good & (i < Json.KeyCount(n)) DO
      k := Json.KeyAt(n, i);
      v := Json.Get(n, k);
      IF Json.Kind(v) = 3 THEN
        sv := Json.Str(v, ok);
        Vcol.Put(m, k, sv)
      ELSE
        good := FALSE
      END;
      INC(i)
    END;
    IF ~good THEN
      m := NIL
    END
  END;
  RETURN m
END LoadTree;

PROCEDURE CommitTree*(sha: STRING; VAR ok: BOOLEAN): Vcol.Map;

  VAR
    c: Commit;
    m: Vcol.Map;

BEGIN
  m := NIL;
  IF sha = "" THEN
    m := Vcol.NewMap();
    ok := TRUE
  ELSIF LoadCommit(sha, c) THEN
    m := LoadTree(c.tree);
    ok := (m # NIL)
  ELSE
    ok := FALSE
  END;
  RETURN m
END CommitTree;

PROCEDURE StoreTree*(tree: Vcol.Map): STRING;

  VAR
    obj: Json.Node;
    c: Vcol.Cursor;

BEGIN
  obj := Json.NewObj();
  IF (tree # NIL) & Vcol.First(tree, c) THEN
    REPEAT
      Json.Set(obj, Vcol.CurKey(c), Json.NewStr(Vcol.CurVal(c)))
    UNTIL ~Vcol.Next(c)
  END;
  RETURN HashAndStore(JsonEncodeAscii(obj, {0}))
END StoreTree;

PROCEDURE StoreCommit*(c: Commit): STRING;

  VAR
    obj: Json.Node;

BEGIN
  obj := Json.NewObj();
  Json.Set(obj, "tree", Json.NewStr(c.tree));
  Json.Set(obj, "parent", Json.NewStr(c.parent));
  Json.Set(obj, "author", Json.NewStr(c.author));
  Json.Set(obj, "timestamp", Json.NewStr(c.timestamp));
  Json.Set(obj, "message", Json.NewStr(c.message));
  RETURN HashAndStore(Json.Text(obj, {1}))
END StoreCommit;

PROCEDURE AddFanObjs(dpath: STRING; out: Vcol.Map);

  VAR
    lst: Files.List;
    err: GO.Error;
    i: INTEGER;
    name: STRING;

BEGIN
  IF Files.IsDir(dpath) THEN
    lst := Files.ListDir(dpath, err);
    IF err = NIL THEN
      FOR i := 0 TO Files.Count(lst) - 1 DO
        name := Files.EntryName(lst, i);
        IF Vvalid.IsSha(name) THEN
          Vcol.PutSet(out, name)
        END
      END
    END
  END
END AddFanObjs;

PROCEDURE LocalObjects*(fan: STRING): Vcol.Map;

  VAR
    out: Vcol.Map;
    lst: Files.List;
    err: GO.Error;
    i: INTEGER;

BEGIN
  out := Vcol.NewMap();
  IF LEN(fan) = 2 THEN
    AddFanObjs(Vcol.Cat(ObjectsDir, "/") + fan, out)
  ELSIF Files.IsDir(ObjectsDir) THEN
    lst := Files.ListDir(ObjectsDir, err);
    IF err = NIL THEN
      FOR i := 0 TO Files.Count(lst) - 1 DO
        IF Files.EntryIsDir(lst, i) THEN
          AddFanObjs(Vcol.Cat(ObjectsDir, "/") + Files.EntryName(
            lst, i), out)
        END
      END
    END
  END;
  RETURN out
END LocalObjects;

PROCEDURE BadTagName(s: STRING): BOOLEAN;
BEGIN
  RETURN Strings.Contains(s, "/") OR Strings.Contains(s, 5CX) OR
    Strings.Contains(s, ":") OR (s = ".") OR (s = "..")
END BadTagName;

PROCEDURE ResolveCommitPrefix*(prefix: STRING): STRING;

  VAR
    tag, sha, res, hit: STRING;
    info: Files.Info;
    err: GO.Error;
    objs: Vcol.Map;
    c: Vcol.Cursor;
    cnt: INTEGER;

BEGIN
  res := "";
  prefix := Strings.TrimSpace(prefix);
  IF prefix # "" THEN
    tag := Vcol.Cat(TagsDir, "/") + prefix;
    IF ~BadTagName(prefix) & (Files.Stat(tag, info) = NIL) & ~
      info.IsDir THEN
      sha := Files.ReadText(tag, err);
      IF err = NIL THEN
        sha := Strings.TrimSpace(sha);
        IF IsCommitObj(sha) THEN
          res := sha
        END
      END
    ELSIF LEN(prefix) >= MinPrefix THEN
      IF ObjectExists(prefix) & IsCommitObj(prefix) THEN
        res := prefix
      ELSE
        objs := LocalObjects(Strings.Slice(prefix, 0, 2));
        cnt := 0;
        hit := "";
        IF Vcol.First(objs, c) THEN
          REPEAT
            sha := Vcol.CurKey(c);
            IF Strings.HasPrefix(sha, prefix) & IsCommitObj(sha)
              THEN
              hit := sha;
              INC(cnt)
            END
          UNTIL ~Vcol.Next(c)
        END;
        IF cnt = 1 THEN
          res := hit
        END
      END
    END
  END;
  RETURN res
END ResolveCommitPrefix;

PROCEDURE Chain*(head: STRING): Vcol.StrList;

  VAR
    out: Vcol.StrList;
    seen: Vcol.Map;
    curr: STRING;
    c: Commit;

BEGIN
  out := Vcol.NewList();
  seen := Vcol.NewMap();
  curr := head;
  WHILE (curr # "") & ~Vcol.Has(seen, curr) & LoadCommit(curr, c
    ) DO
    Vcol.PutSet(seen, curr);
    Vcol.ListAdd(out, curr);
    curr := c.parent
  END;
  RETURN out
END Chain;

PROCEDURE IsAncestor*(anc, head: STRING): BOOLEAN;

  VAR
    seen: Vcol.Map;
    curr: STRING;
    c: Commit;
    found: BOOLEAN;

BEGIN
  found := (anc = "");
  seen := Vcol.NewMap();
  curr := head;
  WHILE ~found & (curr # "") & ~Vcol.Has(seen, curr) & LoadCommit
    (curr, c) DO
    IF curr = anc THEN
      found := TRUE
    ELSE
      Vcol.PutSet(seen, curr);
      curr := c.parent
    END
  END;
  RETURN found
END IsAncestor;

END Vstore.
