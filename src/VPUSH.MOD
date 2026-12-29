MODULE Vpush;

(* Upload of a push. One stream sends the packs one after
   another, the last one with HEAD to /push. With more
   streams every pack goes to /objects, several at a time, and
   a last request to /push carries HEAD only, after all of
   them: HEAD never moves before the server has everything.

   The streams share only the record Run, under its mutex, and
   its atomic flag quit; every request is its own Http object.
   A stream that meets a network error or a busy server while
   others run hands its pack back and ends, so a server that
   takes few connections is served by fewer streams. *)

IMPORT Arc, Files, GO, Http, Strings, Sync, Time, Vcol, Vnet,
  Vprog, Vsig, Vstore;

CONST
  MaxStreams = Vnet.MaxStreams;
  (* for the streams to end once they are given up; a stop
     signal allows 2 s *)
  GiveUpMs = 1500;
  ZipType = "application/zip";

TYPE
  (* one request: head # "" makes it the one for /push *)
  Job = POINTER TO JobDesc;
  JobDesc = RECORD
    url, head: STRING;
    objs: Vcol.StrList;
    num, bytes: INTEGER;
    next: Job
  END;
  Run = POINTER TO RunDesc;
  RunDesc = RECORD
    mu: GO.Mutex;
    quit: Sync.AtomicBool;
    queue: Job;
    sizes: Vcol.Map;
    (* packs of the push; bars of their own for each *)
    count: INTEGER;
    bars: BOOLEAN;
    (* streams running, the pack file of each *)
    alive: INTEGER;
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
  (* The progress callback of Http names no request: one
   procedure for each slot. *)

PROCEDURE Sent0(sent, total: INTEGER);
BEGIN
  Vprog.SlotSent(0, sent, total)
END Sent0;

PROCEDURE Sent1(sent, total: INTEGER);
BEGIN
  Vprog.SlotSent(1, sent, total)
END Sent1;

PROCEDURE Sent2(sent, total: INTEGER);
BEGIN
  Vprog.SlotSent(2, sent, total)
END Sent2;

PROCEDURE Sent3(sent, total: INTEGER);
BEGIN
  Vprog.SlotSent(3, sent, total)
END Sent3;

PROCEDURE Sent4(sent, total: INTEGER);
BEGIN
  Vprog.SlotSent(4, sent, total)
END Sent4;

PROCEDURE Sent5(sent, total: INTEGER);
BEGIN
  Vprog.SlotSent(5, sent, total)
END Sent5;

PROCEDURE Sent6(sent, total: INTEGER);
BEGIN
  Vprog.SlotSent(6, sent, total)
END Sent6;

PROCEDURE Sent7(sent, total: INTEGER);
BEGIN
  Vprog.SlotSent(7, sent, total)
END Sent7;

PROCEDURE Sent8(sent, total: INTEGER);
BEGIN
  Vprog.SlotSent(8, sent, total)
END Sent8;

PROCEDURE Sent9(sent, total: INTEGER);
BEGIN
  Vprog.SlotSent(9, sent, total)
END Sent9;

PROCEDURE Sent10(sent, total: INTEGER);
BEGIN
  Vprog.SlotSent(10, sent, total)
END Sent10;

PROCEDURE Sent11(sent, total: INTEGER);
BEGIN
  Vprog.SlotSent(11, sent, total)
END Sent11;

PROCEDURE Sent12(sent, total: INTEGER);
BEGIN
  Vprog.SlotSent(12, sent, total)
END Sent12;

PROCEDURE Sent13(sent, total: INTEGER);
BEGIN
  Vprog.SlotSent(13, sent, total)
END Sent13;

PROCEDURE Sent14(sent, total: INTEGER);
BEGIN
  Vprog.SlotSent(14, sent, total)
END Sent14;

PROCEDURE Sent15(sent, total: INTEGER);
BEGIN
  Vprog.SlotSent(15, sent, total)
END Sent15;

PROCEDURE HookOf(slot: INTEGER): Http.Progress;

  VAR
    p: Http.Progress;

BEGIN
  CASE slot OF
    0:
      p := Sent0
    | 1:
      p := Sent1
    | 2:
      p := Sent2
    | 3:
      p := Sent3
    | 4:
      p := Sent4
    | 5:
      p := Sent5
    | 6:
      p := Sent6
    | 7:
      p := Sent7
    | 8:
      p := Sent8
    | 9:
      p := Sent9
    | 10:
      p := Sent10
    | 11:
      p := Sent11
    | 12:
      p := Sent12
    | 13:
      p := Sent13
    | 14:
      p := Sent14
    | 15:
      p := Sent15
  END;
  RETURN p
END HookOf;

PROCEDURE NewRun(sizes: Vcol.Map; count: INTEGER; bars: BOOLEAN)
  : Run;

  VAR
    run: Run;

BEGIN
  NEW(run);
  run.quit := Sync.NewAtomicBool(FALSE);
  run.sizes := sizes;
  run.count := count;
  run.bars := bars;
  run.status := 200;
  RETURN run
END NewRun;

(* Append a request to the queue; no stream runs yet. *)

PROCEDURE Queue(run: Run; url, head: STRING; objs: Vcol.StrList;
  num: INTEGER);

  VAR
    job, last: Job;
    i, size: INTEGER;
    ok: BOOLEAN;

BEGIN
  NEW(job);
  job.url := url;
  job.head := head;
  job.objs := objs;
  job.num := num;
  job.bytes := 0;
  FOR i := 0 TO Vcol.ListLen(objs) - 1 DO
    ok := Vcol.GetInt(run.sizes, Vcol.ListGet(objs, i), size);
    job.bytes := job.bytes + size
  END;
  IF run.queue = NIL THEN
    run.queue := job
  ELSE
    last := run.queue;
    WHILE last.next # NIL DO
      last := last.next
    END;
    last.next := job
  END
END Queue;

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

(* Send the pack file of a job. *)

PROCEDURE Upload1(run: Run; slot: INTEGER; job: Job; path, part:
  STRING; VAR status: INTEGER; VAR body: STRING; VAR err: GO.
  Error);

  VAR
    note: STRING;

BEGIN
  IF job.head # "" THEN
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
  Vnet.PostFile(job.url, path, ZipType, HookOf(slot), slot, run.
    quit, status, body, err);
  IF run.bars THEN
    Vprog.Close()
  ELSIF (err = NIL) & (status >= 200) & (status < 400) THEN
    Vprog.EndSlot(slot)
  ELSE
    Vprog.ResetSlot(slot)
  END
END Upload1;

(* Build the pack of a job in a temp file and send it. *)

PROCEDURE Send(run: Run; slot: INTEGER; job: Job; VAR status:
  INTEGER; VAR body, failure: STRING; VAR err: GO.Error);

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
    IF run.count > 1 THEN
      part := " " + Strings.IntToStr(job.num) + "/" + Strings.
        IntToStr(run.count)
    END;
    IF run.bars THEN
      Vprog.Open("packing" + part, job.bytes, "B")
    END;
    failure := Build(run, job, path);
    IF run.bars THEN
      Vprog.Close()
    END;
    IF (failure = "") & ~Quitting(run) THEN
      Upload1(run, slot, job, path, part, status, body, err)
    END;
    SetTmp(run, slot, "");
    derr := Files.Remove(path)
  END
END Send;

(* The next job; FALSE ends the calling stream. *)

PROCEDURE Take(run: Run; VAR job: Job): BOOLEAN;

  VAR
    ok: BOOLEAN;

BEGIN
  GO.Lock(run.mu);
  ok := (run.queue # NIL) & ~Quitting(run);
  IF ok THEN
    job := run.queue;
    run.queue := job.next
  ELSE
    DEC(run.alive)
  END;
  GO.Unlock(run.mu);
  RETURN ok
END Take;

PROCEDURE Work(s: Stream);

  VAR
    run: Run;
    job: Job;
    status: INTEGER;
    body, failure: STRING;
    err: GO.Error;
    retired: BOOLEAN;

BEGIN
  run := s.run;
  retired := FALSE;
  WHILE ~retired & Take(run, job) DO
    Send(run, s.slot, job, status, body, failure, err);
    GO.Lock(run.mu);
    IF ~Quitting(run) THEN
      IF (failure = "") & (err = NIL) & (status >= 200) & (
        status < 400) THEN
        run.status := status;
        run.body := body;
        IF (job.head = "") & ~Vprog.Shown() THEN
          Vstore.PrintLn("  pack " + Strings.IntToStr(job.num) +
            "/" + Strings.IntToStr(run.count) + " uploaded")
        END
      ELSIF (failure = "") & (run.alive > 1) & Vnet.IsTransient(
        status, err) THEN
        job.next := run.queue;
        run.queue := job;
        DEC(run.alive);
        retired := TRUE
      ELSE
        run.status := status;
        run.body := body;
        run.failure := failure;
        run.err := err;
        Sync.StoreBool(run.quit, TRUE)
      END
    END;
    GO.Unlock(run.mu)
  END
END Work;

PROCEDURE Alive(run: Run): INTEGER;

  VAR
    n: INTEGER;

BEGIN
  GO.Lock(run.mu);
  n := run.alive;
  GO.Unlock(run.mu);
  RETURN n
END Alive;

(* Give up the running uploads: a body that ends short of
   its length breaks the request, and the server stores
   nothing of it. rt.ogo has no other way to cancel. *)

PROCEDURE Cut(run: Run);

  VAR
    f: Files.File;
    i: INTEGER;
    err: GO.Error;

BEGIN
  GO.Lock(run.mu);
  FOR i := 0 TO MaxStreams - 1 DO
    IF run.tmp[i] # "" THEN
      f := Files.OpenRW(run.tmp[i], err);
      IF err = NIL THEN
        err := Files.Truncate(f, 0);
        err := Files.Close(f)
      END
    END
  END;
  GO.Unlock(run.mu)
END Cut;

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
  run.alive := n;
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
    Cut(run);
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
  run := NewRun(sizes, count, TRUE);
  FOR i := 1 TO count - 1 DO
    Queue(run, remote + "/objects", "", Vnet.PackAt(packs, i - 1)
      , i)
  END;
  Queue(run, url, head, Vnet.PackAt(packs, count - 1), count);
  Execute(run, 1);
  Result(run, status, body, err)
END InTurn;

(* All packs to /objects at once, then HEAD alone to url. *)

PROCEDURE AtOnce(remote, url, head: STRING; packs: Vnet.PackList
  ; sizes: Vcol.Map; total, streams: INTEGER; VAR status: INTEGER
  ; VAR body: STRING; VAR err: GO.Error);

  VAR
    run: Run;
    i, count: INTEGER;

BEGIN
  count := Vnet.PackCount(packs);
  run := NewRun(sizes, count, FALSE);
  FOR i := 1 TO count DO
    Queue(run, remote + "/objects", "", Vnet.PackAt(packs, i - 1)
      , i)
  END;
  IF streams > count THEN
    streams := count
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

(* Send the objects missing (their sizes in sizes, total of
   them) and set HEAD to head by url (/push of remote); the
   result is that of the failed or the last request. *)

PROCEDURE Upload*(remote, url, head: STRING; missing: Vcol.
  StrList; sizes: Vcol.Map; total: INTEGER; VAR status: INTEGER;
  VAR body: STRING; VAR err: GO.Error);

  VAR
    packs: Vnet.PackList;
    run: Run;
    count, streams: INTEGER;

BEGIN
  (* left by a run that was killed *)
  Vstore.RemoveTemps("push-");
  streams := Vnet.Streams();
  packs := Vnet.Packs(sizes);
  count := Vnet.PackCount(packs);
  IF (streams = 1) OR (count = 1) THEN
    InTurn(remote, url, head, packs, sizes, status, body, err)
  ELSE
    AtOnce(remote, url, head, packs, sizes, total, streams,
      status, body, err)
  END;
  IF (err = NIL) & (status = 404) & (count > 1) THEN
    Vstore.PrintLn("Old server (no /objects): sending one pack.")
      ;
    run := NewRun(sizes, 1, TRUE);
    Queue(run, url, head, missing, 1);
    Execute(run, 1);
    Result(run, status, body, err)
  END
END Upload;

END Vpush.
