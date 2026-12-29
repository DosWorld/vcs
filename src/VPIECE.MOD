MODULE Vpiece;

(* An object over 8 MB goes to the server in pieces, if the
   server takes them: what it is asked, the file of a piece and
   the join of them (MANUAL.md, Resume of Big Transfers). The
   stream is the stored file of the object. *)

IMPORT Files, GO, Http, Json, Strings, Vcol, Vnet, Vprog, Vstore;

CONST
  (* a bigger stored file goes in pieces *)
  Limit* = 8388608;
  (* the piece sizes a server may name *)
  MinPiece = 1048576;
  MaxPiece = 67108864;

TYPE
  Object* = POINTER TO ObjectDesc;
  ObjectDesc* = RECORD
    sha*, stream: STRING;
    size*, piece: INTEGER;
    count*: INTEGER;
    (* the server has the object *)
    stored*: BOOLEAN;
    (* the pieces it has, by number *)
    have: Vcol.Map;
    (* of the push: pieces not yet accepted, joins that missed
       some *)
    left*, rounds*: INTEGER;
    (* the server had no room for a piece: it goes in a pack *)
    packed*: BOOLEAN;
    next*: Object
  END;

PROCEDURE Names(o: Object): STRING;

  VAR
    n: Json.Node;

BEGIN
  n := Json.NewObj();
  Json.SetStr(n, "sha", o.sha);
  Json.SetStr(n, "stream", o.stream);
  Json.SetInt(n, "size", o.size);
  RETURN Json.Text(n, {1})
END Names;

(* The numbers in the array key of the answer body. *)

PROCEDURE Numbers(n: Json.Node; key: STRING; count: INTEGER):
  Vcol.Map;

  VAR
    arr: Json.Node;
    res: Vcol.Map;
    i, v: INTEGER;
    ok: BOOLEAN;

BEGIN
  res := Vcol.NewMap();
  arr := Json.Get(n, key);
  IF Json.Kind(arr) = 4 THEN
    FOR i := 0 TO Json.Len(arr) - 1 DO
      v := Json.Int(Json.At(arr, i), ok);
      IF ok & (v >= 0) & (v < count) THEN
        Vcol.PutSet(res, Strings.IntToStr(v))
      END
    END
  END;
  RETURN res
END Numbers;

(* Fill o from the answer to /pieces; FALSE: nonsense. *)

PROCEDURE Answer(o: Object; body: STRING): BOOLEAN;

  VAR
    n, v: Json.Node;
    ok, isStored, res: BOOLEAN;
    jerr: GO.Error;

BEGIN
  res := FALSE;
  n := Json.Parse(body, jerr);
  IF (jerr = NIL) & (Json.Kind(n) = 5) THEN
    isStored := Json.Bool(Json.Get(n, "stored"), ok);
    IF ok & isStored THEN
      o.stored := TRUE;
      res := TRUE
    ELSIF ok THEN
      v := Json.Get(n, "piece");
      o.piece := Json.Int(v, ok);
      IF ok & (o.piece >= MinPiece) & (o.piece <= MaxPiece) THEN
        o.count := (o.size - 1) DIV o.piece + 1;
        o.have := Numbers(n, "have", o.count);
        res := TRUE
      END
    END
  END;
  RETURN res
END Answer;

(* Ask the server about the object sha of size bytes. NIL: it
   goes in a pack. old: the server knows no pieces. status,
   body, err: err is set if the server could not be asked. *)

PROCEDURE Ask*(remote, sha: STRING; size: INTEGER; VAR old:
  BOOLEAN; VAR status: INTEGER; VAR body: STRING; VAR err: GO.
  Error): Object;

  VAR
    o: Object;
    serr: GO.Error;

