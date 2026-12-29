MODULE Vpush;

(* Upload of a push. One stream sends the packs one after
   another, the last one with HEAD to /push. With more
   streams every pack goes to /objects, several at a time, and
   a last request to /push carries HEAD only, after all of
   them: HEAD never moves before the server has everything. An
   object over 8 MB goes in pieces if the server takes them
   (Vpiece): each piece is a job of the same queue, the stream
   that gets the last one accepted sends the join, and HEAD
   goes alone as above.

   The streams share only the record Run, under its mutex, and
   its atomic flag quit; every request is its own Http object.
   A stream that meets a network error or a busy server while
   others run hands its pack back and ends, so a server that
   takes few connections is served by fewer streams. *)

IMPORT Arc, Files, GO, Http, Strings, Sync, Time, Vcol, Vnet,
  Vpiece, Vprog, Vsig, Vstore;

CONST
  MaxStreams = Vnet.MaxStreams;
  (* for the streams to end once they are given up; a stop
     signal allows 2 s *)
  GiveUpMs = 1500;
  ZipType = "application/zip";
  PieceType = "application/octet-stream";
  (* a status: the server has no room for a piece *)
  NoRoom = 507;
  (* joins that may miss pieces, for one object *)
  Rounds = 3;

TYPE
  (* one request: a pack (head # "" makes it the one for
     /push), or piece n of big; n < 0: the join of big *)
  Job = POINTER TO JobDesc;
  JobDesc = RECORD
    url, head: STRING;
    objs: Vcol.StrList;
    num, bytes: INTEGER;
    big: Vpiece.Object;
    n: INTEGER;
    (* the pack is that of an object without room for pieces *)
    whole: Vpiece.Object;
    next: Job
  END;
  Run = POINTER TO RunDesc;
  RunDesc = RECORD
    mu: GO.Mutex;
    quit: Sync.AtomicBool;
    (* set with quit: breaks the running uploads *)
    cancel: Http.Cancel;
    queue: Job;
    remote: STRING;
    sizes: Vcol.Map;
    (* packs of the push, under mu while there are pieces; bars
       of their own for each *)
    count: INTEGER;
    bars: BOOLEAN;
    (* streams running, the pack file of each *)
    alive: Sync.AtomicInt;
    tmp: ARRAY MaxStreams OF STRING;
    (* the first failure, else the last answer *)
    status: INTEGER;
    body, failure: STRING;
    err: GO.Error
  END;
  Stream = POINTER TO StreamDesc;
  StreamDesc = RECORD
    run: Run;
    slot: INTEGER
  END;

PROCEDURE NewRun(remote: STRING; sizes: Vcol.Map; count: INTEGER
  ; bars: BOOLEAN): Run;

  VAR
    run: Run;

BEGIN
  NEW(run);
  run.quit := Sync.NewAtomicBool(FALSE);
  run.cancel := Http.NewCancel();
  run.remote := remote;
  run.sizes := sizes;
  run.count := count;
  run.bars := bars;
  run.status := 200;
  run.alive := Sync.NewAtomicInt(0);
  RETURN run
END NewRun;

PROCEDURE Append(run: Run; job: Job);

  VAR
    last: Job;

BEGIN
  job.next := NIL;
  IF run.queue = NIL THEN
    run.queue := job
  ELSE
    last := run.queue;
    WHILE last.next # NIL DO
      last := last.next
    END;
    last.next := job
  END
END Append;

(* Append a pack to the queue; no stream runs yet. *)

PROCEDURE Queue(run: Run; url, head: STRING; objs: Vcol.StrList;
  num: INTEGER);

  VAR
    job: Job;
    i, size: INTEGER;
    ok: BOOLEAN;

BEGIN
  NEW(job);
  job.url := url;
  job.head := head;
  job.objs := objs;
  job.num := num;
  job.bytes := 0;
  job.big := NIL;
  job.n := 0;
  job.whole := NIL;
  FOR i := 0 TO Vcol.ListLen(objs) - 1 DO
    ok := Vcol.GetInt(run.sizes, Vcol.ListGet(objs, i), size);
    job.bytes := job.bytes + size
  END;
  Append(run, job)
END Queue;

(* Append the piece n of o, len bytes; n < 0: its join. *)

PROCEDURE AddPiece(run: Run; o: Vpiece.Object; n, len: INTEGER);

  VAR
    job: Job;

BEGIN
  NEW(job);
  job.head := "";
  job.objs := NIL;
  job.num := 0;
  job.big := o;
  job.n := n;
  job.whole := NIL;
  job.bytes := len;
  IF n >= 0 THEN
    job.url := Vpiece.Url(run.remote, o, n)
  END;
  Append(run, job)
