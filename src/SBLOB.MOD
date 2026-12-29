MODULE Sblob;

(* The objects of a repository archive, stored or deflated
   (SIDX.MOD), in their zlib form: copied, read into memory,
   peeked, and unpacked through files by blocks of constant
   memory, checked against their hash. *)

IMPORT Files, Flate, GO, Hash, Sidx, Strings, Vcol, Vvalid;

CONST
  (* the two bytes before a raw deflate body *)
  ZlibHead = 09C78H;
  AdlerMod = 65521;
  (* header and Adler-32 around a deflate body *)
  WrapLen* = 6;

TYPE
  (* of a checked zlib stream: its length, the size and CRC-32
     of its data, its Adler-32 *)
  Meta* = RECORD
    size*, fsize*, crc*, adler*: INTEGER
  END;

VAR
  zHead: STRING;
  (* The CRC-32 crc continued by s, at most 8 bytes. *)

PROCEDURE CrcAdd*(s: STRING; crc: INTEGER): INTEGER;

  VAR
    b: ARRAY 8 OF BYTE;
    n: INTEGER;

BEGIN
  ASSERT(LEN(s) <= LEN(b));
  n := Strings.ToBytes(s, b);
  RETURN Hash.Crc32(b, n, crc)
END CrcAdd;

(* Adler-32 as the four bytes that end a zlib stream. *)

PROCEDURE AdlerText*(a: INTEGER): STRING;

  VAR
    sb: Strings.Builder;
    i: INTEGER;

BEGIN
  sb := Strings.NewBuilder();
  FOR i := 3 TO 0 BY -1 DO
    Strings.AddChar(sb, CHR(ASR(a, i * 8) MOD 256))
  END;
  RETURN Strings.Text(sb)
END AdlerText;

PROCEDURE ZlibHeadText*(): STRING;
  RETURN zHead
END ZlibHeadText;

(* The Adler-32 of two blocks from those of each; len2 is
   the length of the second. *)

PROCEDURE AdlerJoin(a1, a2, len2: INTEGER): INTEGER;

  VAR
    rem, a, b, low: INTEGER;

BEGIN
  rem := len2 MOD AdlerMod;
  low := a1 MOD 65536;
  a := (low + a2 MOD 65536 + AdlerMod - 1) MOD AdlerMod;
  b := (rem * low + a1 DIV 65536 + a2 DIV 65536 + AdlerMod - rem
    ) MOD AdlerMod;
  RETURN b * 65536 + a
END AdlerJoin;

(* Close and remove a temporary file; NIL is none. *)

PROCEDURE DropTemp*(f: Files.File);

  VAR
    name: STRING;
    err: GO.Error;

BEGIN
  IF f # NIL THEN
    name := Files.Name(f);
    err := Files.Close(f);
    err := Files.Remove(name)
  END
END DropTemp;

(* Make f empty, at its start. *)

PROCEDURE Rewind*(f: Files.File): GO.Error;

  VAR
    err: GO.Error;

BEGIN
  err := Files.Truncate(f, 0);
  IF err = NIL THEN
    err := Files.Seek(f, 0)
  END;
  RETURN err
END Rewind;

(* The zlib form of the deflated object entry sha in memory:
   from the extra field, else made of the plain data (which
   another tool may have left as the zlib stream itself). *)

PROCEDURE ReadWrapped(z: Sidx.Archive; sha: STRING; info: Sidx.
  EntryInfo; VAR data: STRING; VAR err: GO.Error);

  VAR
    sb: Strings.Builder;
    plain: STRING;
    dataOff, crc: INTEGER;
    stopped, ok: BOOLEAN;

BEGIN
  ok := FALSE;
  dataOff := Sidx.DataOffChecked(z, info, err);
  IF (err = NIL) & info.hasZ THEN
    sb := Strings.NewBuilder();
    Strings.Add(sb, zHead);
    crc := 0;
    Sidx.ReadRange(z, dataOff, info.csize, NIL, sb, NIL, crc,
      stopped, err);
    Strings.Add(sb, AdlerText(info.adler));
    IF err = NIL THEN
      data := Strings.Text(sb);
      ok := Sidx.Crc32Str(data, Vcol.NewBuf()) = info.zcrc
    END
  END;
  IF (err = NIL) & ~ok THEN
    data := "";
    Sidx.ReadDeflated(z, dataOff, info, Vvalid.MetaMax, plain,
      err);
    IF err = NIL THEN
      IF info.hasZ OR (Hash.Sha256Hex(plain) = sha) THEN
        data := Flate.Compress(plain, 1, err)
      ELSE
        data := plain
      END
    END
  END