BEGIN
  status := 200;
  body := "";
  err := NIL;
  NEW(o);
  o.sha := sha;
  o.size := size;
  o.stored := FALSE;
  o.count := 0;
  o.left := 0;
  o.rounds := 0;
  o.packed := FALSE;
  o.next := NIL;
  Vprog.Open("reading a big object", size, "B");
  o.stream := Vstore.FileSha(Vstore.ObjPath(sha), serr);
  Vprog.Close;
  IF serr # NIL THEN
    Vstore.Fail("Error: " + Vstore.FormatErr(serr))
  END;
  Vnet.Post(remote + "/pieces", Names(o), "application/json", NIL
    , status, body, err);
  old := (err = NIL) & (status = 404);
  IF (err # NIL) OR (status # 200) OR ~Answer(o, body) THEN
    o := NIL;
    IF err = NIL THEN
      status := 200;
      body := ""
    END
  END;
  RETURN o
END Ask;

PROCEDURE Has*(o: Object; n: INTEGER): BOOLEAN;
  RETURN Vcol.Has(o.have, Strings.IntToStr(n))
END Has;

(* The bytes of piece n. *)

PROCEDURE Len*(o: Object; n: INTEGER): INTEGER;

  VAR
    res: INTEGER;

BEGIN
  res := o.size - n * o.piece;
  IF res > o.piece THEN
    res := o.piece
  END;
  RETURN res
END Len;

PROCEDURE Url*(remote: STRING; o: Object; n: INTEGER): STRING;
  RETURN remote + "/piece?sha=" + o.sha + "&stream=" + o.stream
    + "&size=" + Strings.IntToStr(o.size) + "&n=" + Strings.
    IntToStr(n)
END Url;

(* Copy piece n to the file path; the result is why it could
   not be, or "". *)

PROCEDURE Write*(o: Object; n: INTEGER; path: STRING): STRING;

  VAR
    src, dst: Files.File;
    buf: Vcol.IoBuf;
    k, len: INTEGER;
    res: STRING;
    err, cerr: GO.Error;

BEGIN
  dst := NIL;
  len := Len(o, n);
  src := Files.Open(Vstore.ObjPath(o.sha), err);
  IF err = NIL THEN
    dst := Files.Create(path, err)
  END;
  IF err = NIL THEN
    err := Files.Seek(src, n * o.piece);
    buf := Vcol.NewBuf();
    k := 1;
    WHILE (err = NIL) & (len > 0) & (k > 0) DO
      Files.ReadBlock(src, buf.b, k, err);
      IF k > len THEN
        k := len
      END;
      IF (err = NIL) & (k > 0) THEN
        err := Files.WriteBlock(dst, buf.b, k);
        len := len - k
      END
    END
  END;
  IF dst # NIL THEN
    cerr := Files.Close(dst);
    IF err = NIL THEN
      err := cerr
    END
  END;
  IF src # NIL THEN
    cerr := Files.Close(src)
  END;
  res := "";
  IF err # NIL THEN
    res := Vstore.FormatErr(err)
  ELSIF len > 0 THEN
    res := "object " + Strings.Slice(o.sha, 0, 12) +
      " changed while it was sent"
  END;
  RETURN res
END Write;

(* Ask the server to join the pieces, with the tries of t.
   With status 409 the pieces it lacks become those not in
   have; lacking: their number. *)

PROCEDURE Join*(remote: STRING; o: Object; t: Vnet.Tries; cancel
  : Http.Cancel; VAR lacking, status: INTEGER; VAR body: STRING;
  VAR err: GO.Error);

  VAR
    n: Json.Node;
    miss: Vcol.Map;
    i: INTEGER;
    jerr: GO.Error;

BEGIN
  lacking := 0;
  Vnet.Renew(t);
  REPEAT
    Vnet.PostOnce(remote + "/join", Names(o), "application/json"
      , NIL, cancel, status, body, err)
  UNTIL ~Vnet.Again(t, status, err);
  IF (err = NIL) & (status = 409) THEN
    n := Json.Parse(body, jerr);
    IF (jerr = NIL) & (Json.Kind(n) = 5) THEN
      miss := Numbers(n, "missing", o.count);
      lacking := Vcol.MapLen(miss);
      o.have := Vcol.NewMap();
      FOR i := 0 TO o.count - 1 DO
        IF ~Vcol.Has(miss, Strings.IntToStr(i)) THEN
          Vcol.PutSet(o.have, Strings.IntToStr(i))
        END
      END
    END
  END
END Join;

(* The object went in a pack: a join lets the server remove
   the pieces it took nevertheless. One try, for tidiness: old
   pieces go by themselves. *)

PROCEDURE Forget*(remote: STRING; o: Object; cancel: Http.Cancel)
  ;

  VAR
    status: INTEGER;
    body: STRING;
    err: GO.Error;

BEGIN
  Vnet.PostOnce(remote + "/join", Names(o), "application/json",
    NIL, cancel, status, body, err)
END Forget;

END Vpiece.
