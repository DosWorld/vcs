MODULE Sstore;

(* Repository ZIP storage: journal, crash recovery, append
   and atomic rewrite. A repository keeps an object as a
   deflated entry of its plain data (SIDX.MOD): the body of
   the zlib stream goes in as it is. A pack (AsPack) keeps
   the stream in a stored entry. *)

IMPORT Arc, Files, GO, Hash, Flate, Io, Os, Sblob, Sidx, Strings
  , Time, Vcol, Vvalid;

CONST
  Prefix* = "objects/";
  JournalExt* = ".journal";
  JournalLen = 8;
  SrcBytes* = 0;
  SrcFile* = 1;
  SrcArc* = 2;
  SrcIdx* = 3;
  (* any other entry of an archive, copied as it is *)
  SrcEntry = 4;
  (* of a zlib stream, before its deflate body *)
  HeadLen = 2;

TYPE
  SourceNode = POINTER TO SourceNodeDesc;
  SourceNodeDesc = RECORD
    kind: INTEGER;
    sha, data, path: STRING;
    arc: Arc.Reader;
    idx: Sidx.Archive;
    entryIdx: INTEGER;
    (* of the stream, if it was checked before *)
    checked: BOOLEAN;
    meta: Sblob.Meta;
    next: SourceNode
  END;
  SourceList* = POINTER TO SourceListDesc;
  SourceListDesc* = RECORD
    head, tail: SourceNode;
    pack: BOOLEAN;
    arcToClose: Arc.Reader;
    idxToClose: Sidx.Archive
  END;

VAR
  sigEocd, sig64Loc, sig64Eocd, sigCd, sigLf: STRING;

PROCEDURE NewSources*(): SourceList;

  VAR
    sl: SourceList;

BEGIN
  NEW(sl);
  RETURN sl
END NewSources;