END ReadWrapped;

(* The zlib form of the object sha, at most maxBytes. *)

PROCEDURE ReadObjectSmall*(z: Sidx.Archive; sha: STRING; maxBytes
  : INTEGER; VAR data: STRING; VAR found: BOOLEAN; VAR err: GO.
  Error);

  VAR
    info: Sidx.EntryInfo;

BEGIN
  data := "";
  found := FALSE;
  err := NIL;
  IF Vvalid.IsSha(sha) & Sidx.FindEntry(z, Sidx.Prefix + sha,
    info) THEN
    IF info.method # 8 THEN
      Sidx.ReadEntrySmall(z, Sidx.Prefix + sha, maxBytes, data,
        found, err)
    ELSE
      found := TRUE;
      IF (maxBytes >= 0) & (Sidx.ZSize(info) > maxBytes) THEN
        err := Sidx.BadZip("entry exceeds maxBytes")
      ELSE
        ReadWrapped(z, sha, info, data, err)
      END
    END
  END
END ReadObjectSmall;

(* Inflate the deflated entry info, at dataOff, into plain by
   blocks and check size and CRC-32; give the Adler-32 and
   SHA-256 of the data. *)

PROCEDURE Unwrap(z: Sidx.Archive; info: Sidx.EntryInfo; dataOff:
  INTEGER; plain: Files.File; tick: Sidx.Tick; VAR adler: INTEGER
  ; VAR sha: STRING; VAR stopped: BOOLEAN; VAR err: GO.Error);

  VAR
    raw: Files.File;
    rd: Flate.Reader;
    buf: Vcol.IoBuf;
    h: Hash.Hash;
    n, size, crc, ignored: INTEGER;
    rerr, cerr: GO.Error;

