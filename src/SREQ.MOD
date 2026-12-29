MODULE Sreq;

(* One request of the server: the settings shared by all of
   them, the query and path, access check, the body, the
   answers and the temporary files. Error text goes to the
   body only, never to a header. The temporary files lie in the
   private folder of the server, which the stop removes. *)

IMPORT Files, GO, Hash, Http, Json, Os, Sauth, Sidx, Sntfy, Spage
  , Strings, Vcol;

CONST
  TextType = "text/plain; charset=utf-8";
  JsonType = "application/json; charset=utf-8";
  HtmlType = "text/html; charset=utf-8";
  MaxInt = 9223372036854775807;

TYPE
  (* set once, before the first request *)
  Config* = POINTER TO ConfigDesc;
  ConfigDesc* = RECORD
    storage*, manual*, scheme*, hostDefault*: STRING;
    publicUi*, authorCheck*: BOOLEAN;
    (* bytes *)
    maxBody*, maxUnpacked*: INTEGER;
    users*: Sauth.Users;
    notify*: Sntfy.Notifier
  END;
  Request* = POINTER TO RequestDesc;
  RequestDesc* = RECORD
    r*: Http.InReq;
    w*: Http.OutResp;
    (* the path split at "/", empty parts dropped *)
    parts*: Vcol.StrList;
    (* a web page: Basic is accepted, a 401 asks for it *)
    ui*: BOOLEAN;
    (* set by Auth *)
    user*, role*: STRING
  END;
  (* a temporary file, removed by DropTemp *)
  Temp* = POINTER TO TempDesc;
  TempDesc* = RECORD
    name*: STRING;
    f*: Files.File;
    next: Temp
  END;

VAR
  cfg*: Config;
  (* the temporaries open now, for CloseTemps *)
  opened: Temp;
  openMu: GO.Mutex;

PROCEDURE Configure*(c: Config);
BEGIN
  cfg := c
END Configure;

(* ---- temporary files ---- *)

PROCEDURE Opened(t: Temp);
BEGIN
  GO.Lock(openMu);
  t.next := opened;
  opened := t;
  GO.Unlock(openMu)
END Opened;

(* A new temporary file in dir ("": the private folder), open
   for writing; NIL and err. *)

PROCEDURE NewTempIn*(dir: STRING; VAR err: GO.Error): Temp;

  VAR
    f: Files.File;
    t: Temp;

BEGIN
  t := NIL;
  f := Files.TempFile(dir, "vcs-srv-*.tmp", err);
  IF err = NIL THEN
    NEW(t);
    t.name := Files.Name(f);
    t.f := f;
    Opened(t)
  END;
  RETURN t
END NewTempIn;

PROCEDURE NewTemp*(VAR err: GO.Error): Temp;
  RETURN NewTempIn("", err)
END NewTemp;

(* Take over the closed temporary file name. *)

PROCEDURE AdoptTemp*(name: STRING): Temp;

  VAR
    t: Temp;

BEGIN
  NEW(t);
  t.name := name;
  t.f := NIL;
  RETURN t
END AdoptTemp;

PROCEDURE CloseTemp*(t: Temp): GO.Error;

  VAR
    p: Temp;
    err: GO.Error;

