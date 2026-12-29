MODULE Vpart;

(* What a broken download leaves usable. The whole entries of
   a cut /fetch answer are stored; the data of the cut one, if
   there is enough of it, goes to .myvcs/part/<sha>, the first
   bytes of the object's zlib stream, and the rest is asked
   with a Range. Nothing enters the store without its
   SHA-256. *)

IMPORT Files, GO, Hash, Http, Strings, Sync, Vcol, Vnet, Vprog,
  Vsig, Vstore, Vvalid, Sidx;

CONST
  PartDir = ".myvcs/part";
  (* of a cut entry worth keeping *)
  MinPart = 1048576;
  (* new bytes of a part that are kept progress *)
  MinGain = 65536;
  AnswerMs = 300000;
  (* a local header of the server's pack; the entry name of a
     sha; the ZIP64 extra *)
  HeadLen = 30;
  NameLen = 72;
  ExtraLen = 20;
  (* The name of a temporary file for an object. *)

PROCEDURE TempName*(VAR err: GO.Error): STRING;

  VAR
    tmp: STRING;

BEGIN
  tmp := "";
  err := Files.MakeDirAll(Vstore.ObjectsDir);
  IF err = NIL THEN
    tmp := Vcol.Cat(Vstore.ObjectsDir, "/.in.") + Vstore.NextTag(
      ) + ".tmp"
  END;
  RETURN tmp
END TempName;

(* Check the file tmp against sha and put it into the store;
   what is left of tmp is for the caller to remove. *)

PROCEDURE Keep*(sha, tmp: STRING; VAR corrupt: BOOLEAN; VAR err:
  GO.Error);

  VAR
    dst: STRING;
    chkF: Files.File;
    cerr: GO.Error;

