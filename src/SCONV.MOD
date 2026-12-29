MODULE Sconv;

(* vcs-server --convert: every repository archive with stored
   object entries is written again with deflated ones, checked
   and put in its place in one step. The caller holds the
   storage lock and has recovered the journals. *)

IMPORT Files, GO, Os, Sblob, Sidx, Srepo, Sstore, Strings, Vcol,
  Vvalid;

CONST
  (* the most an entry grows: the extra field and zip64 *)
  EntryGrowth = 40;
  Slack = 65536;
  (* the largest new archive allowed, in bytes *)
  LimitVar = "VCS_CONVERT_MAX";

PROCEDURE PrintLn(s: STRING);

  VAR
    line: STRING;

BEGIN
  line := s + 0AX;
  Os.WriteStdout(line)
END PrintLn;

(* The new archive tmp of at most need bytes fits the disk,
   or the limit set instead. *)

PROCEDURE CheckSpace(tmp: STRING; need: INTEGER; VAR err: GO.
  Error);

  VAR
    free: INTEGER;
    bad: GO.Error;

BEGIN
  free := Strings.StrToInt(Os.Getenv(LimitVar), bad);
  IF bad # NIL THEN
    free := Files.FreeSpace(Files.Dir(tmp), err)
  END;
  IF (err = NIL) & (need > free) THEN
    err := Sidx.BadZip("not enough space: " + Strings.IntToStr(
      need) + " bytes needed")
  END
END CheckSpace;

(* The entry name is the same in both archives, its data in
   the new one checked against its CRC-32. *)

PROCEDURE CheckOther(old, new: Sidx.Archive; name: STRING;
  scratch: Files.File; VAR err: GO.Error);

  VAR
    a, b: Sidx.EntryInfo;

