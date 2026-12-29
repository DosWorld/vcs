MODULE Vwork;

(* Working copy updates: Materialize, ResumeMaterialize,
   RequireClean, RequireNoRebase, CleanupEmptyDirs. *)

IMPORT Files, GO, Json, Strings, Vcol, Vprog, Vscan, Vsig, Vstore
  , Vvalid;

TYPE
  CopyJob = POINTER TO CopyJobDesc;
  CopyJobDesc = RECORD
    rel, sha: STRING;
    corrupt: BOOLEAN;
    err: GO.Error
  END;
  CopyCtx = POINTER TO CopyCtxDesc;
  CopyCtxDesc = RECORD
    todo: Vcol.StrList;
    tree: Vcol.Map;
    jobs, results: GO.Chan;
    aborted: BOOLEAN;
    mu: GO.Mutex
  END;

PROCEDURE RequireNoRebase*;
BEGIN
  IF Files.Exists(Vstore.RebaseFile) THEN
    Vstore.Fail(Vcol.Cat("Error: pull rebase in progress. ",
      "Resolve conflicts and run 'vcs pull --continue' or ") +
      "'vcs pull --abort'.")
  END
END RequireNoRebase;

PROCEDURE RequireClean*(op: STRING; force: BOOLEAN): Vcol.Map;

  VAR
    current, old: Vcol.Map;
    err: GO.Error;
    ok: BOOLEAN;
    c: Vcol.Cursor;
    hint: STRING;
    dirty: BOOLEAN;

BEGIN
  current := Vscan.ScanWorkspace(FALSE, err);
  IF err # NIL THEN
    Vstore.Fail("Error: " + Vstore.FormatErr(err))
  END;
  old := Vstore.CommitTree(Vstore.GetHead(), ok);
  IF ~ok THEN
    Vstore.FailCorrupt(Vstore.GetHead())
  END;
  dirty := FALSE;
  IF ~force & Vcol.First(old, c) THEN
    REPEAT
      IF Vcol.GetOr(current, Vcol.CurKey(c), "") # Vcol.CurVal(c
        ) THEN
        dirty := TRUE
      END
    UNTIL dirty OR ~Vcol.Next(c)
  END;
  IF dirty THEN
    IF op = "pull" THEN
      hint := ""
    ELSE
      hint := " (or pass -f)"
    END;
    Vstore.Fail("Error: uncommitted changes; " + op +
      " would overwrite them." + 0AX +
      "Commit them, or discard with 'vcs reset --hard'" + hint +
      ".")
  END;
  RETURN current
END RequireClean;

(* Folders below dir, the deepest first; ignored ones are not
   entered. *)

PROCEDURE WalkDirsBottomUp(dir, base: STRING; m: Vscan.
  IgnoreMatcher; out: Vcol.StrList);

  VAR
    lst: Files.List;
    err: GO.Error;
    i: INTEGER;
    name, rel: STRING;

BEGIN
  lst := Files.ListDir(dir, err);
  IF err = NIL THEN
    FOR i := 0 TO Files.Count(lst) - 1 DO
      IF Files.EntryIsDir(lst, i) & ~Files.EntryIsLink(lst, i)
        THEN
        name := Files.EntryName(lst, i);
        IF base = "" THEN
          rel := name
        ELSE
          rel := base + "/" + name
        END;
        IF ~Vscan.IsIgnored(m, name, rel) THEN
          WalkDirsBottomUp(Files.Join(dir, name), rel, m, out);
          Vcol.ListAdd(out, rel)
        END
      END
    END
  END
END WalkDirsBottomUp;

PROCEDURE BasePosix*(rel: STRING): STRING;

  VAR
    pos: INTEGER;
    res: STRING;

BEGIN
  pos := Strings.FindLast(rel, "/");
  IF pos >= 0 THEN
    res := Strings.Slice(rel, pos + 1, LEN(rel))
  ELSE
    res := rel
  END;
  RETURN res
END BasePosix;

(* Remove the empty folders that hold no file of keepPaths:
   those above the files of only, or (only = NIL) all below the
   folder base ("": the working copy), base itself not. *)

PROCEDURE CleanupEmptyDirs*(keepPaths: Vcol.Map; only: Vcol.
  StrList; base: STRING);

  VAR
    keep, dirSet: Vcol.Map;
    c: Vcol.Cursor;
    dirs: Vcol.StrList;
    i: INTEGER;
    rel, top: STRING;
    m: Vscan.IgnoreMatcher;
    err: GO.Error;

