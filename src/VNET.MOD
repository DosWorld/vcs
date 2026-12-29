MODULE Vnet;

(* HTTP client with retries, pack splitting and
   negotiation. *)

IMPORT Files, GO, Http, Json, Os, Strings, Sync, Time, Vcfg, Vcol
  , Vpack, Vprog, Vstore, Vvalid;

CONST
  (* tries without patience: before the first good answer, and
     of a stream while others run *)
  Retries* = 3;
  MaxPauseS = 30;
  DefaultPatienceS = 300;
  MaxPatienceS = 3600;
  AskBatch* = 100000;
  (* a status: the answer came, its file was not written *)
  DiskError* = -1;
  (* of one push pack: a broken upload is sent again *)
  PackMb = 8;
  Mb = 1048576;
  MaxStreams* = Vprog.Slots;
  DefaultStreams = 8;
  AnswerMs = 300000;
  (* the server ends a request after 6 hours *)
  MaxUploadMs = 21600000;

TYPE
  PackNode = POINTER TO PackNodeDesc;
  PackNodeDesc = RECORD
    objs: Vcol.StrList;
    next: PackNode
  END;
  PackList* = POINTER TO PackListDesc;
  PackListDesc* = RECORD
    head, tail, cur: PackNode;
    curIdx, len*: INTEGER
  END;
  (* the tries of the requests of one stream or command; over:
     given up for good, not only for the streams that run
     besides *)
  Tries* = POINTER TO TriesDesc;
  TriesDesc = RECORD
    quit: Sync.AtomicBool;
    alive: Sync.AtomicInt;
    (* failed tries in a row; pauses and their seconds since
       kept progress; the count of progress seen *)
    fails, step, spent, seen: INTEGER;
    over*: BOOLEAN
  END;

VAR
  (* the server has given a good answer *)
  connected: Sync.AtomicBool;
  (* counts what need not be sent again *)
  kept: Sync.AtomicInt;
  (* The number in the environment variable name; FALSE if it
   is unset or no number. *)

PROCEDURE EnvInt(name: STRING; VAR n: INTEGER): BOOLEAN;

  VAR
    s: STRING;
    ok: BOOLEAN;
    err: GO.Error;

BEGIN
  s := Os.Getenv(name);
  ok := s # "";
  IF ok THEN
    n := Strings.StrToInt(s, err);
    ok := err = NIL
  END;
  RETURN ok
END EnvInt;

(* Parallel uploads of a push: VCS_STREAMS, 1..16. *)

PROCEDURE Streams*(): INTEGER;

  VAR
    n: INTEGER;

BEGIN
  IF ~EnvInt("VCS_STREAMS", n) OR (n < 1) OR (n > MaxStreams)
    THEN
    n := DefaultStreams
  END;
  RETURN n
END Streams;

(* The most seconds of pauses without progress:
   VCS_PATIENCE, 0..3600. *)

PROCEDURE Patience(): INTEGER;

  VAR
    n: INTEGER;

BEGIN
  IF ~EnvInt("VCS_PATIENCE", n) OR (n < 0) OR (n > MaxPatienceS)
    THEN
    n := DefaultPatienceS
  END;
  RETURN n
END Patience;

(* VCS_PACK_MB if set, else a share of total for each
   stream, from 1 to 8 MB. *)

PROCEDURE PackBytes(total: INTEGER): INTEGER;

  VAR
    mb, res: INTEGER;

BEGIN
  IF EnvInt("VCS_PACK_MB", mb) THEN
    res := mb * Mb
  ELSE
    res := total DIV Streams();
    IF res < Mb THEN
      res := Mb
    ELSIF res > PackMb * Mb THEN
      res := PackMb * Mb
    END
  END;
  RETURN res
END PackBytes;

PROCEDURE MakeRequest*(method, url, body: STRING; VAR err: GO.
  Error): Http.Request;

  VAR
    req: Http.Request;
    tok: STRING;

BEGIN
  req := Http.NewRequest(method, url, err);
  IF err = NIL THEN
    tok := Vcfg.Token(url);
    IF tok # "" THEN
      Http.SetHeader(req, "Authorization", "Bearer " + tok)
    END;
    IF body # "" THEN
      Http.BodyString(req, body)
    END
  END;
  RETURN req
