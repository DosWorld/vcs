MODULE Vcmd2;

(* Local working-copy and history commands. *)

IMPORT Files, GO, Regexp, Strings, Term, Time, Vcfg, Vcol, Vdiff
  , Vprog, Vroot, Vscan, Vstore, Vvalid, Vwork;

TYPE
  LogNode = POINTER TO LogNodeDesc;
  LogNodeDesc = RECORD
    sha, ts, author, msg, tree: STRING;
    valid: BOOLEAN;
    next, prev: LogNode
  END;
  LogList = POINTER TO LogListDesc;
  LogListDesc = RECORD
    head, tail: LogNode
  END;

VAR
  tagRx: Regexp.Regexp;

PROCEDURE Status*(short: BOOLEAN);

  VAR
    head, p, h, cStr, reset, esc: STRING;
    lastTree, current: Vcol.Map;
    curKeys, lastKeys, kinds, paths: Vcol.StrList;
    i, nNew, nMod, nDel: INTEGER;
    ok, useColor: BOOLEAN;
    err: GO.Error;

BEGIN
  head := Vstore.GetHead();
  IF (head # "") & ~Vstore.IsCommitObj(head) THEN
    Vstore.Fail(Vcol.Cat("Error: HEAD is corrupted ",
      "(run 'vcs fsck' or 'vcs undo')."))
  END;
  IF Files.Exists(Vstore.RebaseFile) THEN
    Vstore.PrintLn(Vcol.Cat("Pull rebase in progress: fix ",
      "conflicts, then 'vcs pull --continue' or '--abort'."))
  END;
  lastTree := Vstore.CommitTree(head, ok);
  IF ~ok THEN
    Vstore.FailCorrupt(head)
  END;
  current := Vscan.ScanWorkspace(FALSE, err);
  IF err # NIL THEN
    Vstore.Fail("Error: " + Vstore.FormatErr(err))
  END;
  kinds := Vcol.NewList();
  paths := Vcol.NewList();
  nNew := 0;
  nMod := 0;
  nDel := 0;
  curKeys := Vcol.SortedKeys(current);
  FOR i := 0 TO Vcol.ListLen(curKeys) - 1 DO
    p := Vcol.ListGet(curKeys, i);
    ok := Vcol.Get(current, p, h);
    IF ~Vcol.Has(lastTree, p) THEN
      INC(nNew);
      Vcol.ListAdd(kinds, "new");
      Vcol.ListAdd(paths, p)
    ELSIF Vcol.GetOr(lastTree, p, "") # h THEN
      INC(nMod);
      Vcol.ListAdd(kinds, "modified");
      Vcol.ListAdd(paths, p)
    END
  END;
  lastKeys := Vcol.SortedKeys(lastTree);
  FOR i := 0 TO Vcol.ListLen(lastKeys) - 1 DO
    p := Vcol.ListGet(lastKeys, i);
    IF ~Vcol.Has(current, p) THEN
      INC(nDel);
      Vcol.ListAdd(kinds, "deleted");
      Vcol.ListAdd(paths, p)
    END
  END;
  IF Vcol.ListLen(paths) = 0 THEN
    Vstore.PrintLn("Working directory clean, nothing to commit.")
  ELSIF short THEN
    FOR i := 0 TO Vcol.ListLen(paths) - 1 DO
      p := Vcol.ListGet(kinds, i);
      IF p = "new" THEN
        cStr := "A "
      ELSIF p = "modified" THEN
        cStr := "M "
      ELSE
        cStr := "D "
      END;
      Vstore.PrintLn(cStr + Vcol.ListGet(paths, i))
    END
  ELSE
    useColor := Term.IsTerminal(1);
    reset := "";
    esc := "";
    esc := esc + 1BX;
    IF useColor THEN
      reset := esc + "[0m"
    END;
    FOR i := 0 TO Vcol.ListLen(paths) - 1 DO
      p := Vcol.ListGet(kinds, i);
      cStr := "";
      IF useColor THEN
        IF p = "new" THEN
          cStr := esc + "[32m"
        ELSIF p = "modified" THEN
          cStr := esc + "[33m"
        ELSE
          cStr := esc + "[31m"
        END
      END;
      Vstore.PrintLn("  " + cStr + "[" + p + "]" + reset + "  "
        + Vcol.ListGet(paths, i))
    END;
    cStr := "";
    cStr := cStr + 0AX;
    Vstore.PrintLn(cStr + Strings.IntToStr(nNew) + " new, " +
      Strings.IntToStr(nMod) + " modified, " + Strings.IntToStr(
      nDel) + " deleted")
  END
END Status;

PROCEDURE ReadSmallWork(path: STRING; limit: INTEGER; VAR data:
  STRING; VAR tooBig: BOOLEAN; VAR err: GO.Error);

  VAR
    f: Files.File;
    cerr: GO.Error;
    buf: Vcol.IoBuf;
    sb: Strings.Builder;
    n, total: INTEGER;

BEGIN
  data := "";
  tooBig := FALSE;
  err := NIL;
  IF Files.Exists(path) THEN
    f := Files.Open(path, err);
    IF err = NIL THEN
      buf := Vcol.NewBuf();
      sb := Strings.NewBuilder();
      total := 0;
      REPEAT
        Files.ReadBlock(f, buf.b, n, err);
        IF (err = NIL) & (n > 0) THEN
          IF total + n > limit THEN
            tooBig := TRUE
          ELSE
            Strings.Add(sb, Strings.FromBytes(buf.b, n));
            total := total + n
          END
        END
      UNTIL (err # NIL) OR (n = 0) OR tooBig;
      cerr := Files.Close(f);
      IF (err = NIL) & ~tooBig THEN
        err := cerr;
        IF err = NIL THEN
          data := Strings.Text(sb)
        END
      END
    END
  END
END ReadSmallWork;

PROCEDURE Diff*(hasPrefix: BOOLEAN; prefix: STRING);

  VAR
    head, baseSha, label, p, oldH, newH: STRING;
    oldData, newData, cyan, reset, esc: STRING;
    lastTree, current, unionMap: Vcol.Map;
    allPaths: Vcol.StrList;
    c: Vcol.Cursor;
    i: INTEGER;
    ok, anyDiff, oldBig, newBig: BOOLEAN;
    err: GO.Error;

BEGIN
  head := Vstore.GetHead();
  IF hasPrefix THEN
    baseSha := Vstore.ResolveCommitPrefix(prefix);
    IF baseSha = "" THEN
      Vstore.Fail("Error: commit '" + prefix +
        "' not found or ambiguous.")
    END;
    lastTree := Vstore.CommitTree(baseSha, ok);
    IF ~ok THEN
      Vstore.FailCorrupt(baseSha)
    END;
    label := Strings.Slice(baseSha, 0, 12)
  ELSE
    IF (head # "") & ~Vstore.IsCommitObj(head) THEN
      Vstore.Fail("Error: HEAD is corrupted.")
    END;
    lastTree := Vstore.CommitTree(head, ok);
    IF ~ok THEN
      Vstore.FailCorrupt(head)
    END;
    label := "HEAD"
  END;
  current := Vscan.ScanWorkspace(FALSE, err);
  IF err # NIL THEN
    Vstore.Fail("Error: " + Vstore.FormatErr(err))
  END;
  unionMap := Vcol.NewMap();
  IF Vcol.First(lastTree, c) THEN
    REPEAT
      Vcol.PutSet(unionMap, Vcol.CurKey(c))
    UNTIL ~Vcol.Next(c)
  END;
  IF Vcol.First(current, c) THEN
    REPEAT
      Vcol.PutSet(unionMap, Vcol.CurKey(c))
    UNTIL ~Vcol.Next(c)
  END;
  allPaths := Vcol.SortedKeys(unionMap);
  cyan := "";
  reset := "";
  IF Term.IsTerminal(1) THEN
    esc := "";
    esc := esc + 1BX;
    cyan := esc + "[36m";
    reset := esc + "[0m"
  END;
  anyDiff := FALSE;
  FOR i := 0 TO Vcol.ListLen(allPaths) - 1 DO
    p := Vcol.ListGet(allPaths, i);
    oldH := Vcol.GetOr(lastTree, p, "");
    newH := Vcol.GetOr(current, p, "");
    IF oldH # newH THEN
      anyDiff := TRUE;
      oldBig := FALSE;
      newBig := FALSE;
      oldData := "";
      newData := "";
      IF oldH # "" THEN
        Vstore.ReadSmall(oldH, Vdiff.DiffMaxBytes, oldData,
          oldBig, err);
        IF err # NIL THEN
          Vstore.FailCorrupt(oldH)
        END
      END;
      IF newH # "" THEN
        ReadSmallWork(p, Vdiff.DiffMaxBytes, newData, newBig, err
          );
        IF err # NIL THEN
          Vstore.Fail("Error: " + Vstore.FormatErr(err))
        END
      END;
      IF oldBig OR newBig THEN
        Vstore.PrintLn(cyan + "Large file " + p + " differs" +
          reset)
      ELSIF ~Vdiff.PrintUnified(p, oldData, newData) THEN
        Vstore.PrintLn(cyan + "Binary file " + p + " differs" +
          reset)
      END
    END
  END;
  IF ~anyDiff THEN
    Vstore.PrintLn("No differences between " + label +
      " and working copy.")
  END
END Diff;

PROCEDURE Commit*(message: STRING);

  VAR
    t0: INTEGER;
    elapsed: REAL;
    tree, old: Vcol.Map;
    treeHash, parent, commitHash: STRING;
    parentCommit, c: Vstore.Commit;
    err: GO.Error;
    ok, unchanged: BOOLEAN;

BEGIN
  Vwork.RequireNoRebase();
  IF Strings.TrimSpace(message) = "" THEN
    message := "Update"
  END;
  t0 := Time.Mono();
  tree := Vscan.ScanFolder(Vroot.scope, TRUE, err);
  IF err # NIL THEN
    Vstore.Fail("Error: " + Vstore.FormatErr(err))
  END;
  parent := Vstore.GetHead();
  IF Vroot.scope # "" THEN
    old := Vstore.CommitTree(parent, ok);
    IF ~ok THEN
      Vstore.FailCorrupt(parent)
    END;
    tree := Vroot.Merge(old, tree)
  END;
  treeHash := Vstore.StoreTree(tree);
  unchanged := FALSE;
  IF parent # "" THEN
    IF ~Vstore.IsCommitObj(parent) THEN
      Vstore.Fail(Vcol.Cat("Error: HEAD is corrupted. ",
        "Run 'vcs fsck' or 'vcs undo'."))
    END;
    ok := Vstore.LoadCommit(parent, parentCommit);
    IF parentCommit.tree = treeHash THEN
      IF Vroot.scope = "" THEN
        Vstore.PrintLn("Nothing to commit: no changes detected.")
      ELSE
        Vstore.PrintLn("Nothing to commit: no changes in " +
          Vroot.scope + "/.")
      END;
      unchanged := TRUE
    END
  END;
  IF ~unchanged THEN
    c.tree := treeHash;
    c.parent := parent;
    c.author := Vcfg.GetUser();
    c.timestamp := Time.Format(Time.Unix(), Time.CommitLayout());
    c.message := message;
    commitHash := Vstore.StoreCommit(c);
    err := Vstore.AtomicWriteText(Vstore.HeadFile, commitHash);
    IF err # NIL THEN
      Vstore.Fail("Error: " + Vstore.FormatErr(err))
    END;
    elapsed := FLT(Time.Mono() - t0) / 1.0E9;
    Vstore.PrintLn("[" + Strings.Slice(commitHash, 0, 8) + "] "
      + message + " (" + Strings.IntToStr(Vcol.MapLen(tree)) +
      " files, " + Strings.RealToStr(elapsed, 2) + "s)")
  END
END Commit;

PROCEDURE AddLogNode(l: LogList; sha: STRING; ok: BOOLEAN; c:
  Vstore.Commit);

  VAR
    nd: LogNode;

BEGIN
  NEW(nd);
  nd.sha := sha;
  nd.valid := ok;
  IF ok THEN
    nd.ts := Vstore.Plain(c.timestamp);
    nd.author := Vstore.Plain(c.author);
    nd.msg := Vstore.Plain(c.message);
    nd.tree := c.tree
  END;
  nd.prev := l.tail;
  IF l.head = NIL THEN
    l.head := nd;
    l.tail := nd
  ELSE
    l.tail.next := nd;
    l.tail := nd
  END
END AddLogNode;

PROCEDURE PrintLogNode(nd: LogNode; oneline, stat: BOOLEAN);

  VAR
    author: STRING;
    tree: Vcol.Map;
    n: INTEGER;

BEGIN
  IF ~nd.valid THEN
    Vstore.PrintLn("commit " + Strings.Slice(nd.sha, 0, 12) +
      " | <corrupted>")
  ELSIF oneline THEN
    Vstore.PrintLn(Strings.Slice(nd.sha, 0, 8) + " " + nd.msg)
  ELSE
    author := nd.author;
    IF author = "" THEN
      author := "?"
    END;
    Vstore.PrintLn("commit " + Strings.Slice(nd.sha, 0, 12) +
      " | " + nd.ts + " | " + author + " | " + nd.msg);
    IF stat THEN
      tree := Vstore.LoadTree(nd.tree);
      n := Vcol.MapLen(tree);
      Vstore.PrintLn("         " + Strings.IntToStr(n) + " files"
        )
    END
  END
END PrintLogNode;

PROCEDURE Log*(oneline, stat, reverse: BOOLEAN);

  VAR
    curr: STRING;
    entries: LogList;
    seen: Vcol.Map;
    c: Vstore.Commit;
    nd: LogNode;
    ok: BOOLEAN;

BEGIN
  curr := Vstore.GetHead();
  IF curr = "" THEN
    Vstore.PrintLn("Commit history is empty.")
  ELSE
    NEW(entries);
    seen := Vcol.NewMap();
    WHILE (curr # "") & ~Vcol.Has(seen, curr) DO
      Vcol.PutSet(seen, curr);
      ok := Vstore.LoadCommit(curr, c);
      AddLogNode(entries, curr, ok, c);
      IF ~ok THEN
        curr := ""
      ELSE
        curr := c.parent
      END
    END;
    IF reverse THEN
      nd := entries.head;
      WHILE nd # NIL DO
        PrintLogNode(nd, oneline, stat);
        nd := nd.next
      END
    ELSE
      nd := entries.tail;
      WHILE nd # NIL DO
        PrintLogNode(nd, oneline, stat);
        nd := nd.prev
      END
    END
  END
END Log;

PROCEDURE Show*(prefix: STRING);

  VAR
    sha, parent, author: STRING;
    c: Vstore.Commit;
    tree: Vcol.Map;
    keys: Vcol.StrList;
    i: INTEGER;
    ok: BOOLEAN;

BEGIN
  sha := Vstore.ResolveCommitPrefix(prefix);
  IF sha = "" THEN
    Vstore.Fail("Error: commit '" + prefix +
      "' not found or ambiguous.")
  END;
  IF ~Vstore.LoadCommit(sha, c) THEN
    Vstore.Fail("Error: not a commit.")
  END;
  tree := Vstore.CommitTree(sha, ok);
  IF ~ok THEN
    Vstore.FailCorrupt(sha)
  END;
  parent := c.parent;
  IF parent = "" THEN
    parent := "(none)"
  END;
  author := Vstore.Plain(c.author);
  IF author = "" THEN
    author := "?"
  END;
  Vstore.PrintLn("commit  " + sha);
  Vstore.PrintLn("parent  " + parent);
  Vstore.PrintLn("author  " + author);
  Vstore.PrintLn("date    " + Vstore.Plain(c.timestamp));
  Vstore.PrintLn("message " + Vstore.Plain(c.message));
  Vstore.PrintLn("files   " + Strings.IntToStr(Vcol.MapLen(tree))
    );
  keys := Vcol.SortedKeys(tree);
  FOR i := 0 TO Vcol.ListLen(keys) - 1 DO
    Vstore.PrintLn("  " + Vcol.ListGet(keys, i))
  END
END Show;

PROCEDURE Checkout*(prefix: STRING; force: BOOLEAN);

  VAR
    fullHash: STRING;
    tree, current: Vcol.Map;
    c: Vstore.Commit;
    ok: BOOLEAN;

BEGIN
  Vwork.RequireNoRebase();
  fullHash := Vstore.ResolveCommitPrefix(prefix);
  IF fullHash = "" THEN
    Vstore.Fail("Error: commit not found or hash is ambiguous.")
  END;
  tree := Vstore.CommitTree(fullHash, ok);
  IF ~ok THEN
    Vstore.FailCorrupt(fullHash)
  END;
  current := Vwork.RequireClean("checkout", force);
  Vwork.Materialize(tree, fullHash, TRUE, current, force);
  ok := Vstore.LoadCommit(fullHash, c);
  Vstore.PrintLn("Checked out " + Strings.Slice(fullHash, 0, 8)
    + ": " + Vstore.Plain(c.message))
END Checkout;

PROCEDURE Undo*(force: BOOLEAN);

  VAR
    head, parent, msg: STRING;
    current, tree: Vcol.Map;
    c: Vstore.Commit;
    ok: BOOLEAN;

BEGIN
  Vwork.RequireNoRebase();
  current := Vwork.RequireClean("undo", force);
  head := Vstore.GetHead();
  IF head = "" THEN
    Vstore.PrintLn("Nothing to undo: commit history is empty.")
  ELSE
    IF ~Vstore.LoadCommit(head, c) THEN
      Vstore.Fail("Error: HEAD is corrupted.")
    END;
    parent := c.parent;
    msg := Vstore.Plain(c.message);
    tree := Vstore.CommitTree(parent, ok);
    IF ~ok THEN
      Vstore.FailCorrupt(parent)
    END;
    Vwork.Materialize(tree, parent, TRUE, current, force);
    IF parent = "" THEN
      Vstore.PrintLn("Undid initial commit " + Strings.Slice(head
        , 0, 8) + " ('" + msg + "'). History is now empty.")
    ELSE
      Vstore.PrintLn("Undid commit " + Strings.Slice(head, 0, 8)
        + " ('" + msg + "'); HEAD -> " + Strings.Slice(parent, 0
        , 8) + ".")
    END
  END
END Undo;

PROCEDURE Tags*(): Vcol.Map;

  VAR
    res: Vcol.Map;
    lst: Files.List;
    err: GO.Error;
    i: INTEGER;
    nm, p, sha: STRING;
    info: Files.Info;

BEGIN
  res := Vcol.NewMap();
  IF Files.IsDir(Vstore.TagsDir) THEN
    lst := Files.ListDir(Vstore.TagsDir, err);
    IF err = NIL THEN
      FOR i := 0 TO Files.Count(lst) - 1 DO
        nm := Files.EntryName(lst, i);
        p := Vcol.Cat(Vstore.TagsDir, "/") + nm;
        IF (Files.Stat(p, info) = NIL) & ~info.IsDir THEN
          sha := Files.ReadText(p, err);
          IF err = NIL THEN
            Vcol.Put(res, nm, Strings.TrimSpace(sha))
          END
        END
      END
    END
  END;
  RETURN res
END Tags;

PROCEDURE Tag*(hasName: BOOLEAN; name: STRING; hasTarget: BOOLEAN
  ; target: STRING; force: BOOLEAN);

  VAR
    tags: Vcol.Map;
    keys: Vcol.StrList;
    i: INTEGER;
    t, sha, path: STRING;
    err: GO.Error;

BEGIN
  IF ~hasName THEN
    tags := Tags();
    IF Vcol.MapLen(tags) = 0 THEN
      Vstore.PrintLn("No tags.")
    ELSE
      keys := Vcol.SortedKeys(tags);
      FOR i := 0 TO Vcol.ListLen(keys) - 1 DO
        t := Vcol.ListGet(keys, i);
        sha := Vcol.GetOr(tags, t, "");
        Vstore.PrintLn(t + " -> " + Strings.Slice(sha, 0, 12))
      END
    END
  ELSIF ~(Regexp.FullMatch(tagRx, name) & Vvalid.IsSafePath(name)
    ) THEN
    Vstore.Fail("Error: bad tag name '" + name +
      "': use letters, digits, '.', '_', '-'.")
  ELSE
    IF hasTarget THEN
      sha := Vstore.ResolveCommitPrefix(target)
    ELSE
      sha := Vstore.GetHead()
    END;
    IF sha = "" THEN
      IF hasTarget THEN
        Vstore.Fail("Error: commit '" + target +
          "' not found or ambiguous.")
      ELSE
        Vstore.Fail("Error: HEAD is empty, nothing to tag.")
      END
    END;
    path := Vcol.Cat(Vstore.TagsDir, "/") + name;
    IF Files.Exists(path) & ~force THEN
      Vstore.Fail("Error: tag " + name +
        " exists; pass -f to move it.")
    END;
    err := Vstore.AtomicWriteText(path, sha + 0AX);
    IF err # NIL THEN
      Vstore.Fail("Error: " + Vstore.FormatErr(err))
    END;
    Vstore.PrintLn("Tagged " + name + " -> " + Strings.Slice(sha
      , 0, 12))
  END
END Tag;

PROCEDURE FsckCommit(sha, label: STRING; blobs: Vcol.Map;
  problems: Vcol.StrList);

  VAR
    c: Vstore.Commit;
    tree: Vcol.Map;
    tp, path, blob: STRING;
    cur: Vcol.Cursor;

BEGIN
  IF ~Vstore.ObjectExists(sha) THEN
    Vcol.ListAdd(problems, "missing commit " + Strings.Slice(sha
      , 0, 12) + " (" + label + ")")
  ELSIF ~Vstore.LoadCommit(sha, c) THEN
    Vcol.ListAdd(problems, "corrupted commit " + Strings.Slice(
      sha, 0, 12) + " (" + label + ")")
  ELSE
    tree := Vstore.LoadTree(c.tree);
    IF tree = NIL THEN
      Vcol.ListAdd(problems, "missing/corrupted tree " + Strings.
        Slice(c.tree, 0, 12) + " of commit " + Strings.Slice(sha
        , 0, 12))
    ELSE
      tp := Vvalid.TreeProblem(tree, Vvalid.CaseInsensitive());
      IF tp # "" THEN
        Vcol.ListAdd(problems, "commit " + Strings.Slice(sha, 0,
          12) + ": " + tp)
      END;
      IF Vcol.First(tree, cur) THEN
        REPEAT
          path := Vcol.CurKey(cur);
          blob := Vcol.CurVal(cur);
          IF ~Vcol.Has(blobs, blob) THEN
            Vcol.PutInt(blobs, blob, 0);
            Vprog.Add();
            IF ~Vstore.ObjectExists(blob) THEN
              Vcol.ListAdd(problems, "missing blob " + Strings.
                Slice(blob, 0, 12) + " for " + path)
            ELSIF Vstore.VerifyObjectCounted(blob) THEN
              Vcol.PutInt(blobs, blob, 1)
            ELSE
              Vcol.ListAdd(problems, "corrupted blob " + Strings.
                Slice(blob, 0, 12) + " for " + path)
            END
          END
        UNTIL ~Vcol.Next(cur)
      END
    END
  END
END FsckCommit;

PROCEDURE Fsck*;

  VAR
    labels, shas, tKeys, problems: Vcol.StrList;
    tags, commits, blobs: Vcol.Map;
    i, lim, nProb, okBlobs: INTEGER;
    t, curr, label: STRING;
    c: Vstore.Commit;
    cur: Vcol.Cursor;
    anyCommit: BOOLEAN;

BEGIN
  labels := Vcol.NewList();
  shas := Vcol.NewList();
  Vcol.ListAdd(labels, "HEAD");
  Vcol.ListAdd(shas, Vstore.GetHead());
  tags := Tags();
  tKeys := Vcol.SortedKeys(tags);
  FOR i := 0 TO Vcol.ListLen(tKeys) - 1 DO
    t := Vcol.ListGet(tKeys, i);
    Vcol.ListAdd(labels, "tag " + t);
    Vcol.ListAdd(shas, Vcol.GetOr(tags, t, ""))
  END;
  anyCommit := FALSE;
  FOR i := 0 TO Vcol.ListLen(shas) - 1 DO
    IF Vcol.ListGet(shas, i) # "" THEN
      anyCommit := TRUE
    END
  END;
  IF ~anyCommit THEN
    Vstore.PrintLn("Repository is empty (no commits).")
  ELSE
    problems := Vcol.NewList();
    commits := Vcol.NewMap();
    blobs := Vcol.NewMap();
    Vprog.Open("fsck", 0, "obj");
    FOR i := 0 TO Vcol.ListLen(shas) - 1 DO
      label := Vcol.ListGet(labels, i);
      curr := Vcol.ListGet(shas, i);
      WHILE (curr # "") & ~Vcol.Has(commits, curr) DO
        Vcol.PutSet(commits, curr);
        FsckCommit(curr, label, blobs, problems);
        IF Vstore.LoadCommit(curr, c) THEN
          curr := c.parent
        ELSE
          curr := ""
        END
      END
    END;
    Vprog.Close();
    nProb := Vcol.ListLen(problems);
    IF nProb > 0 THEN
      Vstore.PrintLn("fsck: " + Strings.IntToStr(nProb) +
        " problem(s) found:");
      lim := nProb;
      IF lim > 50 THEN
        lim := 50
      END;
      FOR i := 0 TO lim - 1 DO
        Vstore.PrintLn("  - " + Vcol.ListGet(problems, i))
      END;
      IF nProb > 50 THEN
        Vstore.PrintLn("  ... and " + Strings.IntToStr(nProb - 50
          ) + " more")
      END;
      Vstore.ExitWithSync(1)
    ELSE
      okBlobs := 0;
      IF Vcol.First(blobs, cur) THEN
        REPEAT
          IF Vcol.CurInt(cur) = 1 THEN
            INC(okBlobs)
          END
        UNTIL ~Vcol.Next(cur)
      END;
      Vstore.PrintLn("fsck: OK (" + Strings.IntToStr(Vcol.MapLen(
        commits)) + " commits, " + Strings.IntToStr(okBlobs) +
        " blobs verified)")
    END
  END
END Fsck;

(* A name on disk that differs from a tracked one in case only
   is the tracked file where the file system folds case. *)

PROCEDURE FoldName(rel: STRING): STRING;

  VAR
    res: STRING;

BEGIN
  res := rel;
  IF Vvalid.CaseInsensitive() THEN
    res := Strings.Lower(rel)
  END;
  RETURN res
END FoldName;

PROCEDURE Clean*(force: BOOLEAN);

  VAR
    head, p: STRING;
    tree, current, tracked: Vcol.Map;
    keys, untracked: Vcol.StrList;
    c: Vcol.Cursor;
    i: INTEGER;
    ok: BOOLEAN;
    err: GO.Error;

BEGIN
  IF force THEN
    Vwork.RequireNoRebase()
  END;
  head := Vstore.GetHead();
  tree := Vstore.CommitTree(head, ok);
  IF ~ok THEN
    Vstore.FailCorrupt(head)
  END;
  current := Vscan.ScanFolder(Vroot.scope, FALSE, err);
  IF err # NIL THEN
    Vstore.Fail("Error: " + Vstore.FormatErr(err))
  END;
  keys := Vcol.SortedKeys(current);
  tracked := Vcol.NewMap();
  IF Vcol.First(tree, c) THEN
    REPEAT
      Vcol.PutSet(tracked, FoldName(Vcol.CurKey(c)))
    UNTIL ~Vcol.Next(c)
  END;
  untracked := Vcol.NewList();
  FOR i := 0 TO Vcol.ListLen(keys) - 1 DO
    p := Vcol.ListGet(keys, i);
    IF ~Vcol.Has(tracked, FoldName(p)) THEN
      Vcol.ListAdd(untracked, p)
    END
  END;
  IF Vcol.ListLen(untracked) = 0 THEN
    Vstore.PrintLn("No untracked files.")
  ELSIF ~force THEN
    Vstore.PrintLn("Would remove:");
    FOR i := 0 TO Vcol.ListLen(untracked) - 1 DO
      Vstore.PrintLn("  " + Vcol.ListGet(untracked, i))
    END;
    Vstore.PrintLn("Run with -f to actually delete.")
  ELSE
    FOR i := 0 TO Vcol.ListLen(untracked) - 1 DO
      p := Vcol.ListGet(untracked, i);
      err := Files.Remove(p);
      IF err # NIL THEN
        Vstore.PrintLn("Failed to remove " + p + ": " + Vstore.
          FormatErr(err))
      END
    END;
    Vwork.CleanupEmptyDirs(tree, NIL, Vroot.scope);
    Vstore.PrintLn("Removed " + Strings.IntToStr(Vcol.ListLen(
      untracked)) + " untracked files.")
  END
END Clean;

PROCEDURE InitRx;

  VAR
    err: GO.Error;

BEGIN
  tagRx := Regexp.Compile("[A-Za-z0-9_][A-Za-z0-9._-]{0,99}", err
    );
  ASSERT(err = NIL)
END InitRx;

BEGIN
  InitRx
END Vcmd2.
