MODULE Sblob;

(* Objects of a repository archive unpacked through files by
   blocks of constant memory, checked against their hash. *)

IMPORT Files, Flate, GO, Hash, Sidx, Vcol;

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

(* Write what rd gives into dst, size bytes; max >= 0 ends
   after more than that. With h the bytes are hashed and
   counted for tick, without it their CRC-32 is made. rerr:
   reading failed; the result: writing did. *)

PROCEDURE Pump(rd: Flate.Reader; dst: Files.File; max: INTEGER; h
  : Hash.Hash; tick: Sidx.Tick; VAR size, crc: INTEGER; VAR
  stopped: BOOLEAN; VAR rerr: GO.Error): GO.Error;

  VAR
    buf: Vcol.IoBuf;
    n, done: INTEGER;
    err: GO.Error;

BEGIN
  buf := Vcol.NewBuf();
  err := NIL;
  rerr := NIL;
  size := 0;
  crc := 0;
  stopped := FALSE;
  REPEAT
    rerr := Flate.Read(rd, buf.b, n);
    IF (rerr = NIL) & (n > 0) THEN
      done := 0;
      IF h # NIL THEN
        Hash.Write(h, buf.b, n);
        done := n
      ELSE
        crc := Hash.Crc32(buf.b, n, crc)
      END;
      size := size + n;
      err := Files.WriteBlock(dst, buf.b, n);
      IF (err = NIL) & (tick # NIL) THEN
        stopped := ~tick(done)
      END
    END
  UNTIL (err # NIL) OR (rerr # NIL) OR (n = 0) OR stopped OR (
    max >= 0) & (size > max);
  RETURN err
END Pump;

(* The deflated entry of blob, inflated into f and checked
   against the size and CRC-32 of the archive. *)

PROCEDURE Inflate(z: Sidx.Archive; blob: STRING; f: Files.File;
  tick: Sidx.Tick; VAR stopped: BOOLEAN): GO.Error;

  VAR
    raw: Files.File;
    rd: Flate.Reader;
    info: Sidx.EntryInfo;
    size, crc: INTEGER;
    err, rerr, cerr: GO.Error;

BEGIN
  stopped := FALSE;
  raw := Files.TempFile("", "vcs-raw-*.bin", err);
  IF err = NIL THEN
    Sidx.CopyData(z, blob, raw, tick, info, stopped, err);
    IF (err = NIL) & ~stopped THEN
      err := Files.Seek(raw, 0)
    END;
    IF (err = NIL) & ~stopped THEN
      rd := Flate.NewRawReader(raw);
      err := Pump(rd, f, info.fsize, NIL, tick, size, crc,
        stopped, rerr);
      cerr := Flate.CloseReader(rd);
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
  END;
  RETURN err
END Inflate;

(* Put the stored (zlib) form of blob into f, from its start,
   and go back there. tick: NIL or Sidx.Tick; after a stop f
   is not whole. *)

PROCEDURE ObjectToFile*(z: Sidx.Archive; blob: STRING; f: Files.
  File; tick: Sidx.Tick; VAR stopped: BOOLEAN): GO.Error;

  VAR
    info: Sidx.EntryInfo;
    err: GO.Error;

BEGIN
  stopped := FALSE;
  err := Rewind(f);
  IF err = NIL THEN
    (* a deflated entry, not written by the server *)
    IF Sidx.FindEntry(z, Sidx.Prefix + blob, info) & (info.
      method # 0) THEN
      err := Inflate(z, blob, f, tick, stopped)
    ELSE
      Sidx.CopyData(z, blob, f, tick, info, stopped, err)
    END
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
    size, crc: INTEGER;
    err, rerr, cerr: GO.Error;

BEGIN
  corrupted := FALSE;
  err := ObjectToFile(z, blob, packed, tick, stopped);
  IF (err = NIL) & ~stopped THEN
    rd := Flate.NewReader(packed, rerr);
    IF rerr = NIL THEN
      h := Hash.Sha256();
      err := Pump(rd, dst, -1, h, tick, size, crc, stopped, rerr)
        ;
      cerr := Flate.CloseReader(rd)
    END;
    corrupted := (err = NIL) & ~stopped & ((rerr # NIL) OR (Hash.
      SumHex(h) # blob))
  END;
  RETURN err
END Unpack;

END Sblob.