END AddPiece;

(* Append the pieces of o the server lacks, or its join if it
   has them all; bytes is that of the pieces. Under the mutex
   while streams run. *)

PROCEDURE QueuePieces(run: Run; o: Vpiece.Object; VAR bytes:
  INTEGER);

  VAR
    n: INTEGER;

BEGIN
  o.left := 0;
  bytes := 0;
  FOR n := 0 TO o.count - 1 DO
    IF ~Vpiece.Has(o, n) THEN
      AddPiece(run, o, n, Vpiece.Len(o, n));
      INC(o.left);
      bytes := bytes + Vpiece.Len(o, n)
    END
  END;
  IF o.left = 0 THEN
    AddPiece(run, o, -1, 0)
  END
END QueuePieces;

PROCEDURE Quitting(run: Run): BOOLEAN;
  RETURN Sync.LoadBool(run.quit)
END Quitting;

(* Write the pack of a job to path; the result is why it
   could not be, or "". *)

PROCEDURE Build(run: Run; job: Job; path: STRING): STRING;

  VAR
    w: Arc.Writer;
    buf: Vcol.IoBuf;
    sha, res: STRING;
    i, n, size: INTEGER;
    err, cerr: GO.Error;
    ok: BOOLEAN;

BEGIN
  w := Arc.Create(path, err);
  IF err = NIL THEN
    IF job.head # "" THEN
      buf := Vcol.NewBuf();
      n := Strings.ToBytes(job.head, buf.b);
      err := Arc.AddBlock(w, "HEAD", buf.b, n, TRUE)
    END;
    i := 0;
    WHILE (err = NIL) & (i < Vcol.ListLen(job.objs)) & ~Quitting(
      run) DO
      sha := Vcol.ListGet(job.objs, i);
      err := Arc.AddFile(w, "objects/" + sha, Vstore.ObjPath(sha)
        , TRUE, 0);
      IF (err = NIL) & run.bars THEN
        ok := Vcol.GetInt(run.sizes, sha, size);
        Vprog.Received(size)
      END;
      INC(i)
    END;
    cerr := Arc.Close(w);
    IF err = NIL THEN
      err := cerr
    END
  END;
  res := "";
  IF err # NIL THEN
    res := Vstore.FormatErr(err)
  END;
  RETURN res
END Build;

PROCEDURE SetTmp(run: Run; slot: INTEGER; path: STRING);
BEGIN
  GO.Lock(run.mu);
  run.tmp[slot] := path;
  GO.Unlock(run.mu)
END SetTmp;

(* Send the file of a job: a pack or a piece. *)

PROCEDURE Upload1(run: Run; slot: INTEGER; job: Job; path, part:
  STRING; t: Vnet.Tries; VAR status: INTEGER; VAR body: STRING;
  VAR err: GO.Error);

  VAR
    note, ctype: STRING;

BEGIN
  ctype := ZipType;
  IF job.big # NIL THEN
    ctype := PieceType;
    note := ""
  ELSIF job.head # "" THEN
    note := "server checks the pack and updates HEAD"
  ELSIF run.bars THEN
    note := "server stores the objects"
  ELSE
    note := ""
  END;
  IF run.bars THEN
    Vprog.Open("upload" + part, job.bytes, "B")
  END;
  Vprog.BeginSlot(slot, job.bytes, note);
  Vnet.PostFile(job.url, path, ctype, slot, t, run.cancel, status
    , body, err);
  IF run.bars THEN
    Vprog.Close()
  ELSIF (err = NIL) & (status >= 200) & (status < 400) THEN
    Vprog.EndSlot(slot)
  ELSE
    Vprog.ResetSlot(slot)
  END
END Upload1;

(* Build the pack or the piece of a job in a temp file and
   send it. *)

PROCEDURE SendFile(run: Run; slot: INTEGER; job: Job; t: Vnet.
  Tries; VAR status: INTEGER; VAR body, failure: STRING; VAR err
  : GO.Error);

  VAR
    f: Files.File;
    path, part: STRING;
    cerr, derr: GO.Error;