BEGIN
  err := Sblob.Rewind(scratch);
  IF err = NIL THEN
    Sblob.CopyEntry(new, name, scratch, b, err)
  END;
  IF (err = NIL) & (~Sidx.FindEntry(old, name, a) OR (a.method #
    b.method) OR (a.crc # b.crc) OR (a.csize # b.csize) OR (a.
    fsize # b.fsize)) THEN
    err := Sidx.BadZip("new entry '" + name + "' differs")
  END
END CheckOther;

(* Every entry of the new archive, read back from the disk,
   against the old one. *)

PROCEDURE Compare(old, new: Sidx.Archive; VAR err: GO.Error);

  VAR
    names, others: Vcol.StrList;
    scratch: Files.File;
    i, size, crc: INTEGER;
    stopped: BOOLEAN;
    sha: STRING;

BEGIN
  names := Sidx.ObjectNames(old);
  others := Sidx.OtherNames(old);
  IF (new.comment # old.comment) OR (Sidx.ObjectCount(new) # Vcol
    .ListLen(names)) OR (Vcol.ListLen(Sidx.OtherNames(new)) #
    Vcol.ListLen(others)) OR ~Sidx.AllDeflated(new) THEN
    err := Sidx.BadZip("new archive differs")
  ELSE
    scratch := Files.TempFile("", "vcs-conv-*.bin", err);
    i := 0;
    WHILE (err = NIL) & (i < Vcol.ListLen(names)) DO
      sha := Vcol.ListGet(names, i);
      err := Sblob.Rewind(scratch);
      IF err = NIL THEN
        Sblob.CopyData(new, sha, scratch, NIL, size, crc, stopped
          , err)
      END;
      IF err = NIL THEN
        err := Files.Seek(scratch, 0)
      END;
      IF (err = NIL) & ~Vvalid.StreamOk(sha, scratch) THEN
        err := Sidx.BadZip("new object " + sha + " differs")
      END;
      INC(i)
    END;
    i := 0;
    WHILE (err = NIL) & (i < Vcol.ListLen(others)) DO
      CheckOther(old, new, Vcol.ListGet(others, i), scratch, err)
        ;
      INC(i)
    END;
    Sblob.DropTemp(scratch)
  END
END Compare;

(* Write the new archive of z, open on path, to tmp and check
   it. size: of the old file. *)

PROCEDURE Make(z: Sidx.Archive; tmp: STRING; size: INTEGER; VAR
  err: GO.Error);

  VAR
    sl: Sstore.SourceList;
    names: Vcol.StrList;
    new: Sidx.Archive;
    i, need: INTEGER;
    cerr, rerr: GO.Error;

BEGIN
  sl := Sstore.NewSources();
  names := Sidx.ObjectNames(z);
  FOR i := 0 TO Vcol.ListLen(names) - 1 DO
    Sstore.AddFromArchive(sl, Vcol.ListGet(names, i), z)
  END;
  need := size + Vcol.ListLen(names) * EntryGrowth + Slack;
  names := Sidx.OtherNames(z);
  FOR i := 0 TO Vcol.ListLen(names) - 1 DO
    Sstore.AddEntry(sl, Vcol.ListGet(names, i), z)
  END;
  err := NIL;
  CheckSpace(tmp, need, err);
  IF err = NIL THEN
    err := Sstore.Build(tmp, sl, z.comment)
  END;
  IF err = NIL THEN
    new := Sidx.Open(tmp, err);
    IF err = NIL THEN
      Compare(z, new, err);
      cerr := Sidx.Close(new)
    END;
    IF err # NIL THEN
      rerr := Files.Remove(tmp)
    END
  END
END Make;

(* Convert the archive path; done: it was converted before.
   text: what to tell about it. *)

PROCEDURE Convert(path: STRING; VAR done: BOOLEAN; VAR text:
  STRING; VAR err: GO.Error);

  VAR
    z: Sidx.Archive;
    info: Files.Info;
    tmp: STRING;
    count, size: INTEGER;
    cerr: GO.Error;

BEGIN
  done := FALSE;
  text := "";
  err := Files.Stat(path, info);
  IF err = NIL THEN
    z := Sidx.Open(path, err)
  END;
  IF err = NIL THEN
    done := Sidx.AllDeflated(z);
    count := Sidx.ObjectCount(z);
    tmp := Sstore.RewriteTmpPath(path);
    size := info.Size;
    IF ~done THEN
      Make(z, tmp, size, err)
    END;
    cerr := Sidx.Close(z);
    IF (err = NIL) & ~done THEN
      err := Sstore.Replace(tmp, path);
      IF err = NIL THEN
        err := Files.Stat(path, info)
      END;
      IF err = NIL THEN
        text := "converted, " + Strings.IntToStr(count) +
          " objects, " + Strings.IntToStr(size) + " -> " +
          Strings.IntToStr(info.Size) + " bytes"
      END
    ELSIF err = NIL THEN
      text := "already converted"
    END
  END
END Convert;

(* Convert the repositories names of storage, all of them if
   there are none. The result is the exit code. *)

PROCEDURE Run*(storage: STRING; names: Vcol.StrList): INTEGER;

  VAR
    found: Vcol.Map;
    keys, files: Vcol.StrList;
    name, text: STRING;
    i, converted, skipped, failed: INTEGER;
    done: BOOLEAN;
    err: GO.Error;

BEGIN
  converted := 0;
  skipped := 0;
  failed := 0;
  err := NIL;
  files := Vcol.NewList();
  IF Vcol.ListLen(names) = 0 THEN
    found := Srepo.Archives(storage, err);
    keys := Vcol.SortedKeys(found);
    FOR i := 0 TO Vcol.ListLen(keys) - 1 DO
      name := Vcol.GetOr(found, Vcol.ListGet(keys, i), "");
      Vcol.ListAdd(files, Strings.Slice(name, 0, LEN(name) - 4))
    END
  ELSE
    files := names
  END;
  IF err # NIL THEN
    PrintLn("FAILED: " + Sidx.ErrText(err));
    INC(failed)
  END;
  FOR i := 0 TO Vcol.ListLen(files) - 1 DO
    name := Vcol.ListGet(files, i);
    IF Vvalid.IsSafeRepoName(name) THEN
      Convert(Files.Join(storage, name + ".zip"), done, text, err
        )
    ELSE
      err := Sidx.BadZip("invalid repository name")
    END;
    IF err # NIL THEN
      INC(failed);
      text := "FAILED, left as it was: " + Sidx.ErrText(err)
    ELSIF done THEN
      INC(skipped)
    ELSE
      INC(converted)
    END;
    PrintLn(name + ": " + text)
  END;
  PrintLn("Total: " + Strings.IntToStr(converted) +
    " converted, " + Strings.IntToStr(skipped) +
    " already converted, " + Strings.IntToStr(failed) + " failed"
    );
  RETURN ORD(failed > 0)
END Run;

END Sconv.
