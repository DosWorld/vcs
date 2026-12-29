MODULE Sidx;

(* Compact server ZIP archive reader and object index. *)

IMPORT Files, Flate, GO, Hash, Strings, Vcol, Vvalid;

CONST
  Prefix* = "objects/";
  ShaLen = 64;
  ObjNameLen = 72;
  RecBytes = 64;
  InfoBytes = 32;
  U32Max* = 0FFFFFFFFH;
  U16Max* = 0FFFFH;
  EocdSize = 22;
  Z64LocSize = 20;
  Z64EocdSize = 56;
  CdSize = 46;
  LfSize = 30;
  MaxComment = 65535;
  HeadMaxBytes = 4096;

TYPE
  (* told the bytes of a block written; FALSE stops *)
  Tick* = PROCEDURE(n: INTEGER): BOOLEAN;
  EntryInfo* = RECORD
    off*, csize*, fsize*, crc*, method*, flags*: INTEGER
  END;
  Archive* = POINTER TO ArchiveDesc;
  ArchiveDesc* = RECORD
    comment*: STRING;
    startDir*, cdSize*, cdCount*, prefix*: INTEGER;
    table: STRING;
    nObj: INTEGER;
    other: Vcol.Map;
    f: Files.File;
    mu: GO.Mutex;
    tmpCleanup: STRING
  END;

VAR
  sigEocd, sig64Loc, sig64Eocd, sigCd, sigLf: STRING;

PROCEDURE BadZip*(msg: STRING): GO.Error;

  VAR
    err: GO.Error;
    n: INTEGER;

BEGIN
  n := Strings.StrToInt("bad zip: " + msg, err);
  RETURN err
END BadZip;

PROCEDURE IsBadZip*(err: GO.Error): BOOLEAN;

  VAR
    s: STRING;

BEGIN
  s := "";
  IF err # NIL THEN
    s := GO.Text(err)
  END;
  RETURN (err # NIL) & (Strings.Contains(s, "bad zip:") OR
    Strings.Contains(s, "flate:") OR Strings.Contains(s, "zlib:")
    )
END IsBadZip;

PROCEDURE GetU16*(s: STRING; pos: INTEGER): INTEGER;
  RETURN ORD(s[pos]) + LSL(ORD(s[pos + 1]), 8)
END GetU16;

PROCEDURE GetU32*(s: STRING; pos: INTEGER): INTEGER;
  RETURN ORD(s[pos]) + LSL(ORD(s[pos + 1]), 8) + LSL(ORD(s[pos +
    2]), 16) + LSL(ORD(s[pos + 3]), 24)
END GetU32;

PROCEDURE GetU64*(s: STRING; pos: INTEGER): INTEGER;
  RETURN GetU32(s, pos) + LSL(GetU32(s, pos + 4), 32)
END GetU64;

PROCEDURE AddU16*(sb: Strings.Builder; v: INTEGER);
BEGIN
  Strings.AddChar(sb, CHR(v MOD 256));
  Strings.AddChar(sb, CHR(ASR(v, 8) MOD 256))
END AddU16;

PROCEDURE AddU32*(sb: Strings.Builder; v: INTEGER);

  VAR
    i: INTEGER;

BEGIN
  FOR i := 0 TO 3 DO
    Strings.AddChar(sb, CHR(ASR(v, i * 8) MOD 256))
  END
END AddU32;

PROCEDURE AddU64*(sb: Strings.Builder; v: INTEGER);

  VAR
    i: INTEGER;

BEGIN
  FOR i := 0 TO 7 DO
    Strings.AddChar(sb, CHR(ASR(v, i * 8) MOD 256))
  END
END AddU64;

PROCEDURE PackInfo(sb: Strings.Builder; info: EntryInfo);
BEGIN
  AddU64(sb, info.off);
  AddU64(sb, info.csize);
  AddU64(sb, info.fsize);
  AddU32(sb, info.crc);
  AddU16(sb, info.method);
  AddU16(sb, info.flags)
END PackInfo;

PROCEDURE UnpackInfo(s: STRING; base: INTEGER; VAR info:
  EntryInfo);
BEGIN
  info.off := GetU64(s, base);
  info.csize := GetU64(s, base + 8);
  info.fsize := GetU64(s, base + 16);
  info.crc := GetU32(s, base + 24);
  info.method := GetU16(s, base + 28);
  info.flags := GetU16(s, base + 30)
END UnpackInfo;

PROCEDURE Crc32Str*(s: STRING; buf: Vcol.IoBuf): INTEGER;

  VAR
    pos, total, chunk, got, crc: INTEGER;

BEGIN
  crc := 0;
  pos := 0;
  total := LEN(s);
  WHILE pos < total DO
    chunk := total - pos;
    IF chunk > LEN(buf.b) THEN
      chunk := LEN(buf.b)
    END;
    got := Strings.ToBytes(Strings.Slice(s, pos, pos + chunk),
      buf.b);
    crc := Hash.Crc32(buf.b, got, crc);
    pos := pos + chunk
  END;
  RETURN crc
