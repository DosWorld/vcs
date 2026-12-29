MODULE Vcmd3;

(* Network and history commands: push, pull, reset, gc, clone. *)

IMPORT Files, GO, Http, Json, Os, Strings, Time, Url, Vcfg, Vcmd1
  , Vcmd2, Vcol, Vfetch, Vnet, Vprog, Vpush, Vrebase, Vroot, Vsig
  , Vstore, Vwork;

VAR
  cloneOrigCwd, cloneDestAbs, cloneDest: STRING;
  (* the folder was made by this clone; it goes on with one that
     was there; the server gave its HEAD; the network failed *)
  cloneMade, cloneResumed, answered, netFailed: BOOLEAN;

PROCEDURE CheckRemoteRes(status: INTEGER; body: STRING; err: GO.
  Error);
BEGIN
  IF err # NIL THEN
    Vstore.Fail("Network error: " + Vnet.NetworkReason(err))
  ELSIF status >= 400 THEN
    Vstore.Fail(Vnet.ServerError(status, body))
  END
END CheckRemoteRes;

PROCEDURE Push*(force, dryRun: BOOLEAN);

  VAR
    remote, localHead, remoteHead, url, sha: STRING;
    respBody, serverHead: STRING;
    t0, status, i, totalBytes: INTEGER;
    elapsed, sizeKb: REAL;
    dummyObjs, sizes: Vcol.Map;
    missing: Vcol.StrList;
    info: Files.Info;
    n: Json.Node;
    err, jerr: GO.Error;
    ok: BOOLEAN;