BEGIN
  err := NIL;
  IF t.f # NIL THEN
    GO.Lock(openMu);
    IF opened = t THEN
      opened := t.next
    ELSE
      p := opened;
      WHILE (p # NIL) & (p.next # t) DO
        p := p.next
      END;
      IF p # NIL THEN
        p.next := t.next
      END
    END;
    GO.Unlock(openMu);
    err := Files.Close(t.f);
    t.f := NIL
  END;
  RETURN err
END CloseTemp;

(* NIL is nothing. *)

PROCEDURE DropTemp*(t: Temp);

  VAR
    err: GO.Error;

BEGIN
  IF t # NIL THEN
    err := CloseTemp(t);
    IF Files.Exists(t.name) THEN
      err := Files.Remove(t.name)
    END
  END
END DropTemp;

(* At the stop: a request cut off keeps its body or answer
   open. Windows cannot remove an open file, and one outside
   the private folder would stay: close and remove. *)

PROCEDURE CloseTemps*;

  VAR
    t: Temp;
    err: GO.Error;

BEGIN
  GO.Lock(openMu);
  t := opened;
  WHILE t # NIL DO
    err := Files.Close(t.f);
    err := Files.Remove(t.name);
    t := t.next
  END;
  opened := NIL;
  GO.Unlock(openMu)
END CloseTemps;

(* ---- answers ---- *)
(* What a page may do: its own style and script, no other
   source, no frame, no form. *)

PROCEDURE PagePolicy(): STRING;

  VAR
    s: STRING;

BEGIN
  s := "default-src 'none'; style-src 'unsafe-inline'; ";
  s := s + "script-src 'unsafe-inline'; base-uri 'none'; ";
  RETURN s + "form-action 'none'; frame-ancestors 'none'"
END PagePolicy;

PROCEDURE Head(x: Request; status: INTEGER; ctype: STRING; size:
  INTEGER);
BEGIN
  Http.RespHeader(x.w, "Content-Type", ctype);
  Http.RespHeader(x.w, "Content-Length", Strings.IntToStr(size));
  Http.RespHeader(x.w, "X-Content-Type-Options", "nosniff");
  Http.RespHeader(x.w, "Referrer-Policy", "same-origin");
  IF ctype = HtmlType THEN
    Http.RespHeader(x.w, "Content-Security-Policy", PagePolicy())
  END;
  Http.RespStatus(x.w, status)
END Head;

(* A client that went away is not an error. *)

PROCEDURE Send(x: Request; status: INTEGER; ctype, body: STRING);

  VAR
    err: GO.Error;

BEGIN
  Head(x, status, ctype, LEN(body));
  err := Http.RespWriteString(x.w, body)
END Send;

PROCEDURE Fail*(x: Request; status: INTEGER; text: STRING);
BEGIN
  (* the browser asks to log in *)
  IF (status = 401) & x.ui THEN
    Http.RespHeader(x.w, "WWW-Authenticate", Spage.Q(
      "Basic realm=`vcs`, charset=`UTF-8`"))
  END;
  Send(x, status, TextType, text + 0AX)
END Fail;

PROCEDURE SendJsonAs*(x: Request; status: INTEGER; node: Json.
  Node);
BEGIN
  Send(x, status, JsonType, Json.Text(node, {1}))
END SendJsonAs;

PROCEDURE SendJson*(x: Request; node: Json.Node);
BEGIN
  SendJsonAs(x, 200, node)
END SendJson;

PROCEDURE SendHtml*(x: Request; page: STRING);
BEGIN
  Send(x, 200, HtmlType, page)
END SendHtml;

(* name "": the message has no archive name. *)

PROCEDURE Damaged*(x: Request; name: STRING);

  VAR
    msg: STRING;

BEGIN
  msg := "Repository archive";
  IF name # "" THEN
    msg := msg + " '" + name + ".zip'"
  END;
  Fail(x, 500, msg +
    " is damaged; the administrator must restore it.")
END Damaged;

(* what goes to the log only: it may name paths of the
   server. *)

PROCEDURE Internal*(x: Request; what: STRING);

  VAR
    line: STRING;

BEGIN
  line := "Error handling request " + Http.ReqMethod(x.r) + " "
    + Http.ReqPath(x.r) + ": " + what + 0AX;
  Os.WriteStderr(line);
  Fail(x, 500, "Internal server error (see the server log)")
END Internal;

(* The answer to an error of an archive or a file. *)

PROCEDURE Broken*(x: Request; err: GO.Error);
BEGIN
  IF Sidx.IsBadZip(err) THEN
    Damaged(x, "")
  ELSE
    Internal(x, GO.Text(err))
  END
END Broken;

(* s is one or more digits; v is their value, the largest
   integer if it is beyond the range. *)

PROCEDURE Number*(s: STRING; VAR v: INTEGER): BOOLEAN;

  VAR
    i: INTEGER;
    ok: BOOLEAN;
    err: GO.Error;

BEGIN
  ok := s # "";
  i := 0;
  WHILE ok & (i < LEN(s)) DO
    ok := (s[i] >= "0") & (s[i] <= "9");
    INC(i)
  END;
  v := 0;
  IF ok THEN
    v := Strings.StrToInt(s, err);
    IF err # NIL THEN
      v := MaxInt
    END
  END;
  RETURN ok
END Number;

(* N of "Range: bytes=N-", the only form served; else -1. *)

PROCEDURE RangeStart(x: Request): INTEGER;

  VAR
    s: STRING;
    n: INTEGER;

BEGIN
  s := Http.ReqHeader(x.r, "Range");
  IF ~Strings.HasPrefix(s, "bytes=") OR ~Strings.HasSuffix(s, "-"
    ) OR ~Number(Strings.Slice(s, 6, LEN(s) - 1), n) THEN
    n := -1
  END;
  RETURN n
END RangeStart;

(* Send the closed temporary file t by blocks; attachment ""
   for none. ranged: a Range of the request is honoured. *)

PROCEDURE SendFile*(x: Request; t: Temp; ctype, attachment:
  STRING; ranged: BOOLEAN);

  VAR
    buf: Vcol.IoBuf;
    n, size, from, status: INTEGER;
    total: STRING;
    err, werr: GO.Error;

BEGIN
  size := 0;
  from := -1;
  t.f := Files.Open(t.name, err);
  IF err = NIL THEN
    Opened(t);
    size := Files.Size(t.f, err)
  END;
  IF (err = NIL) & ranged THEN
    Http.RespHeader(x.w, "Accept-Ranges", "bytes");
    from := RangeStart(x);
    IF (from >= 0) & (from < size) THEN
      err := Files.Seek(t.f, from)
    END
  END;
  total := Strings.IntToStr(size);
  IF err # NIL THEN
    Internal(x, GO.Text(err))
  ELSIF from >= size THEN
    Http.RespHeader(x.w, "Content-Range", "bytes */" + total);
    Fail(x, 416, "Range Not Satisfiable")
  ELSE
    status := 200;
    IF from >= 0 THEN
      status := 206;
      Http.RespHeader(x.w, "Content-Range", "bytes " + Strings.
        IntToStr(from) + "-" + Strings.IntToStr(size - 1) + "/"
        + total);
      size := size - from
    END;
    IF attachment # "" THEN
      Http.RespHeader(x.w, "Content-Disposition", Spage.Q(
        "attachment; filename=`") + attachment + Spage.Q("`"))
    END;
    Head(x, status, ctype, size);
    buf := Vcol.NewBuf();
    REPEAT
      Files.ReadBlock(t.f, buf.b, n, err);
      werr := NIL;
      IF n > 0 THEN
        werr := Http.RespWrite(x.w, buf.b, n)
      END
    UNTIL (err # NIL) OR (werr # NIL) OR (n = 0)
  END
END SendFile;

(* ---- request ---- *)

PROCEDURE HexDigit(c: CHAR): INTEGER;

  VAR
    n: INTEGER;

BEGIN
  n := -1;
  IF (c >= "0") & (c <= "9") THEN
    n := ORD(c) - ORD("0")
  ELSIF (c >= "a") & (c <= "f") THEN
    n := ORD(c) - ORD("a") + 10
  ELSIF (c >= "A") & (c <= "F") THEN
    n := ORD(c) - ORD("A") + 10
  END;
  RETURN n
END HexDigit;

(* A part of a query: "+" is a space, a bad "%" stays. *)

PROCEDURE Unquote(s: STRING): STRING;

  VAR
    sb: Strings.Builder;
    i, hi, lo: INTEGER;
    c: CHAR;

BEGIN
  sb := Strings.NewBuilder();
  i := 0;
  WHILE i < LEN(s) DO
    c := s[i];
    hi := -1;
    lo := -1;
    IF (c = "%") & (i + 2 < LEN(s)) THEN
      hi := HexDigit(s[i + 1]);
      lo := HexDigit(s[i + 2])
    END;
    IF (hi >= 0) & (lo >= 0) THEN
      c := CHR(hi * 16 + lo);
      INC(i, 2)
    ELSIF c = "+" THEN
      c := " "
    END;
    Strings.AddChar(sb, c);
    INC(i)
  END;
  RETURN Strings.Text(sb)
END Unquote;

(* The number of values of key in the query, the first one in
   value; a blank value does not count (as parse_qs). *)

PROCEDURE Query*(x: Request; key: STRING; VAR value: STRING):
  INTEGER;

  VAR
    pairs: Strings.List;
    pair: STRING;
    i, eq, n: INTEGER;

BEGIN
  value := "";
  n := 0;
  pairs := Strings.Split(Http.ReqRawQuery(x.r), "&");
  FOR i := 0 TO Strings.Count(pairs) - 1 DO
    pair := Strings.Item(pairs, i);
    eq := Strings.Find(pair, "=", 0);
    IF (eq >= 0) & (eq + 1 < LEN(pair)) & (Unquote(Strings.Slice(
      pair, 0, eq)) = key) THEN
      IF n = 0 THEN
        value := Unquote(Strings.Slice(pair, eq + 1, LEN(pair)))
      END;
      INC(n)
    END
  END;
  RETURN n
END Query;

PROCEDURE NewRequest*(r: Http.InReq; w: Http.OutResp): Request;

  VAR
    x: Request;
    list: Strings.List;
    part: STRING;
    i: INTEGER;

BEGIN
  NEW(x);
  x.r := r;
  x.w := w;
  x.parts := Vcol.NewList();
  list := Strings.Split(Http.ReqPath(r), "/");
  FOR i := 0 TO Strings.Count(list) - 1 DO
    part := Strings.Item(list, i);
    IF part # "" THEN
      Vcol.ListAdd(x.parts, part)
    END
  END;
  RETURN x
END NewRequest;

(* Part i of the path, "" beyond the last one. *)

PROCEDURE Part*(x: Request; i: INTEGER): STRING;

  VAR
    s: STRING;

BEGIN
  s := "";
  IF i < Vcol.ListLen(x.parts) THEN
    s := Vcol.ListGet(x.parts, i)
  END;
  RETURN s
END Part;

(* The name and token of a Basic value; both "" if it is
   malformed. *)

PROCEDURE Basic(value: STRING; VAR name, token: STRING);

  VAR
    text: STRING;
    colon: INTEGER;
    err: GO.Error;

BEGIN
  name := "";
  token := "";
  text := Hash.FromBase64(value, err);
  IF (err = NIL) & Strings.ValidUtf8(text) THEN
    colon := Strings.Find(text, ":", 0);
    IF colon >= 0 THEN
      name := Strings.Slice(text, 0, colon);
      token := Strings.Slice(text, colon + 1, LEN(text))
    END
  END
END Basic;

(* TRUE if the request has the role need; else 401 or 403 is
   sent. The API takes Bearer only: a browser would send
   cached Basic credentials with a forged cross-site POST. *)

PROCEDURE Auth*(x: Request; need: STRING): BOOLEAN;

  VAR
    head, scheme, value, name, token: STRING;
    space: INTEGER;
    named, ok, res: BOOLEAN;

BEGIN
  head := Http.ReqHeader(x.r, "Authorization");
  space := Strings.Find(head, " ", 0);
  IF space < 0 THEN
    space := LEN(head)
  END;
  scheme := Strings.Lower(Strings.Slice(head, 0, space));
  value := Strings.TrimSpace(Strings.Slice(head, space + 1, LEN(
    head)));
  name := "";
  token := "";
  named := (scheme = "basic") & x.ui;
  IF scheme = "bearer" THEN
    token := value
  ELSIF named THEN
    Basic(value, name, token)
  END;
  ok := Sauth.Lookup(cfg.users, token, x.user, x.role);
  IF ok & named & ~Sauth.OpenMode(cfg.users) THEN
    ok := name = x.user
  END;
  res := ok & Sauth.RoleOk(x.role, need);
  IF ~ok THEN
    Fail(x, 401, "Unauthorized: invalid or missing token")
  ELSIF ~res THEN
    Fail(x, 403, "Forbidden: '" + need + "' role required")
  END;
  RETURN res
END Auth;

(* Writing to the disk of dir failed for want of need bytes:
   507; else as Broken. *)

PROCEDURE WriteFailed*(x: Request; dir: STRING; need: INTEGER;
  err: GO.Error);

  VAR
    free: INTEGER;
    ferr: GO.Error;

BEGIN
  free := Files.FreeSpace(dir, ferr);
  IF (ferr = NIL) & (free < need) THEN
    Fail(x, 507, "No space left on the server")
  ELSE
    Broken(x, err)
  END
END WriteFailed;

(* Copy the body of size bytes to t; FALSE: it came short.
   durable: it is on the disk at the end. err: the file cannot
   be written. *)

PROCEDURE CopyBody(x: Request; size: INTEGER; t: Temp; durable:
  BOOLEAN; VAR err: GO.Error): BOOLEAN;

  VAR
    buf: Vcol.IoBuf;
    n, total: INTEGER;
    rerr: GO.Error;

BEGIN
  err := NIL;
  rerr := NIL;
  total := 0;
  buf := Vcol.NewBuf();
  REPEAT
    rerr := Http.ReqRead(x.r, buf.b, n);
    IF n > 0 THEN
      total := total + n;
      err := Files.WriteBlock(t.f, buf.b, n)
    END
  UNTIL (rerr # NIL) OR (err # NIL) OR (n = 0);
  IF (err = NIL) & durable THEN
    err := Files.Sync(t.f)
  END;
  IF err = NIL THEN
    err := CloseTemp(t)
  END;
  RETURN (rerr = NIL) & (total = size)
END CopyBody;

(* The body, at most limit bytes, in a closed temporary file
   of size bytes; NIL: the answer is already sent. dir: where
   the file is made and synced, "" the private folder. *)

PROCEDURE ReadBodyIn*(x: Request; dir: STRING; limit: INTEGER;
  VAR size: INTEGER): Temp;

  VAR
    t: Temp;
    whole: BOOLEAN;
    err: GO.Error;

BEGIN
  t := NIL;
  size := Http.ReqLength(x.r);
  IF size < 0 THEN
    Fail(x, 411, "Length Required")
  ELSIF size > limit THEN
    Fail(x, 413, "Payload too large (max " + Strings.IntToStr(
      limit) + " bytes)")
  ELSE
    t := NewTempIn(dir, err);
    whole := TRUE;
    IF err = NIL THEN
      whole := CopyBody(x, size, t, dir # "", err)
    END;
    IF (err # NIL) & (dir # "") THEN
      WriteFailed(x, dir, size, err)
    ELSIF err # NIL THEN
      Internal(x, GO.Text(err))
    ELSIF ~whole THEN
      Fail(x, 400, "Request body is shorter than Content-Length")
    END;
    IF (err # NIL) OR ~whole THEN
      DropTemp(t);
      t := NIL
    END
  END;
  RETURN t
END ReadBodyIn;

PROCEDURE ReadBody*(x: Request; limit: INTEGER; VAR size: INTEGER
  ): Temp;
  RETURN ReadBodyIn(x, "", limit, size)
END ReadBody;

PROCEDURE ZipPath*(repo: STRING): STRING;
  RETURN Files.Join(cfg.storage, repo + ".zip")
END ZipPath;

END Sreq.