BEGIN
  status := 0;
  body := "";
  failure := "";
  err := NIL;
  f := Files.TempFile(Vstore.VcsDir, "push-*.tmp", cerr);
  IF cerr # NIL THEN
    failure := Vstore.FormatErr(cerr)
  ELSE
    path := Files.Name(f);
    cerr := Files.Close(f);
    SetTmp(run, slot, path);
    part := "";
    IF run.bars & (run.count > 1) THEN
      part := " " + Strings.IntToStr(job.num) + "/" + Strings.
        IntToStr(run.count)
    END;
    IF job.big # NIL THEN
      failure := Vpiece.Write(job.big, job.n, path)
    ELSE
      IF run.bars THEN
        Vprog.Open("packing" + part, job.bytes, "B")
      END;
      failure := Build(run, job, path);
      IF run.bars THEN
        Vprog.Close()
      END
    END;
    IF (failure = "") & ~Quitting(run) THEN
      Upload1(run, slot, job, path, part, t, status, body, err)
    END;
    SetTmp(run, slot, "");
    derr := Files.Remove(path)
  END
END SendFile;

PROCEDURE Good(failure: STRING; status: INTEGER; err: GO.Error):
  BOOLEAN;
  RETURN (failure = "") & (err = NIL) & (status >= 200) & (
    status < 400)
END Good;

(* The join of the object of job; pieces the server lacks are
   queued again. *)

PROCEDURE Join(run: Run; job: Job; t: Vnet.Tries; VAR status:
  INTEGER; VAR body, failure: STRING; VAR err: GO.Error);

  VAR
    lacking, bytes: INTEGER;

BEGIN
  Vpiece.Join(run.remote, job.big, t, run.cancel, lacking, status
    , body, err);
  IF (err = NIL) & (status = 409) THEN
    GO.Lock(run.mu);
    INC(job.big.rounds);
    IF (lacking > 0) & (job.big.rounds < Rounds) THEN
      QueuePieces(run, job.big, bytes);
      status := 200
    ELSE
      failure := "the server still lacks pieces of an object"
    END;
    GO.Unlock(run.mu)
  END
END Join;

(* The server has no room for a piece of o (it counts its
   limits when the first one comes): the pieces not yet sent
   leave the queue and o goes in a pack, once. *)

PROCEDURE ToPack(run: Run; o: Vpiece.Object);

  VAR
    job, next: Job;
    objs: Vcol.StrList;

BEGIN
  GO.Lock(run.mu);
  IF ~o.packed THEN
    o.packed := TRUE;
    job := run.queue;
    run.queue := NIL;
    WHILE job # NIL DO
      next := job.next;
      IF job.big # o THEN
        Append(run, job)
      END;
      job := next
    END;
    Vcol.PutInt(run.sizes, o.sha, o.size);
    objs := Vcol.NewList();
    Vcol.ListAdd(objs, o.sha);
    INC(run.count);
    Queue(run, run.remote + "/objects", "", objs, run.count);
    job := run.queue;
    WHILE job.next # NIL DO
      job := job.next
    END;
    job.whole := o
  END;
  GO.Unlock(run.mu)
END ToPack;

(* Do a job: the last accepted piece of an object turns into
   its join. *)

PROCEDURE Send(run: Run; slot: INTEGER; job: Job; t: Vnet.Tries;
  VAR status: INTEGER; VAR body, failure: STRING; VAR err: GO.
  Error);