BEGIN
  corrupt := FALSE;
  chkF := Files.Open(tmp, err);
  IF err = NIL THEN
    corrupt := ~Vvalid.StreamOk(sha, chkF);
    cerr := Files.Close(chkF)
  END;
  IF (err = NIL) & ~corrupt THEN
    dst := Vstore.ObjPath(sha);
    IF ~Files.Exists(dst) THEN
      err := Files.MakeDirAll(Files.Dir(dst));
      IF err = NIL THEN
        err := Vstore.MarkUnsynced(dst)
      END;
      IF err = NIL THEN
        err := Vstore.Rename(tmp, dst);
        IF (err # NIL) & Files.Exists(dst) THEN
          err := NIL
        END
      END
    END
  END
END Keep;

(* The local header at pos of the pack f of size bytes, if it
   is just as the server writes it: stored, no flags, the name
   of an object, its sizes in it. The data may be cut. *)

PROCEDURE NextEntry(f: Files.File; size, pos: INTEGER; buf: Vcol.
  IoBuf; VAR sha: STRING; VAR data, len, crc: INTEGER): BOOLEAN;

  VAR
    s: STRING;
    n, extra, x, csize, fsize: INTEGER;
    ok: BOOLEAN;
    err: GO.Error;

BEGIN
  ok := FALSE;
  err := Files.Seek(f, pos);
  IF err = NIL THEN
    Files.ReadFull(f, buf.b, n, err)
  END;
  IF (err = NIL) & (n >= HeadLen + NameLen) THEN
    IF n > HeadLen + NameLen + ExtraLen THEN
      n := HeadLen + NameLen + ExtraLen
    END;
    s := Strings.FromBytes(buf.b, n);
    csize := Sidx.GetU32(s, 18);
    fsize := Sidx.GetU32(s, 22);
    extra := Sidx.GetU16(s, 28);
    x := HeadLen + NameLen;
    ok := (Strings.Slice(s, 0, 4) = Sidx.sigLf) & (Sidx.GetU16(s
      , 6) = 0) & (Sidx.GetU16(s, 8) = 0) & (Sidx.GetU16(s, 26)
      = NameLen) & (Strings.Slice(s, HeadLen, HeadLen + 8) =
      "objects/");
    IF ok & (extra = ExtraLen) THEN
      ok := (n = x + ExtraLen) & (csize = Sidx.U32Max) & (fsize
        = Sidx.U32Max) & (Sidx.GetU16(s, x) = 1) & (Sidx.GetU16(s
        , x + 2) = 16);
      IF ok THEN
        fsize := Sidx.GetU64(s, x + 4);
        csize := Sidx.GetU64(s, x + 12)
      END
    ELSIF ok THEN
      ok := (extra = 0) & (csize < Sidx.U32Max)
    END;
    IF ok THEN
      sha := Strings.Slice(s, HeadLen + 8, x);
      data := pos + x + extra;
      len := csize;
      crc := Sidx.GetU32(s, 14);
      ok := Vvalid.IsSha(sha) & (csize = fsize) & (csize >= 0) &
        (data <= size)
    END
  END;
  RETURN ok
END NextEntry;

(* Copy len bytes of f from data to the file name; sum: their
   CRC-32. FALSE: not all of them are there. *)

PROCEDURE CopyTo(f: Files.File; data, len: INTEGER; name: STRING
  ; buf: Vcol.IoBuf; VAR sum: INTEGER; VAR err: GO.Error):
  BOOLEAN;

  VAR
    out: Files.File;
    n: INTEGER;
    cerr: GO.Error;

BEGIN
  sum := 0;
  out := Files.Create(name, err);
  IF err = NIL THEN
    err := Files.Seek(f, data);
    n := 1;
    WHILE (err = NIL) & (len > 0) & (n > 0) DO
      Files.ReadBlock(f, buf.b, n, err);
      IF n > len THEN
        n := len
      END;
      IF (err = NIL) & (n > 0) THEN
        sum := Hash.Crc32(buf.b, n, sum);
        err := Files.WriteBlock(out, buf.b, n);
        len := len - n
      END
    END;
    cerr := Files.Close(out);
    IF err = NIL THEN
      err := cerr
    END
  END;
  RETURN (err = NIL) & (len = 0)
END CopyTo;

(* Store the whole entry at data as sha; FALSE: the data is
   not that of the object. *)

PROCEDURE KeepEntry(f: Files.File; sha: STRING; data, len, crc:
  INTEGER; buf: Vcol.IoBuf; VAR err: GO.Error): BOOLEAN;

  VAR
    tmp: STRING;
    sum: INTEGER;
    corrupt: BOOLEAN;
    derr: GO.Error;

BEGIN
  corrupt := TRUE;
  tmp := TempName(err);
  IF (err = NIL) & CopyTo(f, data, len, tmp, buf, sum, err) & (
    sum = crc) THEN
    Keep(sha, tmp, corrupt, err)
  END;
  IF (tmp # "") & Files.Exists(tmp) THEN
    derr := Files.Remove(tmp)
  END;
  RETURN (err = NIL) & ~corrupt
END KeepEntry;

PROCEDURE PartPath(sha: STRING): STRING;
BEGIN
  RETURN Vcol.Cat(PartDir, "/") + sha
END PartPath;

(* The bytes of the part of sha, 0 if there is none; what is
   no file is removed. *)

PROCEDURE PartLen(sha: STRING): INTEGER;

  VAR
    info: Files.Info;
    res: INTEGER;
    err: GO.Error;

BEGIN
  res := 0;
  IF Files.Lstat(PartPath(sha), info) = NIL THEN
    IF info.IsDir OR info.IsLink THEN
      err := Files.RemoveAll(PartPath(sha))
    ELSE
      res := info.Size
    END
  END;
  RETURN res
END PartLen;

PROCEDURE MakePartDir(): GO.Error;

  VAR
    err: GO.Error;

BEGIN
  IF Files.Exists(PartDir) & ~Files.IsDir(PartDir) THEN
    err := Files.Remove(PartDir)
  END;
  RETURN Files.MakeDirAll(PartDir)
END MakePartDir;

(* Keep the cut entry at data, len bytes of it, as the part of
   sha; a longer part stays. *)

PROCEDURE SavePart(f: Files.File; sha: STRING; data, len: INTEGER
  ; buf: Vcol.IoBuf; VAR err: GO.Error): BOOLEAN;

  VAR
    sum: INTEGER;
    ok: BOOLEAN;

BEGIN
  err := MakePartDir();
  ok := err = NIL;
  IF ok & (PartLen(sha) < len) THEN
    ok := CopyTo(f, data, len, PartPath(sha), buf, sum, err)
  END;
  RETURN ok
END SavePart;

PROCEDURE Halted(quit: Sync.AtomicBool): BOOLEAN;
  RETURN Vsig.Stopped() OR (quit # NIL) & Sync.LoadBool(quit)
END Halted;

(* Use the pack f, cut anywhere: store the whole entries of
   the objects in want and keep the cut one as a part; those
   leave want, got counts the stored, part names the cut one.
   The walk ends at anything the server would not have
   written; skip: an entry not wanted or damaged is passed
   over, as in a file left by an earlier run. count: add the
   stored to the bar. FALSE: halted or failed before the end. *)

PROCEDURE Salvage*(f: Files.File; want: Vcol.Map; skip, count:
  BOOLEAN; quit: Sync.AtomicBool; VAR got: INTEGER; VAR part:
  STRING; VAR err: GO.Error): BOOLEAN;

  VAR
    buf: Vcol.IoBuf;
    sha: STRING;
    size, pos, data, len, crc: INTEGER;
    more, wanted, whole: BOOLEAN;

BEGIN
  got := 0;
  part := "";
  buf := Vcol.NewBuf();
  pos := 0;
  size := Files.Size(f, err);
  more := err = NIL;
  WHILE more & ~Halted(quit) DO
    more := NextEntry(f, size, pos, buf, sha, data, len, crc);
    IF more THEN
      wanted := Vcol.Has(want, sha);
      whole := len <= size - data;
      IF ~wanted THEN
        more := skip & whole
      ELSIF whole THEN
        IF KeepEntry(f, sha, data, len, crc, buf, err) THEN
          more := Vcol.Delete(want, sha);
          INC(got);
          IF count THEN
            Vprog.Add()
          END
        ELSE
          more := skip & (err = NIL)
        END
      ELSE
        more := FALSE;
        IF (size - data >= MinPart) & SavePart(f, sha, data,
          size - data, buf, err) THEN
          part := sha;
          IF Vcol.Delete(want, sha) THEN
          END
        END
      END;
      IF more THEN
        pos := data + len
      END
    END
  END;
  RETURN (err = NIL) & ~Halted(quit)
END Salvage;

(* Use the answers an earlier run left behind and remove
   them; the objects kept leave want. *)

PROCEDURE Leftovers*(want: Vcol.Map);

  VAR
    lst: Files.List;
    f: Files.File;
    name, part: STRING;
    i, got: INTEGER;
    done: BOOLEAN;
    err, serr: GO.Error;

BEGIN
  lst := Files.ListDir(Vstore.VcsDir, err);
  FOR i := 0 TO Files.Count(lst) - 1 DO
    name := Files.EntryName(lst, i);
    IF ~Files.EntryIsDir(lst, i) & ~Files.EntryIsLink(lst, i) &
      Strings.HasPrefix(name, "fetch-") & Strings.HasSuffix(name
      , ".tmp") & ~Vsig.Stopped() THEN
      name := Vcol.Cat(Vstore.VcsDir, "/") + name;
      done := TRUE;
      f := Files.Open(name, err);
      IF err = NIL THEN
        Vprog.Open("using data received before", 0, "");
        done := Salvage(f, want, TRUE, FALSE, NIL, got, part,
          serr);
        Vprog.Close;
        err := Files.Close(f);
        (* its object is still to be had *)
        IF part # "" THEN
          Vcol.PutSet(want, part)
        END;
        IF serr # NIL THEN
          Vstore.Fail("Error: " + Vstore.FormatErr(serr))
        END
      END;
      IF done THEN
        err := Files.Remove(name)
      END
    END
  END
END Leftovers;

(* The objects of want that have a part; they leave want.
   All else in the folder of parts is removed. *)

PROCEDURE Parts*(want: Vcol.Map): Vcol.StrList;

  VAR
    lst: Files.List;
    res: Vcol.StrList;
    name: STRING;
    i: INTEGER;
    err: GO.Error;

BEGIN
  res := Vcol.NewList();
  IF Files.IsDir(PartDir) THEN
    lst := Files.ListDir(PartDir, err);
    FOR i := 0 TO Files.Count(lst) - 1 DO
      name := Files.EntryName(lst, i);
      IF Vcol.Has(want, name) & ~Files.EntryIsDir(lst, i) & ~
        Files.EntryIsLink(lst, i) THEN
        Vcol.ListAdd(res, name);
        IF Vcol.Delete(want, name) THEN
        END
      ELSE
        err := Files.RemoveAll(Files.Join(PartDir, name))
      END
    END
  END;
  RETURN res
END Parts;

(* After a fetch that ended well. *)

PROCEDURE Drop*;

  VAR
    err: GO.Error;

BEGIN
  err := Files.RemoveAll(PartDir)
END Drop;

(* Write the body of resp to the part of sha from byte n on;
   the bar gets the bytes. disk: err is not the network's. *)

PROCEDURE Append(resp: Http.Response; sha: STRING; n: INTEGER;
  VAR len: INTEGER; VAR disk: BOOLEAN; VAR err: GO.Error);

  VAR
    f: Files.File;
    buf: Vcol.IoBuf;
    k: INTEGER;
    cerr: GO.Error;

BEGIN
  len := n;
  f := NIL;
  err := MakePartDir();
  IF err = NIL THEN
    f := Files.OpenRW(PartPath(sha), err)
  END;
  IF err = NIL THEN
    err := Files.Truncate(f, n)
  END;
  IF err = NIL THEN
    err := Files.Seek(f, n)
  END;
  disk := err # NIL;
  IF err = NIL THEN
    buf := Vcol.NewBuf();
    REPEAT
      err := Http.ReadBlock(resp, buf.b, k);
      IF (err = NIL) & (k > 0) THEN
        err := Files.WriteBlock(f, buf.b, k);
        disk := err # NIL;
        IF err = NIL THEN
          Vprog.Received(k);
          len := len + k
        END
      END
    UNTIL (err # NIL) OR (k = 0)
  END;
  IF f # NIL THEN
    cerr := Files.Close(f);
    IF (err = NIL) & (cerr # NIL) THEN
      err := cerr;
      disk := TRUE
    END
  END
END Append;

(* The size of the object if cr is the Content-Range of an
   answer from byte n to the end; else -1. *)

PROCEDURE RangeTotal(cr: STRING; n: INTEGER): INTEGER;

  VAR
    i, total: INTEGER;
    err: GO.Error;

BEGIN
  total := -1;
  i := Strings.Find(cr, "/", 0);
  IF i >= 0 THEN
    total := Strings.StrToInt(Strings.Slice(cr, i + 1, LEN(cr)),
      err);
    IF (err # NIL) OR (total <= n) OR (cr # "bytes " + Strings.
      IntToStr(n) + "-" + Strings.IntToStr(total - 1) + "/" +
      Strings.IntToStr(total)) THEN
      total := -1
    END
  END;
  RETURN total
END RangeTotal;

(* Get the object sha of the repository url, going on from
   its part, and store it. The tries are those of t; quit and
   cancel end them. status, body, err: of the last request;
   failure: why the object cannot be had. *)

PROCEDURE Get*(url, sha: STRING; t: Vnet.Tries; quit: Sync.
  AtomicBool; cancel: Http.Cancel; VAR status: INTEGER; VAR body
  , failure: STRING; VAR err: GO.Error);

  VAR
    req: Http.Request;
    resp: Http.Response;
    cr: STRING;
    n, len, high, shown, total: INTEGER;
    again, whole, damaged, complete, disk, corrupt, stored:
      BOOLEAN;
    cerr, derr: GO.Error;

BEGIN
  status := 0;
  body := "";
  failure := "";
  err := NIL;
  high := PartLen(sha);
  shown := high;
  Vprog.Received(shown);
  whole := FALSE;
  damaged := FALSE;
  stored := FALSE;
  again := ~Halted(quit);
  WHILE again DO
    again := FALSE;
    IF whole THEN
      derr := Files.Remove(PartPath(sha));
      whole := FALSE
    END;
    n := PartLen(sha);
    complete := FALSE;
    disk := FALSE;
    total := -1;
    len := n;
    status := 0;
    req := Vnet.MakeRequest("GET", url + "/objects/" + sha, "",
      err);
    IF err = NIL THEN
      IF n > 0 THEN
        Http.SetHeader(req, "Range", "bytes=" + Strings.IntToStr(
          n) + "-")
      END;
      Http.SetCancel(req, cancel);
      resp := Http.Do(req, AnswerMs, err)
    END;
    IF err = NIL THEN
      status := Http.Status(resp);
      cr := Http.Header(resp, "Content-Range");
      IF status = 206 THEN
        total := RangeTotal(cr, n)
      ELSIF status = 200 THEN
        (* a server without Range: from the start *)
        n := 0;
        total := Http.Length(resp)
      END;
      IF (status = 200) OR (status = 206) & (total >= 0) THEN
        Vprog.Received(n - shown);
        Append(resp, sha, n, len, disk, err);
        shown := len;
        complete := err = NIL;
        cerr := Http.Close(resp)
      ELSIF (status = 416) & (n > 0) & (cr = "bytes */" + Strings
        .IntToStr(n)) THEN
        (* all of it is here already *)
        status := 200;
        total := n;
        complete := TRUE;
        cerr := Http.Close(resp)
      ELSIF ((status = 206) OR (status = 416)) & (n > 0) THEN
        whole := TRUE;
        again := TRUE;
        cerr := Http.Close(resp)
      ELSIF status >= 400 THEN
        body := Vnet.ReadRespBody(resp, err);
        again := Vnet.Again(t, status, err)
      ELSE
        failure := "unexpected answer of the server (HTTP " +
          Strings.IntToStr(status) + ")";
        cerr := Http.Close(resp)
      END
    END;
    IF disk THEN
      failure := Vstore.FormatErr(err)
    ELSIF complete THEN
      corrupt := (total >= 0) & (len # total);
      IF ~corrupt THEN
        Keep(sha, PartPath(sha), corrupt, err)
      END;
      IF err # NIL THEN
        failure := Vstore.FormatErr(err)
      ELSIF ~corrupt THEN
        derr := Files.Remove(PartPath(sha));
        stored := TRUE;
        Vnet.Gained(t);
        Vprog.Add()
      ELSIF damaged THEN
        derr := Files.Remove(PartPath(sha));
        failure := "object " + Strings.Slice(sha, 0, 12) +
          " from the server is damaged. HEAD not updated."
      ELSE
        damaged := TRUE;
        high := 0;
        whole := TRUE;
        again := TRUE
      END
    ELSIF (err # NIL) & (failure = "") & (status < 400) THEN
      IF len >= high + MinGain THEN
        high := len;
        Vnet.Gained(t)
      END;
      again := Vnet.Again(t, status, err)
    END;
    again := again & ~Halted(quit)
  END;
  IF ~stored THEN
    (* a job that goes on counts them anew *)
    Vprog.Received(-shown)
  END
END Get;

END Vpart.