END Crc32Str;

PROCEDURE ReadExact(f: Files.File; pos, want: INTEGER; VAR err:
  GO.Error): STRING;

  VAR
    buf: Vcol.IoBuf;
    sb: Strings.Builder;
    left, n, take: INTEGER;

BEGIN
  err := Files.Seek(f, pos);
  sb := Strings.NewBuilder();
  IF (err = NIL) & (want > 0) THEN
    buf := Vcol.NewBuf();
    left := want;
    WHILE (err = NIL) & (left > 0) DO
      Files.ReadFull(f, buf.b, n, err);
      IF err = NIL THEN
        take := left;
        IF take > n THEN
          take := n
        END;
        IF take > 0 THEN
          Strings.Add(sb, Strings.FromBytes(buf.b, take));
          left := left - take
        END;
        IF (left > 0) & (n < LEN(buf.b)) THEN
          err := BadZip("truncated archive")
        END
      END
    END
  END;
  RETURN Strings.Text(sb)
END ReadExact;

PROCEDURE Pread(z: Archive; pos: INTEGER; VAR buf: ARRAY OF BYTE
  ; want: INTEGER; VAR err: GO.Error);

  VAR
    n: INTEGER;

BEGIN
  GO.Lock(z.mu);
  err := Files.Seek(z.f, pos);
  IF err = NIL THEN
    Files.ReadFull(z.f, buf, n, err);
    IF (err = NIL) & (n < want) THEN
      err := BadZip("truncated archive")
    END
  END;
  GO.Unlock(z.mu)
END Pread;

PROCEDURE ParseZip64Extra(extra: STRING; VAR info: EntryInfo;
  VAR err: GO.Error);

  VAR
    pos, lim, tp, ln, need, cur: INTEGER;

BEGIN
  pos := 0;
  lim := LEN(extra);
  WHILE (err = NIL) & (pos + 4 <= lim) DO
    tp := GetU16(extra, pos);
    ln := GetU16(extra, pos + 2);
    IF pos + 4 + ln > lim THEN
      err := BadZip("corrupt extra field")
    ELSIF tp = 1 THEN
      need := 0;
      IF info.fsize = U32Max THEN
        INC(need)
      END;
      IF info.csize = U32Max THEN
        INC(need)
      END;
      IF info.off = U32Max THEN
        INC(need)
      END;
      IF ln < need * 8 THEN
        err := BadZip("corrupt zip64 extra field")
      ELSE
        cur := pos + 4;
        IF info.fsize = U32Max THEN
          info.fsize := GetU64(extra, cur);
          cur := cur + 8
        END;
        IF info.csize = U32Max THEN
          info.csize := GetU64(extra, cur);
          cur := cur + 8
        END;
        IF info.off = U32Max THEN
          info.off := GetU64(extra, cur)
        END
      END
    END;
    pos := pos + 4 + ln
  END
END ParseZip64Extra;

PROCEDURE BuildTable(raw: STRING; n: INTEGER; VAR outTable:
  STRING; VAR outN: INTEGER);

  VAR
    i, j, step, left, mid, right: INTEGER;
    sorted, hasDup: BOOLEAN;
    k1, k2: STRING;
    sb: Strings.Builder;

BEGIN
  IF n <= 0 THEN
    outTable := "";
    outN := 0
  ELSIF n = 1 THEN
    outTable := raw;
    outN := 1
  ELSE
    sorted := TRUE;
    hasDup := FALSE;
    FOR i := 0 TO n - 2 DO
      k1 := Strings.Slice(raw, i * RecBytes, i * RecBytes + 32);
      k2 := Strings.Slice(raw, (i + 1) * RecBytes, (i + 1) *
        RecBytes + 32);
      IF k1 > k2 THEN
        sorted := FALSE
      ELSIF k1 = k2 THEN
        hasDup := TRUE
      END
    END;
    IF ~sorted THEN
      step := 1;
      WHILE step < n DO
        sb := Strings.NewBuilder();
        left := 0;
        WHILE left < n DO
          mid := left + step;
          IF mid > n THEN
            mid := n
          END;
          right := mid + step;
          IF right > n THEN
            right := n
          END;
          i := left;
          j := mid;
          WHILE (i < mid) & (j < right) DO
            k1 := Strings.Slice(raw, i * RecBytes, i * RecBytes
              + 32);
            k2 := Strings.Slice(raw, j * RecBytes, j * RecBytes
              + 32);
            IF k1 <= k2 THEN
              IF k1 = k2 THEN
                hasDup := TRUE
              END;
              Strings.Add(sb, Strings.Slice(raw, i * RecBytes, (
                i + 1) * RecBytes));
              INC(i)
            ELSE
              Strings.Add(sb, Strings.Slice(raw, j * RecBytes, (
                j + 1) * RecBytes));
              INC(j)
            END
          END;
          WHILE i < mid DO
            Strings.Add(sb, Strings.Slice(raw, i * RecBytes, (i
              + 1) * RecBytes));
            INC(i)
          END;
          WHILE j < right DO
            Strings.Add(sb, Strings.Slice(raw, j * RecBytes, (j
              + 1) * RecBytes));
            INC(j)
          END;
          left := right
        END;
        raw := Strings.Text(sb);
        step := step * 2
      END
    END;
    IF hasDup THEN
      sb := Strings.NewBuilder();
      outN := 0;
      FOR i := 0 TO n - 1 DO
        IF (i = n - 1) OR (Strings.Slice(raw, i * RecBytes, i *
          RecBytes + 32) # Strings.Slice(raw, (i + 1) * RecBytes
          , (i + 1) * RecBytes + 32)) THEN
          Strings.Add(sb, Strings.Slice(raw, i * RecBytes, (i + 1
            ) * RecBytes));
          INC(outN)
        END
      END;
      outTable := Strings.Text(sb)
    ELSE
      outTable := raw;
      outN := n
    END
  END
