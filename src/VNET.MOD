MODULE Vnet;

(* HTTP client with retries, pack splitting, negotiation and
   parallel batch object fetch. *)

IMPORT Arc, Files, GO, Http, Json, Os, Strings, Sync, Time, Vcfg
  , Vcol, Vpack, Vprog, Vsig, Vstore, Vvalid;

CONST
  Retries* = 3;
  AskBatch* = 100000;
  FetchBatch* = 1000;
  (* of one push pack: a broken upload is sent again *)
  PackMb = 8;
  Mb = 1048576;
  MaxStreams* = Vprog.Slots;
  DefaultStreams = 6;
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
  FetchJob = POINTER TO FetchJobDesc;
  FetchJobDesc = RECORD
    sha: STRING;
    idx: INTEGER;
    corrupt: BOOLEAN;
    err: GO.Error
  END;
  FetchCtx = POINTER TO FetchCtxDesc;
  FetchCtxDesc = RECORD
    r: Arc.Reader;
    wantList: Vcol.StrList;
    idxMap: Vcol.Map;
    jobs, results: GO.Chan;
    aborted: BOOLEAN;
    mu: GO.Mutex
  END;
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

PROCEDURE ReadRespBody(resp: Http.Response; VAR err: GO.Error):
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

PROCEDURE StreamRespFile(resp: Http.Response; outFile: Files.File
  ; VAR err: GO.Error);

  VAR
    cl, got, n: INTEGER;
    buf: Vcol.IoBuf;
    cerr: GO.Error;

BEGIN
  err := Files.Seek(outFile, 0);
  IF err = NIL THEN
    err := Files.Truncate(outFile, 0)
  END;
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

PROCEDURE HttpRead*(req: Http.Request; timeoutMs: INTEGER;
  outFile: Files.File; VAR status: INTEGER; VAR body: STRING;
  VAR err: GO.Error);

  VAR
    resp: Http.Response;