PROCEDURE AddNode(sl: SourceList; nd: SourceNode);
BEGIN
  ASSERT(sl # NIL);
  IF sl.head = NIL THEN
    sl.head := nd;
    sl.tail := nd
  ELSE
    sl.tail.next := nd;
    sl.tail := nd
  END
END AddNode;

PROCEDURE AddBytes*(sl: SourceList; sha, rawZlib: STRING);

  VAR
    nd: SourceNode;

BEGIN
  NEW(nd);
  nd.kind := SrcBytes;
  nd.sha := sha;
  nd.data := rawZlib;
  AddNode(sl, nd)
END AddBytes;

PROCEDURE AddFile*(sl: SourceList; sha, filePath: STRING);

  VAR
    nd: SourceNode;

BEGIN
  NEW(nd);
  nd.kind := SrcFile;
  nd.sha := sha;
  nd.path := filePath;
  AddNode(sl, nd)
END AddFile;

PROCEDURE AddArcEntry*(sl: SourceList; sha: STRING; r: Arc.Reader
  ; entryIdx: INTEGER);

  VAR
    nd: SourceNode;

BEGIN
  NEW(nd);
  nd.kind := SrcArc;
  nd.sha := sha;
  nd.arc := r;
  nd.entryIdx := entryIdx;
  AddNode(sl, nd)
END AddArcEntry;

PROCEDURE AddFromArchive*(sl: SourceList; sha: STRING; z: Sidx.
  Archive);

  VAR
    nd: SourceNode;

BEGIN
  NEW(nd);
  nd.kind := SrcIdx;
  nd.sha := sha;
  nd.idx := z;
  AddNode(sl, nd)
END AddFromArchive;

(* The pack entry entryIdx whose stream was checked: it goes
   into the archive without being inflated again. *)

PROCEDURE AddChecked*(sl: SourceList; sha: STRING; r: Arc.Reader
  ; entryIdx: INTEGER; meta: Sblob.Meta);
BEGIN
  AddArcEntry(sl, sha, r, entryIdx);
  sl.tail.checked := TRUE;
  sl.tail.meta := meta
END AddChecked;

(* The entry name of z that is no object. *)

PROCEDURE AddEntry*(sl: SourceList; name: STRING; z: Sidx.Archive
  );

  VAR
    nd: SourceNode;

BEGIN
  NEW(nd);
  nd.kind := SrcEntry;
  nd.path := name;
  nd.idx := z;
  AddNode(sl, nd)
END AddEntry;

(* Write a pack: the stored zlib streams of an archive. *)

PROCEDURE AsPack*(sl: SourceList);
BEGIN
  sl.pack := TRUE
END AsPack;

PROCEDURE OwnArchive*(sl: SourceList; z: Sidx.Archive);
BEGIN
  IF sl # NIL THEN
    sl.idxToClose := z
  END
END OwnArchive;

PROCEDURE OwnReader*(sl: SourceList; r: Arc.Reader);
BEGIN
  IF sl # NIL THEN
    sl.arcToClose := r
  END
END OwnReader;

PROCEDURE CloseSources*(sl: SourceList);

  VAR
    err: GO.Error;

BEGIN
  IF sl # NIL THEN
    IF sl.idxToClose # NIL THEN
      err := Sidx.Close(sl.idxToClose);
      sl.idxToClose := NIL
    END;
    IF sl.arcToClose # NIL THEN
      err := Arc.CloseReader(sl.arcToClose);
      sl.arcToClose := NIL
    END
  END
END CloseSources;

PROCEDURE JournalPath(zipPath: STRING): STRING;
  RETURN zipPath + JournalExt
END JournalPath;

PROCEDURE JournalTmpPath(zipPath: STRING): STRING;
  RETURN Files.Join(Files.Dir(zipPath), "." + Files.Base(zipPath
    ) + JournalExt + ".tmp")
END JournalTmpPath;

PROCEDURE RewriteTmpPath*(zipPath: STRING): STRING;
  RETURN Files.Join(Files.Dir(zipPath), "." + Files.Base(zipPath
    ) + "." + Strings.IntToStr(Os.Pid()) + ".tmp")
END RewriteTmpPath;

(* Make the names in the folder of path durable: a rename or
   a removal in it survives a power loss from here on. Windows
   does this itself and opens no folder. *)

PROCEDURE SyncDir(path: STRING): GO.Error;

  VAR
    f: Files.File;
    err, cerr: GO.Error;

BEGIN
  err := NIL;
  IF Os.Goos() # "windows" THEN
    f := Files.Open(Files.Dir(path), err);
    IF err = NIL THEN
      err := Files.Sync(f);
      cerr := Files.Close(f);
      IF (err # NIL) & Strings.HasSuffix(GO.Text(err),
        "invalid argument") THEN
        (* a file system that cannot do it *)
        err := NIL
      END
    END
  END;
  RETURN err
END SyncDir;

(* The whole journal of zipPath; FALSE with err NIL: there is
   none, or a broken one, written before the archive was
   touched. err: it cannot be read, so it must be kept. *)

PROCEDURE ReadJournal*(zipPath: STRING; VAR offset: INTEGER; VAR
  tail: STRING; VAR err: GO.Error): BOOLEAN;

  VAR
    jpath, data: STRING;
    info: Files.Info;
    start, endPos, cLen: INTEGER;
    ok, found: BOOLEAN;

BEGIN
  offset := 0;
  tail := "";
  err := NIL;
  ok := FALSE;
  jpath := JournalPath(zipPath);
  IF Files.Exists(jpath) & Files.Exists(zipPath) THEN
    err := Files.Stat(zipPath, info);
    IF err = NIL THEN
      data := Files.ReadText(jpath, err);
      IF (err = NIL) & (LEN(data) >= 30) THEN
        offset := Sidx.GetU64(data, 0);
        IF (offset >= 0) & (offset <= info.Size) THEN
          tail := Strings.Slice(data, 8, LEN(data));
          start := LEN(tail) - 22 - 65535;
          IF start < 0 THEN
            start := 0
          END;
          found := FALSE;
          endPos := LEN(tail) - 22;
          WHILE ~found & (endPos >= start) DO
            IF Strings.Slice(tail, endPos, endPos + 4) = sigEocd
              THEN
              cLen := Sidx.GetU16(tail, endPos + 20);
              IF endPos + 22 + cLen = LEN(tail) THEN
                found := TRUE
              ELSE
                DEC(endPos)
              END
            ELSE
              DEC(endPos)
            END
          END;
          ok := found
        END
      END
    END
  END;
  IF ~ok THEN
    offset := 0;
    tail := ""
  END;
  RETURN ok
END ReadJournal;

PROCEDURE Recover*(zipPath: STRING; VAR repaired: BOOLEAN): GO.
  Error;

  VAR
    jpath, tail: STRING;
    offset: INTEGER;
    f: Files.File;
    err, cerr: GO.Error;

BEGIN
  repaired := FALSE;
  err := NIL;
  jpath := JournalPath(zipPath);
  IF Files.Exists(jpath) THEN
    IF ReadJournal(zipPath, offset, tail, err) THEN
      f := Files.OpenRW(zipPath, err);
      IF err = NIL THEN
        err := Files.Truncate(f, offset);
        IF err = NIL THEN
          err := Files.Seek(f, offset)
        END;
        IF err = NIL THEN
          err := Files.WriteString(f, tail)
        END;
        IF err = NIL THEN
          err := Files.Sync(f)
        END;
        cerr := Files.Close(f);
        IF err = NIL THEN
          err := cerr
        END
      END;
      IF err = NIL THEN
        repaired := TRUE
      END
    END;
    IF err = NIL THEN
      err := Files.Remove(jpath);
      IF err = NIL THEN
        err := SyncDir(jpath)
      END
    END
  END;
  RETURN err
END Recover;

PROCEDURE RecoverAll*(storageDir: STRING; VAR err: GO.Error):
  Vcol.StrList;

  VAR
    fixed: Vcol.StrList;
    lst: Files.List;
    i: INTEGER;
    nm, zpath: STRING;
    repaired: BOOLEAN;

BEGIN
  fixed := Vcol.NewList();
  lst := Files.ListDir(storageDir, err);
  IF err = NIL THEN
    i := 0;
    WHILE (err = NIL) & (i < Files.Count(lst)) DO
      nm := Files.EntryName(lst, i);
      IF ~Files.EntryIsDir(lst, i) & Strings.HasSuffix(nm, Vcol.
        Cat(".zip", JournalExt)) THEN
        zpath := Files.Join(storageDir, Strings.Slice(nm, 0, LEN(
          nm) - JournalLen));
        err := Recover(zpath, repaired);
        IF (err = NIL) & repaired THEN
          Vcol.ListAdd(fixed, zpath)
        END
      END;
      INC(i)
    END
  END;
  RETURN fixed
END RecoverAll;

PROCEDURE OpenReadOnly*(zipPath: STRING; VAR err: GO.Error): Sidx
  .Archive;

  VAR
    offset, n: INTEGER;
    tail, tmpPath: STRING;
    tmpF, srcF: Files.File;
    cerr, tcerr, rerr: GO.Error;
    res: Sidx.Archive;

BEGIN
  res := NIL;
  IF ~ReadJournal(zipPath, offset, tail, err) THEN
    IF err = NIL THEN
      res := Sidx.Open(zipPath, err)
    END
  ELSE
    tmpF := Files.TempFile("", "vcs-ro-*.zip", err);
    IF err = NIL THEN
      tmpPath := Files.Name(tmpF);
      srcF := Files.Open(zipPath, err);
      IF err = NIL THEN
        err := Io.CopyFileN(srcF, tmpF, offset, n);
        cerr := Files.Close(srcF);
        IF err = NIL THEN
          err := cerr
        END;
        IF (err = NIL) & (n # offset) THEN
          err := Sidx.BadZip("short archive")
        END;
        IF err = NIL THEN
          err := Files.WriteString(tmpF, tail)
        END
      END;
      tcerr := Files.Close(tmpF);
      IF err = NIL THEN
        err := tcerr
      END;
      IF err = NIL THEN
        res := Sidx.OpenTemp(tmpPath, err)
      ELSE
        rerr := Files.Remove(tmpPath)
      END
    END
  END;
  RETURN res
END OpenReadOnly;

PROCEDURE DosTimeDate(VAR dosTime, dosDate: INTEGER);

  VAR
    now, yr: INTEGER;

BEGIN
  now := Time.Unix();
  yr := Time.Year(now, FALSE);
  IF yr < 1980 THEN
    yr := 1980
  ELSIF yr > 2107 THEN
    yr := 2107
  END;
  dosDate := LSL(yr - 1980, 9) + LSL(Time.Month(now, FALSE), 5)
    + Time.Day(now, FALSE);
  dosTime := LSL(Time.Hour(now, FALSE), 11) + LSL(Time.Minute(now
    , FALSE), 5) + (Time.Second(now, FALSE) DIV 2)
END DosTimeDate;

PROCEDURE PatchLocalHeader(f: Files.File; lhOff, nameLen, size,
  crc: INTEGER; needZ64Size: BOOLEAN; VAR err: GO.Error);

  VAR
    sb: Strings.Builder;
    sz32, exLen: INTEGER;

BEGIN
  sb := Strings.NewBuilder();
  sz32 := size;
  exLen := 0;
  IF needZ64Size THEN
    sz32 := Sidx.U32Max;
    exLen := 20
  END;
  Sidx.AddU32(sb, crc);
  Sidx.AddU32(sb, sz32);
  Sidx.AddU32(sb, sz32);
  err := Files.Seek(f, lhOff + 14);
  IF err = NIL THEN
    err := Files.WriteString(f, Strings.Text(sb))
  END;
  IF (err = NIL) & needZ64Size THEN
    Strings.Reset(sb);
    Sidx.AddU64(sb, size);
    Sidx.AddU64(sb, size);
    err := Files.Seek(f, lhOff + 30 + nameLen + 4);
    IF err = NIL THEN
      err := Files.WriteString(f, Strings.Text(sb))
    END
  END;
  IF err = NIL THEN
    err := Files.Seek(f, lhOff + 30 + nameLen + exLen + size)
  END
END PatchLocalHeader;

PROCEDURE AppendCdRecord(cdSb: Strings.Builder; entryName: STRING
  ; dosTime, dosDate, method, crc, csize, fsize, lhOff: INTEGER;
  extra: STRING);

  VAR
    zSize, zOff: BOOLEAN;
    exLen, ver, c32, f32, off32: INTEGER;
    exSb: Strings.Builder;

BEGIN
  zSize := (csize >= Sidx.U32Max) OR (fsize >= Sidx.U32Max);
  zOff := lhOff >= Sidx.U32Max;
  exSb := Strings.NewBuilder();
  IF zSize OR zOff THEN
    Sidx.AddU16(exSb, 1);
    Sidx.AddU16(exSb, 8 * (ORD(zSize) * 2 + ORD(zOff)));
    IF zSize THEN
      Sidx.AddU64(exSb, fsize);
      Sidx.AddU64(exSb, csize)
    END;
    IF zOff THEN
      Sidx.AddU64(exSb, lhOff)
    END
  END;
  ver := 20;
  IF zSize OR zOff THEN
    ver := 45
  END;
  Strings.Add(exSb, extra);
  exLen := LEN(Strings.Text(exSb));
  c32 := csize;
  f32 := fsize;
  IF zSize THEN
    c32 := Sidx.U32Max;
    f32 := Sidx.U32Max
  END;
  off32 := lhOff;
  IF zOff THEN
    off32 := Sidx.U32Max
  END;
  Strings.Add(cdSb, sigCd);
  Sidx.AddU16(cdSb, ver);
  Sidx.AddU16(cdSb, ver);
  Sidx.AddU16(cdSb, 0);
  Sidx.AddU16(cdSb, method);
  Sidx.AddU16(cdSb, dosTime);
  Sidx.AddU16(cdSb, dosDate);
  Sidx.AddU32(cdSb, crc);
  Sidx.AddU32(cdSb, c32);
  Sidx.AddU32(cdSb, f32);
  Sidx.AddU16(cdSb, LEN(entryName));
  Sidx.AddU16(cdSb, exLen);
  Sidx.AddU16(cdSb, 0);
  Sidx.AddU16(cdSb, 0);
  Sidx.AddU16(cdSb, 0);
  Sidx.AddU32(cdSb, 0);
  Sidx.AddU32(cdSb, off32);
  Strings.Add(cdSb, entryName);
  Strings.Add(cdSb, Strings.Text(exSb))
END AppendCdRecord;

PROCEDURE WriteLocalHeader(f: Files.File; entryName: STRING;
  dosTime, dosDate, method, crc, csize, fsize: INTEGER; z64:
  BOOLEAN; VAR err: GO.Error);

  VAR
    ver, exLen, c32, f32: INTEGER;
    sb: Strings.Builder;

BEGIN
  ver := 20;
  exLen := 0;
  c32 := csize;
  f32 := fsize;
  IF z64 THEN
    ver := 45;
    exLen := 20;
    c32 := Sidx.U32Max;
    f32 := Sidx.U32Max
  END;
  sb := Strings.NewBuilder();
  Strings.Add(sb, sigLf);
  Sidx.AddU16(sb, ver);
  Sidx.AddU16(sb, 0);
  Sidx.AddU16(sb, method);
  Sidx.AddU16(sb, dosTime);
  Sidx.AddU16(sb, dosDate);
  Sidx.AddU32(sb, crc);
  Sidx.AddU32(sb, c32);
  Sidx.AddU32(sb, f32);
  Sidx.AddU16(sb, LEN(entryName));
  Sidx.AddU16(sb, exLen);
  Strings.Add(sb, entryName);
  IF z64 THEN
    Sidx.AddU16(sb, 1);
    Sidx.AddU16(sb, 16);
    Sidx.AddU64(sb, fsize);
    Sidx.AddU64(sb, csize)
  END;
  err := Files.WriteString(f, Strings.Text(sb))
END WriteLocalHeader;

(* An entry of a pack: the zlib stream of an object of an
   archive, stored. *)

PROCEDURE WritePacked(f: Files.File; nd: SourceNode; dosTime,
  dosDate: INTEGER; cdSb: Strings.Builder; VAR err: GO.Error);

  VAR
    entryName: STRING;
    lhOff, size, crc, copied, sum: INTEGER;
    known, z64, stopped: BOOLEAN;
    info: Sidx.EntryInfo;

BEGIN
  entryName := Prefix + nd.sha;
  IF (nd.kind # SrcIdx) OR ~Sidx.FindEntry(nd.idx, entryName,
    info) THEN
    err := Sidx.BadZip("source object not found")
  ELSE
    known := info.method = 0;
    size := 0;
    crc := 0;
    IF known THEN
      size := info.csize;
      crc := info.crc
    END;
    z64 := (info.csize + Sblob.WrapLen >= Sidx.U32Max) OR (info.
      fsize >= Sidx.U32Max);
    lhOff := Files.Pos(f, err);
    IF err = NIL THEN
      WriteLocalHeader(f, entryName, dosTime, dosDate, 0, crc,
        size, size, z64, err)
    END;
    IF err = NIL THEN
      Sblob.CopyData(nd.idx, nd.sha, f, NIL, copied, sum, stopped
        , err)
    END;
    IF (err = NIL) & ~known THEN
      size := copied;
      crc := sum;
      IF ~z64 & (size >= Sidx.U32Max) THEN
        err := Sidx.BadZip("streamed object exceeded 4GB")
      ELSE
        PatchLocalHeader(f, lhOff, LEN(entryName), size, crc, z64
          , err)
      END
    ELSIF (err = NIL) & (copied # size) THEN
      err := Sidx.BadZip("copied size mismatch")
    END;
    IF err = NIL THEN
      AppendCdRecord(cdSb, entryName, dosTime, dosDate, 0, crc,
        size, size, lhOff, "")
    END
  END
END WritePacked;

(* Put the zlib stream of the object source into f and check
   it against its name. *)

PROCEDURE Fetch(nd: SourceNode; f: Files.File; buf: Vcol.IoBuf;
  VAR meta: Sblob.Meta; VAR err: GO.Error);

  VAR
    e: Arc.Entry;
    src: Files.File;
    b: Vvalid.Budget;
    n, size, crc: INTEGER;
    stopped, tooLarge: BOOLEAN;
    cerr: GO.Error;

BEGIN
  err := Sblob.Rewind(f);
  IF err = NIL THEN
    IF nd.kind = SrcBytes THEN
      err := Files.WriteString(f, nd.data)
    ELSIF nd.kind = SrcIdx THEN
      Sblob.CopyData(nd.idx, nd.sha, f, NIL, size, crc, stopped,
        err)
    ELSIF nd.kind = SrcFile THEN
      src := Files.Open(nd.path, err);
      IF err = NIL THEN
        err := Io.CopyFile(src, f, n);
        cerr := Files.Close(src)
      END
    ELSIF nd.kind = SrcArc THEN
      e := Arc.OpenEntry(nd.arc, nd.entryIdx, err);
      IF err = NIL THEN
        REPEAT
          err := Arc.ReadBlock(e, buf.b, n);
          IF (err = NIL) & (n > 0) THEN
            err := Files.WriteBlock(f, buf.b, n)
          END
        UNTIL (err # NIL) OR (n = 0);
        cerr := Arc.CloseEntry(e);
        IF err = NIL THEN
          err := cerr
        END
      END
    ELSE
      err := Sidx.BadZip("unknown source kind")
    END
  END;
  IF err = NIL THEN
    Vvalid.BudgetInit(b, 0);
    IF ~Sblob.Check(nd.sha, f, b, FALSE, meta, tooLarge, err) & (
      err = NIL) THEN
      err := Sidx.BadZip("object " + nd.sha + " is corrupted")
    END
  END
END Fetch;

(* Write the deflate body of the stream in f, len bytes. *)

PROCEDURE BodyOfFile(f, dst: Files.File; len: INTEGER; buf: Vcol.
  IoBuf; VAR crc: INTEGER; VAR err: GO.Error);

  VAR
    n: INTEGER;

BEGIN
  err := Files.Seek(f, HeadLen);
  WHILE (err = NIL) & (len > 0) DO
    Files.ReadBlock(f, buf.b, n, err);
    IF (err = NIL) & (n = 0) THEN
      err := Sidx.BadZip("short object stream")
    ELSIF err = NIL THEN
      IF n > len THEN
        n := len
      END;
      crc := Hash.Crc32(buf.b, n, crc);
      err := Files.WriteBlock(dst, buf.b, n);
      len := len - n
    END
  END
END BodyOfFile;

(* The same from a pack entry, read to its end so that its
   CRC-32 is checked. *)

PROCEDURE BodyOfPack(r: Arc.Reader; idx: INTEGER; dst: Files.File
  ; len: INTEGER; buf: Vcol.IoBuf; VAR crc: INTEGER; VAR err: GO.
  Error);

  VAR
    e: Arc.Entry;
    one: ARRAY 1 OF BYTE;
    n, skip: INTEGER;
    cerr: GO.Error;

BEGIN
  e := Arc.OpenEntry(r, idx, err);
  IF err = NIL THEN
    skip := HeadLen;
    n := 1;
    WHILE (err = NIL) & (skip > 0) & (n > 0) DO
      err := Arc.ReadBlock(e, one, n);
      skip := skip - n
    END;
    n := 1;
    WHILE (err = NIL) & (n > 0) DO
      err := Arc.ReadBlock(e, buf.b, n);
      IF (err = NIL) & (n > 0) & (len > 0) THEN
        IF n < len THEN
          len := len - n
        ELSE
          n := len;
          len := 0
        END;
        crc := Hash.Crc32(buf.b, n, crc);
        err := Files.WriteBlock(dst, buf.b, n);
        n := 1
      END
    END;
    IF (err = NIL) & (len > 0) THEN
      err := Sidx.BadZip("short object stream")
    END;
    cerr := Arc.CloseEntry(e);
    IF err = NIL THEN
      err := cerr
    END
  END
END BodyOfPack;

(* An object entry of a repository: method 8. scratch: a
   temporary file, made at the first use. *)

PROCEDURE WriteObject(f: Files.File; nd: SourceNode; prefix,
  dosTime, dosDate: INTEGER; buf: Vcol.IoBuf; VAR scratch: Files.
  File; cdSb: Strings.Builder; VAR err: GO.Error);

  VAR
    entryName: STRING;
    meta: Sblob.Meta;
    lhOff, body, crc: INTEGER;
    fromPack: BOOLEAN;
    extra: Strings.Builder;

BEGIN
  entryName := Prefix + nd.sha;
  fromPack := nd.checked;
  err := NIL;
  IF fromPack THEN
    meta := nd.meta
  ELSE
    IF scratch = NIL THEN
      scratch := Files.TempFile("", "vcs-put-*.bin", err)
    END;
    IF err = NIL THEN
      Fetch(nd, scratch, buf, meta, err)
    END
  END;
  IF err = NIL THEN
    lhOff := Files.Pos(f, err)
  END;
  IF err = NIL THEN
    body := meta.size - Sblob.WrapLen;
    WriteLocalHeader(f, entryName, dosTime, dosDate, 8, meta.crc
      , body, meta.fsize, (body >= Sidx.U32Max) OR (meta.fsize
      >= Sidx.U32Max), err)
  END;
  IF err = NIL THEN
    (* of the zlib stream as it is given back *)
    crc := Sblob.CrcAdd(Sblob.ZlibHeadText(), 0);
    IF fromPack THEN
      BodyOfPack(nd.arc, nd.entryIdx, f, body, buf, crc, err)
    ELSE
      BodyOfFile(scratch, f, body, buf, crc, err)
    END
  END;
  IF err = NIL THEN
    crc := Sblob.CrcAdd(Sblob.AdlerText(meta.adler), crc);
    extra := Strings.NewBuilder();
    Sidx.AddU16(extra, Sidx.ExtraId);
    Sidx.AddU16(extra, Sidx.ExtraLen);
    Sidx.AddU32(extra, meta.adler);
    Sidx.AddU32(extra, crc);
    AppendCdRecord(cdSb, entryName, dosTime, dosDate, 8, meta.crc
      , body, meta.fsize, lhOff - prefix, Strings.Text(extra))
  END
END WriteObject;

(* Another entry of an archive, its data as they lie. *)

PROCEDURE WriteOther(f: Files.File; nd: SourceNode; prefix,
  dosTime, dosDate: INTEGER; cdSb: Strings.Builder; VAR err: GO.
  Error);

  VAR
    info: Sidx.EntryInfo;
    lhOff: INTEGER;
    z64: BOOLEAN;

BEGIN
  IF ~Sidx.FindEntry(nd.idx, nd.path, info) THEN
    err := Sidx.BadZip("entry not found")
  ELSE
    lhOff := Files.Pos(f, err);
    z64 := (info.csize >= Sidx.U32Max) OR (info.fsize >= Sidx.
      U32Max);
    IF err = NIL THEN
      WriteLocalHeader(f, nd.path, dosTime, dosDate, info.method
        , info.crc, info.csize, info.fsize, z64, err)
    END;
    IF err = NIL THEN
      Sblob.CopyEntry(nd.idx, nd.path, f, info, err)
    END;
    IF err = NIL THEN
      AppendCdRecord(cdSb, nd.path, dosTime, dosDate, info.method
        , info.crc, info.csize, info.fsize, lhOff - prefix, "")
    END
  END
END WriteOther;

PROCEDURE WriteEntries(f: Files.File; sources: SourceList; prefix
  : INTEGER; cdSb: Strings.Builder; VAR cnt: INTEGER; VAR err: GO
  .Error);

  VAR
    buf: Vcol.IoBuf;
    nd: SourceNode;
    scratch: Files.File;
    dosTime, dosDate: INTEGER;

BEGIN
  cnt := 0;
  err := NIL;
  IF (sources # NIL) & (sources.head # NIL) THEN
    buf := Vcol.NewBuf();
    scratch := NIL;
    DosTimeDate(dosTime, dosDate);
    nd := sources.head;
    WHILE (err = NIL) & (nd # NIL) DO
      IF sources.pack THEN
        WritePacked(f, nd, dosTime, dosDate, cdSb, err)
      ELSIF nd.kind = SrcEntry THEN
        WriteOther(f, nd, prefix, dosTime, dosDate, cdSb, err)
      ELSE
        WriteObject(f, nd, prefix, dosTime, dosDate, buf, scratch
          , cdSb, err)
      END;
      IF err = NIL THEN
        INC(cnt);
        nd := nd.next
      END
    END;
    Sblob.DropTemp(scratch)
  END
END WriteEntries;

PROCEDURE WriteEndRecords(f: Files.File; cdCount, cdSize, cdOff:
  INTEGER; comment: STRING; VAR err: GO.Error);

  VAR
    sb: Strings.Builder;
    cnt16, sz32, off32: INTEGER;
    needZ64: BOOLEAN;

BEGIN
  IF LEN(comment) > 65535 THEN
    err := Sidx.BadZip("comment too long")
  ELSE
    sb := Strings.NewBuilder();
    needZ64 := (cdCount >= Sidx.U16Max) OR (cdSize >= Sidx.U32Max
      ) OR (cdOff >= Sidx.U32Max);
    IF needZ64 THEN
      Strings.Add(sb, sig64Eocd);
      Sidx.AddU64(sb, 44);
      Sidx.AddU16(sb, 45);
      Sidx.AddU16(sb, 45);
      Sidx.AddU32(sb, 0);
      Sidx.AddU32(sb, 0);
      Sidx.AddU64(sb, cdCount);
      Sidx.AddU64(sb, cdCount);
      Sidx.AddU64(sb, cdSize);
      Sidx.AddU64(sb, cdOff);
      Strings.Add(sb, sig64Loc);
      Sidx.AddU32(sb, 0);
      Sidx.AddU64(sb, cdOff + cdSize);
      Sidx.AddU32(sb, 1)
    END;
    cnt16 := cdCount;
    IF cnt16 > Sidx.U16Max THEN
      cnt16 := Sidx.U16Max
    END;
    sz32 := cdSize;
    IF sz32 > Sidx.U32Max THEN
      sz32 := Sidx.U32Max
    END;
    off32 := cdOff;
    IF off32 > Sidx.U32Max THEN
      off32 := Sidx.U32Max
    END;
    Strings.Add(sb, sigEocd);
    Sidx.AddU16(sb, 0);
    Sidx.AddU16(sb, 0);
    Sidx.AddU16(sb, cnt16);
    Sidx.AddU16(sb, cnt16);
    Sidx.AddU32(sb, sz32);
    Sidx.AddU32(sb, off32);
    Sidx.AddU16(sb, LEN(comment));
    Strings.Add(sb, comment);
    err := Files.WriteString(f, Strings.Text(sb))
  END
END WriteEndRecords;

(* Write a new archive of sources with the given comment to
   the file tmp. The sources stay open; on an error tmp is
   gone. A pack is a temporary file: it is not synced. *)

PROCEDURE Build*(tmp: STRING; sources: SourceList; comment:
  STRING): GO.Error;

  VAR
    cdBytes: STRING;
    f: Files.File;
    cdSb: Strings.Builder;
    cnt, cdOff: INTEGER;
    err, cerr, rerr: GO.Error;

BEGIN
  f := Files.Create(tmp, err);
  IF err = NIL THEN
    cdSb := Strings.NewBuilder();
    WriteEntries(f, sources, 0, cdSb, cnt, err);
    IF err = NIL THEN
      cdOff := Files.Pos(f, err)
    END;
    IF err = NIL THEN
      cdBytes := Strings.Text(cdSb);
      err := Files.WriteString(f, cdBytes)
    END;
    IF err = NIL THEN
      WriteEndRecords(f, cnt, LEN(cdBytes), cdOff, comment, err)
    END;
    IF (err = NIL) & ((sources = NIL) OR ~sources.pack) THEN
      err := Files.Sync(f)
    END;
    cerr := Files.Close(f);
    IF err = NIL THEN
      err := cerr
    END;
    IF err # NIL THEN
      rerr := Files.Remove(tmp)
    END
  END;
  RETURN err
END Build;

(* Put the built file tmp in the place of zipPath, in one
   step; on an error tmp is gone. *)

PROCEDURE Replace*(tmp, zipPath: STRING): GO.Error;

  VAR
    err, rerr: GO.Error;

BEGIN
  err := Sidx.MoveOver(tmp, zipPath);
  IF err = NIL THEN
    err := SyncDir(zipPath)
  END;
  IF Files.Exists(tmp) THEN
    rerr := Files.Remove(tmp)
  END;
  RETURN err
END Replace;

PROCEDURE Rewrite*(zipPath: STRING; sources: SourceList; head:
  STRING): GO.Error;

  VAR
    dir, tmp: STRING;
    err: GO.Error;

BEGIN
  err := NIL;
  dir := Files.Dir(zipPath);
  IF (dir # "") & (dir # ".") THEN
    err := Files.MakeDirAll(dir)
  END;
  IF err = NIL THEN
    tmp := RewriteTmpPath(zipPath);
    err := Build(tmp, sources, "HEAD:" + head)
  END;
  CloseSources(sources);
  IF err = NIL THEN
    err := Replace(tmp, zipPath)
  END;
  RETURN err
END Rewrite;

PROCEDURE ReadTail(zipPath: STRING; startDir: INTEGER; VAR tail:
  STRING; VAR err: GO.Error);

  VAR
    f: Files.File;
    buf: Vcol.IoBuf;
    sb: Strings.Builder;
    n: INTEGER;
    cerr: GO.Error;

BEGIN
  tail := "";
  f := Files.Open(zipPath, err);
  IF err = NIL THEN
    err := Files.Seek(f, startDir);
    IF err = NIL THEN
      buf := Vcol.NewBuf();
      sb := Strings.NewBuilder();
      REPEAT
        Files.ReadBlock(f, buf.b, n, err);
        IF (err = NIL) & (n > 0) THEN
          Strings.Add(sb, Strings.FromBytes(buf.b, n))
        END
      UNTIL (err # NIL) OR (n = 0);
      IF err = NIL THEN
        tail := Strings.Text(sb)
      END
    END;
    cerr := Files.Close(f);
    IF err = NIL THEN
      err := cerr
    END
  END
END ReadTail;

PROCEDURE WriteJournal(zipPath: STRING; startDir: INTEGER; tail:
  STRING; VAR err: GO.Error);

  VAR
    jtmp, jpath: STRING;
    f: Files.File;
    sb: Strings.Builder;
    cerr, rerr: GO.Error;

BEGIN
  jpath := JournalPath(zipPath);
  jtmp := JournalTmpPath(zipPath);
  f := Files.Create(jtmp, err);
  IF err = NIL THEN
    sb := Strings.NewBuilder();
    Sidx.AddU64(sb, startDir);
    Strings.Add(sb, tail);
    err := Files.WriteString(f, Strings.Text(sb));
    IF err = NIL THEN
      err := Files.Sync(f)
    END;
    cerr := Files.Close(f);
    IF err = NIL THEN
      err := cerr
    END;
    IF err = NIL THEN
      err := Sidx.MoveOver(jtmp, jpath)
    END;
    IF err = NIL THEN
      (* before the archive is touched *)
      err := SyncDir(jpath)
    END;
    IF Files.Exists(jtmp) THEN
      rerr := Files.Remove(jtmp)
    END
  END
END WriteJournal;

PROCEDURE Append*(zipPath: STRING; sources: SourceList; head:
  STRING): GO.Error;

  VAR
    z: Sidx.Archive;
    f: Files.File;
    startDir, oldCdSize, oldCount, prefix, newCount, cdOff,
      endPos: INTEGER;
    tail, oldCd, newCd: STRING;
    newCdSb: Strings.Builder;
    repaired: BOOLEAN;
    info: Files.Info;
    err, cerr, recErr: GO.Error;

BEGIN
  err := Files.Stat(zipPath, info);
  IF Vvalid.NotExist(err) THEN
    err := Rewrite(zipPath, sources, head)
  ELSIF err # NIL THEN
    (* it may be there: a new one must not replace it *)
    CloseSources(sources)
  ELSE
    err := Recover(zipPath, repaired);
    IF err = NIL THEN
      z := Sidx.Open(zipPath, err)
    END;
    IF err = NIL THEN
      startDir := z.startDir;
      oldCdSize := z.cdSize;
      oldCount := z.cdCount;
      prefix := z.prefix;
      err := Sidx.Close(z);
      IF err = NIL THEN
        ReadTail(zipPath, startDir, tail, err)
      END;
      IF err = NIL THEN
        WriteJournal(zipPath, startDir, tail, err)
      END;
      IF err = NIL THEN
        f := Files.OpenRW(zipPath, err);
        IF err = NIL THEN
          err := Files.Seek(f, startDir);
          IF err = NIL THEN
            newCdSb := Strings.NewBuilder();
            WriteEntries(f, sources, prefix, newCdSb, newCount,
              err)
          END;
          IF err = NIL THEN
            cdOff := Files.Pos(f, err)
          END;
          IF err = NIL THEN
            oldCd := Strings.Slice(tail, 0, oldCdSize);
            err := Files.WriteString(f, oldCd)
          END;
          IF err = NIL THEN
            newCd := Strings.Text(newCdSb);
            err := Files.WriteString(f, newCd)
          END;
          IF err = NIL THEN
            WriteEndRecords(f, oldCount + newCount, oldCdSize +
              LEN(newCd), cdOff - prefix, "HEAD:" + head, err)
          END;
          IF err = NIL THEN
            endPos := Files.Pos(f, err)
          END;
          IF err = NIL THEN
            err := Files.Truncate(f, endPos)
          END;
          IF err = NIL THEN
            err := Files.Sync(f)
          END;
          cerr := Files.Close(f);
          IF err = NIL THEN
            err := cerr
          END
        END;
        CloseSources(sources);
        IF err = NIL THEN
          err := Files.Remove(JournalPath(zipPath));
          IF err = NIL THEN
            (* else a power loss could undo the push *)
            err := SyncDir(zipPath)
          END
        ELSE
          recErr := Recover(zipPath, repaired)
        END
      ELSE
        CloseSources(sources)
      END
    ELSE
      CloseSources(sources)
    END
  END;
  RETURN err
END Append;

PROCEDURE InitSigs;
BEGIN
  sigEocd := "PK";
  sigEocd := sigEocd + 05X + 06X;
  sig64Loc := "PK";
  sig64Loc := sig64Loc + 06X + 07X;
  sig64Eocd := "PK";
  sig64Eocd := sig64Eocd + 06X + 06X;
  sigCd := "PK";
  sigCd := sigCd + 01X + 02X;
  sigLf := "PK";
  sigLf := sigLf + 03X + 04X
END InitSigs;

BEGIN
  InitSigs
END Sstore.
