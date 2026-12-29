MODULE Vscan;

(* Ignore rules, workspace walk and .myvcs/INDEX StatCache. *)

IMPORT Files, GO, Json, Os, Regexp, Strings, Time, Vcol, Vprog,
  Vsig, Vstore, Vvalid;

TYPE
  IgnoreMatcher* = POINTER TO IgnoreMatcherDesc;
  IgnoreMatcherDesc* = RECORD
    exact*, nameGlobs*, pathGlobs*: Vcol.Map;
    fold*: BOOLEAN
  END;
  StatCache* = POINTER TO StatCacheDesc;
  StatCacheDesc* = RECORD
    old*, new*: Vcol.Map
  END;
  ScanJob = POINTER TO ScanJobDesc;
  ScanJobDesc = RECORD
    rel, path, sha: STRING;
    before, after: Files.Info;
    startNs: INTEGER;
    afterOk: BOOLEAN;
    err: GO.Error
  END;
  ScanCtx = POINTER TO ScanCtxDesc;
  ScanCtxDesc = RECORD
    jobs, results: GO.Chan;
    todoRel, todoPath: Vcol.StrList;
    todoMeta: Vcol.Map;
    store, aborted: BOOLEAN;
    mu: GO.Mutex
  END;

PROCEDURE AddDefaults(dst: Vcol.Map);
BEGIN
  Vcol.PutSet(dst, ".myvcs");
  Vcol.PutSet(dst, ".git");
  Vcol.PutSet(dst, "__pycache__");
  Vcol.PutSet(dst, ".DS_Store");
  Vcol.PutSet(dst, "Thumbs.db");
  Vcol.PutSet(dst, "dist");
  Vcol.PutSet(dst, "build");
  Vcol.PutSet(dst, "node_modules");
  Vcol.PutSet(dst, ".venv");
  Vcol.PutSet(dst, "venv");
  Vcol.PutSet(dst, ".idea");
  Vcol.PutSet(dst, ".vscode");
  Vcol.PutSet(dst, "*.pyc");
  Vcol.PutSet(dst, "*.pyo");
  Vcol.PutSet(dst, "*.log");
  Vcol.PutSet(dst, "*.tmp")
END AddDefaults;

PROCEDURE GetIgnoreSet*(): Vcol.Map;

  VAR
    m: Vcol.Map;
    text, line: STRING;
    err: GO.Error;
    lines: Strings.List;
    i: INTEGER;