BEGIN
  stopped := FALSE;
  adler := 1;
  sha := "";
  raw := Files.TempFile("", "vcs-raw-*.bin", err);
  IF err = NIL THEN
    ignored := 0;
    Sidx.ReadRange(z, dataOff, info.csize, raw, NIL, tick,
      ignored, stopped, err);
    IF (err = NIL) & ~stopped THEN
      err := Files.Seek(raw, 0)
    END;
    IF (err = NIL) & ~stopped THEN
      buf := Vcol.NewBuf();
      h := Hash.Sha256();
      size := 0;
      crc := 0;
      rd := Flate.NewRawReader(raw);
      REPEAT
        rerr := Flate.Read(rd, buf.b, n);
        IF (rerr = NIL) & (n > 0) THEN
          Hash.Write(h, buf.b, n);
          crc := Hash.Crc32(buf.b, n, crc);
          adler := AdlerJoin(adler, Hash.Adler32(buf.b, n), n);
          size := size + n;
          err := Files.WriteBlock(plain, buf.b, n);
          IF (err = NIL) & (tick # NIL) THEN
            stopped := ~tick(0)
          END
        END
      UNTIL (err # NIL) OR (rerr # NIL) OR (n = 0) OR stopped OR
        (size > info.fsize);
      cerr := Flate.CloseReader(rd);
      sha := Hash.SumHex(h);
      IF (err = NIL) & ~stopped THEN
        IF rerr # NIL THEN
          err := Sidx.BadZip(GO.Text(rerr))
        ELSIF size # info.fsize THEN
          err := Sidx.BadZip("deflated entry size mismatch")
        ELSIF crc # info.crc THEN
          err := Sidx.BadZip("bad CRC-32")
        END
      END
    END;
    DropTemp(raw)
  END
END Unwrap;

(* Append s to dst, continuing size and CRC-32. *)

PROCEDURE Emit(dst: Files.File; s: STRING; VAR size, crc: INTEGER
  ; VAR err: GO.Error);
BEGIN
  IF err = NIL THEN
    crc := CrcAdd(s, crc);
    size := size + LEN(s);
    err := Files.WriteString(dst, s)
  END
END Emit;

(* Write header, deflate body and Adler-32 to dst. *)

PROCEDURE EmitZlib(z: Sidx.Archive; info: Sidx.EntryInfo; dataOff
  , adler: INTEGER; dst: Files.File; tick: Sidx.Tick; VAR size,
  crc: INTEGER; VAR stopped: BOOLEAN; VAR err: GO.Error);
BEGIN
  size := 0;
  crc := 0;
  Emit(dst, zHead, size, crc, err);
  IF err = NIL THEN
    Sidx.ReadRange(z, dataOff, info.csize, dst, NIL, tick, crc,
      stopped, err);
    size := size + info.csize
  END;
  IF ~stopped THEN
    Emit(dst, AdlerText(adler), size, crc, err)
  END
END EmitZlib;

(* The plain data of f, from its start, to dst. *)

PROCEDURE CopyBack(f, dst: Files.File; VAR size, crc: INTEGER;
  VAR err: GO.Error);

  VAR
    buf: Vcol.IoBuf;
    n: INTEGER;

BEGIN
  size := 0;
  crc := 0;
  err := Files.Seek(f, 0);
  buf := Vcol.NewBuf();
  n := 1;
  WHILE (err = NIL) & (n > 0) DO
    Files.ReadBlock(f, buf.b, n, err);
    IF (err = NIL) & (n > 0) THEN
      crc := Hash.Crc32(buf.b, n, crc);
      size := size + n;
      err := Files.WriteBlock(dst, buf.b, n)
    END
  END
END CopyBack;

(* The extra field does not fit the deflated entry, or there
   is none: check the data itself and write the zlib form at
   start of dst again. *)

PROCEDURE Rewrap(z: Sidx.Archive; sha: STRING; info: Sidx.
  EntryInfo; dataOff, start: INTEGER; dst: Files.File; tick: Sidx
  .Tick; VAR size, crc: INTEGER; VAR stopped: BOOLEAN; VAR err:
  GO.Error);

  VAR
    plain: Files.File;
    adler: INTEGER;
    digest: STRING;

BEGIN
  plain := Files.TempFile("", "vcs-plain-*.bin", err);
  IF err = NIL THEN
    Unwrap(z, info, dataOff, plain, tick, adler, digest, stopped
      , err);
    IF (err = NIL) & ~stopped THEN
      err := Files.Seek(dst, start)
    END;
    IF (err = NIL) & ~stopped THEN
      IF info.hasZ OR (digest = sha) THEN
        EmitZlib(z, info, dataOff, adler, dst, tick, size, crc,
          stopped, err)
      ELSE
        CopyBack(plain, dst, size, crc, err)
      END
    END;
    DropTemp(plain)
  END
END Rewrap;

(* Write the zlib form of the object sha at the position of
   dst, which ends there; size and crc: of the bytes written.
   Damage is an error. *)

PROCEDURE CopyData*(z: Sidx.Archive; sha: STRING; dst: Files.File
  ; tick: Sidx.Tick; VAR size, crc: INTEGER; VAR stopped: BOOLEAN
  ; VAR err: GO.Error);

  VAR
    info: Sidx.EntryInfo;
    dataOff, start, endPos: INTEGER;

BEGIN
  stopped := FALSE;
  err := NIL;
  size := 0;
  crc := 0;
  IF (z = NIL) OR ~Vvalid.IsSha(sha) OR ~Sidx.FindEntry(z, Sidx.
    Prefix + sha, info) THEN
    err := Sidx.BadZip("object not found")
  ELSIF ODD(info.flags) THEN
    err := Sidx.BadZip("encrypted entry not supported")
  ELSE
    dataOff := Sidx.DataOffChecked(z, info, err);
    IF (err = NIL) & (info.method = 0) THEN
      Sidx.ReadStored(z, dataOff, info, dst, NIL, tick, stopped,
        err);
      size := info.csize;
      crc := info.crc
    ELSIF err = NIL THEN
      start := Files.Pos(dst, err);
      IF (err = NIL) & info.hasZ THEN
        EmitZlib(z, info, dataOff, info.adler, dst, tick, size,
          crc, stopped, err)
      END;
      IF (err = NIL) & ~stopped & (~info.hasZ OR (crc # info.zcrc
        )) THEN
        Rewrap(z, sha, info, dataOff, start, dst, tick, size, crc
          , stopped, err);
        IF (err = NIL) & ~stopped THEN
          endPos := Files.Pos(dst, err);
          IF err = NIL THEN
            err := Files.Truncate(dst, endPos)
          END
        END
      END
    END
  END
END CopyData;

PROCEDURE CopyObjectRaw*(z: Sidx.Archive; sha: STRING; dst: Files
  .File; VAR csize: INTEGER; VAR err: GO.Error);

  VAR
    crc: INTEGER;
    stopped: BOOLEAN;

BEGIN
  CopyData(z, sha, dst, NIL, csize, crc, stopped, err);
  IF err # NIL THEN
    csize := 0
  END
END CopyObjectRaw;

(* Copy the data of the entry name to dst as it lies in the
   ZIP, and check it against the sizes and CRC-32 of info. *)

PROCEDURE CopyEntry*(z: Sidx.Archive; name: STRING; dst: Files.
  File; VAR info: Sidx.EntryInfo; VAR err: GO.Error);

  VAR
    plain: Files.File;
    dataOff, adler, crc: INTEGER;
    digest: STRING;
    stopped: BOOLEAN;

BEGIN
  err := NIL;
  IF ~Sidx.FindEntry(z, name, info) THEN
    err := Sidx.BadZip("entry not found")
  ELSE
    dataOff := Sidx.DataOffChecked(z, info, err);
    IF (err = NIL) & (info.method = 0) THEN
      Sidx.ReadStored(z, dataOff, info, dst, NIL, NIL, stopped,
        err)
    ELSIF err = NIL THEN
      plain := Files.TempFile("", "vcs-plain-*.bin", err);
      IF err = NIL THEN
        Unwrap(z, info, dataOff, plain, NIL, adler, digest,
          stopped, err);
        DropTemp(plain)
      END;
      IF err = NIL THEN
        crc := 0;
        Sidx.ReadRange(z, dataOff, info.csize, dst, NIL, NIL, crc
          , stopped, err)
      END
    END
  END
END CopyEntry;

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

(* Peek an entry whose data is the zlib stream (stored), or
   its deflate body (then with header and Adler-32 around it):
   only as much of it is read as the limit needs. *)

PROCEDURE PeekStored(z: Sidx.Archive; dataOff: INTEGER; info:
  Sidx.EntryInfo; limit: INTEGER; VAR data: STRING; VAR more,
  corrupt: BOOLEAN);

  VAR
    tmpF: Files.File;
    tmpPath: STRING;
    buf: Vcol.IoBuf;
    crc, want, copied, stepCap, target, lead, goal: INTEGER;
    err, cerr, rerr: GO.Error;
    retry: BOOLEAN;
    head, tail: STRING;

BEGIN
  tmpF := Files.TempFile("", "vcs-ps-*.bin", err);
  IF err # NIL THEN
    corrupt := TRUE
  ELSE
    tmpPath := Files.Name(tmpF);
    buf := Vcol.NewBuf();
    crc := 0;
    copied := 0;
    head := "";
    tail := "";
    goal := info.crc;
    IF info.method = 8 THEN
      head := zHead;
      tail := AdlerText(info.adler);
      goal := info.zcrc;
      crc := CrcAdd(head, crc);
      err := Files.WriteString(tmpF, head)
    END;
    lead := LEN(head);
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
      IF err = NIL THEN
        err := Files.Seek(tmpF, lead + copied)
      END;
      WHILE (err = NIL) & (copied < target) DO
        want := target - copied;
        IF want > LEN(buf.b) THEN
          want := LEN(buf.b)
        END;
        Sidx.Pread(z, dataOff + copied, buf.b, want, err);
        IF err = NIL THEN
          crc := Hash.Crc32(buf.b, want, crc);
          err := Files.WriteBlock(tmpF, buf.b, want);
          copied := copied + want
        END
      END;
      IF (err = NIL) & (copied = info.csize) & (tail # "") THEN
        crc := CrcAdd(tail, crc);
        err := Files.WriteString(tmpF, tail)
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
        Sidx.Pread(z, dataOff + copied, buf.b, want, err);
        IF err = NIL THEN
          crc := Hash.Crc32(buf.b, want, crc);
          copied := copied + want
        END
      END
    END;
    IF (err # NIL) OR (~more & (crc # goal)) THEN
      corrupt := TRUE;
      data := "";
      more := FALSE
    END;
    cerr := Files.Close(tmpF);
    rerr := Files.Remove(tmpPath)
  END
END PeekStored;

(* The zlib form made in a temporary file, then peeked. *)

PROCEDURE PeekWhole(z: Sidx.Archive; sha: STRING; limit: INTEGER
  ; VAR data: STRING; VAR more, corrupt: BOOLEAN);

  VAR
    f: Files.File;
    size, crc: INTEGER;
    stopped: BOOLEAN;
    err: GO.Error;

BEGIN
  data := "";
  more := FALSE;
  f := Files.TempFile("", "vcs-pk-*.bin", err);
  IF err = NIL THEN
    CopyData(z, sha, f, NIL, size, crc, stopped, err);
    IF err = NIL THEN
      err := Files.Seek(f, 0)
    END;
    IF err = NIL THEN
      Vvalid.ReadSmallFile(f, limit, data, more, err)
    END;
    DropTemp(f)
  END;
  corrupt := err # NIL;
  IF corrupt THEN
    data := "";
    more := FALSE
  END
END PeekWhole;

PROCEDURE PeekObject*(z: Sidx.Archive; sha: STRING; limit:
  INTEGER; VAR data: STRING; VAR more, missing, corrupt: BOOLEAN)
  ;

  VAR
    info: Sidx.EntryInfo;
    dataOff: INTEGER;
    err: GO.Error;

BEGIN
  data := "";
  more := FALSE;
  missing := FALSE;
  corrupt := FALSE;
  IF (z = NIL) OR ~Vvalid.IsSha(sha) OR ~Sidx.FindEntry(z, Sidx.
    Prefix + sha, info) THEN
    missing := TRUE
  ELSIF ODD(info.flags) OR ((info.method # 0) & (info.method # 8)
    ) THEN
    corrupt := TRUE
  ELSE
    dataOff := Sidx.DataOffChecked(z, info, err);
    IF err # NIL THEN
      corrupt := TRUE
    ELSIF (info.method = 0) & (info.csize # info.fsize) THEN
      corrupt := TRUE
    ELSIF (info.method = 0) OR info.hasZ THEN
      PeekStored(z, dataOff, info, limit, data, more, corrupt);
      (* the extra field may not fit: look at the data *)
      IF corrupt & info.hasZ THEN
        PeekWhole(z, sha, limit, data, more, corrupt)
      END
    ELSE
      PeekWhole(z, sha, limit, data, more, corrupt)
    END
  END
END PeekObject;

(* Write what rd gives into dst, hashed and counted for
   tick. rerr: reading failed; the result: writing did. *)

PROCEDURE Pump(rd: Flate.Reader; dst: Files.File; h: Hash.Hash;
  tick: Sidx.Tick; VAR stopped: BOOLEAN; VAR rerr: GO.Error): GO.
  Error;

  VAR
    buf: Vcol.IoBuf;
    n: INTEGER;
    err: GO.Error;

BEGIN
  buf := Vcol.NewBuf();
  err := NIL;
  rerr := NIL;
  stopped := FALSE;
  REPEAT
    rerr := Flate.Read(rd, buf.b, n);
    IF (rerr = NIL) & (n > 0) THEN
      Hash.Write(h, buf.b, n);
      err := Files.WriteBlock(dst, buf.b, n);
      IF (err = NIL) & (tick # NIL) THEN
        stopped := ~tick(n)
      END
    END
  UNTIL (err # NIL) OR (rerr # NIL) OR (n = 0) OR stopped;
  RETURN err
END Pump;

(* Put the zlib form of blob into f, from its start, and go
   back there. tick: NIL or Sidx.Tick; after a stop f is not
   whole. *)

PROCEDURE ObjectToFile*(z: Sidx.Archive; blob: STRING; f: Files.
  File; tick: Sidx.Tick; VAR stopped: BOOLEAN): GO.Error;

  VAR
    size, crc: INTEGER;
    err: GO.Error;

BEGIN
  stopped := FALSE;
  err := Rewind(f);
  IF err = NIL THEN
    CopyData(z, blob, f, tick, size, crc, stopped, err)
  END;
  IF err = NIL THEN
    err := Files.Seek(f, 0)
  END;
  RETURN err
END ObjectToFile;

(* Write the data of blob into dst. packed: a temporary file
   for its stored form. tick gets the bytes written to dst
   (0: other work) and stops by FALSE. corrupted: the object
   does not unpack to its hash. *)

PROCEDURE Unpack*(z: Sidx.Archive; blob: STRING; packed, dst:
  Files.File; tick: Sidx.Tick; VAR corrupted, stopped: BOOLEAN):
  GO.Error;

  VAR
    rd: Flate.Reader;
    h: Hash.Hash;
    err, rerr, cerr: GO.Error;

BEGIN
  corrupted := FALSE;
  err := ObjectToFile(z, blob, packed, tick, stopped);
  IF (err = NIL) & ~stopped THEN
    rd := Flate.NewReader(packed, rerr);
    IF rerr = NIL THEN
      h := Hash.Sha256();
      err := Pump(rd, dst, h, tick, stopped, rerr);
      cerr := Flate.CloseReader(rd)
    END;
    corrupted := (err = NIL) & ~stopped & ((rerr # NIL) OR (Hash.
      SumHex(h) # blob))
  END;
  RETURN err
END Unpack;

(* f, a zlib stream that VerifyFile accepted: its length,
   size, CRC-32 and Adler-32. FALSE: it has a preset dictionary
   or bytes after its Adler-32. To tell the latter it is read
   again without its last byte, which must end early. f is
   cut. *)

PROCEDURE Measure(f: Files.File; buf: Vcol.IoBuf; VAR meta: Meta
  ; VAR err: GO.Error): BOOLEAN;

  VAR
    rd: Flate.Reader;
    head: ARRAY 2 OF BYTE;
    last: ARRAY 4 OF BYTE;
    n, i: INTEGER;
    rerr, cerr: GO.Error;
    ok: BOOLEAN;

BEGIN
  ok := FALSE;
  meta.fsize := 0;
  meta.crc := 0;
  meta.adler := 0;
  meta.size := Files.Size(f, err);
  IF (err = NIL) & (meta.size > WrapLen) THEN
    err := Files.Seek(f, 0);
    IF err = NIL THEN
      Files.ReadFull(f, head, n, err)
    END;
    IF err = NIL THEN
      err := Files.Seek(f, meta.size - 4)
    END;
    IF err = NIL THEN
      Files.ReadFull(f, last, n, err)
    END;
    FOR i := 0 TO 3 DO
      meta.adler := meta.adler * 256 + last[i]
    END;
    IF err = NIL THEN
      err := Files.Truncate(f, meta.size - 1)
    END;
    IF err = NIL THEN
      err := Files.Seek(f, 0)
    END;
    (* method 8, no dictionary *)
    IF (err = NIL) & (head[0] MOD 16 = 8) & ~ODD(head[1] DIV 32)
      THEN
      rd := Flate.NewReader(f, err);
      IF err = NIL THEN
        REPEAT
          rerr := Flate.Read(rd, buf.b, n);
          IF n > 0 THEN
            meta.crc := Hash.Crc32(buf.b, n, meta.crc);
            meta.fsize := meta.fsize + n
          END
        UNTIL (rerr # NIL) OR (n = 0);
        cerr := Flate.CloseReader(rd);
        ok := (rerr # NIL) & Strings.Contains(GO.Text(rerr),
          "unexpected EOF")
      END
    END
  END;
  RETURN ok
END Measure;

(* f is one zlib stream, and nothing else, of data whose
   SHA-256 is sha. With useBudget the data count against b.
   f is cut by its last byte; buf is work space. *)

PROCEDURE Check*(sha: STRING; f: Files.File; VAR b: Vvalid.Budget
  ; useBudget: BOOLEAN; buf: Vcol.IoBuf; VAR meta: Meta; VAR
  tooLarge: BOOLEAN; VAR err: GO.Error): BOOLEAN;

  VAR
    ok: BOOLEAN;

BEGIN
  ok := FALSE;
  tooLarge := FALSE;
  err := Files.Seek(f, 0);
  IF (err = NIL) & Vvalid.VerifyFile(sha, f, b, useBudget,
    tooLarge) THEN
    ok := Measure(f, buf, meta, err)
  END;
  RETURN ok
END Check;

PROCEDURE InitHead;

  VAR
    sb: Strings.Builder;

BEGIN
  sb := Strings.NewBuilder();
  Sidx.AddU16(sb, ZlibHead);
  zHead := Strings.Text(sb)
END InitHead;

BEGIN
  InitHead
END Sblob.