END MakeRequest;

PROCEDURE ReadRespBody*(resp: Http.Response; VAR err: GO.Error):
  STRING;

  VAR
    buf: Vcol.IoBuf;
    sb: Strings.Builder;
    n: INTEGER;
    cerr: GO.Error;

BEGIN
  buf := Vcol.NewBuf();
  sb := Strings.NewBuilder();
  REPEAT
    err := Http.ReadBlock(resp, buf.b, n);
    IF (err = NIL) & (n > 0) THEN
      Strings.Add(sb, Strings.FromBytes(buf.b, n))
    END
  UNTIL (err # NIL) OR (n = 0);
  cerr := Http.Close(resp);
  RETURN Strings.Text(sb)
END ReadRespBody;

(* disk: err comes from outFile, not from the network. *)

PROCEDURE StreamRespFile(resp: Http.Response; outFile: Files.File
  ; VAR disk: BOOLEAN; VAR err: GO.Error);

  VAR
    cl, got, n: INTEGER;
    buf: Vcol.IoBuf;
    cerr: GO.Error;

BEGIN
  err := Files.Seek(outFile, 0);
  IF err = NIL THEN
    err := Files.Truncate(outFile, 0)
  END;
  disk := err # NIL;
  IF err = NIL THEN
    cl := Http.Length(resp);
    IF cl < 0 THEN
      cl := 0
    END;
    Vprog.Expect(cl);
    got := 0;
    buf := Vcol.NewBuf();
    REPEAT
      err := Http.ReadBlock(resp, buf.b, n);
      IF (err = NIL) & (n > 0) THEN
        err := Files.WriteBlock(outFile, buf.b, n);
        disk := err # NIL;
        IF err = NIL THEN
          Vprog.Received(n);
          got := got + n
        END
      END
    UNTIL (err # NIL) OR (n = 0);
    IF err # NIL THEN
      Vprog.Received(-got)
    END
  END;
  cerr := Http.Close(resp)
END StreamRespFile;

(* Something arrived that need not be sent again. *)

PROCEDURE Keep;

  VAR
    n: INTEGER;

BEGIN
  Sync.StoreBool(connected, TRUE);
  n := Sync.AddInt(kept, 1)
END Keep;

PROCEDURE HttpRead*(req: Http.Request; timeoutMs: INTEGER;
  outFile: Files.File; VAR status: INTEGER; VAR body: STRING;
  VAR err: GO.Error);

  VAR
    resp: Http.Response;
    disk: BOOLEAN;

BEGIN
  status := 0;
  body := "";
  resp := Http.Do(req, timeoutMs, err);
  IF err = NIL THEN
    status := Http.Status(resp);
    IF (outFile # NIL) & (status < 400) THEN
      StreamRespFile(resp, outFile, disk, err);
      IF disk THEN
        status := DiskError
      END
    ELSE
      body := ReadRespBody(resp, err)
    END;
    IF (err = NIL) & (status >= 200) & (status < 400) THEN
      Keep
    END
  END
END HttpRead;

(* Worth another try: the network or a busy server, not a
   full disk here. *)

PROCEDURE IsTransient*(status: INTEGER; err: GO.Error): BOOLEAN;
BEGIN
  RETURN (status = 502) OR (status = 503) OR (status = 504) OR ((
    status # DiskError) & (err # NIL) & (Http.IsNetwork(err) OR
    Http.IsTimeout(err)))
END IsTransient;

PROCEDURE NetworkReason*(err: GO.Error): STRING;

  VAR
    s: STRING;

BEGIN
  s := "";
  IF err # NIL THEN
    s := GO.Text(err);
    IF (s = "EOF") OR Strings.HasSuffix(s, ": EOF") THEN
      s := Vcol.Cat("server closed the connection ",
        "(check the server log)")
    END
  END;
  RETURN s
END NetworkReason;

(* quit may be NIL: nothing to quit. *)

PROCEDURE Quit(quit: Sync.AtomicBool): BOOLEAN;
  RETURN (quit # NIL) & Sync.LoadBool(quit)
END Quit;

(* Say why and when, then wait; quit ends the wait. *)

PROCEDURE Pause(sec, status: INTEGER; err: GO.Error; quit: Sync.
  AtomicBool);

  VAR
    waited: INTEGER;
    msg: STRING;

BEGIN
  IF err # NIL THEN
    msg := NetworkReason(err)
  ELSE
    msg := "HTTP " + Strings.IntToStr(status)
  END;
  Vprog.Clear();
  Vcol.PrintLn("Network error (" + msg + "); next try in " +
    Strings.IntToStr(sec) + " s");
  waited := 0;
  WHILE (waited < sec * 1000) & ~Quit(quit) DO
    Time.Sleep(50);
    waited := waited + 50
  END
END Pause;

(* quit (or NIL) ends the tries; alive (or NIL) counts the
   streams running, this one included. *)

PROCEDURE NewTries*(quit: Sync.AtomicBool; alive: Sync.AtomicInt)
  : Tries;

  VAR
    t: Tries;

BEGIN
  NEW(t);
  t.quit := quit;
  t.alive := alive;
  t.fails := 0;
  t.step := 0;
  t.spent := 0;
  t.seen := Sync.LoadInt(kept);
  t.over := FALSE;
  RETURN t
END NewTries;

(* For the next request: the pauses made since the last kept
   progress stay. *)

PROCEDURE Renew*(t: Tries);
BEGIN
  t.fails := 0;
  t.over := FALSE
END Renew;

(* A part of a failed answer was kept: the request is not
   failing in a row. *)

PROCEDURE Gained*(t: Tries);
BEGIN
  Keep;
  t.fails := 0
END Gained;

(* The retry policy: after a try, pause and give TRUE if the
   request is to be tried again. Pauses of 1, 2, 4, 8, 16, 30,
   30... s since the last kept progress add up to at most the
   patience; before the first good answer of the server, and
   for a stream while others run, Retries tries. *)

PROCEDURE Again*(t: Tries; status: INTEGER; err: GO.Error):
  BOOLEAN;

  VAR
    sec, n: INTEGER;
    res, ok: BOOLEAN;

BEGIN
  res := FALSE;
  IF IsTransient(status, err) & ~Quit(t.quit) THEN
    n := Sync.LoadInt(kept);
    IF n # t.seen THEN
      t.seen := n;
      t.step := 0;
      t.spent := 0
    END;
    INC(t.fails);
    INC(t.step);
    IF (t.alive = NIL) OR (Sync.LoadInt(t.alive) <= 1) OR (t.
      fails < Retries) THEN
      sec := MaxPauseS;
      IF t.step <= 5 THEN
        sec := LSL(1, t.step - 1)
      END;
      IF Sync.LoadBool(connected) THEN
        ok := t.spent + sec <= Patience()
      ELSE
        ok := t.fails < Retries
      END;
      IF ok THEN
        t.spent := t.spent + sec;
        Pause(sec, status, err, t.quit);
        res := ~Quit(t.quit)
      ELSE
        t.over := TRUE
      END
    END
  END;
  RETURN res
END Again;

PROCEDURE Get*(url: STRING; timeoutMs: INTEGER; outFile: Files.
  File; VAR status: INTEGER; VAR body: STRING; VAR err: GO.Error)
  ;

  VAR
    req: Http.Request;
    t: Tries;

BEGIN
  IF timeoutMs <= 0 THEN
    timeoutMs := 60000
  END;
  t := NewTries(NIL, NIL);
  REPEAT
    status := 0;
    body := "";
    err := NIL;
    req := MakeRequest("GET", url, "", err);
    IF err = NIL THEN
      HttpRead(req, timeoutMs, outFile, status, body, err)
    END
  UNTIL ~Again(t, status, err)
END Get;

(* One try of a POST of data; cancel (or NIL) breaks it. *)

PROCEDURE PostOnce*(url, data, ctype: STRING; outFile: Files.File
  ; cancel: Http.Cancel; VAR status: INTEGER; VAR body: STRING;
  VAR err: GO.Error);

  VAR
    req: Http.Request;

BEGIN
  status := 0;
  body := "";
  err := NIL;
  req := MakeRequest("POST", url, data, err);
  IF err = NIL THEN
    Http.SetHeader(req, "Content-Type", ctype);
    Http.SetCancel(req, cancel);
    HttpRead(req, 300000, outFile, status, body, err)
  END
END PostOnce;

PROCEDURE Post*(url, data, ctype: STRING; outFile: Files.File;
  VAR status: INTEGER; VAR body: STRING; VAR err: GO.Error);

  VAR
    t: Tries;

BEGIN
  t := NewTries(NIL, NIL);
  REPEAT
    PostOnce(url, data, ctype, outFile, NIL, status, body, err)
  UNTIL ~Again(t, status, err)
END Post;

(* The wait for the answer starts with the upload, not after
   it: 1 ms for 4 bytes lets a link of 4 KB/s finish. *)

PROCEDURE UploadMs(filePath: STRING): INTEGER;

  VAR
    info: Files.Info;
    ms: INTEGER;

BEGIN
  ms := AnswerMs;
  IF Files.Stat(filePath, info) = NIL THEN
    ms := ms + info.Size DIV 4
  END;
  IF ms > MaxUploadMs THEN
    ms := MaxUploadMs
  END;
  RETURN ms
END UploadMs;

(* One try of PostFile. *)

PROCEDURE SendFile(url, filePath, ctype: STRING; slot: INTEGER;
  cancel: Http.Cancel; VAR status: INTEGER; VAR body: STRING;
  VAR err: GO.Error);

  VAR
    req: Http.Request;

BEGIN
  status := 0;
  body := "";
  err := NIL;
  req := MakeRequest("POST", url, "", err);
  IF err = NIL THEN
    err := Http.BodyFile(req, filePath);
    IF err = NIL THEN
      Http.SetHeader(req, "Content-Type", ctype);
      Http.SetProgressId(req, Vprog.SlotSent, slot);
      Http.SetCancel(req, cancel);
      HttpRead(req, UploadMs(filePath), NIL, status, body, err)
    END
  END
END SendFile;

(* POST a file with the tries of t. slot names the part of the
   bar this upload draws. When t's quit is set, no new try
   starts and the wait between tries ends; status is then 0 if
   nothing was sent. cancel breaks a running try. *)

PROCEDURE PostFile*(url, filePath, ctype: STRING; slot: INTEGER;
  t: Tries; cancel: Http.Cancel; VAR status: INTEGER; VAR body:
  STRING; VAR err: GO.Error);

  VAR
    again: BOOLEAN;

BEGIN
  status := 0;
  body := "";
  err := NIL;
  again := ~Quit(t.quit);
  WHILE again DO
    SendFile(url, filePath, ctype, slot, cancel, status, body,
      err);
    IF IsTransient(status, err) THEN
      Vprog.ResetSlot(slot)
    END;
    again := Again(t, status, err)
  END
END PostFile;

PROCEDURE ServerError*(status: INTEGER; body: STRING): STRING;

  VAR
    msg, detail: STRING;

BEGIN
  detail := Vstore.Plain(body);
  IF detail = "" THEN
    detail := "HTTP " + Strings.IntToStr(status)
  END;
  msg := "Server error (" + Strings.IntToStr(status) + "): " +
    detail;
  IF status = 401 THEN
    msg := msg + 0AX +
      "Hint: set VCS_TOKEN, or 'vcs token <token>' in a " +
      "working copy (it wins); clone: --token <token>."
  END;
  RETURN msg
END ServerError;

PROCEDURE AddPack(p: PackList; lst: Vcol.StrList);

  VAR
    nd: PackNode;

BEGIN
  NEW(nd);
  nd.objs := lst;
  IF p.head = NIL THEN
    p.head := nd;
    p.tail := nd
  ELSE
    p.tail.next := nd;
    p.tail := nd
  END;
  INC(p.len)
END AddPack;

PROCEDURE PackCount*(p: PackList): INTEGER;

  VAR
    n: INTEGER;

BEGIN
  n := 0;
  IF p # NIL THEN
    n := p.len
  END;
  RETURN n
END PackCount;

PROCEDURE PackAt*(p: PackList; i: INTEGER): Vcol.StrList;
BEGIN
  ASSERT((p # NIL) & (i >= 0) & (i < p.len));
  IF (p.cur = NIL) OR (i < p.curIdx) THEN
    p.cur := p.head;
    p.curIdx := 0
  END;
  WHILE p.curIdx < i DO
    p.cur := p.cur.next;
    INC(p.curIdx)
  END;
  RETURN p.cur.objs
END PackAt;

PROCEDURE Packs*(sizes: Vcol.Map): PackList;

  VAR
    out: PackList;
    cur: Vcol.StrList;
    c: Vcol.Cursor;
    size, limit, n, total: INTEGER;

BEGIN
  total := 0;
  IF (sizes # NIL) & Vcol.First(sizes, c) THEN
    REPEAT
      total := total + Vcol.CurInt(c)
    UNTIL ~Vcol.Next(c)
  END;
  NEW(out);
  cur := Vcol.NewList();
  AddPack(out, cur);
  size := 0;
  limit := PackBytes(total);
  IF (sizes # NIL) & Vcol.First(sizes, c) THEN
    REPEAT
      n := Vcol.CurInt(c);
      IF (Vcol.ListLen(cur) > 0) & (size + n > limit) THEN
        cur := Vcol.NewList();
        AddPack(out, cur);
        size := 0
      END;
      Vcol.ListAdd(cur, Vcol.CurKey(c));
      size := size + n
    UNTIL ~Vcol.Next(c)
  END;
  RETURN out
END Packs;

PROCEDURE JsonBadErr(jerr: GO.Error): GO.Error;

  VAR
    n: Json.Node;
    e: GO.Error;

BEGIN
  IF jerr # NIL THEN
    e := jerr
  ELSE
    n := Json.Parse("!", e)
  END;
  RETURN e
END JsonBadErr;

PROCEDURE RemoteInfo*(remote: STRING; objects: BOOLEAN; VAR head
  : STRING; VAR objs: Vcol.Map; VAR status: INTEGER; VAR respBody
  : STRING; VAR err: GO.Error);

  VAR
    q, s: STRING;
    n, arr: Json.Node;
    i: INTEGER;
    ok: BOOLEAN;
    jerr: GO.Error;

BEGIN
  head := "";
  objs := NIL;
  respBody := "";
  IF objects THEN
    q := ""
  ELSE
    q := "?objects=0"
  END;
  Get(remote + "/info" + q, 60000, NIL, status, respBody, err);
  IF (err = NIL) & (status < 400) THEN
    n := Json.Parse(respBody, jerr);
    IF (jerr = NIL) & (status = 200) & (Json.Kind(n) = 5) & (Json
      .Kind(Json.Get(n, "head")) = 3) & (~objects OR (Json.Kind(
      Json.Get(n, "objects")) = 4)) THEN
      head := Json.Str(Json.Get(n, "head"), ok);
      IF objects THEN
        objs := Vcol.NewMap();
        arr := Json.Get(n, "objects");
        FOR i := 0 TO Json.Len(arr) - 1 DO
          s := Json.Str(Json.At(arr, i), ok);
          IF ok & Vvalid.IsSha(s) THEN
            Vcol.PutSet(objs, s)
          END
        END
      END
    ELSE
      err := JsonBadErr(jerr)
    END
  END
END RemoteInfo;

PROCEDURE LoadCommitForPack(ctx: Vpack.Ctx; sha: STRING; VAR
  treeSha, parentSha: STRING): BOOLEAN;

  VAR
    c: Vstore.Commit;
    ok: BOOLEAN;

BEGIN
  Vprog.Add();
  ok := Vstore.LoadCommit(sha, c);
  IF ok THEN
    treeSha := c.tree;
    parentSha := c.parent
  ELSE
    treeSha := "";
    parentSha := ""
  END;
  RETURN ok
END LoadCommitForPack;

PROCEDURE LoadTreeForPack(ctx: Vpack.Ctx; sha: STRING): Vcol.Map;
  RETURN Vstore.LoadTree(sha)
END LoadTreeForPack;

PROCEDURE BuildShaArray(names: Vcol.StrList; from, to: INTEGER):
  Json.Node;

  VAR
    arr: Json.Node;
    i: INTEGER;

BEGIN
  arr := Json.NewArr();
  FOR i := from TO to - 1 DO
    Json.Add(arr, Json.NewStr(Vcol.ListGet(names, i)))
  END;
  RETURN arr
END BuildShaArray;

PROCEDURE AskList(remote, op, key: STRING; lst: Vcol.StrList;
  VAR out: Vcol.StrList; VAR is404: BOOLEAN; VAR status: INTEGER
  ; VAR respBody: STRING; VAR err: GO.Error);

  VAR
    obj, n, arr: Json.Node;
    s: STRING;
    jerr: GO.Error;
    i: INTEGER;
    ok: BOOLEAN;

BEGIN
  out := NIL;
  is404 := FALSE;
  respBody := "";
  obj := Json.NewObj();
  Json.Set(obj, key, BuildShaArray(lst, 0, Vcol.ListLen(lst)));
  Post(remote + "/" + op, Json.Text(obj, {1}), "application/json"
    , NIL, status, respBody, err);
  IF err = NIL THEN
    IF status = 404 THEN
      is404 := TRUE
    ELSIF status = 200 THEN
      n := Json.Parse(respBody, jerr);
      IF (jerr = NIL) & (Json.Kind(n) = 5) THEN
        out := Vcol.NewList();
        IF op = "missing" THEN
          arr := Json.Get(n, "missing")
        ELSE
          arr := Json.Get(n, "objects")
        END;
        IF Json.Kind(arr) = 4 THEN
          FOR i := 0 TO Json.Len(arr) - 1 DO
            s := Json.Str(Json.At(arr, i), ok);
            IF ok & Vvalid.IsSha(s) THEN
              Vcol.ListAdd(out, s)
            END
          END
        END
      ELSE
        err := JsonBadErr(jerr)
      END
    END
  END
END AskList;

PROCEDURE AllObjectsExist(objs: Vcol.Map): BOOLEAN;

  VAR
    c: Vcol.Cursor;
    allOk: BOOLEAN;

BEGIN
  allOk := TRUE;
  Vprog.Open("checking objects", Vcol.MapLen(objs), "obj");
  IF Vcol.First(objs, c) THEN
    REPEAT
      IF ~Vstore.ObjectExists(Vcol.CurKey(c)) THEN
        allOk := FALSE
      END;
      Vprog.Add()
    UNTIL ~allOk OR ~Vcol.Next(c)
  END;
  Vprog.Close;
  RETURN allOk
END AllObjectsExist;

PROCEDURE ToPush*(remote, head, remoteHead: STRING; VAR missing:
  Vcol.StrList; VAR ok: BOOLEAN; VAR status: INTEGER; VAR
  respBody: STRING; VAR err: GO.Error);

  VAR
    have, objs, missMap, rObjs: Vcol.Map;
    names, slice, part: Vcol.StrList;
    base, rhead, sha: STRING;
    i, j, endIdx, nNames: INTEGER;
    is404, stop: BOOLEAN;
    c: Vcol.Cursor;

BEGIN
  missing := NIL;
  ok := FALSE;
  status := 0;
  respBody := "";
  err := NIL;
  have := Vcol.NewMap();
  IF (remoteHead # "") & Vstore.ObjectExists(remoteHead) THEN
    Vcol.PutSet(have, remoteHead)
  END;
  Vprog.Open("collecting commits", 0, "commits");
  Vpack.ObjectsSince(NIL, LoadCommitForPack, LoadTreeForPack,
    head, have, objs, base);
  Vprog.Close;
  IF AllObjectsExist(objs) THEN
    ok := TRUE;
    names := Vcol.SortedKeys(objs);
    missMap := Vcol.NewMap();
    nNames := Vcol.ListLen(names);
    IF nNames = 0 THEN
      status := 200;
      missing := Vcol.NewList()
    ELSE
      Vprog.Open("asking the server", 0, "");
      i := 0;
      stop := FALSE;
      WHILE (i < nNames) & ~stop & (err = NIL) DO
        endIdx := i + AskBatch;
        IF endIdx > nNames THEN
          endIdx := nNames
        END;
        slice := Vcol.NewList();
        FOR j := i TO endIdx - 1 DO
          Vcol.ListAdd(slice, Vcol.ListGet(names, j))
        END;
        AskList(remote, "missing", "objects", slice, part, is404
          , status, respBody, err);
        IF err = NIL THEN
          IF is404 THEN
            RemoteInfo(remote, TRUE, rhead, rObjs, status,
              respBody, err);
            IF (err = NIL) & (status = 200) & Vcol.First(objs, c
              ) THEN
              REPEAT
                sha := Vcol.CurKey(c);
                IF ~Vcol.Has(rObjs, sha) THEN
                  Vcol.PutSet(missMap, sha)
                END
              UNTIL ~Vcol.Next(c)
            END;
            stop := TRUE
          ELSIF status = 200 THEN
            FOR j := 0 TO Vcol.ListLen(part) - 1 DO
              sha := Vcol.ListGet(part, j);
              IF Vcol.Has(objs, sha) THEN
                Vcol.PutSet(missMap, sha)
              END
            END
          ELSE
            stop := TRUE
          END
        END;
        i := endIdx
      END;
      Vprog.Close;
      IF (err = NIL) & (status = 200) THEN
        missing := Vcol.SortedKeys(missMap)
      END
    END
  END
END ToPush;

PROCEDURE ToPull*(remote, head: STRING; VAR wanted: Vcol.StrList
  ; VAR status: INTEGER; VAR respBody: STRING; VAR err: GO.Error)
  ;

  VAR
    obj, n, arr: Json.Node;
    rhead, sha: STRING;
    wantMap, rObjs: Vcol.Map;
    ch: Vcol.StrList;
    ok: BOOLEAN;
    i: INTEGER;
    jerr: GO.Error;
    c: Vcol.Cursor;

BEGIN
  wanted := NIL;
  status := 0;
  respBody := "";
  err := NIL;
  Vprog.Open("asking the server", 0, "");
  ch := Vstore.Chain(Vstore.GetHead());
  obj := Json.NewObj();
  Json.Set(obj, "head", Json.NewStr(head));
  Json.Set(obj, "have", BuildShaArray(ch, 0, Vcol.ListLen(ch)));
  Post(remote + "/since", Json.Text(obj, {1}), "application/json"
    , NIL, status, respBody, err);
  wantMap := Vcol.NewMap();
  IF err = NIL THEN
    IF status = 404 THEN
      RemoteInfo(remote, TRUE, rhead, rObjs, status, respBody,
        err);
      IF (err = NIL) & (status = 200) & Vcol.First(rObjs, c) THEN
        REPEAT
          sha := Vcol.CurKey(c);
          IF ~Vstore.ObjectExists(sha) THEN
            Vcol.PutSet(wantMap, sha)
          END
        UNTIL ~Vcol.Next(c)
      END
    ELSIF status = 200 THEN
      n := Json.Parse(respBody, jerr);
      IF (jerr = NIL) & (Json.Kind(n) = 5) THEN
        arr := Json.Get(n, "objects");
        IF Json.Kind(arr) = 4 THEN
          FOR i := 0 TO Json.Len(arr) - 1 DO
            sha := Json.Str(Json.At(arr, i), ok);
            IF ok & Vvalid.IsSha(sha) & ~Vstore.ObjectExists(sha
              ) THEN
              Vcol.PutSet(wantMap, sha)
            END
          END
        END
      ELSE
        err := JsonBadErr(jerr)
      END
    END
  END;
  Vprog.Close;
  IF (err = NIL) & (status = 200) THEN
    wanted := Vcol.SortedKeys(wantMap)
  END
END ToPull;

BEGIN
  connected := Sync.NewAtomicBool(FALSE);
  kept := Sync.NewAtomicInt(0)
END Vnet.