BEGIN
  m := Vcol.NewMap();
  AddDefaults(m);
  IF Files.Exists(".myvcsignore") THEN
    text := Files.ReadText(".myvcsignore", err);
    IF err = NIL THEN
      lines := Strings.SplitLines(text);
      FOR i := 0 TO Strings.Count(lines) - 1 DO
        line := Strings.TrimSpace(Strings.Item(lines, i));
        IF (line # "") & ~Strings.HasPrefix(line, "#") THEN
          line := Strings.TrimRight(line, "/");
          IF line # "" THEN
            Vcol.PutSet(m, line)
          END
        END
      END
    END
  END;
  RETURN m
END GetIgnoreSet;

PROCEDURE HasGlob(s: STRING): BOOLEAN;

  VAR
    i, n: INTEGER;
    c: CHAR;
    hit: BOOLEAN;

BEGIN
  n := LEN(s);
  hit := FALSE;
  i := 0;
  WHILE ~hit & (i < n) DO
    c := s[i];
    IF (c = "*") OR (c = "?") OR (c = "[") OR (c = "]") THEN
      hit := TRUE
    END;
    INC(i)
  END;
  RETURN hit
END HasGlob;

PROCEDURE NewIgnoreMatcher*(): IgnoreMatcher;

  VAR
    m: IgnoreMatcher;
    ig: Vcol.Map;
    c: Vcol.Cursor;
    p: STRING;

BEGIN
  NEW(m);
  m.exact := Vcol.NewMap();
  m.nameGlobs := Vcol.NewMap();
  m.pathGlobs := Vcol.NewMap();
  m.fold := (Os.Goos() = "windows");
  ig := GetIgnoreSet();
  IF Vcol.First(ig, c) THEN
    REPEAT
      p := Vcol.CurKey(c);
      IF Strings.Contains(p, "/") THEN
        p := Strings.TrimLeft(p, "/");
        IF m.fold THEN
          p := Strings.Lower(p)
        END;
        Vcol.PutSet(m.pathGlobs, p)
      ELSIF HasGlob(p) THEN
        IF m.fold THEN
          p := Strings.Lower(p)
        END;
        Vcol.PutSet(m.nameGlobs, p)
      ELSE
        Vcol.PutSet(m.exact, p)
      END
    UNTIL ~Vcol.Next(c)
  END;
  RETURN m
END NewIgnoreMatcher;

PROCEDURE MatchAny(globs: Vcol.Map; s: STRING): BOOLEAN;

  VAR
    c: Vcol.Cursor;
    hit: BOOLEAN;

BEGIN
  hit := FALSE;
  IF Vcol.First(globs, c) THEN
    REPEAT
      IF Regexp.Match(Vcol.CurKey(c), s) THEN
        hit := TRUE
      END
    UNTIL hit OR ~Vcol.Next(c)
  END;
  RETURN hit
END MatchAny;

PROCEDURE IsIgnored*(m: IgnoreMatcher; name, rel: STRING):
  BOOLEAN;

  VAR
    chkN, chkR: STRING;
    hit: BOOLEAN;

BEGIN
  hit := Vcol.Has(m.exact, name);
  IF ~hit & (Vcol.MapLen(m.nameGlobs) > 0) THEN
    chkN := name;
    IF m.fold THEN
      chkN := Strings.Lower(name)
    END;
    hit := MatchAny(m.nameGlobs, chkN)
  END;
  IF ~hit & (Vcol.MapLen(m.pathGlobs) > 0) THEN
    chkR := rel;
    IF chkR = "" THEN
      chkR := name
    END;
    IF m.fold THEN
      chkR := Strings.Lower(chkR)
    END;
    hit := MatchAny(m.pathGlobs, chkR)
  END;
  RETURN hit
END IsIgnored;

PROCEDURE Parents*(rel: STRING; dst: Vcol.Map);

  VAR
    pos: INTEGER;
    cur: STRING;

BEGIN
  cur := rel;
  pos := Strings.FindLast(cur, "/");
  WHILE pos >= 0 DO
    cur := Strings.Slice(cur, 0, pos);
    Vcol.PutSet(dst, cur);
    pos := Strings.FindLast(cur, "/")
  END
END Parents;

PROCEDURE JoinRel(base, name: STRING): STRING;

  VAR
    res: STRING;

BEGIN
  IF base = "" THEN
    res := name
  ELSE
    res := base + "/" + name
  END;
  RETURN res
END JoinRel;

PROCEDURE WalkDir(dir, base: STRING; inside: BOOLEAN; m:
  IgnoreMatcher; tracked, trackedDirs: Vcol.Map; outRel, outPath
  : Vcol.StrList);

  VAR
    lst: Files.List;
    err: GO.Error;
    i, n: INTEGER;
    name, rel, full: STRING;
    skip, subIn: BOOLEAN;

BEGIN
  lst := Files.ListDir(dir, err);
  IF err # NIL THEN
    Vprog.Clear();
    Vstore.Fail("Error: cannot read directory '" + dir + "': " +
      Vstore.FormatErr(err) +
      ". Fix the access rights or add it to .myvcsignore.")
  END;
  n := Files.Count(lst);
  FOR i := 0 TO n - 1 DO
    IF ~Files.EntryIsDir(lst, i) THEN
      name := Files.EntryName(lst, i);
      full := Files.Join(dir, name);
      IF ~(Files.EntryIsLink(lst, i) & Files.IsDir(full)) THEN
        rel := JoinRel(base, name);
        skip := inside OR IsIgnored(m, name, rel);
        IF ~skip OR Vcol.Has(tracked, rel) THEN
          Vcol.ListAdd(outRel, rel);
          Vcol.ListAdd(outPath, full)
        END
      END
    END
  END;
  FOR i := 0 TO n - 1 DO
    IF Files.EntryIsDir(lst, i) & ~Files.EntryIsLink(lst, i) THEN
      name := Files.EntryName(lst, i);
      rel := JoinRel(base, name);
      subIn := inside OR IsIgnored(m, name, rel);
      IF ~subIn OR Vcol.Has(trackedDirs, rel) THEN
        WalkDir(Files.Join(dir, name), rel, subIn, m, tracked,
          trackedDirs, outRel, outPath)
      END
    END
  END
END WalkDir;

(* rel is base or lies below it; base "" holds all. Case is
   folded where the file system folds it. *)

PROCEDURE Under(rel, base: STRING): BOOLEAN;

  VAR
    i, p: INTEGER;
    head: STRING;
    res: BOOLEAN;

BEGIN
  res := base = "";
  IF ~res THEN
    (* as many components of rel as base has *)
    p := -1;
    i := Strings.Find(base, "/", 0);
    WHILE i >= 0 DO
      p := Strings.Find(rel, "/", p + 1);
      i := Strings.Find(base, "/", i + 1)
    END;
    p := Strings.Find(rel, "/", p + 1);
    IF p >= 0 THEN
      head := Strings.Slice(rel, 0, p);
      res := head = base;
      IF ~res & Vvalid.CaseInsensitive() THEN
        res := Strings.Lower(head) = Strings.Lower(base)
      END
    END
  END;
  RETURN res
END Under;

(* The files of the folder base ("": of the working copy). *)

PROCEDURE IterWorkspaceFiles(base: STRING; outRel, outPath: Vcol.
  StrList);

  VAR
    tracked, trackedDirs: Vcol.Map;
    ok: BOOLEAN;
    c: Vcol.Cursor;
    m: IgnoreMatcher;
    dir: STRING;

BEGIN
  tracked := Vstore.CommitTree(Vstore.GetHead(), ok);
  IF ~ok THEN
    tracked := Vcol.NewMap()
  END;
  trackedDirs := Vcol.NewMap();
  IF Vcol.First(tracked, c) THEN
    REPEAT
      Parents(Vcol.CurKey(c), trackedDirs)
    UNTIL ~Vcol.Next(c)
  END;
  m := NewIgnoreMatcher();
  dir := base;
  IF dir = "" THEN
    dir := "."
  END;
  WalkDir(dir, base, FALSE, m, tracked, trackedDirs, outRel,
    outPath)
END IterWorkspaceFiles;

PROCEDURE NewStatCache*(): StatCache;

  VAR
    c: StatCache;
    text, k, sha: STRING;
    err, jerr: GO.Error;
    n, arr: Json.Node;
    i, sz, mt: INTEGER;
    ok1, ok2, ok3: BOOLEAN;

BEGIN
  NEW(c);
  c.old := Vcol.NewMap();
  c.new := Vcol.NewMap();
  IF Files.Exists(Vstore.IndexFile) THEN
    text := Files.ReadText(Vstore.IndexFile, err);
    IF err = NIL THEN
      n := Json.Parse(text, jerr);
      IF (jerr = NIL) & (Json.Kind(n) = 5) THEN
        FOR i := 0 TO Json.KeyCount(n) - 1 DO
          k := Json.KeyAt(n, i);
          arr := Json.Get(n, k);
          IF (Json.Kind(arr) = 4) & (Json.Len(arr) = 3) THEN
            sz := Json.Int(Json.At(arr, 0), ok1);
            mt := Json.Int(Json.At(arr, 1), ok2);
            sha := Json.Str(Json.At(arr, 2), ok3);
            IF ok1 & ok2 & ok3 & Vvalid.IsSha(sha) THEN
              Vcol.PutStat(c.old, k, sha, sz, mt)
            END
          END
        END
      END
    END
  END;
  RETURN c
END NewStatCache;

PROCEDURE Cached*(c: StatCache; rel: STRING; st: Files.Info;
  store: BOOLEAN): STRING;

  VAR
    sha, res: STRING;
    sz, mt: INTEGER;

BEGIN
  res := "";
  IF Vcol.GetStat(c.old, rel, sha, sz, mt) & (sz = st.Size) & (
    mt = st.MtimeNs) & (~store OR Vstore.ObjectExists(sha)) THEN
    Vcol.PutStat(c.new, rel, sha, sz, mt);
    res := sha
  END;
  RETURN res
END Cached;

PROCEDURE Put*(c: StatCache; rel, path, sha: STRING; knownAt:
  INTEGER; before: Files.Info);

  VAR
    st: Files.Info;

BEGIN
  IF (Files.Stat(path, st) = NIL) & (st.Size = before.Size) & (st
    .MtimeNs = before.MtimeNs) & (st.MtimeNs + Vstore.RacyNs <=
    knownAt) THEN
    Vcol.PutStat(c.new, rel, sha, st.Size, st.MtimeNs)
  END
END Put;

PROCEDURE IsAborted(ctx: ScanCtx): BOOLEAN;

  VAR
    stop: BOOLEAN;

BEGIN
  GO.Lock(ctx.mu);
  stop := ctx.aborted;
  GO.Unlock(ctx.mu);
  RETURN stop
END IsAborted;

PROCEDURE SetAborted(ctx: ScanCtx);
BEGIN
  GO.Lock(ctx.mu);
  ctx.aborted := TRUE;
  GO.Unlock(ctx.mu)
END SetAborted;

PROCEDURE ScanFeeder(ctx: ScanCtx);

  VAR
    i, n, sz, mt: INTEGER;
    rel, path, dummy: STRING;
    job: ScanJob;
    ok: BOOLEAN;

BEGIN
  n := Vcol.ListLen(ctx.todoRel);
  i := 0;
  WHILE (i < n) & ~IsAborted(ctx) & ~Vsig.Stopped() DO
    rel := Vcol.ListGet(ctx.todoRel, i);
    path := Vcol.ListGet(ctx.todoPath, i);
    ok := Vcol.GetStat(ctx.todoMeta, rel, dummy, sz, mt);
    NEW(job);
    job.rel := rel;
    job.path := path;
    job.before.Size := sz;
    job.before.MtimeNs := mt;
    GO.Send(ctx.jobs, job);
    INC(i)
  END;
  GO.Close(ctx.jobs)
END ScanFeeder;

PROCEDURE ScanWorker(ctx: ScanCtx);

  VAR
    job: ScanJob;

BEGIN
  WHILE GO.Receive(ctx.jobs, job) DO
    IF ~IsAborted(ctx) & ~Vsig.Stopped() THEN
      job.startNs := Time.UnixNs();
      IF ctx.store THEN
        job.sha := Vstore.StoreFile(job.path, job.err)
      ELSE
        job.sha := Vstore.FileSha(job.path, job.err)
      END;
      IF job.err = NIL THEN
        job.afterOk := (Files.Stat(job.path, job.after) = NIL)
      END;
      Vprog.Add();
      GO.Send(ctx.results, job)
    END
  END;
  job := NIL;
  GO.Send(ctx.results, job)
END ScanWorker;

PROCEDURE RunParallelScan(c: StatCache; ctx: ScanCtx; out: Vcol.
  Map; VAR err: GO.Error);

  VAR
    nTodo, nw, i, doneCnt: INTEGER;
    job: ScanJob;
    label: STRING;
    ok: BOOLEAN;

BEGIN
  nTodo := Vcol.ListLen(ctx.todoRel);
  nw := Vstore.Workers;
  IF nTodo < nw THEN
    nw := nTodo
  END;
  GO.Open(ctx.jobs, nw * 2);
  GO.Open(ctx.results, nw * 2);
  IF ctx.store THEN
    label := "scanning files"
  ELSE
    label := "scanning working copy"
  END;
  Vprog.Open(label, nTodo, "files");
  Vsig.EnterPool;
  FOR i := 1 TO nw DO
    GO.Spawn1(ScanWorker, ctx)
  END;
  GO.Spawn1(ScanFeeder, ctx);
  doneCnt := 0;
  WHILE doneCnt < nw DO
    ok := GO.Receive(ctx.results, job);
    IF job = NIL THEN
      INC(doneCnt)
    ELSIF job.err # NIL THEN
      IF err = NIL THEN
        err := job.err
      END;
      SetAborted(ctx)
    ELSIF err = NIL THEN
      Vcol.Put(out, job.rel, job.sha);
      IF job.afterOk & (job.after.Size = job.before.Size) & (job.
        after.MtimeNs = job.before.MtimeNs) & (job.after.MtimeNs
        + Vstore.RacyNs <= job.startNs) THEN
        Vcol.PutStat(c.new, job.rel, job.sha, job.after.Size, job
          .after.MtimeNs)
      END
    END
  END;
  Vsig.LeavePool;
  Vprog.Close;
  Vsig.AbortIfStopped
END RunParallelScan;

(* The INDEX entries of files outside base stay. *)

PROCEDURE KeepOutside(c: StatCache; base: STRING);

  VAR
    cur: Vcol.Cursor;

BEGIN
  IF Vcol.First(c.old, cur) THEN
    REPEAT
      IF ~Under(Vcol.CurKey(cur), base) THEN
        Vcol.PutStat(c.new, Vcol.CurKey(cur), Vcol.CurVal(cur),
          Vcol.CurInt(cur), Vcol.CurInt2(cur))
      END
    UNTIL ~Vcol.Next(cur)
  END
END KeepOutside;

PROCEDURE Scan*(c: StatCache; base: STRING; store: BOOLEAN; VAR
  err: GO.Error): Vcol.Map;

  VAR
    out: Vcol.Map;
    outRel, outPath: Vcol.StrList;
    ctx: ScanCtx;
    i, n: INTEGER;
    rel, path, sha: STRING;
    st: Files.Info;

BEGIN
  err := NIL;
  out := Vcol.NewMap();
  outRel := Vcol.NewList();
  outPath := Vcol.NewList();
  Vprog.Open("listing files", 0, "files");
  IterWorkspaceFiles(base, outRel, outPath);
  KeepOutside(c, base);
  NEW(ctx);
  ctx.todoRel := Vcol.NewList();
  ctx.todoPath := Vcol.NewList();
  ctx.todoMeta := Vcol.NewMap();
  ctx.store := store;
  n := Vcol.ListLen(outRel);
  i := 0;
  WHILE (i < n) & (err = NIL) DO
    rel := Vcol.ListGet(outRel, i);
    path := Vcol.ListGet(outPath, i);
    err := Files.Stat(path, st);
    IF err = NIL THEN
      sha := Cached(c, rel, st, store);
      IF sha # "" THEN
        Vcol.Put(out, rel, sha)
      ELSE
        Vcol.ListAdd(ctx.todoRel, rel);
        Vcol.ListAdd(ctx.todoPath, path);
        Vcol.PutStat(ctx.todoMeta, rel, "", st.Size, st.MtimeNs)
      END;
      Vprog.Add()
    END;
    INC(i)
  END;
  Vprog.Close;
  IF (err = NIL) & (Vcol.ListLen(ctx.todoRel) > 0) THEN
    RunParallelScan(c, ctx, out, err)
  END;
  RETURN out
END Scan;

PROCEDURE Save*(c: StatCache);

  VAR
    obj, arr: Json.Node;
    cur: Vcol.Cursor;
    err: GO.Error;

BEGIN
  IF ~Vcol.EqualStat(c.new, c.old) & Files.IsDir(Vstore.VcsDir)
    THEN
    obj := Json.NewObj();
    IF Vcol.First(c.new, cur) THEN
      REPEAT
        arr := Json.NewArr();
        Json.Add(arr, Json.NewInt(Vcol.CurInt(cur)));
        Json.Add(arr, Json.NewInt(Vcol.CurInt2(cur)));
        Json.Add(arr, Json.NewStr(Vcol.CurVal(cur)));
        Json.Set(obj, Vcol.CurKey(cur), arr)
      UNTIL ~Vcol.Next(cur)
    END;
    err := Vstore.AtomicWriteBytes(Vstore.IndexFile, Vstore.
      JsonEncodeAscii(obj, {2}), FALSE)
  END
END Save;

PROCEDURE ScanFolder*(base: STRING; store: BOOLEAN; VAR err: GO.
  Error): Vcol.Map;

  VAR
    c: StatCache;
    out: Vcol.Map;

BEGIN
  c := NewStatCache();
  out := Scan(c, base, store, err);
  IF err = NIL THEN
    Save(c)
  END;
  RETURN out
END ScanFolder;

PROCEDURE ScanWorkspace*(store: BOOLEAN; VAR err: GO.Error): Vcol
  .Map;
  RETURN ScanFolder("", store, err)
END ScanWorkspace;

PROCEDURE SnapshotTree*(VAR err: GO.Error): Vcol.Map;
BEGIN
  RETURN ScanWorkspace(TRUE, err)
END SnapshotTree;

END Vscan.