BEGIN
  keep := Vcol.NewMap();
  IF (keepPaths # NIL) & Vcol.First(keepPaths, c) THEN
    REPEAT
      Vscan.Parents(Vcol.CurKey(c), keep)
    UNTIL ~Vcol.Next(c)
  END;
  m := Vscan.NewIgnoreMatcher();
  IF only = NIL THEN
    dirs := Vcol.NewList();
    top := base;
    IF top = "" THEN
      top := "."
    END;
    WalkDirsBottomUp(top, base, m, dirs)
  ELSE
    dirSet := Vcol.NewMap();
    FOR i := 0 TO Vcol.ListLen(only) - 1 DO
      Vscan.Parents(Vcol.ListGet(only, i), dirSet)
    END;
    dirs := Vcol.Keys(dirSet);
    Vcol.SortDepthDesc(dirs)
  END;
  FOR i := 0 TO Vcol.ListLen(dirs) - 1 DO
    rel := Vcol.ListGet(dirs, i);
    IF ~Vcol.Has(keep, rel) & ~Vscan.IsIgnored(m, BasePosix(rel)
      , rel) THEN
      err := Files.Remove(rel)
    END
  END
END CleanupEmptyDirs;

PROCEDURE WalkBlocked(dir, base: STRING; tree, current: Vcol.Map)
  : BOOLEAN;

  VAR
    lst: Files.List;
    err: GO.Error;
    i: INTEGER;
    name, sub: STRING;
    hit: BOOLEAN;

BEGIN
  hit := FALSE;
  lst := Files.ListDir(dir, err);
  IF err = NIL THEN
    i := 0;
    WHILE ~hit & (i < Files.Count(lst)) DO
      name := Files.EntryName(lst, i);
      sub := base + "/" + name;
      IF Files.EntryIsDir(lst, i) & ~Files.EntryIsLink(lst, i)
        THEN
        hit := WalkBlocked(Files.Join(dir, name), sub, tree,
          current)
      ELSIF Vcol.Has(tree, sub) OR ~Vcol.Has(current, sub) THEN
        hit := TRUE
      END;
      INC(i)
    END
  END;
  RETURN hit
END WalkBlocked;

PROCEDURE BlockedDir(tree, current: Vcol.Map; rel: STRING):
  BOOLEAN;

  VAR
    res: BOOLEAN;

BEGIN
  res := FALSE;
  IF Files.IsDir(rel) THEN
    res := WalkBlocked(rel, rel, tree, current)
  END;
  RETURN res
END BlockedDir;

PROCEDURE HeadTree(current: Vcol.Map): Vcol.Map;

  VAR
    m: Vcol.Map;
    ok: BOOLEAN;

BEGIN
  m := Vstore.CommitTree(Vstore.GetHead(), ok);
  IF ~ok THEN
    m := current
  END;
  RETURN m
END HeadTree;

PROCEDURE CopyAborted(ctx: CopyCtx): BOOLEAN;

  VAR
    stop: BOOLEAN;

BEGIN
  GO.Lock(ctx.mu);
  stop := ctx.aborted;
  GO.Unlock(ctx.mu);
  RETURN stop
END CopyAborted;

PROCEDURE SetCopyAborted(ctx: CopyCtx);
BEGIN
  GO.Lock(ctx.mu);
  ctx.aborted := TRUE;
  GO.Unlock(ctx.mu)
END SetCopyAborted;

PROCEDURE CopyFeeder(ctx: CopyCtx);

  VAR
    i, n: INTEGER;
    rel, sha: STRING;
    job: CopyJob;
    ok: BOOLEAN;

BEGIN
  n := Vcol.ListLen(ctx.todo);
  i := 0;
  WHILE (i < n) & ~CopyAborted(ctx) & ~Vsig.Stopped() DO
    rel := Vcol.ListGet(ctx.todo, i);
    ok := Vcol.Get(ctx.tree, rel, sha);
    NEW(job);
    job.rel := rel;
    job.sha := sha;
    GO.Send(ctx.jobs, job);
    INC(i)
  END;
  GO.Close(ctx.jobs)
END CopyFeeder;

PROCEDURE CopyWorker(ctx: CopyCtx);

  VAR
    job: CopyJob;

BEGIN
  WHILE GO.Receive(ctx.jobs, job) DO
    IF ~CopyAborted(ctx) & ~Vsig.Stopped() THEN
      Vstore.CheckoutObject(job.sha, job.rel, job.corrupt, job.
        err);
      Vprog.Add();
      GO.Send(ctx.results, job)
    END
  END;
  job := NIL;
  GO.Send(ctx.results, job)
END CopyWorker;

PROCEDURE FailBusy(rel: STRING; err: GO.Error);
BEGIN
  Vstore.Fail("Error: cannot change '" + rel + "': " + Vstore.
    FormatErr(err) + "." + 0AX +
    "The working copy is partly updated. Close the " +
    "program using the file, then run any vcs command " +
    "(e.g. 'vcs status') to finish; or 'vcs reset --soft' " +
    "to keep the files as they are.")
END FailBusy;

PROCEDURE CopyTodo(todo: Vcol.StrList; tree: Vcol.Map);

  VAR
    ctx: CopyCtx;
    nTodo, nw, i, doneCnt: INTEGER;
    job: CopyJob;
    ok, badCorrupt: BOOLEAN;
    badSha, busyRel: STRING;
    busyErr, derr: GO.Error;

BEGIN
  nTodo := Vcol.ListLen(todo);
  IF nTodo > 0 THEN
    NEW(ctx);
    ctx.todo := todo;
    ctx.tree := tree;
    nw := Vstore.Workers;
    IF nTodo < nw THEN
      nw := nTodo
    END;
    GO.Open(ctx.jobs, nw * 2);
    GO.Open(ctx.results, nw * 2);
    Vprog.Open("copying files", nTodo, "files");
    Vsig.EnterPool;
    FOR i := 1 TO nw DO
      GO.Spawn1(CopyWorker, ctx)
    END;
    GO.Spawn1(CopyFeeder, ctx);
    badCorrupt := FALSE;
    busyErr := NIL;
    doneCnt := 0;
    WHILE doneCnt < nw DO
      ok := GO.Receive(ctx.results, job);
      IF job = NIL THEN
        INC(doneCnt)
      ELSIF job.corrupt THEN
        IF ~badCorrupt & (busyErr = NIL) THEN
          badCorrupt := TRUE;
          badSha := job.sha
        END;
        SetCopyAborted(ctx)
      ELSIF job.err # NIL THEN
        IF ~badCorrupt & (busyErr = NIL) THEN
          busyErr := job.err;
          busyRel := job.rel
        END;
        SetCopyAborted(ctx)
      END
    END;
    Vsig.LeavePool;
    Vprog.Close;
    Vsig.AbortIfStopped;
    IF badCorrupt THEN
      derr := Files.Remove(Vstore.TargetFile);
      Vstore.Fail("Error: object " + Strings.Slice(badSha, 0, 12
        ) + " is corrupted (run 'vcs fsck'). The working copy "
        + "is partly updated, HEAD unchanged.")
    ELSIF busyErr # NIL THEN
      FailBusy(busyRel, busyErr)
    END
  END
END CopyTodo;

PROCEDURE PrintListFail(title, tail: STRING; lst: Vcol.StrList);

  VAR
    i, n, lim: INTEGER;

BEGIN
  Vstore.PrintLn(title);
  n := Vcol.ListLen(lst);
  lim := 10;
  IF n < lim THEN
    lim := n
  END;
  FOR i := 0 TO lim - 1 DO
    Vstore.PrintLn("  " + Vcol.ListGet(lst, i))
  END;
  IF n > 10 THEN
    Vstore.PrintLn("  ... and " + Strings.IntToStr(n - 10) +
      " more")
  END;
  Vstore.Fail(tail)
END PrintListFail;

PROCEDURE KeepScannedCache(cache: Vscan.StatCache; current: Vcol.
  Map);

  VAR
    c: Vcol.Cursor;

BEGIN
  IF Vcol.First(cache.old, c) THEN
    REPEAT
      IF Vcol.Has(current, Vcol.CurKey(c)) THEN
        Vcol.PutStat(cache.new, Vcol.CurKey(c), Vcol.CurVal(c),
          Vcol.CurInt(c), Vcol.CurInt2(c))
      END
    UNTIL ~Vcol.Next(c)
  END
END KeepScannedCache;

PROCEDURE WriteTarget(tree: Vcol.Map; head: STRING; hasHead:
  BOOLEAN);

  VAR
    tgt: Json.Node;
    err: GO.Error;

BEGIN
  tgt := Json.NewObj();
  Json.Set(tgt, "tree", Json.NewStr(Vstore.StoreTree(tree)));
  IF hasHead THEN
    Json.Set(tgt, "head", Json.NewStr(head))
  ELSE
    Json.Set(tgt, "head", Json.NewNull())
  END;
  err := Vstore.AtomicWriteText(Vstore.TargetFile, Vstore.
    JsonEncodeAscii(tgt, {}));
  IF err # NIL THEN
    Vstore.Fail("Error: " + Vstore.FormatErr(err))
  END
END WriteTarget;

PROCEDURE CheckPreconditions(tree, current, old: Vcol.Map; todo:
  Vcol.StrList; overwrite: BOOLEAN);

  VAR
    clash: Vcol.StrList;
    i: INTEGER;
    rel, sha, minLost, minBlk: STRING;
    ok: BOOLEAN;

BEGIN
  clash := Vcol.NewList();
  minLost := "";
  minBlk := "";
  Vprog.Open("checking working copy", Vcol.ListLen(todo), "files"
    );
  FOR i := 0 TO Vcol.ListLen(todo) - 1 DO
    rel := Vcol.ListGet(todo, i);
    ok := Vcol.Get(tree, rel, sha);
    IF Vcol.Has(current, rel) & ~Vcol.Has(old, rel) THEN
      Vcol.ListAdd(clash, rel)
    END;
    IF ~Vstore.ObjectExists(sha) THEN
      IF (minLost = "") OR (rel < minLost) THEN
        minLost := rel
      END
    ELSIF ~Vcol.Has(current, rel) & BlockedDir(tree, current, rel
      ) THEN
      IF (minBlk = "") OR (rel < minBlk) THEN
        minBlk := rel
      END
    END;
    Vprog.Add()
  END;
  Vprog.Close;
  IF (Vcol.ListLen(clash) > 0) & ~overwrite THEN
    Vcol.Sort(clash);
    PrintListFail("Error: untracked files would be overwritten:"
      , Vcol.Cat("Move or commit them; or pass -f (pull: ",
      "commit them first). Working copy not changed."), clash)
  END;
  IF minLost # "" THEN
    Vstore.Fail("Error: object of '" + minLost +
      "' is missing (run 'vcs fsck'). Working copy not " +
      "changed.")
  END;
  IF minBlk # "" THEN
    Vstore.Fail("Error: '" + minBlk + "' is a directory " +
      "with untracked or ignored files; cannot replace it " +
      "with a file. Working copy not changed.")
  END
END CheckPreconditions;

PROCEDURE Materialize*(tree: Vcol.Map; head: STRING; hasHead:
  BOOLEAN; current: Vcol.Map; overwrite: BOOLEAN);

  VAR
    problem, rel: STRING;
    cache: Vscan.StatCache;
    err: GO.Error;
    todo, gone: Vcol.StrList;
    c: Vcol.Cursor;
    old: Vcol.Map;
    i: INTEGER;
    ok: BOOLEAN;

BEGIN
  problem := Vvalid.TreeProblem(tree, Vvalid.CaseInsensitive());
  IF problem # "" THEN
    Vstore.Fail("Error: cannot check out this tree: " + problem
      + ". Working copy not changed.")
  END;
  cache := Vscan.NewStatCache();
  IF current = NIL THEN
    current := Vscan.Scan(cache, "", FALSE, err);
    IF err # NIL THEN
      Vstore.Fail("Error: " + Vstore.FormatErr(err))
    END
  ELSE
    KeepScannedCache(cache, current)
  END;
  todo := Vcol.NewList();
  IF Vcol.First(tree, c) THEN
    REPEAT
      rel := Vcol.CurKey(c);
      IF Vcol.GetOr(current, rel, "") # Vcol.CurVal(c) THEN
        Vcol.ListAdd(todo, rel)
      END
    UNTIL ~Vcol.Next(c)
  END;
  old := HeadTree(current);
  CheckPreconditions(tree, current, old, todo, overwrite);
  WriteTarget(tree, head, hasHead);
  gone := Vcol.NewList();
  IF Vcol.First(current, c) THEN
    REPEAT
      rel := Vcol.CurKey(c);
      IF ~Vcol.Has(tree, rel) & Vcol.Has(old, rel) THEN
        Vcol.ListAdd(gone, rel)
      END
    UNTIL ~Vcol.Next(c)
  END;
  Vprog.Open("removing files", Vcol.ListLen(gone), "files");
  FOR i := 0 TO Vcol.ListLen(gone) - 1 DO
    rel := Vcol.ListGet(gone, i);
    err := Vstore.RemoveFile(rel);
    IF err # NIL THEN
      Vprog.Close;
      FailBusy(rel, err)
    END;
    ok := Vcol.Delete(cache.new, rel);
    Vprog.Add()
  END;
  CleanupEmptyDirs(tree, gone, "");
  Vprog.Close;
  CopyTodo(todo, tree);
  FOR i := 0 TO Vcol.ListLen(todo) - 1 DO
    ok := Vcol.Delete(cache.new, Vcol.ListGet(todo, i))
  END;
  Vscan.Save(cache);
  IF hasHead THEN
    err := Vstore.AtomicWriteText(Vstore.HeadFile, head);
    IF err # NIL THEN
      Vstore.Fail("Error: " + Vstore.FormatErr(err))
    END
  END;
  err := Files.Remove(Vstore.TargetFile)
END Materialize;

PROCEDURE ParseTarget(VAR tree: Vcol.Map; VAR head: STRING; VAR
  hasHead: BOOLEAN);

  VAR
    text, treeSha: STRING;
    err, jerr: GO.Error;
    n, hn: Json.Node;
    ok: BOOLEAN;

BEGIN
  tree := NIL;
  head := "";
  hasHead := FALSE;
  text := Files.ReadText(Vstore.TargetFile, err);
  IF err = NIL THEN
    n := Json.Parse(text, jerr);
    IF (jerr = NIL) & (Json.Kind(n) = 5) & Json.Has(n, "tree") &
      Json.Has(n, "head") THEN
      treeSha := Json.Str(Json.Get(n, "tree"), ok);
      IF ok THEN
        hn := Json.Get(n, "head");
        IF Json.Kind(hn) = 0 THEN
          hasHead := FALSE;
          tree := Vstore.LoadTree(treeSha)
        ELSIF Json.Kind(hn) = 3 THEN
          hasHead := TRUE;
          head := Json.Str(hn, ok);
          tree := Vstore.LoadTree(treeSha)
        END
      END
    END
  END
END ParseTarget;

PROCEDURE ResumeMaterialize*;

  VAR
    tree, old, current: Vcol.Map;
    head, r, sha: STRING;
    hasHead, ok: BOOLEAN;
    err: GO.Error;
    changed: Vcol.StrList;
    c: Vcol.Cursor;

BEGIN
  IF Files.Exists(Vstore.TargetFile) THEN
    ParseTarget(tree, head, hasHead);
    IF tree = NIL THEN
      err := Files.Remove(Vstore.TargetFile);
      Vstore.PrintLn(Vcol.Cat("Warning: cannot finish an ",
        "interrupted checkout (journal broken); check 'vcs ") +
        "status', 'vcs reset --hard' if needed.")
    ELSE
      old := Vstore.CommitTree(Vstore.GetHead(), ok);
      IF ~ok THEN
        Vstore.Fail("Error: object " + Strings.Slice(Vstore.
          GetHead(), 0, 12) +
          " is missing or damaged; run 'vcs fsck'.")
      END;
      current := Vscan.ScanWorkspace(FALSE, err);
      IF err # NIL THEN
        Vstore.Fail("Error: " + Vstore.FormatErr(err))
      END;
      changed := Vcol.NewList();
      IF Vcol.First(current, c) THEN
        REPEAT
          r := Vcol.CurKey(c);
          sha := Vcol.CurVal(c);
          IF (Vcol.Has(tree, r) OR Vcol.Has(old, r)) & (sha #
            Vcol.GetOr(tree, r, "")) & (sha # Vcol.GetOr(old, r,
            "")) THEN
            Vcol.ListAdd(changed, r)
          END
        UNTIL ~Vcol.Next(c)
      END;
      IF Vcol.ListLen(changed) > 0 THEN
        Vcol.Sort(changed);
        PrintListFail(Vcol.Cat("Error: a checkout was ",
          "interrupted and these files were changed or ") +
          "added since:", Vcol.Cat(
          "Copy them away and run the command again ",
          "to finish the checkout; or 'vcs reset --soft' to ") +
          "keep all files as they are (HEAD stays " + Strings.
          Slice(Vstore.GetHead(), 0, 8) + ").", changed)
      END;
      Vstore.PrintLn("Finishing an interrupted checkout...");
      Materialize(tree, head, hasHead, current, TRUE)
    END
  END
END ResumeMaterialize;

END Vwork.
