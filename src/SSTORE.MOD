MODULE Sstore;

(* Repository ZIP storage: journal, crash recovery, append
   and atomic rewrite. *)

IMPORT Arc, Files, GO, Hash, Io, Os, Sidx, Strings, Time, Vcol;

CONST
  Prefix* = "objects/";
  JournalExt* = ".journal";
  JournalLen = 8;
  SrcBytes* = 0;
  SrcFile* = 1;
  SrcArc* = 2;
  SrcIdx* = 3;

TYPE
  SourceNode = POINTER TO SourceNodeDesc;
  SourceNodeDesc = RECORD
    kind: INTEGER;
    sha, data, path: STRING;
    arc: Arc.Reader;
    idx: Sidx.Archive;
    entryIdx: INTEGER;
    next: SourceNode
  END;
  SourceList* = POINTER TO SourceListDesc;
  SourceListDesc* = RECORD
    head, tail: SourceNode;
    len: INTEGER;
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

PROCEDURE SourceCount*(sl: SourceList): INTEGER;

  VAR
    n: INTEGER;

BEGIN
  n := 0;
  IF sl # NIL THEN
    n := sl.len
  END;
  RETURN n
END SourceCount;

PROCEDURE AddNode(sl: SourceList; nd: SourceNode);
BEGIN
  ASSERT(sl # NIL);
  IF sl.head = NIL THEN
    sl.head := nd;
    sl.tail := nd
  ELSE
    sl.tail.next := nd;
    sl.tail := nd
  END;
  INC(sl.len)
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

PROCEDURE RewriteTmpPath(zipPath: STRING): STRING;
  RETURN Files.Join(Files.Dir(zipPath), "." + Files.Base(zipPath
    ) + "." + Strings.IntToStr(Os.Pid()) + ".tmp")
END RewriteTmpPath;

PROCEDURE ReadJournal*(zipPath: STRING; VAR offset: INTEGER; VAR
  tail: STRING): BOOLEAN;

  VAR
    jpath, data: STRING;
    info: Files.Info;
    err: GO.Error;
    start, endPos, cLen: INTEGER;
    ok, found: BOOLEAN;

BEGIN
  offset := 0;
  tail := "";
  ok := FALSE;
  jpath := JournalPath(zipPath);
  IF Files.Exists(jpath) & Files.Exists(zipPath) THEN
    IF Files.Stat(zipPath, info) = NIL THEN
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
    IF ReadJournal(zipPath, offset, tail) THEN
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
      err := Files.Remove(jpath)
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
  IF ~ReadJournal(zipPath, offset, tail) THEN
    res := Sidx.Open(zipPath, err)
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

PROCEDURE StreamFile(srcPath: STRING; dst: Files.File; buf: Vcol.
  IoBuf; VAR size, crc: INTEGER; VAR err: GO.Error);

  VAR
    f: Files.File;
    n: INTEGER;
    cerr: GO.Error;

BEGIN
  size := 0;
  crc := 0;
  f := Files.Open(srcPath, err);
  IF err = NIL THEN
    REPEAT
      Files.ReadBlock(f, buf.b, n, err);
      IF (err = NIL) & (n > 0) THEN
        crc := Hash.Crc32(buf.b, n, crc);
        err := Files.WriteBlock(dst, buf.b, n);
        size := size + n
      END
    UNTIL (err # NIL) OR (n = 0);
    cerr := Files.Close(f);
    IF err = NIL THEN
      err := cerr
    END
  END
END StreamFile;

PROCEDURE StreamArc(r: Arc.Reader; idx: INTEGER; dst: Files.File
  ; buf: Vcol.IoBuf; VAR size, crc: INTEGER; VAR err: GO.Error);

  VAR
    e: Arc.Entry;
    n: INTEGER;
    cerr: GO.Error;

BEGIN
  size := 0;
  crc := 0;
  e := Arc.OpenEntry(r, idx, err);
  IF err = NIL THEN
    REPEAT
      err := Arc.ReadBlock(e, buf.b, n);
      IF (err = NIL) & (n > 0) THEN
        crc := Hash.Crc32(buf.b, n, crc);
        err := Files.WriteBlock(dst, buf.b, n);
        size := size + n
      END
    UNTIL (err # NIL) OR (n = 0);
    cerr := Arc.CloseEntry(e);
    IF err = NIL THEN
      err := cerr
    END
  END
END StreamArc;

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
  ; dosTime, dosDate, crc, size, lhOff: INTEGER);

  VAR
    zSize, zOff: BOOLEAN;
    exLen, ver, sz32, off32: INTEGER;
    exSb: Strings.Builder;

BEGIN
  zSize := size >= Sidx.U32Max;
  zOff := lhOff >= Sidx.U32Max;
  exSb := Strings.NewBuilder();
  exLen := 0;
  IF zSize OR zOff THEN
    exLen := 4 + 8 * (ORD(zSize) * 2 + ORD(zOff));
    Sidx.AddU16(exSb, 1);
    Sidx.AddU16(exSb, exLen - 4);
    IF zSize THEN
      Sidx.AddU64(exSb, size);
      Sidx.AddU64(exSb, size)
    END;
    IF zOff THEN
      Sidx.AddU64(exSb, lhOff)
    END
  END;
  ver := 20;
  IF exLen > 0 THEN
    ver := 45
  END;
  sz32 := size;
  IF zSize THEN
    sz32 := Sidx.U32Max
  END;
  off32 := lhOff;
  IF zOff THEN
    off32 := Sidx.U32Max
  END;
  Strings.Add(cdSb, sigCd);
  Sidx.AddU16(cdSb, ver);
  Sidx.AddU16(cdSb, ver);
  Sidx.AddU16(cdSb, 0);
  Sidx.AddU16(cdSb, 0);
  Sidx.AddU16(cdSb, dosTime);
  Sidx.AddU16(cdSb, dosDate);
  Sidx.AddU32(cdSb, crc);
  Sidx.AddU32(cdSb, sz32);
  Sidx.AddU32(cdSb, sz32);
  Sidx.AddU16(cdSb, LEN(entryName));
  Sidx.AddU16(cdSb, exLen);
  Sidx.AddU16(cdSb, 0);
  Sidx.AddU16(cdSb, 0);
  Sidx.AddU16(cdSb, 0);
  Sidx.AddU32(cdSb, 0);
  Sidx.AddU32(cdSb, off32);
  Strings.Add(cdSb, entryName);
  IF exLen > 0 THEN
    Strings.Add(cdSb, Strings.Text(exSb))
  END
END AppendCdRecord;

PROCEDURE WriteEntry(f: Files.File; nd: SourceNode; prefix,
  dosTime, dosDate: INTEGER; buf: Vcol.IoBuf; cdSb: Strings.
  Builder; VAR err: GO.Error);

  VAR
    entryName: STRING;
    lhOff, size, crc, ver, exLen, sz32, copied: INTEGER;
    knownMeta, needZ64Size: BOOLEAN;
    info: Sidx.EntryInfo;
    st: Files.Info;
    lhSb: Strings.Builder;

BEGIN
  entryName := Prefix + nd.sha;
  lhOff := Files.Pos(f, err);
  IF err = NIL THEN
    knownMeta := FALSE;
    size := 0;
    crc := 0;
    needZ64Size := FALSE;
    IF nd.kind = SrcBytes THEN
      knownMeta := TRUE;
      size := LEN(nd.data);
      crc := Sidx.Crc32Str(nd.data, buf);
      needZ64Size := size >= Sidx.U32Max
    ELSIF nd.kind = SrcIdx THEN
      IF ~Sidx.FindEntry(nd.idx, entryName, info) THEN
        err := Sidx.BadZip("source object not found")
      ELSIF ODD(info.flags) OR (info.method # 0) THEN
        err := Sidx.BadZip("source object not stored")
      ELSE
        knownMeta := TRUE;
        size := info.csize;
        crc := info.crc;
        needZ64Size := size >= Sidx.U32Max
      END
    ELSIF nd.kind = SrcFile THEN
      err := Files.Stat(nd.path, st);
      IF err = NIL THEN
        needZ64Size := st.Size >= Sidx.U32Max
      END
    ELSIF nd.kind = SrcArc THEN
      needZ64Size := Arc.Size(nd.arc, nd.entryIdx) >= Sidx.U32Max
    ELSE
      err := Sidx.BadZip("unknown source kind")
    END
  END;
  IF err = NIL THEN
    ver := 20;
    exLen := 0;
    IF needZ64Size THEN
      ver := 45;
      exLen := 20
    END;
    sz32 := size;
    IF needZ64Size THEN
      sz32 := Sidx.U32Max
    END;
    lhSb := Strings.NewBuilder();
    Strings.Add(lhSb, sigLf);
    Sidx.AddU16(lhSb, ver);
    Sidx.AddU16(lhSb, 0);
    Sidx.AddU16(lhSb, 0);
    Sidx.AddU16(lhSb, dosTime);
    Sidx.AddU16(lhSb, dosDate);
    Sidx.AddU32(lhSb, crc);
    Sidx.AddU32(lhSb, sz32);
    Sidx.AddU32(lhSb, sz32);
    Sidx.AddU16(lhSb, LEN(entryName));
    Sidx.AddU16(lhSb, exLen);
    Strings.Add(lhSb, entryName);
    IF needZ64Size THEN
      Sidx.AddU16(lhSb, 1);
      Sidx.AddU16(lhSb, 16);
      Sidx.AddU64(lhSb, size);
      Sidx.AddU64(lhSb, size)
    END;
    err := Files.WriteString(f, Strings.Text(lhSb))
  END;
  IF err = NIL THEN
    IF nd.kind = SrcBytes THEN
      IF size > 0 THEN
        err := Files.WriteString(f, nd.data)
      END
    ELSIF nd.kind = SrcIdx THEN
      Sidx.CopyObjectRaw(nd.idx, nd.sha, f, copied, err);
      IF (err = NIL) & (copied # size) THEN
        err := Sidx.BadZip("copied size mismatch")
      END
    ELSIF nd.kind = SrcFile THEN
      StreamFile(nd.path, f, buf, size, crc, err)
    ELSE
      StreamArc(nd.arc, nd.entryIdx, f, buf, size, crc, err)
    END
  END;
  IF (err = NIL) & ~knownMeta THEN
    IF ~needZ64Size & (size >= Sidx.U32Max) THEN
      err := Sidx.BadZip("streamed object exceeded 4GB")
    ELSE
      PatchLocalHeader(f, lhOff, LEN(entryName), size, crc,
        needZ64Size, err)
    END
  END;
  IF err = NIL THEN
    AppendCdRecord(cdSb, entryName, dosTime, dosDate, crc, size,
      lhOff - prefix)
  END
END WriteEntry;

PROCEDURE WriteEntries(f: Files.File; sources: SourceList; prefix
  : INTEGER; cdSb: Strings.Builder; VAR cnt: INTEGER; VAR err: GO
  .Error);

  VAR
    buf: Vcol.IoBuf;
    nd: SourceNode;
    dosTime, dosDate: INTEGER;

BEGIN
  cnt := 0;
  err := NIL;
  IF (sources # NIL) & (sources.head # NIL) THEN
    buf := Vcol.NewBuf();
    DosTimeDate(dosTime, dosDate);
    nd := sources.head;
    WHILE (err = NIL) & (nd # NIL) DO
      WriteEntry(f, nd, prefix, dosTime, dosDate, buf, cdSb, err)
        ;
      IF err = NIL THEN
        INC(cnt);
        nd := nd.next
      END
    END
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

PROCEDURE Rewrite*(zipPath: STRING; sources: SourceList; head:
  STRING): GO.Error;

  VAR
    dir, tmp, cdBytes: STRING;
    f: Files.File;
    cdSb: Strings.Builder;
    cnt, cdOff: INTEGER;
    err, cerr, rerr: GO.Error;

BEGIN
  err := NIL;
  dir := Files.Dir(zipPath);
  IF (dir # "") & (dir # ".") THEN
    err := Files.MakeDirAll(dir)
  END;
  IF err = NIL THEN
    tmp := RewriteTmpPath(zipPath);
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
        WriteEndRecords(f, cnt, LEN(cdBytes), cdOff, "HEAD:" +
          head, err)
      END;
      IF err = NIL THEN
        err := Files.Sync(f)
      END;
      cerr := Files.Close(f);
      IF err = NIL THEN
        err := cerr
      END;
      CloseSources(sources);
      IF err = NIL THEN
        err := Files.ReplaceFile(tmp, zipPath)
      END;
      IF Files.Exists(tmp) THEN
        rerr := Files.Remove(tmp)
      END
    ELSE
      CloseSources(sources)
    END
  ELSE
    CloseSources(sources)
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
      err := Files.ReplaceFile(jtmp, jpath)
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
    err, cerr, recErr: GO.Error;

BEGIN
  IF ~Files.Exists(zipPath) THEN
    err := Rewrite(zipPath, sources, head)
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
          err := Files.Remove(JournalPath(zipPath))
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
