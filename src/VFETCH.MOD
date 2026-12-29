MODULE Vfetch;

(* Download of the objects of pull and clone. Up to 4 streams
   take batches from a queue, POST each to /fetch into a temp
   file and send it over a channel to the main thread, which
   checks and stores the objects. The channel holds one reply
   for each stream, so unstored files are few.

   The streams share only the record Run: the queue and the
   counts under its mutex, the atomic flags and cancel. Only
   the main thread calls Vstore.Fail, after every stream has
   sent its NIL and every temp file is gone. *)

IMPORT Arc, Files, GO, Http, Json, Strings, Sync, Time, Vcol,
  Vnet, Vprog, Vsig, Vstore, Vvalid;

CONST
  FetchBatch* = 250;
  MaxStreams = 4;

TYPE
  Batch = POINTER TO BatchDesc;
  BatchDesc = RECORD
    num: INTEGER;
    objs: Vcol.StrList;
    next: Batch
  END;
  (* the answer to one batch; path names its temp file, ""
     if there is none *)
  Reply = POINTER TO ReplyDesc;
  ReplyDesc = RECORD
    batch: Batch;
    path, body, failure: STRING;
    status: INTEGER;
    err: GO.Error
  END;
  Run = POINTER TO RunDesc;
  RunDesc = RECORD
    url: STRING;
    mu: GO.Mutex;
    quit, done: Sync.AtomicBool;
    (* set with quit: breaks the running requests *)
    cancel: Http.Cancel;
    queue: Batch;
    (* streams running, batches downloaded *)
    alive, fetched: INTEGER;
    replies: GO.Chan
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
    (* the bar counts bytes too *)
    bytes: BOOLEAN;
    aborted: BOOLEAN;
    mu: GO.Mutex
  END;
  (* Check the entry entryIdx against sha and put it into the
   store; bytes adds its size to the bar. *)

PROCEDURE StorePacked(sha: STRING; r: Arc.Reader; entryIdx:
  INTEGER; bytes: BOOLEAN; VAR corrupt: BOOLEAN; VAR err: GO.
  Error);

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
      IF bytes THEN
        Vprog.Received(Arc.Size(r, entryIdx))
      END;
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
        err := Vstore.MarkUnsynced(dst)
      END;
      IF err = NIL THEN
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
      StorePacked(job.sha, ctx.r, job.idx, ctx.bytes, job.corrupt
        , job.err);
      Vprog.Add();
      GO.Send(ctx.results, job)
    END
  END;
  job := NIL;
  GO.Send(ctx.results, job)
END FetchWorker;

(* Check and store the listed entries with a pool of
   workers; the result is why it failed, or "". *)

PROCEDURE StoreAll(ctx: FetchCtx): STRING;

  VAR
    i, n, nw, doneCnt: INTEGER;
    job: FetchJob;
    ok: BOOLEAN;
    res: STRING;

