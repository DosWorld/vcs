MODULE Vfetch;

(* Download of the objects of pull and clone. Up to 4 streams
   take jobs from a queue: a batch, POSTed to /fetch into a
   temp file that goes over a channel to the main thread, which
   checks and stores the objects; or an object that has a part,
   which Vpart gets and stores. The channel holds one reply for
   each stream, so unstored files are few.

   The streams share only the record Run: the queue and the
   counts under its mutex, the atomic flags and cancel. Only
   the main thread calls Vstore.Fail, after every stream has
   sent its NIL and every temp file is gone. *)

IMPORT Arc, Files, GO, Http, Json, Strings, Sync, Time, Vcol,
  Vnet, Vpart, Vprog, Vsig, Vstore, Vvalid;

CONST
  FetchBatch* = 250;
  MaxStreams = 4;

TYPE
  Batch = POINTER TO BatchDesc;
  BatchDesc = RECORD
    num: INTEGER;
    objs: Vcol.StrList;
    (* the object to get by itself, else "" *)
    part: STRING;
    next: Batch
  END;
  (* the answer to one batch; path names its temp file, ""
     if there is none *)
  Reply = POINTER TO ReplyDesc;
  ReplyDesc = RECORD
    batch: Batch;
    path, body, failure: STRING;
    status: INTEGER;
    err: GO.Error;
    (* failed, but not given up: others were running *)
    early: BOOLEAN
  END;
  Run = POINTER TO RunDesc;
  RunDesc = RECORD
    url: STRING;
    mu: GO.Mutex;
    quit, done: Sync.AtomicBool;
    (* set with quit: breaks the running requests *)
    cancel: Http.Cancel;
    queue: Batch;
    (* streams running *)
    alive: Sync.AtomicInt;
    (* one batch: a bar of bytes, none of objects; a stream
       that makes a second job changes the bar to objects *)
    single: BOOLEAN;
    (* objects and batches of the fetch *)
    total, count: INTEGER;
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
    aborted: Sync.AtomicBool
  END;

PROCEDURE Quitting(run: Run): BOOLEAN;
  RETURN Sync.LoadBool(run.quit)
END Quitting;

(* Check the entry entryIdx against sha and put it into the
   store; bytes adds its size to the bar. *)

PROCEDURE StorePacked(sha: STRING; r: Arc.Reader; entryIdx:
  INTEGER; bytes: BOOLEAN; VAR corrupt: BOOLEAN; VAR err: GO.
  Error);

  VAR
    tmp, msg: STRING;
    derr: GO.Error;