END BuildTable;

PROCEDURE FindEocd(f: Files.File; fileSize: INTEGER; VAR z:
  Archive; VAR err: GO.Error);

  VAR
    winLen, winStart, pos, eocdOff, ecdLoc, cLen: INTEGER;
    diskNo, cdDisk, cdOff, locOff, locDisk, relOff: INTEGER;
    disks, z64Guess, extraSz, recSz: INTEGER;
    tailStr, locStr, z64Str: STRING;
    found: BOOLEAN;

BEGIN
  z.prefix := 0;
  IF fileSize < EocdSize THEN
    err := BadZip("file is not a zip file")
  ELSE
    winLen := fileSize;
    IF winLen > EocdSize + MaxComment THEN
      winLen := EocdSize + MaxComment
    END;
    winStart := fileSize - winLen;
    tailStr := ReadExact(f, winStart, winLen, err);
    IF err = NIL THEN
      found := FALSE;
      pos := winLen - EocdSize;
      WHILE ~found & (pos >= 0) DO
        IF Strings.Slice(tailStr, pos, pos + 4) = sigEocd THEN
          cLen := GetU16(tailStr, pos + 20);
          IF pos + EocdSize + cLen = winLen THEN
            found := TRUE
          ELSE
            DEC(pos)
          END
        ELSE
          DEC(pos)
        END
      END;
      IF ~found THEN
        err := BadZip("file is not a zip file")
      ELSE
        diskNo := GetU16(tailStr, pos + 4);
        cdDisk := GetU16(tailStr, pos + 6);
        z.cdSize := GetU32(tailStr, pos + 12);
        cdOff := GetU32(tailStr, pos + 16);
        cLen := GetU16(tailStr, pos + 20);
        z.comment := Strings.Slice(tailStr, pos + EocdSize, pos
          + EocdSize + cLen);
        eocdOff := winStart + pos;
        ecdLoc := eocdOff;
        locOff := eocdOff - Z64LocSize;
        IF locOff >= 0 THEN
          locStr := ReadExact(f, locOff, Z64LocSize, err);
          IF (err = NIL) & (Strings.Slice(locStr, 0, 4) =
            sig64Loc) THEN
            locDisk := GetU32(locStr, 4);
            relOff := GetU64(locStr, 8);
            disks := GetU32(locStr, 16);
            IF (locDisk # 0) OR (disks > 1) THEN
              err := BadZip("multi-disk zip not supported")
            ELSE
              z64Guess := locOff - Z64EocdSize;
              IF (relOff < 0) OR (relOff > z64Guess) THEN
                err := BadZip("corrupt zip64 locator")
              ELSE
                extraSz := z64Guess - relOff;
                z64Str := ReadExact(f, relOff, Z64EocdSize, err);
                IF (err = NIL) & (Strings.Slice(z64Str, 0, 4) #
                  sig64Eocd) & (relOff # z64Guess) THEN
                  extraSz := 0;
                  z64Str := ReadExact(f, z64Guess, Z64EocdSize,
                    err)
                END;
                IF (err = NIL) & (Strings.Slice(z64Str, 0, 4) #
                  sig64Eocd) THEN
                  err := BadZip("zip64 EOCD not found")
                ELSIF err = NIL THEN
                  recSz := GetU64(z64Str, 4);
                  diskNo := GetU32(z64Str, 16);
                  cdDisk := GetU32(z64Str, 20);
                  z.cdSize := GetU64(z64Str, 40);
                  cdOff := GetU64(z64Str, 48);
                  IF (cdOff < 0) OR (z.cdSize < 0) OR (cdOff + z.
                    cdSize # relOff) OR (recSz + 12 #
                    Z64EocdSize + extraSz) THEN
                    err := BadZip("corrupt zip64 EOCD")
                  ELSE
                    ecdLoc := z64Guess - extraSz
                  END
                END
              END
            END
          END
        END;
        IF err = NIL THEN
          IF (diskNo # 0) OR (cdDisk # 0) THEN
            err := BadZip("multi-disk zip not supported")
          ELSE
            z.prefix := ecdLoc - z.cdSize - cdOff;
            z.startDir := cdOff + z.prefix;
            IF (z.prefix < 0) OR (z.startDir < 0) THEN
              err := BadZip("bad offset for central directory")
            END
          END
        END
      END
    END
  END
END FindEocd;

PROCEDURE ReadDirectory(z: Archive; VAR err: GO.Error);

  VAR
    buf, name, extra, dig: STRING;
    ioBuf: Vcol.IoBuf;
    pos, left, total, n, take, recLen, fnLen, exLen, cmLen:
      INTEGER;
    rawCnt: INTEGER;
    info: EntryInfo;
    objSb, infSb: Strings.Builder;
    derr: GO.Error;

BEGIN
  err := Files.Seek(z.f, z.startDir);
  IF err = NIL THEN
    ioBuf := Vcol.NewBuf();
    objSb := Strings.NewBuilder();
    infSb := Strings.NewBuilder();
    buf := "";
    pos := 0;
    left := z.cdSize;
    total := 0;
    rawCnt := 0;
    z.cdCount := 0;
    WHILE (err = NIL) & (total < z.cdSize) DO
      WHILE (err = NIL) & (LEN(buf) - pos < CdSize) & (left > 0)
        DO
        Files.ReadBlock(z.f, ioBuf.b, n, err);
        IF err = NIL THEN
          IF n = 0 THEN
            err := BadZip("truncated central directory")
          ELSE
            take := n;
            IF take > left THEN
              take := left
            END;
            buf := Strings.Slice(buf, pos, LEN(buf)) + Strings.
              FromBytes(ioBuf.b, take);
            pos := 0;
            left := left - take
          END
        END
      END;
      IF err = NIL THEN
        IF LEN(buf) - pos < CdSize THEN
          err := BadZip("truncated central directory")
        ELSIF Strings.Slice(buf, pos, pos + 4) # sigCd THEN
          err := BadZip("bad central directory signature")
        ELSE
          info.flags := GetU16(buf, pos + 8);
          info.method := GetU16(buf, pos + 10);
          info.crc := GetU32(buf, pos + 16);
          info.csize := GetU32(buf, pos + 20);
          info.fsize := GetU32(buf, pos + 24);
          fnLen := GetU16(buf, pos + 28);
          exLen := GetU16(buf, pos + 30);
          cmLen := GetU16(buf, pos + 32);
          info.off := GetU32(buf, pos + 42);
          recLen := CdSize + fnLen + exLen + cmLen;
          WHILE (err = NIL) & (LEN(buf) - pos < recLen) & (left
            > 0) DO
            Files.ReadBlock(z.f, ioBuf.b, n, err);
            IF err = NIL THEN
              IF n = 0 THEN
                err := BadZip("truncated central directory")
              ELSE
                take := n;
                IF take > left THEN
                  take := left
                END;
                buf := Strings.Slice(buf, pos, LEN(buf)) +
                  Strings.FromBytes(ioBuf.b, take);
                pos := 0;
                left := left - take
              END
            END
          END;
          IF err = NIL THEN
            IF LEN(buf) - pos < recLen THEN
              err := BadZip("truncated central directory")
            ELSIF ODD(info.flags) THEN
              err := BadZip("encrypted entry not supported")
            ELSIF (info.method # 0) & (info.method # 8) THEN
              err := BadZip("unsupported compression method")
            ELSE
              name := Strings.Slice(buf, pos + CdSize, pos +
                CdSize + fnLen);
              extra := Strings.Slice(buf, pos + CdSize + fnLen,
                pos + CdSize + fnLen + exLen);
              ParseZip64Extra(extra, info, err);
              IF err = NIL THEN
                IF (info.off < 0) OR (info.fsize < 0) OR (info.
                  csize < 0) OR (info.off >= z.startDir - z.
                  prefix) THEN
                  err := BadZip("bad entry offset or size")
                ELSE
                  info.off := info.off + z.prefix;
                  IF (LEN(name) = ObjNameLen) & Strings.HasPrefix
                    (name, Prefix) & Vvalid.IsSha(Strings.Slice(
                    name, 8, ObjNameLen)) THEN
                    dig := Hash.HexDecode(Strings.Slice(name, 8,
                      ObjNameLen), derr);
                    ASSERT((derr = NIL) & (LEN(dig) = 32));
                    Strings.Add(objSb, dig);
                    PackInfo(objSb, info);
                    INC(rawCnt)
                  ELSE
                    Strings.Reset(infSb);
                    PackInfo(infSb, info);
                    Vcol.Put(z.other, name, Strings.Text(infSb))
                  END;
                  INC(z.cdCount);
                  pos := pos + recLen;
                  total := total + recLen
                END
              END
            END
          END
        END
      END
    END;
    IF (err = NIL) & ((total # z.cdSize) OR (pos # LEN(buf)))
      THEN
      err := BadZip("corrupt central directory size")
    END;
    IF err = NIL THEN
      BuildTable(Strings.Text(objSb), rawCnt, z.table, z.nObj)
    END
  END
END ReadDirectory;

PROCEDURE OpenInternal(path: STRING; isTemp: BOOLEAN; VAR err: GO
  .Error): Archive;

  VAR
    z: Archive;
    f: Files.File;
    fileSize: INTEGER;
    cerr, rerr: GO.Error;

BEGIN
  z := NIL;
  f := Files.Open(path, err);
  IF err = NIL THEN
    fileSize := Files.Size(f, err);
    IF err = NIL THEN
      NEW(z);
      z.f := f;
      z.other := Vcol.NewMap();
      IF isTemp THEN
        z.tmpCleanup := path
      END;
      FindEocd(f, fileSize, z, err);
      IF err = NIL THEN
        ReadDirectory(z, err)
      END
    END;
    IF err # NIL THEN
      cerr := Files.Close(f);
      IF isTemp THEN
        rerr := Files.Remove(path)
      END;
      z := NIL
    END
  ELSIF isTemp THEN
    rerr := Files.Remove(path)
  END;
  RETURN z
END OpenInternal;

PROCEDURE Open*(path: STRING; VAR err: GO.Error): Archive;
  RETURN OpenInternal(path, FALSE, err)
END Open;

PROCEDURE OpenTemp*(tmpPath: STRING; VAR err: GO.Error): Archive;
  RETURN OpenInternal(tmpPath, TRUE, err)
END OpenTemp;

PROCEDURE Close*(z: Archive): GO.Error;

  VAR
    err, rerr: GO.Error;

BEGIN
  err := NIL;
  IF z # NIL THEN
    IF z.f # NIL THEN
      err := Files.Close(z.f);
      z.f := NIL
    END;
    IF z.tmpCleanup # "" THEN
      rerr := Files.Remove(z.tmpCleanup);
      IF err = NIL THEN
        err := rerr
      END;
      z.tmpCleanup := ""
    END
  END;
  RETURN err
END Close;

PROCEDURE FindInTable(z: Archive; dig: STRING): INTEGER;

  VAR
    lo, hi, mid, res: INTEGER;
    k: STRING;

BEGIN
  lo := 0;
  hi := z.nObj;
  WHILE lo < hi DO
    mid := (lo + hi) DIV 2;
    k := Strings.Slice(z.table, mid * RecBytes, mid * RecBytes +
      32);
    IF k < dig THEN
      lo := mid + 1
    ELSE
      hi := mid
    END
  END;
  res := -1;
  IF (lo < z.nObj) & (Strings.Slice(z.table, lo * RecBytes, lo *
    RecBytes + 32) = dig) THEN
    res := lo
  END;
  RETURN res
END FindInTable;

PROCEDURE FindEntry*(z: Archive; entryName: STRING; VAR info:
  EntryInfo): BOOLEAN;

  VAR
    dig, rec: STRING;
    idx: INTEGER;
    found: BOOLEAN;
    err: GO.Error;

BEGIN
  found := FALSE;
  IF z # NIL THEN
    IF (LEN(entryName) = ObjNameLen) & Strings.HasPrefix(
      entryName, Prefix) & Vvalid.IsSha(Strings.Slice(entryName,
      8, ObjNameLen)) THEN
      dig := Hash.HexDecode(Strings.Slice(entryName, 8,
        ObjNameLen), err);
      IF err = NIL THEN
        idx := FindInTable(z, dig);
        IF idx >= 0 THEN
          UnpackInfo(z.table, idx * RecBytes + 32, info);
          found := TRUE
        END
      END
    ELSIF Vcol.Get(z.other, entryName, rec) & (LEN(rec) =
      InfoBytes) THEN
      UnpackInfo(rec, 0, info);
      found := TRUE
    END
  END;
  RETURN found
END FindEntry;

PROCEDURE Has*(z: Archive; entryName: STRING): BOOLEAN;

  VAR
    info: EntryInfo;

BEGIN
  RETURN FindEntry(z, entryName, info)
END Has;

PROCEDURE HasObject*(z: Archive; sha: STRING): BOOLEAN;

  VAR
    dig: STRING;
    err: GO.Error;
    ok: BOOLEAN;

BEGIN
  ok := FALSE;
  IF (z # NIL) & Vvalid.IsSha(sha) THEN
    dig := Hash.HexDecode(sha, err);
    ok := (err = NIL) & (FindInTable(z, dig) >= 0)
  END;
  RETURN ok
END HasObject;

PROCEDURE ObjectCount*(z: Archive): INTEGER;

  VAR
    n: INTEGER;

BEGIN
  n := 0;
  IF z # NIL THEN
    n := z.nObj
  END;
  RETURN n
END ObjectCount;

PROCEDURE ObjectNames*(z: Archive): Vcol.StrList;

  VAR
    out: Vcol.StrList;
    i: INTEGER;

BEGIN
  out := Vcol.NewList();
  IF z # NIL THEN
    FOR i := 0 TO z.nObj - 1 DO
      Vcol.ListAdd(out, Hash.HexEncode(Strings.Slice(z.table, i
        * RecBytes, i * RecBytes + 32)))
    END
  END;
  RETURN out
END ObjectNames;

PROCEDURE OtherNames*(z: Archive): Vcol.StrList;

  VAR
    out: Vcol.StrList;

BEGIN
  IF z # NIL THEN
    out := Vcol.Keys(z.other)
  ELSE
    out := Vcol.NewList()
  END;
  RETURN out
END OtherNames;

PROCEDURE ReadLocalDataOff(z: Archive; off: INTEGER; VAR err: GO.
  Error): INTEGER;

  VAR
    hdr: ARRAY 30 OF BYTE;
    hs: STRING;
    fnLen, exLen, res: INTEGER;

BEGIN
  res := 0;
  Pread(z, off, hdr, LfSize, err);
  IF err = NIL THEN
    hs := Strings.FromBytes(hdr, LfSize);
    IF Strings.Slice(hs, 0, 4) # sigLf THEN
      err := BadZip("bad local file header")
    ELSE
      fnLen := GetU16(hs, 26);
      exLen := GetU16(hs, 28);
      res := off + LfSize + fnLen + exLen
    END
  END;
  RETURN res
END ReadLocalDataOff;

PROCEDURE DataOffChecked(z: Archive; info: EntryInfo; VAR err: GO
  .Error): INTEGER;

  VAR
    dataOff: INTEGER;

BEGIN
  dataOff := ReadLocalDataOff(z, info.off, err);
  IF (err = NIL) & ((info.csize < 0) OR (dataOff + info.csize > z
    .startDir)) THEN
    err := BadZip("entry crosses central directory")
  END;
  RETURN dataOff
END DataOffChecked;

(* Read len bytes at pos by blocks into dst and sb (either
   may be NIL) and give their CRC-32. tick (NIL: none) gets 0
   after each block; stopped: it said to stop. *)

PROCEDURE ReadRange(z: Archive; pos, len: INTEGER; dst: Files.
  File; sb: Strings.Builder; tick: Tick; VAR crc: INTEGER; VAR
  stopped: BOOLEAN; VAR err: GO.Error);

  VAR
    buf: Vcol.IoBuf;
    want: INTEGER;

BEGIN
  buf := Vcol.NewBuf();
  crc := 0;
  stopped := FALSE;
  WHILE (err = NIL) & ~stopped & (len > 0) DO
    want := len;
    IF want > LEN(buf.b) THEN
      want := LEN(buf.b)
    END;
    Pread(z, pos, buf.b, want, err);
    IF err = NIL THEN
      crc := Hash.Crc32(buf.b, want, crc);
      IF dst # NIL THEN
        err := Files.WriteBlock(dst, buf.b, want)
      END;
      IF sb # NIL THEN
        Strings.Add(sb, Strings.FromBytes(buf.b, want))
      END;
      pos := pos + want;
      len := len - want;
      IF tick # NIL THEN
        stopped := ~tick(0)
      END
    END
  END
END ReadRange;

PROCEDURE ReadStored(z: Archive; dataOff: INTEGER; info:
  EntryInfo; dst: Files.File; sb: Strings.Builder; tick: Tick;
  VAR stopped: BOOLEAN; VAR err: GO.Error);

  VAR
    crc: INTEGER;

BEGIN
  stopped := FALSE;
  IF info.csize # info.fsize THEN
    err := BadZip("stored entry size mismatch")
  ELSE
    ReadRange(z, dataOff, info.csize, dst, sb, tick, crc, stopped
      , err);
    IF (err = NIL) & ~stopped & (crc # info.crc) THEN
      err := BadZip("bad CRC-32")
    END
  END
END ReadStored;

PROCEDURE ReadDeflated(z: Archive; dataOff: INTEGER; info:
  EntryInfo; maxBytes: INTEGER; VAR out: STRING; VAR err: GO.
  Error);

  VAR
    buf: Vcol.IoBuf;
    sb: Strings.Builder;
    limit, crc: INTEGER;
    comp: STRING;
    ferr: GO.Error;
    stopped: BOOLEAN;

BEGIN
  out := "";
  limit := Vvalid.MetaMax;
  IF (maxBytes >= 0) & (maxBytes <= Vvalid.MetaMax DIV 2 - 65536
    ) THEN
    limit := maxBytes * 2 + 65536
  END;
  IF info.csize > limit THEN
    err := BadZip("compressed entry too large")
  ELSE
    buf := Vcol.NewBuf();
    sb := Strings.NewBuilder();
    ReadRange(z, dataOff, info.csize, NIL, sb, NIL, crc, stopped
      , err);
    IF err = NIL THEN
      comp := Strings.Text(sb);
      out := Flate.ExpandRaw(comp, maxBytes, ferr);
      IF ferr # NIL THEN
        out := "";
        err := BadZip(GO.Text(ferr))
      ELSIF LEN(out) # info.fsize THEN
        out := "";
        err := BadZip("deflated entry size mismatch")
      ELSE
        crc := Crc32Str(out, buf);
        IF crc # info.crc THEN
          out := "";
          err := BadZip("bad CRC-32")
        END
      END
    END
  END
END ReadDeflated;

PROCEDURE ReadEntrySmall*(z: Archive; entryName: STRING; maxBytes
  : INTEGER; VAR data: STRING; VAR found: BOOLEAN; VAR err: GO.
  Error);

  VAR
    info: EntryInfo;
    dataOff: INTEGER;
    sb: Strings.Builder;
    stopped: BOOLEAN;

BEGIN
  data := "";
  err := NIL;
  found := FindEntry(z, entryName, info);
  IF found THEN
    IF ODD(info.flags) THEN
      err := BadZip("encrypted entry not supported")
    ELSIF (info.method # 0) & (info.method # 8) THEN
      err := BadZip("unsupported compression method")
    ELSIF (maxBytes >= 0) & (info.fsize > maxBytes) THEN
      err := BadZip("entry exceeds maxBytes")
    ELSE
      dataOff := DataOffChecked(z, info, err);
      IF err = NIL THEN
        IF info.method = 0 THEN
          sb := Strings.NewBuilder();
          ReadStored(z, dataOff, info, NIL, sb, NIL, stopped, err
            );
          IF err = NIL THEN
            data := Strings.Text(sb)
          END
        ELSE
          ReadDeflated(z, dataOff, info, maxBytes, data, err)
        END
      END
    END
  END
END ReadEntrySmall;

PROCEDURE ReadObjectSmall*(z: Archive; sha: STRING; maxBytes:
  INTEGER; VAR data: STRING; VAR found: BOOLEAN; VAR err: GO.
  Error);
BEGIN
  data := "";
  found := FALSE;
  err := NIL;
  IF Vvalid.IsSha(sha) THEN
    ReadEntrySmall(z, Prefix + sha, maxBytes, data, found, err)
  END
END ReadObjectSmall;

PROCEDURE CopyObjectRaw*(z: Archive; sha: STRING; dst: Files.File
  ; VAR csize: INTEGER; VAR err: GO.Error);

  VAR
    info: EntryInfo;
    dataOff: INTEGER;
    stopped: BOOLEAN;

BEGIN
  csize := 0;
  err := NIL;
  IF (z = NIL) OR ~Vvalid.IsSha(sha) OR ~FindEntry(z, Prefix +
    sha, info) THEN
    err := BadZip("object not found")
  ELSIF ODD(info.flags) OR (info.method # 0) THEN
    err := BadZip("object is not stored plain")
  ELSE
    dataOff := DataOffChecked(z, info, err);
    IF err = NIL THEN
      ReadStored(z, dataOff, info, dst, NIL, NIL, stopped, err);
      IF err = NIL THEN
        csize := info.csize
      END
    END
  END
END CopyObjectRaw;

(* Copy the data of the object sha to dst as it lies in the
   ZIP: info.method 0 the zlib stream, its CRC checked; 8
   that stream deflated, to be checked after inflating. *)

PROCEDURE CopyData*(z: Archive; sha: STRING; dst: Files.File;
  tick: Tick; VAR info: EntryInfo; VAR stopped: BOOLEAN; VAR err
  : GO.Error);

  VAR
    dataOff, crc: INTEGER;

BEGIN
  stopped := FALSE;
  err := NIL;
  IF (z = NIL) OR ~Vvalid.IsSha(sha) OR ~FindEntry(z, Prefix +
    sha, info) THEN
    err := BadZip("object not found")
  ELSIF ODD(info.flags) THEN
    err := BadZip("encrypted entry not supported")
  ELSE
    dataOff := DataOffChecked(z, info, err);
    IF err = NIL THEN
      IF info.method = 0 THEN
        ReadStored(z, dataOff, info, dst, NIL, tick, stopped, err
          )
      ELSE
        ReadRange(z, dataOff, info.csize, dst, NIL, tick, crc,
          stopped, err)
      END
    END
  END
END CopyData;

PROCEDURE PeekZlib*(raw: STRING; limit: INTEGER; VAR data: STRING
  ; VAR more, corrupt: BOOLEAN);

  VAR
    tmpF: Files.File;
    tmpPath: STRING;
    err, cerr, rerr: GO.Error;

BEGIN
  data := "";
  more := FALSE;
  corrupt := FALSE;
  tmpF := Files.TempFile("", "vcs-pk-*.bin", err);
  IF err # NIL THEN
    corrupt := TRUE
  ELSE
    tmpPath := Files.Name(tmpF);
    IF raw # "" THEN
      err := Files.WriteString(tmpF, raw)
    END;
    IF err = NIL THEN
      err := Files.Seek(tmpF, 0)
    END;
    IF err = NIL THEN
      Vvalid.ReadSmallFile(tmpF, limit, data, more, err)
    END;
    IF err # NIL THEN
      corrupt := TRUE;
      data := "";
      more := FALSE
    END;
    cerr := Files.Close(tmpF);
    rerr := Files.Remove(tmpPath)
  END
END PeekZlib;

PROCEDURE PeekStored(z: Archive; dataOff: INTEGER; info:
  EntryInfo; limit: INTEGER; VAR data: STRING; VAR more, corrupt
  : BOOLEAN);

  VAR
    tmpF: Files.File;
    tmpPath: STRING;
    buf: Vcol.IoBuf;
    crc, copied, stepCap, target, want: INTEGER;
    err, cerr, rerr: GO.Error;
    retry: BOOLEAN;

BEGIN
  tmpF := Files.TempFile("", "vcs-ps-*.bin", err);
  IF err # NIL THEN
    corrupt := TRUE
  ELSE
    tmpPath := Files.Name(tmpF);
    buf := Vcol.NewBuf();
    crc := 0;
    copied := 0;
    stepCap := 131072;
    IF (limit > 32768) & (limit <= 536870912) THEN
      stepCap := limit * 2 + 65536
    END;
    REPEAT
      retry := FALSE;
      IF stepCap > info.csize - copied THEN
        target := info.csize
      ELSE
        target := copied + stepCap
      END;
      err := Files.Seek(tmpF, copied);
      WHILE (err = NIL) & (copied < target) DO
        want := target - copied;
        IF want > LEN(buf.b) THEN
          want := LEN(buf.b)
        END;
        Pread(z, dataOff + copied, buf.b, want, err);
        IF err = NIL THEN
          crc := Hash.Crc32(buf.b, want, crc);
          err := Files.WriteBlock(tmpF, buf.b, want);
          copied := copied + want
        END
      END;
      IF err = NIL THEN
        err := Files.Seek(tmpF, 0);
        IF err = NIL THEN
          Vvalid.ReadSmallFile(tmpF, limit, data, more, err)
        END;
        IF (err # NIL) & ~more & (copied < info.csize) & Strings.
          Contains(GO.Text(err), "EOF") THEN
          err := NIL;
          retry := TRUE;
          IF stepCap <= (info.csize - copied) DIV 2 THEN
            stepCap := stepCap * 2
          ELSE
            stepCap := info.csize - copied
          END
        END
      END
    UNTIL ~retry;
    IF (err = NIL) & ~more THEN
      WHILE (err = NIL) & (copied < info.csize) DO
        want := info.csize - copied;
        IF want > LEN(buf.b) THEN
          want := LEN(buf.b)
        END;
        Pread(z, dataOff + copied, buf.b, want, err);
        IF err = NIL THEN
          crc := Hash.Crc32(buf.b, want, crc);
          copied := copied + want
        END
      END
    END;
    IF (err # NIL) OR (~more & (crc # info.crc)) THEN
      corrupt := TRUE;
      data := "";
      more := FALSE
    END;
    cerr := Files.Close(tmpF);
    rerr := Files.Remove(tmpPath)
  END
END PeekStored;

PROCEDURE PeekObject*(z: Archive; sha: STRING; limit: INTEGER;
  VAR data: STRING; VAR more, missing, corrupt: BOOLEAN);

  VAR
    info: EntryInfo;
    dataOff: INTEGER;
    raw: STRING;
    err: GO.Error;

BEGIN
  data := "";
  more := FALSE;
  missing := FALSE;
  corrupt := FALSE;
  IF (z = NIL) OR ~Vvalid.IsSha(sha) OR ~FindEntry(z, Prefix +
    sha, info) THEN
    missing := TRUE
  ELSIF ODD(info.flags) OR ((info.method # 0) & (info.method # 8)
    ) THEN
    corrupt := TRUE
  ELSE
    dataOff := DataOffChecked(z, info, err);
    IF err # NIL THEN
      corrupt := TRUE
    ELSIF info.method = 8 THEN
      ReadDeflated(z, dataOff, info, Vvalid.MetaMax, raw, err);
      IF err # NIL THEN
        corrupt := TRUE
      ELSE
        PeekZlib(raw, limit, data, more, corrupt)
      END
    ELSIF info.csize # info.fsize THEN
      corrupt := TRUE
    ELSE
      PeekStored(z, dataOff, info, limit, data, more, corrupt)
    END
  END
END PeekObject;

PROCEDURE ReadHead*(z: Archive; VAR err: GO.Error): STRING;

  VAR
    res, data: STRING;
    found: BOOLEAN;

BEGIN
  err := NIL;
  res := "";
  IF z # NIL THEN
    IF Strings.HasPrefix(z.comment, "HEAD:") THEN
      res := Strings.TrimSpace(Strings.Slice(z.comment, 5, LEN(z.
        comment)))
    ELSE
      ReadEntrySmall(z, "HEAD", HeadMaxBytes, data, found, err);
      IF (err = NIL) & found THEN
        res := Strings.TrimSpace(data)
      END
    END
  END;
  RETURN res
END ReadHead;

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
END Sidx.