BEGIN
  res := "";
  n := Vcol.ListLen(ctx.wantList);
  nw := Vstore.Workers;
  IF n < nw THEN
    nw := n
  END;
  GO.Open(ctx.jobs, nw * 2);
  GO.Open(ctx.results, nw * 2);
  FOR i := 1 TO nw DO
    GO.Spawn1(FetchWorker, ctx)
  END;
  GO.Spawn1(FetchFeeder, ctx);
  doneCnt := 0;
  WHILE doneCnt < nw DO
    ok := GO.Receive(ctx.results, job);
    IF job = NIL THEN
      INC(doneCnt)
    ELSIF job.corrupt OR (job.err # NIL) THEN
      IF res = "" THEN
        IF job.corrupt THEN
          res := "Error: object " + Strings.Slice(job.sha, 0, 12
            ) + " from the server is damaged. HEAD not updated."
        ELSE
          res := "Error: " + Vstore.FormatErr(job.err)
        END
      END;
      SetFetchAborted(ctx)
    END
  END;
  RETURN res
END StoreAll;

(* Store the objects of a reply; got counts those of its
   batch that the archive holds. single: one batch is all,
   it has a bar of its own. The result is why it failed,
   or "". *)

PROCEDURE StoreReply(rep: Reply; single: BOOLEAN; VAR got:
  INTEGER): STRING;

  VAR
    i: INTEGER;
    name, sha, res: STRING;
    r: Arc.Reader;
    wantMap, idxMap: Vcol.Map;
    ctx: FetchCtx;
    err, cerr: GO.Error;

BEGIN
  got := 0;
  res := "";
  r := Arc.Open(rep.path, err);
  IF err # NIL THEN
    res := Vcol.Cat("Error: server returned invalid ",
      "archive. HEAD not updated.")
  ELSE
    wantMap := Vcol.NewMap();
    FOR i := 0 TO Vcol.ListLen(rep.batch.objs) - 1 DO
      Vcol.PutSet(wantMap, Vcol.ListGet(rep.batch.objs, i))
    END;
    idxMap := Vcol.NewMap();
    NEW(ctx);
    ctx.r := r;
    ctx.wantList := Vcol.NewList();
    ctx.idxMap := idxMap;
    ctx.bytes := single;
    FOR i := 0 TO Arc.Count(r) - 1 DO
      name := Arc.Name(r, i);
      IF Strings.HasPrefix(name, "objects/") THEN
        sha := Strings.Slice(name, 8, LEN(name));
        IF Vcol.Has(wantMap, sha) & ~Vcol.Has(idxMap, sha) THEN
          Vcol.PutInt(idxMap, sha, i);
          Vcol.ListAdd(ctx.wantList, sha)
        END
      END
    END;
    got := Vcol.ListLen(ctx.wantList);
    IF got > 0 THEN
      IF single THEN
        Vprog.Open("checking objects", got, "obj")
      END;
      res := StoreAll(ctx);
      IF single THEN
        Vprog.Close
      END
    END;
    cerr := Arc.CloseReader(r)
  END;
  RETURN res
END StoreReply;

PROCEDURE Quitting(run: Run): BOOLEAN;
  RETURN Sync.LoadBool(run.quit)
END Quitting;

PROCEDURE Stop(run: Run);
BEGIN
  Sync.StoreBool(run.quit, TRUE);
  Http.CancelNow(run.cancel)
END Stop;

(* Ends the requests on a stop signal: the main thread only
   waits for replies. *)

PROCEDURE Watch(run: Run);
BEGIN
  WHILE ~Sync.LoadBool(run.done) DO
    IF Vsig.Stopped() THEN
      Stop(run)
    END;
    Time.Sleep(10)
  END
END Watch;

PROCEDURE Failed(rep: Reply): BOOLEAN;
  RETURN (rep.failure # "") OR (rep.err # NIL) OR (rep.status >=
    400)
END Failed;

(* The next batch and the count of downloads so far; FALSE
   ends the calling stream. *)

PROCEDURE Take(run: Run; VAR batch: Batch; VAR fetched: INTEGER)
  : BOOLEAN;

  VAR
    ok: BOOLEAN;

BEGIN
  GO.Lock(run.mu);
  ok := (run.queue # NIL) & ~Quitting(run);
  IF ok THEN
    batch := run.queue;
    run.queue := batch.next;
    fetched := run.fetched
  ELSE
    DEC(run.alive)
  END;
  GO.Unlock(run.mu);
  RETURN ok
END Take;

(* POST /fetch for a batch into a temp file. *)

PROCEDURE Download(run: Run; batch: Batch): Reply;

  VAR
    rep: Reply;
    obj, arr: Json.Node;
    f: Files.File;
    i: INTEGER;
    err, cerr, derr: GO.Error;

BEGIN
  NEW(rep);
  rep.batch := batch;
  rep.path := "";
  rep.body := "";
  rep.failure := "";
  f := Files.TempFile(Vstore.VcsDir, "fetch-*.tmp", err);
  IF err # NIL THEN
    rep.failure := Vstore.FormatErr(err)
  ELSE
    rep.path := Files.Name(f);
    arr := Json.NewArr();
    FOR i := 0 TO Vcol.ListLen(batch.objs) - 1 DO
      Json.Add(arr, Json.NewStr(Vcol.ListGet(batch.objs, i)))
    END;
    obj := Json.NewObj();
    Json.Set(obj, "objects", arr);
    Vnet.PostTo(run.url, Json.Text(obj, {1}), "application/json"
      , f, run.quit, run.cancel, rep.status, rep.body, rep.err);
    cerr := Files.Close(f);
    IF rep.status = Vnet.DiskError THEN
      rep.failure := Vstore.FormatErr(rep.err)
    END;
    IF Failed(rep) THEN
      derr := Files.Remove(rep.path);
      rep.path := ""
    END
  END;
  RETURN rep
END Download;

(* What a stream does with a reply: send it or put the batch
   back, then go on or end. A transient failure while others
   run ends the stream. The last one tries again if a batch
   came through meanwhile: the server works, and the streams
   that left may have freed it. *)

PROCEDURE Settle(run: Run; rep: Reply; fetched: INTEGER; VAR send
  , stay: BOOLEAN);
BEGIN
  send := TRUE;
  stay := TRUE;
  GO.Lock(run.mu);
  IF ~Failed(rep) THEN
    INC(run.fetched)
  ELSE
    IF (rep.failure = "") & ~Quitting(run) & Vnet.IsTransient(rep
      .status, rep.err) & ((run.alive > 1) OR (run.fetched #
      fetched)) THEN
      rep.batch.next := run.queue;
      run.queue := rep.batch;
      send := FALSE;
      stay := run.alive = 1
    ELSE
      stay := FALSE
    END;
    IF ~stay THEN
      DEC(run.alive)
    END
  END;
  GO.Unlock(run.mu)
END Settle;

(* A stream; NIL is its last reply. *)

PROCEDURE Work(run: Run);

  VAR
    batch: Batch;
    rep: Reply;
    fetched: INTEGER;
    send, stay: BOOLEAN;

BEGIN
  stay := TRUE;
  WHILE stay & Take(run, batch, fetched) DO
    rep := Download(run, batch);
    Settle(run, rep, fetched, send, stay);
    IF send THEN
      GO.Send(run.replies, rep)
    END
  END;
  rep := NIL;
  GO.Send(run.replies, rep)
END Work;

(* The list cut into batches; count is their number. *)

PROCEDURE Batches(lst: Vcol.StrList; VAR count: INTEGER): Batch;

  VAR
    head, last, batch: Batch;
    i: INTEGER;

BEGIN
  head := NIL;
  count := 0;
  FOR i := 0 TO Vcol.ListLen(lst) - 1 DO
    IF i MOD FetchBatch = 0 THEN
      NEW(batch);
      INC(count);
      batch.num := count;
      batch.objs := Vcol.NewList();
      IF head = NIL THEN
        head := batch
      ELSE
        last.next := batch
      END;
      last := batch
    END;
    Vcol.ListAdd(last.objs, Vcol.ListGet(lst, i))
  END;
  RETURN head
END Batches;

(* Fetch the n objects of the queued batches. A failure of
   the server or the network is the result; other failures
   and a stop signal end the program here. *)

PROCEDURE Execute(remote: STRING; queue: Batch; count, n: INTEGER
  ; VAR status: INTEGER; VAR respBody: STRING; VAR err: GO.Error)
  ;

  VAR
    run: Run;
    rep: Reply;
    i, streams, ended, got, lost: INTEGER;
    single, down, ok: BOOLEAN;
    msg: STRING;
    derr: GO.Error;

BEGIN
  streams := Vnet.Streams();
  IF streams > MaxStreams THEN
    streams := MaxStreams
  END;
  IF streams > count THEN
    streams := count
  END;
  single := count = 1;
  NEW(run);
  run.url := remote + "/fetch";
  run.quit := Sync.NewAtomicBool(FALSE);
  run.done := Sync.NewAtomicBool(FALSE);
  run.cancel := Http.NewCancel();
  run.queue := queue;
  run.alive := streams;
  run.fetched := 0;
  GO.Open(run.replies, streams);
  msg := "";
  lost := 0;
  Vsig.EnterPool;
  down := single;
  IF single THEN
    Vprog.Open("download", 0, "B")
  ELSE
    Vprog.Open("fetch", n, "obj")
  END;
  GO.Spawn1(Watch, run);
  FOR i := 1 TO streams DO
    GO.Spawn1(Work, run)
  END;
  ended := 0;
  WHILE ended < streams DO
    ok := GO.Receive(run.replies, rep);
    IF down THEN
      Vprog.Close;
      down := FALSE
    END;
    IF rep = NIL THEN
      INC(ended)
    ELSE
      IF ~Quitting(run) & ~Vsig.Stopped() THEN
        IF Failed(rep) THEN
          status := rep.status;
          respBody := rep.body;
          err := rep.err;
          IF rep.failure # "" THEN
            msg := "Error: " + rep.failure
          END;
          Stop(run)
        ELSE
          msg := StoreReply(rep, single, got);
          IF msg # "" THEN
            Stop(run)
          ELSE
            lost := lost + (Vcol.ListLen(rep.batch.objs) - got);
            IF ~single & ~Vprog.Shown() THEN
              Vstore.PrintLn("  batch " + Strings.IntToStr(rep.
                batch.num) + "/" + Strings.IntToStr(count) +
                " fetched")
            END
          END
        END
      END;
      IF rep.path # "" THEN
        derr := Files.Remove(rep.path)
      END
    END
  END;
  Sync.StoreBool(run.done, TRUE);
  IF ~single THEN
    Vprog.Close
  END;
  Vsig.LeavePool;
  Vsig.AbortIfStopped;
  IF msg # "" THEN
    Vstore.Fail(msg)
  END;
  IF (err = NIL) & (status < 400) & (lost > 0) THEN
    Vstore.Fail("Error: " + Strings.IntToStr(lost) +
      " objects missing after fetch. HEAD not updated.")
  END
END Execute;

(* Get the wanted objects from remote into the store. *)

PROCEDURE FetchObjects*(remote: STRING; wanted: Vcol.StrList;
  VAR status: INTEGER; VAR respBody: STRING; VAR err: GO.Error);

  VAR
    valid: Vcol.StrList;
    seen: Vcol.Map;
    queue: Batch;
    i, count: INTEGER;
    s: STRING;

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
  queue := Batches(valid, count);
  IF count > 0 THEN
    Execute(remote, queue, count, Vcol.ListLen(valid), status,
      respBody, err)
  END
END FetchObjects;

END Vfetch.