BEGIN
  status := 200;
  body := "";
  failure := "";
  err := NIL;
  IF (job.big = NIL) OR (job.n >= 0) THEN
    SendFile(run, slot, job, t, status, body, failure, err);
    IF (job.big # NIL) & (failure = "") & (err = NIL) & (status
      = NoRoom) THEN
      ToPack(run, job.big);
      status := 200
    ELSIF (job.big # NIL) & Good(failure, status, err) & ~
      Quitting(run) THEN
      GO.Lock(run.mu);
      DEC(job.big.left);
      IF (job.big.left = 0) & ~job.big.packed THEN
        job.n := -1
      END;
      GO.Unlock(run.mu)
    END
  END;
  IF (job.whole # NIL) & Good(failure, status, err) & ~Quitting(
    run) THEN
    Vpiece.Forget(run.remote, job.whole, run.cancel)
  END;
  IF (job.big # NIL) & (job.n < 0) & Good(failure, status, err)
    & ~Quitting(run) THEN
    Join(run, job, t, status, body, failure, err)
  END
END Send;

(* The next job; FALSE ends the calling stream. *)

PROCEDURE Take(run: Run; VAR job: Job): BOOLEAN;

  VAR
    ok: BOOLEAN;
    n: INTEGER;

BEGIN
  GO.Lock(run.mu);
  ok := (run.queue # NIL) & ~Quitting(run);
  IF ok THEN
    job := run.queue;
    run.queue := job.next
  ELSE
    n := Sync.AddInt(run.alive, -1)
  END;
  GO.Unlock(run.mu);
  RETURN ok
END Take;

PROCEDURE Work(s: Stream);

  VAR
    run: Run;
    job: Job;
    status, n: INTEGER;
    body, failure: STRING;
    err: GO.Error;
    t: Vnet.Tries;
    retired, again: BOOLEAN;

BEGIN
  run := s.run;
  retired := FALSE;
  t := Vnet.NewTries(run.quit, run.alive);
  WHILE ~retired & Take(run, job) DO
    Vnet.Renew(t);
    Send(run, s.slot, job, t, status, body, failure, err);
    GO.Lock(run.mu);
    IF ~Quitting(run) THEN
      IF Good(failure, status, err) THEN
        run.status := status;
        run.body := body;
        IF (job.big = NIL) & (job.head = "") & ~Vprog.Shown()
          THEN
          Vcol.PrintLn("  pack " + Strings.IntToStr(job.num) +
            "/" + Strings.IntToStr(run.count) + " uploaded")
        END
      ELSE
        (* put the pack back: end while others run, or go on
           if they ended after this one had given way *)
        again := FALSE;
        IF (failure = "") & Vnet.IsTransient(status, err) THEN
          retired := Sync.LoadInt(run.alive) > 1;
          again := retired OR ~t.over
        END;
        IF again THEN
          job.next := run.queue;
          run.queue := job;
          IF retired THEN
            n := Sync.AddInt(run.alive, -1)
          END
        ELSE
          run.status := status;
          run.body := body;
          run.failure := failure;
          run.err := err;
          Sync.StoreBool(run.quit, TRUE)
        END
      END
    END;
    GO.Unlock(run.mu)
  END
END Work;

PROCEDURE Alive(run: Run): INTEGER;
  RETURN Sync.LoadInt(run.alive)
END Alive;

(* Do the queued jobs with up to n streams. A failure or a
   stop signal ends all of them; does not return after a
   signal. *)

PROCEDURE Execute(run: Run; n: INTEGER);

  VAR
    s: Stream;
    i, waited: INTEGER;
    derr: GO.Error;

BEGIN
  Vsig.EnterPool;
  Sync.StoreInt(run.alive, n);
  FOR i := 0 TO n - 1 DO
    NEW(s);
    s.run := run;
    s.slot := i;
    GO.Spawn1(Work, s)
  END;
  WHILE (Alive(run) > 0) & ~Quitting(run) & ~Vsig.Stopped() DO
    Time.Sleep(10)
  END;
  IF Alive(run) > 0 THEN
    Sync.StoreBool(run.quit, TRUE);
    Http.CancelNow(run.cancel);
    waited := 0;
    WHILE (Alive(run) > 0) & (waited < GiveUpMs) DO
      Time.Sleep(10);
      waited := waited + 10
    END
  END;
  (* of the streams that did not end in time *)
  GO.Lock(run.mu);
  FOR i := 0 TO MaxStreams - 1 DO
    IF run.tmp[i] # "" THEN
      derr := Files.Remove(run.tmp[i])
    END
  END;
  GO.Unlock(run.mu);
  Vsig.LeavePool;
  Vsig.AbortIfStopped
END Execute;

PROCEDURE Result(run: Run; VAR status: INTEGER; VAR body: STRING
  ; VAR err: GO.Error);
BEGIN
  GO.Lock(run.mu);
  IF run.failure # "" THEN
    Vstore.Fail("Error: " + run.failure)
  END;
  status := run.status;
  body := run.body;
  err := run.err;
  GO.Unlock(run.mu)
END Result;

PROCEDURE Succeeded(run: Run): BOOLEAN;

  VAR
    ok: BOOLEAN;

BEGIN
  GO.Lock(run.mu);
  ok := ~Quitting(run);
  GO.Unlock(run.mu);
  RETURN ok
END Succeeded;

(* Packs one by one, the last one with HEAD to url. *)

PROCEDURE InTurn(remote, url, head: STRING; packs: Vnet.PackList
  ; sizes: Vcol.Map; VAR status: INTEGER; VAR body: STRING; VAR
  err: GO.Error);

  VAR
    run: Run;
    i, count: INTEGER;

BEGIN
  count := Vnet.PackCount(packs);
  run := NewRun(remote, sizes, count, TRUE);
  FOR i := 1 TO count - 1 DO
    Queue(run, remote + "/objects", "", Vnet.PackAt(packs, i - 1)
      , i)
  END;
  Queue(run, url, head, Vnet.PackAt(packs, count - 1), count);
  Execute(run, 1);
  Result(run, status, body, err)
END InTurn;

(* All packs to /objects and the pieces of the bigs at once,
   then HEAD alone to url. total: the bytes of the packs. *)

PROCEDURE AtOnce(remote, url, head: STRING; packs: Vnet.PackList
  ; sizes: Vcol.Map; big: Vpiece.Object; total, streams: INTEGER
  ; VAR status: INTEGER; VAR body: STRING; VAR err: GO.Error);

  VAR
    run: Run;
    i, count, jobs, bytes: INTEGER;
    job: Job;

BEGIN
  count := Vnet.PackCount(packs);
  run := NewRun(remote, sizes, count, FALSE);
  FOR i := 1 TO count DO
    Queue(run, remote + "/objects", "", Vnet.PackAt(packs, i - 1)
      , i)
  END;
  WHILE big # NIL DO
    QueuePieces(run, big, bytes);
    total := total + bytes;
    big := big.next
  END;
  jobs := 0;
  job := run.queue;
  WHILE job # NIL DO
    INC(jobs);
    job := job.next
  END;
  IF streams > jobs THEN
    streams := jobs
  END;
  Vprog.Open("upload", total, "B");
  Execute(run, streams);
  IF Succeeded(run) THEN
    Queue(run, url, head, Vcol.NewList(), count);
    Execute(run, 1)
  END;
  Vprog.Close();
  Result(run, status, body, err)
END AtOnce;

(* Ask the server which of the missing objects over 8 MB it
   takes in pieces: those it lacks are in bigs, pieced is set
   if one of them is not for a pack, and rest and total get the
   others. status, body, err: of an ask that failed. *)

PROCEDURE Sift(remote: STRING; missing: Vcol.StrList; sizes, rest
  : Vcol.Map; VAR bigs: Vpiece.Object; VAR pieced: BOOLEAN; VAR
  total, status: INTEGER; VAR body: STRING; VAR err: GO.Error);

  VAR
    o: Vpiece.Object;
    sha: STRING;
    i, size: INTEGER;
    old, ok: BOOLEAN;

BEGIN
  bigs := NIL;
  pieced := FALSE;
  total := 0;
  status := 200;
  body := "";
  err := NIL;
  old := FALSE;
  i := 0;
  WHILE (i < Vcol.ListLen(missing)) & (err = NIL) DO
    sha := Vcol.ListGet(missing, i);
    ok := Vcol.GetInt(sizes, sha, size);
    o := NIL;
    IF (size > Vpiece.Limit) & ~old THEN
      o := Vpiece.Ask(remote, sha, size, old, status, body, err)
    END;
    IF o = NIL THEN
      Vcol.PutInt(rest, sha, size);
      total := total + size
    ELSE
      pieced := TRUE;
      IF ~o.stored THEN
        o.next := bigs;
        bigs := o
      END
    END;
    INC(i)
  END
END Sift;

(* Send the objects missing (their sizes in sizes) and set
   HEAD to head by url (/push of remote); the result is that of
   the failed or the last request. *)

PROCEDURE Upload*(remote, url, head: STRING; missing: Vcol.
  StrList; sizes: Vcol.Map; VAR status: INTEGER; VAR body: STRING
  ; VAR err: GO.Error);

  VAR
    packs: Vnet.PackList;
    run: Run;
    rest: Vcol.Map;
    bigs: Vpiece.Object;
    count, streams, total: INTEGER;
    pieced: BOOLEAN;

BEGIN
  (* left by a run that was killed *)
  Vstore.RemoveTemps("push-");
  streams := Vnet.Streams();
  rest := Vcol.NewMap();
  Sift(remote, missing, sizes, rest, bigs, pieced, total, status
    , body, err);
  IF err = NIL THEN
    packs := NIL;
    IF ~pieced OR (Vcol.MapLen(rest) > 0) THEN
      packs := Vnet.Packs(rest)
    END;
    count := Vnet.PackCount(packs);
    IF ~pieced & ((streams = 1) OR (count = 1)) THEN
      InTurn(remote, url, head, packs, rest, status, body, err)
    ELSE
      AtOnce(remote, url, head, packs, rest, bigs, total, streams
        , status, body, err)
    END;
    IF ~pieced & (err = NIL) & (status = 404) & (count > 1) THEN
      Vcol.PrintLn("Old server (no /objects): sending one pack.")
        ;
      run := NewRun(remote, sizes, 1, TRUE);
      Queue(run, url, head, missing, 1);
      Execute(run, 1);
      Result(run, status, body, err)
    END;
    (* an answer that came before the end of the upload: the
       file was still open *)
    Vstore.RemoveTemps("push-")
  END
END Upload;

END Vpush.