BEGIN
  remote := Vcfg.GetRemote();
  Vwork.RequireNoRebase();
  localHead := Vstore.GetHead();
  t0 := Time.Mono();
  IF localHead = "" THEN
    Vcol.PrintLn("Nothing to push: no commits.")
  ELSE
    Vcfg.WarnInsecureHttp();
    Vnet.RemoteInfo(remote, FALSE, remoteHead, dummyObjs, status
      , respBody, err);
    CheckRemoteRes(status, respBody, err);
    IF ~force & (remoteHead # "") & ~Vstore.IsAncestor(remoteHead
      , localHead) THEN
      Vstore.Fail("Error: remote HEAD (" + Strings.Slice(
        remoteHead, 0, 8) + ") has commits not present locally."
        + 0AX +
        "Run 'vcs pull' first (it rebases your commits), " +
        "or use 'vcs push --force' to overwrite remote " +
        "history.")
    END;
    Vnet.ToPush(remote, localHead, remoteHead, missing, ok,
      status, respBody, err);
    IF ~ok THEN
      Vstore.Fail(Vcol.Cat("Error: local history is corrupted ",
        "(missing objects). Run 'vcs fsck'."))
    END;
    CheckRemoteRes(status, respBody, err);
    IF (Vcol.ListLen(missing) = 0) & (remoteHead = localHead)
      THEN
      Vcol.PrintLn("Everything up to date.")
    ELSIF dryRun THEN
      Vcol.PrintLn("Would push " + Strings.IntToStr(Vcol.ListLen(
        missing)) + " objects, HEAD -> " + Strings.Slice(
        localHead, 0, 8))
    ELSE
      IF force THEN
        url := remote + "/push?force=1"
      ELSE
        url := remote + "/push"
      END;
      sizes := Vcol.NewMap();
      totalBytes := 0;
      FOR i := 0 TO Vcol.ListLen(missing) - 1 DO
        sha := Vcol.ListGet(missing, i);
        err := Files.Stat(Vstore.ObjPath(sha), info);
        IF err # NIL THEN
          Vstore.Fail("Error: " + Vstore.FormatErr(err))
        END;
        Vcol.PutInt(sizes, sha, info.Size);
        totalBytes := totalBytes + info.Size
      END;
      Vpush.Upload(remote, url, localHead, missing, sizes, status
        , respBody, err);
      IF (err = NIL) & (status = 409) THEN
        Vstore.Fail(Vcol.Cat("Error: remote HEAD moved while ",
          "pushing (another user pushed).") + 0AX +
          "Run 'vcs pull', then 'vcs push' again.")
      END;
      CheckRemoteRes(status, respBody, err);
      serverHead := "";
      n := Json.Parse(respBody, jerr);
      IF (jerr = NIL) & (Json.Kind(n) = 5) THEN
        serverHead := Json.Str(Json.Get(n, "head"), ok)
      END;
      IF (serverHead # "") & (serverHead # localHead) THEN
        Vcol.PrintLn("Warning: server HEAD (" + Strings.Slice(
          serverHead, 0, 8) + ") differs from local (" + Strings.
          Slice(localHead, 0, 8) + ").")
      END;
      elapsed := FLT(Time.Mono() - t0) / 1.0E9;
      sizeKb := FLT(totalBytes) / 1024.0;
      Vcol.PrintLn("Push complete: " + Strings.IntToStr(Vcol.
        ListLen(missing)) + " objects (" + Strings.RealToStr(
        sizeKb, 1) + " KB) uploaded in " + Strings.RealToStr(
        elapsed, 2) + "s, HEAD -> " + Strings.Slice(localHead, 0
        , 8))
    END
  END
END Push;

PROCEDURE RemoteHead(remote: STRING; VAR head: STRING; VAR
  missing: Vcol.StrList; VAR status: INTEGER; VAR respBody:
  STRING; VAR err: GO.Error);

  VAR
    dummy: Vcol.Map;

BEGIN
  Vcfg.WarnInsecureHttp();
  Vnet.RemoteInfo(remote, FALSE, head, dummy, status, respBody,
    err);
  IF (err = NIL) & (status = 200) THEN
    answered := TRUE;
    IF head # "" THEN
      Vnet.ToPull(remote, head, missing, status, respBody, err)
    ELSE
      missing := Vcol.NewList()
    END
  END
END RemoteHead;

PROCEDURE FetchHead(remote, head: STRING; missing: Vcol.StrList;
  VAR status: INTEGER; VAR respBody: STRING; VAR err: GO.Error);
BEGIN
  Vfetch.FetchObjects(remote, missing, status, respBody, err);
  IF (err = NIL) & (status < 400) & (head # "") & ~Vstore.
    IsCommitObj(head) THEN
    Vstore.Fail("Error: remote HEAD (" + Strings.Slice(head, 0, 8
      ) + ") is not a valid commit. HEAD not updated.")
  END
END FetchHead;

PROCEDURE ServerTarget(): STRING;

  VAR
    cfg, v: Json.Node;
    remote, head, respBody: STRING;
    missing: Vcol.StrList;
    status: INTEGER;
    err: GO.Error;
    ok: BOOLEAN;

BEGIN
  cfg := Vcfg.LoadConfig();
  v := Json.Get(cfg, "remote");
  remote := "";
  IF Json.Kind(v) = 3 THEN
    remote := Json.Str(v, ok)
  END;
  IF remote = "" THEN
    head := Vstore.GetHead()
  ELSE
    RemoteHead(remote, head, missing, status, respBody, err);
    IF (err = NIL) & (status < 400) THEN
      FetchHead(remote, head, missing, status, respBody, err)
    END;
    IF err # NIL THEN
      Vstore.Fail("Network error: " + Vnet.NetworkReason(err) +
        0AX + "reset --hard resets to the server HEAD; " +
        "offline, pass a commit: 'vcs reset --hard <hash>'.")
    ELSIF status >= 400 THEN
      Vstore.Fail(Vnet.ServerError(status, respBody))
    END;
    IF head = "" THEN
      Vstore.Fail(Vcol.Cat("reset: the server HEAD is empty; ",
        "pass a commit to reset to."))
    END
  END;
  RETURN head
END ServerTarget;

PROCEDURE ErrLn(s: STRING);
BEGIN
  Os.WriteStderr(s + 0AX)
END ErrLn;

PROCEDURE Reset*(mode: STRING; hasTarget: BOOLEAN; target: STRING
  );

  VAR
    h, targetSha, oldSha: STRING;
    c: Vstore.Commit;
    tree: Vcol.Map;
    err: GO.Error;
    ok: BOOLEAN;

BEGIN
  Vwork.RequireNoRebase();
  IF ~hasTarget & (mode # "hard") & Files.Exists(Vstore.
    TargetFile) THEN
    err := Files.Remove(Vstore.TargetFile);
    h := Strings.Slice(Vstore.GetHead(), 0, 12);
    IF h = "" THEN
      h := "(empty)"
    END;
    Vcol.PrintLn(Vcol.Cat("Dropped the interrupted checkout; ",
      "files kept, HEAD ") + h + ".")
  ELSE
    IF ~hasTarget THEN
      IF mode = "hard" THEN
        targetSha := ServerTarget()
      ELSE
        targetSha := Vstore.GetHead()
      END;
      IF targetSha = "" THEN
        ErrLn("reset: HEAD is empty, nothing to reset to");
        Vstore.ExitWithSync(1)
      END
    ELSE
      targetSha := Vstore.ResolveCommitPrefix(target);
      IF targetSha = "" THEN
        ErrLn("reset: commit '" + target +
          "' not found or ambiguous");
        Vstore.ExitWithSync(1)
      END
    END;
    IF ~Vstore.LoadCommit(targetSha, c) THEN
      ErrLn("reset: '" + Strings.Slice(targetSha, 0, 12) +
        "' is not a valid commit");
      Vstore.ExitWithSync(1)
    END;
    oldSha := Vstore.GetHead();
    IF (mode = "soft") OR (mode = "mixed") THEN
      err := Files.Remove(Vstore.TargetFile);
      IF oldSha # targetSha THEN
        err := Vstore.AtomicWriteText(Vstore.HeadFile, targetSha)
          ;
        IF err # NIL THEN
          Vstore.Fail("Error: " + Vstore.FormatErr(err))
        END;
        Vcol.PrintLn("HEAD reset to " + Strings.Slice(targetSha,
          0, 12))
      ELSE
        Vcol.PrintLn("HEAD is already at " + Strings.Slice(
          targetSha, 0, 12))
      END
    ELSE
      tree := Vstore.CommitTree(targetSha, ok);
      IF ~ok THEN
        Vstore.FailCorrupt(targetSha)
      END;
      Vwork.Materialize(tree, targetSha, TRUE, NIL, TRUE);
      Vcol.PrintLn("HEAD reset to " + Strings.Slice(targetSha, 0
        , 12) + " (working tree updated)")
    END
  END
END Reset;

PROCEDURE FailPullRes(status: INTEGER; respBody: STRING; err: GO.
  Error; cloneWrap: BOOLEAN);
BEGIN
  IF cloneWrap THEN
    netFailed := Vnet.IsTransient(status, err);
    IF err # NIL THEN
      Vstore.Fail("Error during clone: Network error: " + Vnet.
        NetworkReason(err))
    ELSIF status >= 400 THEN
      Vstore.Fail("Error during clone: " + Vnet.ServerError(
        status, respBody))
    END
  ELSE
    CheckRemoteRes(status, respBody, err)
  END
END FailPullRes;

PROCEDURE PullCore(dryRun: BOOLEAN; mode: STRING; cloneWrap:
  BOOLEAN);

  VAR
    remote, newHead, short, local, respBody: STRING;
    missing: Vcol.StrList;
    current, tree: Vcol.Map;
    t0, status: INTEGER;
    elapsed: REAL;
    err: GO.Error;
    ok: BOOLEAN;

BEGIN
  IF mode # "" THEN
    Vrebase.RebaseResume(mode = "abort")
  ELSE
    remote := Vcfg.GetRemote();
    Vwork.RequireNoRebase();
    IF ~cloneWrap & Files.Exists(Vstore.CloneFile) THEN
      (* what a killed clone left *)
      Vstore.CleanupTempObjects
    END;
    t0 := Time.Mono();
    RemoteHead(remote, newHead, missing, status, respBody, err);
    FailPullRes(status, respBody, err, cloneWrap);
    IF newHead # "" THEN
      short := Strings.Slice(newHead, 0, 8)
    ELSE
      short := "empty"
    END;
    IF dryRun THEN
      Vcol.PrintLn("Would pull " + Strings.IntToStr(Vcol.ListLen(
        missing)) + " objects, HEAD -> " + short)
    ELSE
      current := Vwork.RequireClean("pull", FALSE);
      FetchHead(remote, newHead, missing, status, respBody, err);
      FailPullRes(status, respBody, err, cloneWrap);
      elapsed := FLT(Time.Mono() - t0) / 1.0E9;
      Vcol.PrintLn("Fetched " + Strings.IntToStr(Vcol.ListLen(
        missing)) + " objects in " + Strings.RealToStr(elapsed, 2
        ) + "s, remote HEAD -> " + short);
      local := Vstore.GetHead();
      IF newHead = local THEN
        Vcol.PrintLn("Already up to date.")
      ELSIF Vstore.IsAncestor(local, newHead) THEN
        tree := Vstore.CommitTree(newHead, ok);
        IF ~ok THEN
          Vstore.FailCorrupt(newHead)
        END;
        Vwork.Materialize(tree, newHead, TRUE, current, FALSE);
        Vcol.PrintLn("Fast-forward to " + short + ".")
      ELSIF Vstore.IsAncestor(newHead, local) THEN
        Vcol.PrintLn(
          "Local history is ahead of remote; run 'vcs push'.")
      ELSE
        Vrebase.RebaseStart(local, newHead)
      END;
      IF ~cloneWrap THEN
        err := Files.Remove(Vstore.CloneFile)
      END
    END
  END
END PullCore;

PROCEDURE Pull*(dryRun: BOOLEAN; mode: STRING);
BEGIN
  PullCore(dryRun, mode, FALSE)
END Pull;

PROCEDURE GcSync(remote, newHead: STRING; valid, current: Vcol.
  Map; force: BOOLEAN): INTEGER;

  VAR
    localObjs, tree, tags: Vcol.Map;
    toFetch, stale: Vcol.StrList;
    cur: Vcol.Cursor;
    sha, tName, tSha, respBody: STRING;
    i, nStale, status: INTEGER;
    ok: BOOLEAN;
    err: GO.Error;

BEGIN
  localObjs := Vstore.LocalObjects("");
  toFetch := Vcol.NewList();
  IF (valid # NIL) & Vcol.First(valid, cur) THEN
    REPEAT
      sha := Vcol.CurKey(cur);
      IF ~Vcol.Has(localObjs, sha) THEN
        Vcol.ListAdd(toFetch, sha)
      END
    UNTIL ~Vcol.Next(cur)
  END;
  Vcol.Sort(toFetch);
  Vfetch.FetchObjects(remote, toFetch, status, respBody, err);
  CheckRemoteRes(status, respBody, err);
  IF newHead # "" THEN
    tree := Vstore.CommitTree(newHead, ok);
    IF ~ok THEN
      Vstore.FailCorrupt(newHead)
    END;
    Vwork.Materialize(tree, newHead, TRUE, current, force)
  ELSE
    err := Vstore.AtomicWriteText(Vstore.HeadFile, newHead);
    IF err # NIL THEN
      Vstore.Fail("Error: " + Vstore.FormatErr(err))
    END
  END;
  localObjs := Vstore.LocalObjects("");
  stale := Vcol.NewList();
  IF Vcol.First(localObjs, cur) THEN
    REPEAT
      sha := Vcol.CurKey(cur);
      IF (valid = NIL) OR ~Vcol.Has(valid, sha) THEN
        Vcol.ListAdd(stale, sha)
      END
    UNTIL ~Vcol.Next(cur)
  END;
  nStale := Vcol.ListLen(stale);
  Vprog.Open("removing objects", nStale, "obj");
  FOR i := 0 TO nStale - 1 DO
    err := Files.Remove(Vstore.ObjPath(Vcol.ListGet(stale, i)));
    Vprog.Add()
  END;
  Vprog.Close();
  tags := Vcmd2.Tags();
  IF Vcol.First(tags, cur) THEN
    REPEAT
      tName := Vcol.CurKey(cur);
      tSha := Vcol.CurVal(cur);
      IF ~Vstore.ObjectExists(tSha) THEN
        err := Files.Remove(Vcol.Cat(Vstore.TagsDir, "/") + tName
          );
        Vcol.PrintLn("Removed tag " + tName + ": commit " +
          Strings.Slice(tSha, 0, 8) + " no longer exists.")
      END
    UNTIL ~Vcol.Next(cur)
  END;
  RETURN nStale
END GcSync;

PROCEDURE Gc*(keepLast: INTEGER; dryRun, force: BOOLEAN);

  VAR
    remote, localHead, remoteHead, newHead, body: STRING;
    current, dummyObjs, valid: Vcol.Map;
    status, removed, kept, nStale: INTEGER;
    obj, resNode: Json.Node;
    req: Http.Request;
    err, jerr: GO.Error;
    ok1, ok2: BOOLEAN;

BEGIN
  remote := Vcfg.GetRemote();
  IF dryRun THEN
    Vcol.PrintLn(Vcol.Cat("Dry-run: local gc will sync ",
      "objects with server after server-side gc."))
  ELSE
    Vwork.RequireNoRebase();
    current := Vwork.RequireClean("gc", force);
    localHead := Vstore.GetHead();
    Vnet.RemoteInfo(remote, FALSE, remoteHead, dummyObjs, status
      , body, err);
    CheckRemoteRes(status, body, err);
    IF ~force & (localHead # "") & ~Vstore.IsAncestor(localHead,
      remoteHead) THEN
      Vstore.Fail(Vcol.Cat("Error: local HEAD is not on the ",
        "server (unpushed commits, or remote is ahead).") + 0AX
        + "gc would delete local commits: run 'vcs " +
        "pull'/'vcs push' first, or pass -f.")
    END;
    obj := Json.NewObj();
    Json.Set(obj, "keep", Json.NewInt(keepLast));
    req := Vnet.MakeRequest("POST", remote + "/gc", Json.Text(obj
      , {1}), err);
    IF err # NIL THEN
      Vstore.Fail("Error: " + Vstore.FormatErr(err))
    END;
    Http.SetHeader(req, "Content-Type", "application/json");
    Vprog.Open("server removes old objects", 0, "");
    Vnet.HttpRead(req, 300000, NIL, status, body, err);
    Vprog.Close();
    CheckRemoteRes(status, body, err);
    removed := 0;
    kept := 0;
    resNode := Json.Parse(body, jerr);
    IF (jerr = NIL) & (Json.Kind(resNode) = 5) THEN
      removed := Json.Int(Json.Get(resNode, "removed"), ok1);
      IF ~ok1 THEN
        removed := 0
      END;
      kept := Json.Int(Json.Get(resNode, "kept"), ok2);
      IF ~ok2 THEN
        kept := 0
      END
    END;
    Vprog.Open("reading the server object list", 0, "");
    Vnet.RemoteInfo(remote, TRUE, newHead, valid, status, body,
      err);
    Vprog.Close();
    CheckRemoteRes(status, body, err);
    IF ~Vcol.Has(valid, newHead) THEN
      Vstore.Fail(Vcol.Cat(
        "Error: the server gave no valid HEAD ",
        "after gc; nothing removed locally."))
    END;
    nStale := GcSync(remote, newHead, valid, current, force);
    Vcol.PrintLn("GC complete: server removed " + Strings.
      IntToStr(removed) + " objects (kept " + Strings.IntToStr(
      kept) + "), local removed " + Strings.IntToStr(nStale) +
      " objects.")
  END
END Gc;

(* The exit of a failed or stopped clone. What was received is
   kept after a network failure or a stop signal once the server
   has answered, and always in a folder that the clone found
   unfinished; else what the clone made is removed. *)

PROCEDURE RollbackClone;

  VAR
    lst: Files.List;
    err: GO.Error;
    i: INTEGER;
    lost, keep: BOOLEAN;
    note: STRING;

BEGIN
  lost := netFailed OR Vsig.Stopped();
  keep := cloneResumed OR answered & lost;
  (* a kept clone stays the current folder: after a signal the
     checkout may still be writing *)
  IF ~keep THEN
    Vstore.DropUnsynced;
    Vstore.UnlockRepo;
    IF cloneOrigCwd # "" THEN
      err := Files.Chdir(cloneOrigCwd)
    END
  END;
  IF keep THEN
    IF lost THEN
      note := "What was received is kept in '" + cloneDest +
        "'. Go on with 'vcs pull' there or the same 'vcs clone'."
        ;
      IF Vsig.Stopped() THEN
        Vsig.SetNote(note)
      ELSE
        Vcol.PrintLn(note)
      END
    END
  ELSIF cloneDestAbs # "" THEN
    IF cloneMade THEN
      err := Files.RemoveAll(cloneDestAbs)
    ELSE
      lst := Files.ListDir(cloneDestAbs, err);
      IF err = NIL THEN
        FOR i := 0 TO Files.Count(lst) - 1 DO
          err := Files.RemoveAll(Files.Join(cloneDestAbs, Files.
            EntryName(lst, i)))
        END
      END
    END
  END
END RollbackClone;

PROCEDURE RepoNameFromUrl(url: STRING): STRING;

  VAR
    trimmed, path, res: STRING;
    u: Url.URL;
    err: GO.Error;

BEGIN
  trimmed := Strings.TrimRight(url, "/");
  u := Url.Parse(trimmed, err);
  IF err = NIL THEN
    path := Url.Path(u)
  ELSE
    path := ""
  END;
  IF path # "" THEN
    res := Vwork.BasePosix(Strings.TrimRight(path, "/"))
  ELSE
    res := Vwork.BasePosix(trimmed)
  END;
  RETURN res
END RepoNameFromUrl;

(* Bring the unfinished clone in the current folder, the lock
   held, into the state of a copy: files a kill left behind,
   the remote, the checkout. *)

PROCEDURE ResumeClone(repoUrl, dest: STRING);

  VAR
    cfg: Json.Node;
    n: INTEGER;
    ok: BOOLEAN;

BEGIN
  IF Files.IsDir(Vstore.ObjectsDir) THEN
    Vroot.CheckFiles
  END;
  cfg := Vcfg.LoadConfig();
  IF Json.Has(cfg, "remote") & (Json.Str(Json.Get(cfg, "remote")
    , ok) # Strings.TrimRight(repoUrl, "/")) THEN
    Vstore.Fail("Error: directory '" + dest + "' holds an " +
      "unfinished clone of " + Json.Str(Json.Get(cfg, "remote"),
      ok) + ".")
  END;
  Vstore.SetBeforeExit(RollbackClone);
  IF ~Files.IsDir(Vstore.ObjectsDir) OR ~Files.IsDir(Vstore.
    TagsDir) OR ~Files.Exists(Vstore.HeadFile) THEN
    Vcmd1.Init()
  END;
  IF ~Json.Has(cfg, "remote") THEN
    Vcmd1.Remote(TRUE, repoUrl)
  END;
  n := Vstore.CheckUnsynced();
  Vstore.CleanupTempObjects;
  Vwork.ResumeMaterialize()
END ResumeClone;

PROCEDURE Clone*(repoUrl: STRING; hasDir: BOOLEAN; targetDir:
  STRING; hasToken: BOOLEAN; token: STRING);

  VAR
    repoName, dest: STRING;
    lst: Files.List;
    err: GO.Error;

BEGIN
  IF hasToken THEN
    Vcfg.CheckToken(token)
  END;
  repoName := RepoNameFromUrl(repoUrl);
  IF repoName = "" THEN
    Vstore.Fail(
      "Error: cannot determine repository name from URL.")
  END;
  IF hasDir & (targetDir # "") THEN
    dest := targetDir
  ELSE
    dest := repoName
  END;
  IF Files.Exists(dest) & ~Files.IsDir(dest) THEN
    Vstore.Fail("Error: '" + dest +
      "' exists and is not a directory.")
  END;
  cloneResumed := FALSE;
  IF Files.IsDir(dest) THEN
    lst := Files.ListDir(dest, err);
    IF err # NIL THEN
      Vstore.Fail("Error: " + Vstore.FormatErr(err))
    END;
    IF Files.Count(lst) > 0 THEN
      cloneResumed := Files.Exists(Files.Join(dest, Vstore.
        CloneFile));
      IF ~cloneResumed THEN
        Vstore.Fail("Error: directory '" + dest +
          "' already exists and is not empty.")
      END
    END
  END;
  cloneOrigCwd := Files.Getwd(err);
  IF err # NIL THEN
    Vstore.Fail("Error: " + Vstore.FormatErr(err))
  END;
  cloneDest := dest;
  cloneDestAbs := Files.Abs(dest, err);
  IF err # NIL THEN
    cloneDestAbs := dest
  END;
  cloneMade := ~Files.Exists(dest);
  answered := FALSE;
  netFailed := FALSE;
  IF ~cloneResumed THEN
    Vstore.SetBeforeExit(RollbackClone)
  END;
  err := Files.MakeDirAll(dest);
  IF err = NIL THEN
    err := Files.Chdir(dest)
  END;
  IF err = NIL THEN
    err := Files.MakeDirAll(Vstore.VcsDir)
  END;
  IF err # NIL THEN
    Vstore.Fail("Error during clone: " + Vstore.FormatErr(err))
  END;
  IF ~Vstore.LockRepo() THEN
    (* the folder is that of the other command *)
    Vstore.SetBeforeExit(NIL);
    Vstore.Fail(Vcol.Cat("Error: another vcs command is ",
      "running in this working copy; wait for it to ") +
      "finish.")
  END;
  IF cloneResumed THEN
    ResumeClone(repoUrl, dest)
  ELSE
    err := Vstore.AtomicWriteText(Vstore.CloneFile, "");
    IF err # NIL THEN
      Vstore.Fail("Error during clone: " + Vstore.FormatErr(err))
    END;
    Vcmd1.Init();
    Vcmd1.Remote(TRUE, repoUrl)
  END;
  IF hasToken THEN
    Vcmd1.SaveToken(token)
  END;
  PullCore(FALSE, "", TRUE);
  Vstore.SetBeforeExit(NIL);
  Vcol.PrintLn("Cloned '" + repoName + "' into '" + dest + "'.");
  Vstore.SyncObjects(TRUE);
  err := Files.Remove(Vstore.CloneFile);
  err := Files.Chdir(cloneOrigCwd)
END Clone;

END Vcmd3.
