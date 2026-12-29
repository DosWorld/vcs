MODULE Vexport;

(* Entry point of vcs-export: write one commit of a repository
   archive as plain files, as vcs_export.py. The archive is
   only read. The files are made in a temporary folder beside
   the destination and renamed at the end; a failure or a stop
   signal leaves nothing behind. *)

IMPORT Files, GO, Json, Os, Sblob, Shist, Sidx, Sstore, Strings,
  Sync, Vcol, Vprog, Vsig, Vvalid;

CONST
  (* links followed in one path *)
  LinkDepth = 40;
  Perm = 511;
  (* rwxrwxrwx *)

VAR
  (* set by the signal goroutine, stopName and stopCode
     before stopped *)
  stopped: Sync.AtomicBool;
  stopName: STRING;
  stopCode: INTEGER;
  (* the first error; "" none *)
  failure: STRING;

PROCEDURE PrintLn(s: STRING);

  VAR
    line: STRING;

BEGIN
  line := s + 0AX;
  Os.WriteStdout(line)
END PrintLn;

PROCEDURE ErrLn(s: STRING);

  VAR
    line: STRING;

BEGIN
  line := s + 0AX;
  Os.WriteStderr(line)
END ErrLn;

(* The text of err; of a damaged archive without the dressing
   of Sidx.BadZip, the common ones as Python words them. blob:
   the object being read, "" none. *)

PROCEDURE ErrText(err: GO.Error; blob: STRING): STRING;

  VAR
    s, mark, tail: STRING;
    i: INTEGER;