BEGIN
  status := 0;
  body := "";
  resp := Http.Do(req, timeoutMs, err);
  IF err = NIL THEN
    status := Http.Status(resp);
    IF (outFile # NIL) & (status < 400) THEN
      StreamRespFile(resp, outFile, err)
    ELSE
      body := ReadRespBody(resp, err)
    END
  END
END HttpRead;

(* Worth another try: the network or a busy server. *)

PROCEDURE IsTransient*(status: INTEGER; err: GO.Error): BOOLEAN;
BEGIN
  RETURN (status = 502) OR (status = 503) OR (status = 504) OR ((
    err # NIL) & (Http.IsNetwork(err) OR Http.IsTimeout(err)))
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

(* The pause before the try after attempt. *)

PROCEDURE RetryMs(attempt: INTEGER): INTEGER;
  RETURN LSL(1, attempt) * 1000
END RetryMs;

PROCEDURE RetryNote(attempt, status: INTEGER; err: GO.Error);

  VAR
    msg: STRING;

BEGIN
  IF err # NIL THEN
    msg := NetworkReason(err)
  ELSE
    msg := "HTTP " + Strings.IntToStr(status)
  END;
  Vprog.Clear();
  Vstore.PrintLn("Network error (" + msg + "); retry " + Strings.
    IntToStr(attempt) + "/" + Strings.IntToStr(Retries - 1) +
    "...")
END RetryNote;

PROCEDURE RetrySleep(attempt, status: INTEGER; err: GO.Error);
BEGIN
  RetryNote(attempt, status, err);
  Time.Sleep(RetryMs(attempt))
END RetrySleep;

PROCEDURE Get*(url: STRING; timeoutMs: INTEGER; outFile: Files.
  File; VAR status: INTEGER; VAR body: STRING; VAR err: GO.Error)
  ;

  VAR
    attempt: INTEGER;
    req: Http.Request;
    done: BOOLEAN;

BEGIN
  IF timeoutMs <= 0 THEN
    timeoutMs := 60000
  END;
  attempt := 1;
  done := FALSE;
  WHILE ~done DO
    status := 0;
    body := "";
    err := NIL;
    req := MakeRequest("GET", url, "", err);
    IF err = NIL THEN
      HttpRead(req, timeoutMs, outFile, status, body, err)
    END;
    IF (attempt >= Retries) OR ~IsTransient(status, err) THEN
      done := TRUE
    ELSE
      RetrySleep(attempt, status, err);
      INC(attempt)
    END
  END
END Get;

PROCEDURE Post*(url, data, ctype: STRING; outFile: Files.File;
  VAR status: INTEGER; VAR body: STRING; VAR err: GO.Error);

  VAR
    attempt: INTEGER;
    req: Http.Request;
    done: BOOLEAN;

BEGIN
  attempt := 1;
  done := FALSE;
  WHILE ~done DO
    status := 0;
    body := "";
    err := NIL;
    req := MakeRequest("POST", url, data, err);
    IF err = NIL THEN
      Http.SetHeader(req, "Content-Type", ctype);
      HttpRead(req, 300000, outFile, status, body, err)
    END;
    IF (attempt >= Retries) OR ~IsTransient(status, err) THEN
      done := TRUE
    ELSE
      RetrySleep(attempt, status, err);
      INC(attempt)
    END
  END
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

PROCEDURE Quit(quit: Sync.AtomicBool): BOOLEAN;
  RETURN Sync.LoadBool(quit)
END Quit;

(* One try of PostFile. *)

PROCEDURE SendFile(url, filePath, ctype: STRING; progress: Http.
  Progress; VAR status: INTEGER; VAR body: STRING; VAR err: GO.
  Error);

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
      Http.SetProgress(req, progress);
      HttpRead(req, UploadMs(filePath), NIL, status, body, err)
    END
  END
END SendFile;

(* POST a file with the retries of Post. progress and slot
   name the part of the bar this upload draws. When quit is
   set, no new try starts and the wait between tries ends;
   status is then 0 if nothing was sent. *)

PROCEDURE PostFile*(url, filePath, ctype: STRING; progress: Http.
  Progress; slot: INTEGER; quit: Sync.AtomicBool; VAR status:
  INTEGER; VAR body: STRING; VAR err: GO.Error);

  VAR
    attempt, waited: INTEGER;
    done: BOOLEAN;

BEGIN
  status := 0;
  body := "";
  err := NIL;
  attempt := 1;
  done := Quit(quit);
  WHILE ~done DO
    SendFile(url, filePath, ctype, progress, status, body, err);
    IF (attempt >= Retries) OR ~IsTransient(status, err) OR Quit(
      quit) THEN
      done := TRUE
    ELSE
      Vprog.ResetSlot(slot);
      RetryNote(attempt, status, err);
      waited := 0;
      WHILE (waited < RetryMs(attempt)) & ~Quit(quit) DO
        Time.Sleep(50);
        waited := waited + 50
      END;
      INC(attempt);
      done := Quit(quit)
    END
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

PROCEDURE StorePacked*(sha: STRING; r: Arc.Reader; entryIdx:
  INTEGER; VAR corrupt: BOOLEAN; VAR err: GO.Error);

  VAR
    tmp, dst, msg: STRING;
    chkF: Files.File;
    ierr, derr: GO.Error;

BEGIN
  corrupt := FALSE;
  tmp := "";
  err := Files.MakeDirAll(Vstore.ObjectsDir);
  IF err = NIL THEN
    tmp := Vcol.Cat(Vstore.ObjectsDir, "/.in.") + Vstore.NextTag(
      ) + ".tmp";
    err := Arc.Extract(r, entryIdx, tmp);
    IF err # NIL THEN
      msg := GO.Text(err);
      IF Strings.Contains(msg, "zip:") OR Strings.Contains(msg,
        "flate:") OR Strings.Contains(msg, "EOF") THEN
        corrupt := TRUE;
        err := NIL
      END
    ELSE
      Vprog.Received(Arc.Size(r, entryIdx));
      chkF := Files.Open(tmp, err);
      IF err = NIL THEN
        IF ~Vvalid.StreamOk(sha, chkF) THEN
          corrupt := TRUE
        END;
        ierr := Files.Close(chkF)
      END
    END
  END;
  IF (err = NIL) & ~corrupt THEN
    dst := Vstore.ObjPath(sha);
    IF ~Files.Exists(dst) THEN
      err := Files.MakeDirAll(Files.Dir(dst));
      IF err = NIL THEN
        Vstore.MarkUnsynced(dst);
        err := Vstore.Rename(tmp, dst);
        IF (err # NIL) & Files.Exists(dst) THEN
          err := NIL
        END
      END
    END
  END;
  IF (tmp # "") & Files.Exists(tmp) THEN
    derr := Files.Remove(tmp)
  END
END StorePacked;

PROCEDURE FetchAborted(ctx: FetchCtx): BOOLEAN;

  VAR
    stop: BOOLEAN;

BEGIN
  GO.Lock(ctx.mu);
  stop := ctx.aborted;
  GO.Unlock(ctx.mu);
  RETURN stop
END FetchAborted;

PROCEDURE SetFetchAborted(ctx: FetchCtx);
BEGIN
  GO.Lock(ctx.mu);
  ctx.aborted := TRUE;
  GO.Unlock(ctx.mu)
END SetFetchAborted;

PROCEDURE FetchFeeder(ctx: FetchCtx);

  VAR
    i, n, idx: INTEGER;
    sha: STRING;
    job: FetchJob;
    ok: BOOLEAN;

BEGIN
  n := Vcol.ListLen(ctx.wantList);
  i := 0;
  WHILE (i < n) & ~FetchAborted(ctx) & ~Vsig.Stopped() DO
    sha := Vcol.ListGet(ctx.wantList, i);
    ok := Vcol.GetInt(ctx.idxMap, sha, idx);
    NEW(job);
    job.sha := sha;
    job.idx := idx;
    GO.Send(ctx.jobs, job);
    INC(i)
  END;
  GO.Close(ctx.jobs)
END FetchFeeder;

PROCEDURE FetchWorker(ctx: FetchCtx);

  VAR
    job: FetchJob;

BEGIN
  WHILE GO.Receive(ctx.jobs, job) DO
    IF ~FetchAborted(ctx) & ~Vsig.Stopped() THEN
      StorePacked(job.sha, ctx.r, job.idx, job.corrupt, job.err);
      Vprog.Add();
      GO.Send(ctx.results, job)
    END
  END;
  job := NIL;
  GO.Send(ctx.results, job)
END FetchWorker;

PROCEDURE FetchBatchRun(remote: STRING; batch: Vcol.StrList; part
  : STRING; VAR status: INTEGER; VAR respBody: STRING; VAR err:
  GO.Error): INTEGER;

  VAR
    obj: Json.Node;
    tmpF: Files.File;
    tmpPath, name, sha: STRING;
    cerr, derr: GO.Error;
    i, nWant, gotCnt, nw, doneCnt: INTEGER;
    r: Arc.Reader;
    wantMap, idxMap: Vcol.Map;
    gotList: Vcol.StrList;
    ctx: FetchCtx;
    job: FetchJob;
    ok, badCorrupt: BOOLEAN;
    badSha: STRING;
    badErr: GO.Error;

BEGIN
  status := 0;
  respBody := "";
  gotCnt := 0;
  obj := Json.NewObj();
  Json.Set(obj, "objects", BuildShaArray(batch, 0, Vcol.ListLen(
    batch)));
  tmpF := Files.TempFile(Vstore.VcsDir, "fetch-*.tmp", err);
  IF err # NIL THEN
    Vstore.Fail("Error: " + Vstore.FormatErr(err))
  END;
  tmpPath := Files.Name(tmpF);
  Vprog.Open("download" + part, 0, "B");
  Post(remote + "/fetch", Json.Text(obj, {1}), "application/json"
    , tmpF, status, respBody, err);
  Vprog.Close;
  cerr := Files.Close(tmpF);
  IF (err # NIL) OR (status >= 400) THEN
    derr := Files.Remove(tmpPath)
  ELSE
    r := Arc.Open(tmpPath, err);
    IF err # NIL THEN
      derr := Files.Remove(tmpPath);
      Vprog.Clear();
      Vstore.Fail(Vcol.Cat("Error: server returned invalid ",
        "archive. HEAD not updated."))
    END;
    Vsig.EnterPool;
    wantMap := Vcol.NewMap();
    nWant := Vcol.ListLen(batch);
    FOR i := 0 TO nWant - 1 DO
      Vcol.PutSet(wantMap, Vcol.ListGet(batch, i))
    END;
    idxMap := Vcol.NewMap();
    gotList := Vcol.NewList();
    FOR i := 0 TO Arc.Count(r) - 1 DO
      name := Arc.Name(r, i);
      IF Strings.HasPrefix(name, "objects/") THEN
        sha := Strings.Slice(name, 8, LEN(name));
        IF Vcol.Has(wantMap, sha) & ~Vcol.Has(idxMap, sha) THEN
          Vcol.PutInt(idxMap, sha, i);
          Vcol.ListAdd(gotList, sha)
        END
      END
    END;
    gotCnt := Vcol.ListLen(gotList);
    badCorrupt := FALSE;
    badErr := NIL;
    IF gotCnt > 0 THEN
      NEW(ctx);
      ctx.r := r;
      ctx.wantList := gotList;
      ctx.idxMap := idxMap;
      nw := Vstore.Workers;
      IF gotCnt < nw THEN
        nw := gotCnt
      END;
      GO.Open(ctx.jobs, nw * 2);
      GO.Open(ctx.results, nw * 2);
      Vprog.Open("checking objects" + part, gotCnt, "obj");
      FOR i := 1 TO nw DO
        GO.Spawn1(FetchWorker, ctx)
      END;
      GO.Spawn1(FetchFeeder, ctx);
      doneCnt := 0;
      WHILE doneCnt < nw DO
        ok := GO.Receive(ctx.results, job);
        IF job = NIL THEN
          INC(doneCnt)
        ELSIF job.corrupt THEN
          IF ~badCorrupt & (badErr = NIL) THEN
            badCorrupt := TRUE;
            badSha := job.sha
          END;
          SetFetchAborted(ctx)
        ELSIF job.err # NIL THEN
          IF ~badCorrupt & (badErr = NIL) THEN
            badErr := job.err
          END;
          SetFetchAborted(ctx)
        END
      END;
      Vprog.Close
    END;
    cerr := Arc.CloseReader(r);
    derr := Files.Remove(tmpPath);
    Vsig.LeavePool;
    IF Vsig.Stopped() THEN
      Vsig.AbortIfStopped
    ELSIF badCorrupt THEN
      Vprog.Clear();
      Vstore.Fail("Error: object " + Strings.Slice(badSha, 0, 12
        ) + " from the server is damaged. HEAD not updated.")
    ELSIF badErr # NIL THEN
      Vstore.Fail("Error: " + Vstore.FormatErr(badErr))
    END
  END;
  RETURN gotCnt
END FetchBatchRun;

PROCEDURE FetchObjects*(remote: STRING; wanted: Vcol.StrList;
  VAR status: INTEGER; VAR respBody: STRING; VAR err: GO.Error);

  VAR
    valid: Vcol.StrList;
    seen: Vcol.Map;
    i, j, n, endIdx, nBatches, bIdx, lost, got: INTEGER;
    s, of, part: STRING;
    batch: Vcol.StrList;

BEGIN
  status := 200;
  respBody := "";
  err := NIL;
  valid := Vcol.NewList();
  seen := Vcol.NewMap();
  FOR i := 0 TO Vcol.ListLen(wanted) - 1 DO
    s := Vcol.ListGet(wanted, i);
    IF Vvalid.IsSha(s) & ~Vcol.Has(seen, s) THEN
      Vcol.PutSet(seen, s);
      Vcol.ListAdd(valid, s)
    END
  END;
  n := Vcol.ListLen(valid);
  nBatches := (n + FetchBatch - 1) DIV FetchBatch;
  lost := 0;
  bIdx := 0;
  i := 0;
  WHILE (i < n) & (err = NIL) & (status < 400) DO
    INC(bIdx);
    endIdx := i + FetchBatch;
    IF endIdx > n THEN
      endIdx := n
    END;
    batch := Vcol.NewList();
    FOR j := i TO endIdx - 1 DO
      Vcol.ListAdd(batch, Vcol.ListGet(valid, j))
    END;
    IF nBatches > 1 THEN
      of := Strings.IntToStr(bIdx) + "/" + Strings.IntToStr(
        nBatches);
      part := " " + of
    ELSE
      of := "";
      part := ""
    END;
    got := FetchBatchRun(remote, batch, part, status, respBody,
      err);
    IF (err = NIL) & (status < 400) THEN
      lost := lost + (Vcol.ListLen(batch) - got);
      IF (of # "") & ~Vprog.Shown() THEN
        Vstore.PrintLn("  batch " + of + " fetched")
      END
    END;
    i := endIdx
  END;
  IF (err = NIL) & (status < 400) & (lost > 0) THEN
    Vstore.Fail("Error: " + Strings.IntToStr(lost) +
      " objects missing after fetch. HEAD not updated.")
  END
END FetchObjects;

END Vnet.