BEGIN
  corrupt := FALSE;
  tmp := Vpart.TempName(err);
  IF err = NIL THEN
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
      Vpart.Keep(sha, tmp, corrupt, err)
    END
  END;
  IF (tmp # "") & Files.Exists(tmp) THEN
    derr := Files.Remove(tmp)
  END
END StorePacked;

(* A job for the object sha, put before queue. *)

PROCEDURE PartJob(sha: STRING; queue: Batch): Batch;

  VAR
    job: Batch;

BEGIN
  NEW(job);
  job.num := 0;
  job.objs := Vcol.NewList();
  job.part := sha;
  job.next := queue;
  RETURN job
END PartJob;

(* The answer in f was cut: use what it starts with and take
   those objects out of the batch; a part of one is a job of
   its own. FALSE: not all of f was looked at. *)

PROCEDURE Salvage(run: Run; batch: Batch; f: Files.File; t: Vnet.
  Tries; VAR failure: STRING): BOOLEAN;

  VAR
    want: Vcol.Map;
    rest: Vcol.StrList;
    s, part: STRING;
    i, got: INTEGER;
    done: BOOLEAN;
    err: GO.Error;

BEGIN
  want := Vcol.NewMap();
  FOR i := 0 TO Vcol.ListLen(batch.objs) - 1 DO
    Vcol.PutSet(want, Vcol.ListGet(batch.objs, i))
  END;
  done := Vpart.Salvage(f, want, FALSE, ~run.single, run.quit,
    got, part, err);
  IF err # NIL THEN
    failure := Vstore.FormatErr(err)
  END;
  IF (got > 0) OR (part # "") THEN
    rest := Vcol.NewList();
    FOR i := 0 TO Vcol.ListLen(batch.objs) - 1 DO
      s := Vcol.ListGet(batch.objs, i);
      IF Vcol.Has(want, s) THEN
        Vcol.ListAdd(rest, s)
      END
    END;
    batch.objs := rest;
    Vnet.Gained(t)
  END;
  IF part # "" THEN
    IF run.single THEN
      (* the only stream; the main thread waits for it *)
      run.single := FALSE;
      Vprog.Close;
      Vprog.Open("fetch", run.total, "obj");
      FOR i := 1 TO got DO
        Vprog.Add()
      END
    END;
    GO.Lock(run.mu);
    run.queue := PartJob(part, run.queue);
    GO.Unlock(run.mu)
  END;
  RETURN done
END Salvage;

PROCEDURE FetchFeeder(ctx: FetchCtx);

  VAR
    i, n, idx: INTEGER;
    sha: STRING;
    job: FetchJob;
    ok: BOOLEAN;

BEGIN
  n := Vcol.ListLen(ctx.wantList);
  i := 0;
  WHILE (i < n) & ~Sync.LoadBool(ctx.aborted) & ~Vsig.Stopped()
    DO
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
    IF ~Sync.LoadBool(ctx.aborted) & ~Vsig.Stopped() THEN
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
      Sync.StoreBool(ctx.aborted, TRUE)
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
  r := NIL;
  err := NIL;
  IF rep.path # "" THEN
    r := Arc.Open(rep.path, err)
  END;
  IF err # NIL THEN
    res := Vcol.Cat("Error: server returned invalid ",
      "archive. HEAD not updated.")
  ELSIF r # NIL THEN
    wantMap := Vcol.NewMap();
    FOR i := 0 TO Vcol.ListLen(rep.batch.objs) - 1 DO
      Vcol.PutSet(wantMap, Vcol.ListGet(rep.batch.objs, i))
    END;
    idxMap := Vcol.NewMap();
    NEW(ctx);
    ctx.aborted := Sync.NewAtomicBool(FALSE);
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

(* The next batch; FALSE ends the calling stream. *)

PROCEDURE Take(run: Run; VAR batch: Batch): BOOLEAN;

  VAR
    ok: BOOLEAN;
    n: INTEGER;

BEGIN
  GO.Lock(run.mu);
  ok := (run.queue # NIL) & ~Quitting(run);
  IF ok THEN
    batch := run.queue;
    run.queue := batch.next
  ELSE
    n := Sync.AddInt(run.alive, -1)
  END;
  GO.Unlock(run.mu);
  RETURN ok
END Take;

PROCEDURE NewReply(batch: Batch): Reply;

  VAR
    rep: Reply;

BEGIN
  NEW(rep);
  rep.batch := batch;
  rep.path := "";
  rep.body := "";
  rep.failure := "";
  rep.status := 200;
  rep.early := FALSE;
  RETURN rep
END NewReply;

(* POST /fetch for a batch into a temp file. Of a cut answer
   what can be used is kept and the rest is asked again. A cut
   answer that was not looked at stays for the next run. *)

PROCEDURE Download(run: Run; batch: Batch; t: Vnet.Tries): Reply;

  VAR
    rep: Reply;
    obj, arr: Json.Node;
    f: Files.File;
    i: INTEGER;
    again, unused: BOOLEAN;
    err, cerr, derr: GO.Error;

BEGIN
  rep := NewReply(batch);
  unused := FALSE;
  f := Files.TempFile(Vstore.VcsDir, "fetch-*.tmp", err);
  IF err # NIL THEN
    rep.failure := Vstore.FormatErr(err)
  ELSE
    rep.path := Files.Name(f);
    again := ~Quitting(run);
    WHILE again DO
      arr := Json.NewArr();
      FOR i := 0 TO Vcol.ListLen(batch.objs) - 1 DO
        Json.Add(arr, Json.NewStr(Vcol.ListGet(batch.objs, i)))
      END;
      obj := Json.NewObj();
      Json.Set(obj, "objects", arr);
      Vnet.PostOnce(run.url + "/fetch", Json.Text(obj, {1}),
        "application/json", f, run.cancel, rep.status, rep.body,
        rep.err);
      again := FALSE;
      unused := FALSE;
      IF rep.status = Vnet.DiskError THEN
        rep.failure := Vstore.FormatErr(rep.err)
      ELSIF Failed(rep) THEN
        IF (rep.err # NIL) & (rep.status >= 200) & (rep.status <
          300) THEN
          unused := ~Salvage(run, batch, f, t, rep.failure)
        END;
        IF Vcol.ListLen(batch.objs) = 0 THEN
          (* nothing but the rest of the pack was cut *)
          rep.status := 200;
          rep.err := NIL
        ELSIF rep.failure = "" THEN
          again := Vnet.Again(t, rep.status, rep.err)
        END
      END
    END;
    cerr := Files.Close(f);
    IF unused THEN
      rep.path := ""
    ELSIF Failed(rep) OR (Vcol.ListLen(batch.objs) = 0) THEN
      derr := Files.Remove(rep.path);
      rep.path := ""
    END
  END;
  RETURN rep
END Download;

(* Do one job of the queue. *)

PROCEDURE Perform(run: Run; batch: Batch; t: Vnet.Tries): Reply;

  VAR
    rep: Reply;

BEGIN
  Vnet.Renew(t);
  IF batch.part = "" THEN
    rep := Download(run, batch, t)
  ELSE
    rep := NewReply(batch);
    Vpart.Get(run.url, batch.part, t, run.quit, run.cancel, rep.
      status, rep.body, rep.failure, rep.err)
  END;
  rep.early := ~t.over;
  RETURN rep
END Perform;

(* What a stream does with a reply: send it or put the batch
   back, then go on or end. A transient failure ends a stream
   while others run; if they ended after it had given way, it
   goes on. *)

PROCEDURE Settle(run: Run; rep: Reply; VAR send, stay: BOOLEAN);

  VAR
    others: BOOLEAN;
    n: INTEGER;

BEGIN
  send := TRUE;
  stay := TRUE;
  GO.Lock(run.mu);
  IF Failed(rep) THEN
    stay := FALSE;
    IF (rep.failure = "") & ~Quitting(run) & Vnet.IsTransient(rep
      .status, rep.err) THEN
      others := Sync.LoadInt(run.alive) > 1;
      IF others OR rep.early THEN
        rep.batch.next := run.queue;
        run.queue := rep.batch;
        send := FALSE;
        stay := ~others
      END
    END;
    IF ~stay THEN
      n := Sync.AddInt(run.alive, -1)
    END
  END;
  GO.Unlock(run.mu)
END Settle;

(* A stream; NIL is its last reply. *)

PROCEDURE Work(run: Run);

  VAR
    batch: Batch;
    rep: Reply;
    send, stay: BOOLEAN;
    t: Vnet.Tries;

BEGIN
  t := Vnet.NewTries(run.quit, run.alive);
  stay := TRUE;
  WHILE stay & Take(run, batch) DO
    rep := Perform(run, batch, t);
    Settle(run, rep, send, stay);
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
      batch.part := "";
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

(* Do the queued jobs: n objects in all, count batches, jobs
   jobs. A failure of the server or the network is the result;
   other failures and a stop signal end the program here. *)

PROCEDURE Execute(remote: STRING; queue: Batch; count, jobs, n:
  INTEGER; VAR status: INTEGER; VAR respBody: STRING; VAR err: GO
  .Error);

  VAR
    run: Run;
    rep: Reply;
    i, streams, ended, got, lost: INTEGER;
    down, ok: BOOLEAN;
    msg: STRING;
    derr: GO.Error;

BEGIN
  streams := Vnet.Streams();
  IF streams > MaxStreams THEN
    streams := MaxStreams
  END;
  IF streams > jobs THEN
    streams := jobs
  END;
  NEW(run);
  run.url := remote;
  run.quit := Sync.NewAtomicBool(FALSE);
  run.done := Sync.NewAtomicBool(FALSE);
  run.cancel := Http.NewCancel();
  run.queue := queue;
  run.alive := Sync.NewAtomicInt(streams);
  run.single := (count = 1) & (jobs = 1);
  run.total := n;
  run.count := count;
  GO.Open(run.replies, streams);
  msg := "";
  lost := 0;
  Vsig.EnterPool;
  down := run.single;
  IF run.single THEN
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
    IF down & run.single THEN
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
          msg := StoreReply(rep, run.single, got);
          IF msg # "" THEN
            Stop(run)
          ELSE
            lost := lost + (Vcol.ListLen(rep.batch.objs) - got);
            IF (count > 1) & (rep.batch.part = "") & ~Vprog.Shown
              () THEN
              Vcol.PrintLn("  batch " + Strings.IntToStr(rep.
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
  IF ~run.single THEN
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

(* Get the wanted objects from remote into the store, first
   what an earlier run has left. *)

PROCEDURE FetchObjects*(remote: STRING; wanted: Vcol.StrList;
  VAR status: INTEGER; VAR respBody: STRING; VAR err: GO.Error);

  VAR
    valid, rest, parts: Vcol.StrList;
    want: Vcol.Map;
    queue: Batch;
    i, count, n: INTEGER;
    s: STRING;

BEGIN
  status := 200;
  respBody := "";
  err := NIL;
  valid := Vcol.NewList();
  want := Vcol.NewMap();
  FOR i := 0 TO Vcol.ListLen(wanted) - 1 DO
    s := Vcol.ListGet(wanted, i);
    IF Vvalid.IsSha(s) & ~Vcol.Has(want, s) THEN
      Vcol.PutSet(want, s);
      Vcol.ListAdd(valid, s)
    END
  END;
  Vpart.Leftovers(want);
  parts := Vpart.Parts(want);
  rest := Vcol.NewList();
  FOR i := 0 TO Vcol.ListLen(valid) - 1 DO
    s := Vcol.ListGet(valid, i);
    IF Vcol.Has(want, s) THEN
      Vcol.ListAdd(rest, s)
    END
  END;
  queue := Batches(rest, count);
  n := Vcol.ListLen(rest) + Vcol.ListLen(parts);
  FOR i := Vcol.ListLen(parts) - 1 TO 0 BY -1 DO
    queue := PartJob(Vcol.ListGet(parts, i), queue)
  END;
  IF n > 0 THEN
    Execute(remote, queue, count, count + Vcol.ListLen(parts), n
      , status, respBody, err)
  END;
  IF (err = NIL) & (status < 400) THEN
    Vpart.Drop
  END
END FetchObjects;

END Vfetch.