BEGIN
  s := GO.Text(err);
  mark := "bad zip: ";
  i := Strings.Find(s, mark, 0);
  IF i >= 0 THEN
    s := Strings.Slice(s, i + LEN(mark), LEN(s));
    tail := ": invalid syntax";
    IF Strings.HasSuffix(s, tail) THEN
      (* also the closing quote *)
      s := Strings.Slice(s, 0, LEN(s) - LEN(tail) - 1)
    END;
    IF s = "file is not a zip file" THEN
      s := "File is not a zip file"
    ELSIF (s = "bad CRC-32") & (blob # "") THEN
      s := "Bad CRC-32 for file 'objects/" + blob + "'"
    END
  END;
  RETURN s
END ErrText;

PROCEDURE Fail(msg: STRING);
BEGIN
  IF failure = "" THEN
    failure := msg
  END
END Fail;

PROCEDURE Check(err: GO.Error);
BEGIN
  IF err # NIL THEN
    Fail(ErrText(err, ""))
  END
END Check;

(* Later signals change nothing. *)

PROCEDURE OnSignal(name: STRING; code: INTEGER);
BEGIN
  IF ~Sync.LoadBool(stopped) THEN
    stopName := name;
    stopCode := code;
    Sync.StoreBool(stopped, TRUE)
  END
END OnSignal;

PROCEDURE Stopped(): BOOLEAN;
  RETURN Sync.LoadBool(stopped)
END Stopped;

(* The work goes on: no error and no stop. *)

PROCEDURE Going(): BOOLEAN;
  RETURN (failure = "") & ~Stopped()
END Going;

PROCEDURE Tick(n: INTEGER): BOOLEAN;
BEGIN
  IF n > 0 THEN
    Vprog.Received(n)
  END;
  RETURN ~Stopped()
END Tick;

(* ---- paths ---- *)

PROCEDURE Sep(): STRING;

  VAR
    s: STRING;

BEGIN
  s := "/";
  IF Os.Goos() = "windows" THEN
    s := "";
    s := s + 5CX
  END;
  RETURN s
END Sep;

(* name as str(pathlib.Path(name)): no "." parts, no doubled
   or trailing separators. *)

PROCEDURE PathText(name: STRING): STRING;

  VAR
    sep, res, part: STRING;
    i, start, lead: INTEGER;

BEGIN
  sep := Sep();
  IF sep # "/" THEN
    name := Strings.Replace(name, "/", sep)
  END;
  lead := 0;
  WHILE (lead < LEN(name)) & (name[lead] = sep[0]) DO
    INC(lead)
  END;
  (* two leading separators are a Windows share *)
  IF (lead > 1) & (sep # "/") THEN
    res := sep + sep
  ELSIF lead > 0 THEN
    res := sep
  ELSE
    res := ""
  END;
  start := lead;
  FOR i := lead TO LEN(name) DO
    IF (i = LEN(name)) OR (name[i] = sep[0]) THEN
      part := Strings.Slice(name, start, i);
      IF (part # "") & (part # ".") THEN
        IF (res # "") & ~Strings.HasSuffix(res, sep) THEN
          res := res + sep
        END;
        res := res + part
      END;
      start := i + 1
    END
  END;
  (* "C:" + separator is the root of the drive *)
  IF (sep # "/") & (LEN(res) = 2) & (res[1] = ":") & (LEN(name)
    > 2) THEN
    res := res + sep
  END;
  IF res = "" THEN
    res := "."
  END;
  RETURN res
END PathText;

PROCEDURE IsAbs(name: STRING): BOOLEAN;
  RETURN (LEN(name) > 0) & ((name[0] = "/") OR (name[0] = 5CX))
    OR (LEN(name) > 1) & (name[1] = ":")
END IsAbs;

(* The full path full with the links and junctions in it
   followed, also a dangling one; missing parts stay. *)

PROCEDURE Follow(full: STRING; depth: INTEGER): STRING;

  VAR
    dir, res, target: STRING;
    err: GO.Error;

BEGIN
  res := full;
  dir := Files.Dir(full);
  IF dir # full THEN
    dir := Follow(dir, depth);
    res := Files.Join(dir, Files.Base(full));
    target := Files.ReadLink(res, err);
    IF (err = NIL) & (depth < LinkDepth) THEN
      IF ~IsAbs(target) THEN
        target := Files.Join(dir, target)
      END;
      res := Follow(Files.Clean(target), depth + 1)
    END
  END;
  RETURN res
END Follow;

(* As pathlib resolve: absolute, links followed. *)

PROCEDURE Resolve(name: STRING): STRING;

  VAR
    full, real: STRING;
    err: GO.Error;

BEGIN
  full := Files.Abs(name, err);
  Check(err);
  IF err = NIL THEN
    full := Follow(full, 0);
    (* the letter case of the disk *)
    real := Files.EvalSymlinks(full, err);
    IF err = NIL THEN
      full := real
    END
  END;
  RETURN full
END Resolve;

(* dest must be absent or an empty folder. *)

PROCEDURE CheckDest(dest: STRING);

  VAR
    info: Files.Info;
    list: Files.List;
    used: BOOLEAN;
    err: GO.Error;

BEGIN
  IF Files.Stat(dest, info) = NIL THEN
    used := ~info.IsDir;
    IF ~used THEN
      list := Files.ListDir(dest, err);
      Check(err);
      used := Files.Count(list) > 0
    END;
    IF used THEN
      Fail("'" + dest + "' exists and is not an empty directory")
    END
  END
END CheckDest;

(* ---- the commit ---- *)

PROCEDURE IsCommit(ctx: Shist.ArchCtx; sha: STRING; VAR c: Shist.
  Commit): BOOLEAN;

  VAR
    ok: BOOLEAN;

BEGIN
  ok := Shist.LoadCommit(ctx, Shist.ArchGet, sha, c);
  IF ctx.err # NIL THEN
    Fail(ErrText(ctx.err, sha))
  END;
  RETURN ok
END IsCommit;

(* The full hash of HEAD (ref "") or of the one commit whose
   hash starts with ref. *)

PROCEDURE FindCommit(z: Sidx.Archive; ctx: Shist.ArchCtx; ref:
  STRING): STRING;

  VAR
    names: Vcol.StrList;
    name, res: STRING;
    c: Shist.Commit;
    i, found: INTEGER;
    err: GO.Error;

BEGIN
  res := "";
  IF ref = "" THEN
    res := Sidx.ReadHead(z, err);
    Check(err);
    IF res = "" THEN
      Fail("repository is empty (no HEAD)")
    END
  ELSE
    ref := Strings.Lower(ref);
    names := Sidx.ObjectNames(z);
    found := 0;
    i := 0;
    WHILE Going() & (i < Vcol.ListLen(names)) DO
      name := Vcol.ListGet(names, i);
      IF Strings.HasPrefix(name, ref) & IsCommit(ctx, name, c)
        THEN
        res := name;
        INC(found)
      END;
      INC(i)
    END;
    IF Stopped() THEN
      (* not all were seen *)
    ELSIF found = 0 THEN
      Fail("commit '" + ref + "' not found")
    ELSIF found > 1 THEN
      Fail("commit prefix '" + ref + "' is ambiguous (" + Strings
        .IntToStr(found) + " commits)")
    END
  END;
  RETURN res
END FindCommit;

(* The tree of the commit sha: path -> blob. NIL: failed. *)

PROCEDURE CommitTree(ctx: Shist.ArchCtx; sha: STRING): Vcol.Map;

  VAR
    c: Shist.Commit;
    tree: Vcol.Map;
    raw, short: STRING;

BEGIN
  tree := NIL;
  short := Vvalid.CutRunes(sha, 12);
  IF ~IsCommit(ctx, sha, c) THEN
    Fail(short + " is not a commit")
  ELSIF ~Shist.ArchGet(ctx, c.tree, raw) THEN
    IF ctx.err # NIL THEN
      Fail(ErrText(ctx.err, c.tree))
    END;
    Fail("tree of " + short + " is missing")
  ELSE
    tree := Shist.ReadTreeMap(ctx, Shist.ArchGet, c.tree);
    IF tree = NIL THEN
      Fail("tree of " + short + " is corrupted")
    END
  END;
  RETURN tree
END CommitTree;

(* ---- the files ---- *)
(* Create target, which must not exist, and fill it. *)

PROCEDURE FillFile(z: Sidx.Archive; path, blob, target: STRING;
  packed: Files.File);

  VAR
    f: Files.File;
    info: Files.Info;
    corrupted, halted: BOOLEAN;
    err, cerr: GO.Error;

BEGIN
  f := Files.CreateNew(target, err);
  IF err # NIL THEN
    IF Files.Lstat(target, info) = NIL THEN
      Fail("'" + path + "' collides with another file " +
        "(case-insensitive file system?)")
    ELSE
      Check(err)
    END
  ELSE
    err := Sblob.Unpack(z, blob, packed, f, Tick, corrupted,
      halted);
    cerr := Files.Close(f);
    IF err # NIL THEN
      Fail(ErrText(err, blob))
    ELSIF corrupted THEN
      Fail("object " + Vvalid.CutRunes(blob, 12) + " of '" +
        path + "' is corrupted")
    ELSE
      Check(cerr)
    END
  END
END FillFile;

PROCEDURE WriteFile(z: Sidx.Archive; path, blob, root: STRING;
  packed: Files.File);

  VAR
    target: STRING;
    err: GO.Error;

BEGIN
  IF ~Sidx.HasObject(z, blob) THEN
    Fail("object " + Vvalid.CutRunes(blob, 12) + " of '" + path
      + "' is missing")
  ELSE
    target := Files.Join(root, path);
    err := Files.MakeDirAll(Files.Dir(target));
    Check(err);
    IF err = NIL THEN
      FillFile(z, path, blob, target, packed)
    END
  END
END WriteFile;

PROCEDURE WriteTree(z: Sidx.Archive; tree: Vcol.Map; root: STRING
  );

  VAR
    paths: Vcol.StrList;
    packed: Files.File;
    path, problem: STRING;
    i: INTEGER;
    err: GO.Error;

BEGIN
  problem := Vvalid.TreeProblem(tree, Vvalid.CaseInsensitive());
  IF problem # "" THEN
    Fail("cannot export this tree: " + problem)
  ELSE
    packed := Files.TempFile("", "vcs-obj-*.bin", err);
    Check(err);
    paths := Vcol.SortedKeys(tree);
    Vprog.Open("export", Vcol.ListLen(paths), "files");
    i := 0;
    WHILE Going() & (i < Vcol.ListLen(paths)) DO
      path := Vcol.ListGet(paths, i);
      WriteFile(z, path, Vcol.GetOr(tree, path, ""), root, packed
        );
      Vprog.Add;
      INC(i)
    END;
    Vprog.Close;
    Sblob.DropTemp(packed)
  END
END WriteTree;

(* Python mkdtemp made it 0700: give it the usual mode. *)

PROCEDURE UsualMode(dir: STRING);

  VAR
    mask, mode, bit, back: INTEGER;
    err: GO.Error;

BEGIN
  mask := Os.Umask(0);
  back := Os.Umask(mask);
  mode := 0;
  bit := 1;
  WHILE bit < Perm DO
    IF ~ODD(mask DIV bit) THEN
      mode := mode + bit
    END;
    bit := bit * 2
  END;
  err := Files.Chmod(dir, mode);
  Check(err)
END UsualMode;

(* Put the folder tmp at dest, an empty folder or nothing.
   TRUE: done; a stop has no effect from then on. *)

PROCEDURE MoveInto(tmp, dest: STRING): BOOLEAN;

  VAR
    info: Files.Info;
    done: BOOLEAN;
    err: GO.Error;

BEGIN
  done := FALSE;
  IF Going() THEN
    err := NIL;
    (* only a folder is removed *)
    IF (Files.Stat(dest, info) = NIL) & info.IsDir THEN
      err := Files.Remove(dest)
    END;
    IF err = NIL THEN
      err := Files.Rename(tmp, dest)
    END;
    Check(err);
    done := err = NIL
  END;
  RETURN done
END MoveInto;

(* Write the tree into dest by way of a temporary folder. *)

PROCEDURE Place(z: Sidx.Archive; tree: Vcol.Map; dest: STRING):
  BOOLEAN;

  VAR
    parent, tmp: STRING;
    done: BOOLEAN;
    err: GO.Error;

BEGIN
  done := FALSE;
  parent := Files.Dir(dest);
  err := Files.MakeDirAll(parent);
  Check(err);
  IF Going() THEN
    tmp := Files.TempDir(parent, "." + Files.Base(dest) +
      ".*.tmp", err);
    Check(err);
    IF err = NIL THEN
      UsualMode(tmp);
      IF Going() THEN
        WriteTree(z, tree, tmp)
      END;
      done := MoveInto(tmp, dest);
      IF ~done THEN
        err := Files.RemoveAll(tmp)
      END
    END
  END;
  RETURN done
END Place;

(* Export the commit ref of zip into destName. TRUE: done,
   commit sha, count files; else failure or a stop. *)

PROCEDURE Export(zip, destName, ref: STRING; VAR sha: STRING;
  VAR count: INTEGER): BOOLEAN;

  VAR
    dest: STRING;
    info: Files.Info;
    z: Sidx.Archive;
    ctx: Shist.ArchCtx;
    tree: Vcol.Map;
    done: BOOLEAN;
    err: GO.Error;

BEGIN
  done := FALSE;
  count := 0;
  dest := Resolve(PathText(destName));
  IF Going() THEN
    CheckDest(dest)
  END;
  zip := PathText(zip);
  IF Going() & ((Files.Stat(zip, info) # NIL) OR info.IsDir) THEN
    Fail("'" + zip + "' not found")
  END;
  IF Going() THEN
    z := Sstore.OpenReadOnly(zip, err);
    Check(err);
    IF z # NIL THEN
      ctx := Shist.NewArchCtx(z);
      IF Going() THEN
        sha := FindCommit(z, ctx, ref)
      END;
      IF Going() THEN
        tree := CommitTree(ctx, sha)
      END;
      IF Going() THEN
        count := Vcol.MapLen(tree);
        done := Place(z, tree, dest)
      END;
      err := Sidx.Close(z)
    END
  END;
  RETURN done
END Export;

PROCEDURE Usage;
BEGIN
  PrintLn("Export one commit of a vcs-server repository archive")
    ;
  PrintLn("as plain files (no .myvcs).");
  PrintLn("");
  PrintLn("Usage: vcs-export <repo.zip> <dir> [commit]");
  PrintLn("");
  PrintLn("commit is a full hash or a unique prefix of a commit;"
    );
  PrintLn("the default is HEAD. dir must be absent or empty. The"
    );
  PrintLn("files are written to a temp dir next to dir and moved"
    );
  PrintLn("into place at the end: a failed export leaves nothing"
    );
  PrintLn("behind. No server is needed: the archive is only");
  PrintLn("read, never changed. If a crash left an interrupted");
  PrintLn("push (<repo>.zip.journal), the state before that push"
    );
  PrintLn("is exported.")
END Usage;

PROCEDURE Main;

  VAR
    n, count, code: INTEGER;
    first, ref, sha: STRING;

BEGIN
  n := Os.ArgCount();
  first := "";
  IF n > 0 THEN
    first := Os.Arg(1)
  END;
  IF (n < 2) OR (n > 3) OR (first = "-h") OR (first = "--help")
    THEN
    Usage;
    code := 1;
    IF (first = "-h") OR (first = "--help") THEN
      code := 0
    END
  ELSE
    Vsig.Watch(OnSignal);
    ref := "";
    IF n > 2 THEN
      ref := Os.Arg(3)
    END;
    IF Export(first, Os.Arg(2), ref, sha, count) THEN
      code := 0;
      PrintLn("Exported " + Strings.IntToStr(count) +
        " files of commit " + Vvalid.CutRunes(sha, 12) + " to "
        + Os.Arg(2))
    ELSIF failure # "" THEN
      code := 1;
      ErrLn("Error: " + failure)
    ELSE
      code := stopCode;
      ErrLn("Export cancelled (" + stopName +
        "); nothing was written.")
    END
  END;
  Os.Exit(code)
END Main;

BEGIN
  stopped := Sync.NewAtomicBool(FALSE);
  Main
END Vexport.
