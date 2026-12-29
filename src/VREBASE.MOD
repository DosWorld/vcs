MODULE Vrebase;

(* Pull rebase: replay local commits onto the remote HEAD. *)

IMPORT Files, GO, Json, Strings, Vcol, Vmerge, Vscan, Vstore,
  Vvalid, Vwork;

TYPE
  RebaseState = RECORD
    orig, cur, merged: STRING;
    todo, conflicts: Vcol.StrList;
    todoPos: INTEGER
  END;

PROCEDURE CommitTreeOrFail(sha: STRING): Vcol.Map;

  VAR
    t: Vcol.Map;
    ok: BOOLEAN;

BEGIN
  t := Vstore.CommitTree(sha, ok);
  IF ~ok THEN
    Vstore.FailCorrupt(sha)
  END;
  RETURN t
END CommitTreeOrFail;

PROCEDURE StrListToJson(l: Vcol.StrList; from: INTEGER): Json.
  Node;

  VAR
    arr: Json.Node;
    i: INTEGER;

BEGIN
  arr := Json.NewArr();
  FOR i := from TO Vcol.ListLen(l) - 1 DO
    Json.Add(arr, Json.NewStr(Vcol.ListGet(l, i)))
  END;
  RETURN arr
END StrListToJson;

PROCEDURE SaveRebase(st: RebaseState);

  VAR
    obj: Json.Node;
    err: GO.Error;

BEGIN
  obj := Json.NewObj();
  Json.Set(obj, "orig", Json.NewStr(st.orig));
  Json.Set(obj, "cur", Json.NewStr(st.cur));
  Json.Set(obj, "todo", StrListToJson(st.todo, st.todoPos));
  Json.Set(obj, "conflicts", StrListToJson(st.conflicts, 0));
  IF st.merged # "" THEN
    Json.Set(obj, "merged", Json.NewStr(st.merged))
  END;
  err := Vstore.AtomicWriteText(Vstore.RebaseFile, Vstore.
    JsonEncodeAscii(obj, {}));
  IF err # NIL THEN
    Vstore.Fail("Error: " + Vstore.FormatErr(err))
  END
END SaveRebase;

PROCEDURE SameKey(c: Vstore.Commit): STRING;
BEGIN
  RETURN Strings.IntToStr(LEN(c.tree)) + ":" + c.tree + "|" +
    Strings.IntToStr(LEN(c.author)) + ":" + c.author + "|" +
    Strings.IntToStr(LEN(c.timestamp)) + ":" + c.timestamp + "|"
    + Strings.IntToStr(LEN(c.message)) + ":" + c.message
END SameKey;

PROCEDURE LocalOnly(local, upstream: STRING; VAR mine: Vcol.
  StrList): BOOLEAN;

  VAR
    ups, loc, rev: Vcol.StrList;
    byHash, byContent: Vcol.Map;
    i: INTEGER;
    h: STRING;
    c: Vstore.Commit;
    matched: BOOLEAN;

BEGIN
  ups := Vstore.Chain(upstream);
  byHash := Vcol.NewMap();
  byContent := Vcol.NewMap();
  FOR i := 0 TO Vcol.ListLen(ups) - 1 DO
    h := Vcol.ListGet(ups, i);
    Vcol.PutSet(byHash, h);
    IF Vstore.LoadCommit(h, c) THEN
      Vcol.PutSet(byContent, SameKey(c))
    END
  END;
  loc := Vstore.Chain(local);
  rev := Vcol.NewList();
  matched := FALSE;
  i := 0;
  WHILE ~matched & (i < Vcol.ListLen(loc)) DO
    h := Vcol.ListGet(loc, i);
    IF Vcol.Has(byHash, h) THEN
      matched := TRUE
    ELSIF Vstore.LoadCommit(h, c) & Vcol.Has(byContent, SameKey(c
      )) THEN
      matched := TRUE
    ELSE
      Vcol.ListAdd(rev, h);
      INC(i)
    END
  END;
  IF matched THEN
    mine := Vcol.NewList();
    FOR i := Vcol.ListLen(rev) - 1 TO 0 BY -1 DO
      Vcol.ListAdd(mine, Vcol.ListGet(rev, i))
    END
  ELSE
    mine := NIL
  END;
  RETURN matched
END LocalOnly;

PROCEDURE Abort(st: RebaseState);

  VAR
    err: GO.Error;

BEGIN
  Vwork.Materialize(CommitTreeOrFail(st.orig), st.orig, TRUE, NIL
    , TRUE);
  err := Files.Remove(Vstore.RebaseFile);
  Vstore.PrintLn("Pull aborted, HEAD -> " + Strings.Slice(st.orig
    , 0, 8) + ".")
END Abort;

PROCEDURE TreesEqual(a, b: Vcol.Map): BOOLEAN;

  VAR
    c: Vcol.Cursor;
    bv: STRING;
    eq: BOOLEAN;

BEGIN
  eq := Vcol.MapLen(a) = Vcol.MapLen(b);
  IF eq & Vcol.First(a, c) THEN
    REPEAT
      IF ~Vcol.Get(b, Vcol.CurKey(c), bv) OR (bv # Vcol.CurVal(c)
        ) THEN
        eq := FALSE
      END
    UNTIL ~eq OR ~Vcol.Next(c)
  END;
  RETURN eq
END TreesEqual;

PROCEDURE RebaseCommit(VAR st: RebaseState; c: Vstore.Commit;
  treeSha: STRING);

  VAR
    old: STRING;
    nc: Vstore.Commit;
    curT, newT: Vcol.Map;

BEGIN
  old := Vcol.ListGet(st.todo, st.todoPos);
  INC(st.todoPos);
  curT := CommitTreeOrFail(st.cur);
  newT := Vstore.LoadTree(treeSha);
  IF (newT # NIL) & TreesEqual(curT, newT) THEN
    Vstore.PrintLn("  skipped " + Strings.Slice(old, 0, 8) +
      " (no changes left)")
  ELSE
    nc.tree := treeSha;
    nc.parent := st.cur;
    nc.author := c.author;
    nc.timestamp := c.timestamp;
    nc.message := c.message;
    st.cur := Vstore.StoreCommit(nc);
    Vstore.PrintLn("  " + Strings.Slice(old, 0, 8) + " -> " +
      Strings.Slice(st.cur, 0, 8) + " " + Vstore.Plain(c.message)
      )
  END;
  st.conflicts := Vcol.NewList();
  st.merged := "";
  SaveRebase(st)
END RebaseCommit;

PROCEDURE RebaseRun(VAR st: RebaseState);

  VAR
    sha, problem, head: STRING;
    c: Vstore.Commit;
    baseT, oursT, theirsT, tree: Vcol.Map;
    conflicts: Vcol.StrList;
    i: INTEGER;
    err: GO.Error;

BEGIN
  WHILE st.todoPos < Vcol.ListLen(st.todo) DO
    sha := Vcol.ListGet(st.todo, st.todoPos);
    IF ~Vstore.LoadCommit(sha, c) THEN
      Vstore.FailCorrupt(sha)
    END;
    baseT := CommitTreeOrFail(c.parent);
    oursT := CommitTreeOrFail(st.cur);
    theirsT := Vstore.LoadTree(c.tree);
    IF theirsT = NIL THEN
      theirsT := Vcol.NewMap()
    END;
    Vmerge.MergeTrees(baseT, oursT, theirsT, tree, conflicts);
    problem := Vvalid.TreeProblem(tree, Vvalid.CaseInsensitive())
      ;
    IF problem # "" THEN
      Vstore.PrintLn("Error: commit " + Strings.Slice(sha, 0, 8)
        + " cannot be replayed: " + problem + ".");
      Abort(st);
      Vstore.Fail(Vcol.Cat("Rename or remove the file locally, "
        , "commit, then pull again."))
    END;
    IF Vcol.ListLen(conflicts) > 0 THEN
      st.conflicts := conflicts;
      st.merged := Vstore.StoreTree(tree);
      SaveRebase(st);
      Vwork.Materialize(tree, st.cur, TRUE, NIL, FALSE);
      Vstore.PrintLn("Conflict in " + Strings.Slice(sha, 0, 8) +
        " '" + Vstore.Plain(c.message) + "':");
      FOR i := 0 TO Vcol.ListLen(conflicts) - 1 DO
        Vstore.PrintLn("  " + Vcol.ListGet(conflicts, i))
      END;
      Vstore.Fail(Vcol.Cat("Fix the files (remove <<<<<<< ",
        "======= >>>>>>> markers), then run") + 0AX +
        "'vcs pull --continue', or 'vcs pull --abort' to undo "
        + "the pull.")
    END;
    RebaseCommit(st, c, Vstore.StoreTree(tree))
  END;
  head := st.cur;
  Vwork.Materialize(CommitTreeOrFail(head), head, TRUE, NIL,
    FALSE);
  err := Files.Remove(Vstore.RebaseFile);
  Vstore.PrintLn("Rebase complete, HEAD -> " + Strings.Slice(head
    , 0, 8) + ". Run 'vcs push' to publish.")
END RebaseRun;

PROCEDURE RebaseStart*(local, upstream: STRING);

  VAR
    mine: Vcol.StrList;
    tree: Vcol.Map;
    st: RebaseState;

BEGIN
  IF ~LocalOnly(local, upstream, mine) THEN
    Vstore.Fail(Vcol.Cat(
      "Error: local and remote histories have no common ",
      "commit.") + 0AX +
      "'vcs reset --hard' switches to the server HEAD " + Strings
      .Slice(upstream, 0, 8) +
      " (local commits and changes are dropped); an admin " +
      "can keep the local history with 'vcs push --force'.")
  ELSIF Vcol.ListLen(mine) = 0 THEN
    tree := CommitTreeOrFail(upstream);
    Vwork.Materialize(tree, upstream, TRUE, NIL, FALSE);
    Vstore.PrintLn("Remote history was rewritten (gc); HEAD -> "
      + Strings.Slice(upstream, 0, 8) +
      ", no local commits to replay.")
  ELSE
    Vstore.PrintLn("Rebasing " + Strings.IntToStr(Vcol.ListLen(
      mine)) + " local commit(s) onto " + Strings.Slice(upstream
      , 0, 8) + "...");
    st.orig := local;
    st.cur := upstream;
    st.merged := "";
    st.todo := mine;
    st.conflicts := Vcol.NewList();
    st.todoPos := 0;
    SaveRebase(st);
    RebaseRun(st)
  END
END RebaseStart;

PROCEDURE IsStrArray(n: Json.Node): BOOLEAN;

  VAR
    i: INTEGER;
    ok: BOOLEAN;

BEGIN
  ok := Json.Kind(n) = 4;
  i := 0;
  WHILE ok & (i < Json.Len(n)) DO
    IF Json.Kind(Json.At(n, i)) # 3 THEN
      ok := FALSE
    END;
    INC(i)
  END;
  RETURN ok
END IsStrArray;

PROCEDURE JsonToStrList(n: Json.Node): Vcol.StrList;

  VAR
    l: Vcol.StrList;
    i: INTEGER;
    ok: BOOLEAN;

BEGIN
  l := Vcol.NewList();
  FOR i := 0 TO Json.Len(n) - 1 DO
    Vcol.ListAdd(l, Json.Str(Json.At(n, i), ok))
  END;
  RETURN l
END JsonToStrList;

PROCEDURE LoadRebase(VAR st: RebaseState);

  VAR
    text, head: STRING;
    err, jerr: GO.Error;
    n, mn: Json.Node;
    ok, fOk: BOOLEAN;

BEGIN
  ok := FALSE;
  text := Files.ReadText(Vstore.RebaseFile, err);
  IF err = NIL THEN
    n := Json.Parse(text, jerr);
    IF (jerr = NIL) & (Json.Kind(n) = 5) THEN
      ok := (Json.Kind(Json.Get(n, "orig")) = 3) & (Json.Kind(
        Json.Get(n, "cur")) = 3) & IsStrArray(Json.Get(n, "todo")
        ) & IsStrArray(Json.Get(n, "conflicts"))
    END
  END;
  IF ~ok THEN
    head := Strings.Slice(Vstore.GetHead(), 0, 12);
    IF head = "" THEN
      head := "empty"
    END;
    Vstore.Fail(Vcol.Cat("Error: ", Vstore.RebaseFile) +
      " is damaged. Delete it, then 'vcs reset --hard " +
      "<commit>' to the commit you want (HEAD is " + head + ").")
  END;
  st.orig := Json.Str(Json.Get(n, "orig"), fOk);
  st.cur := Json.Str(Json.Get(n, "cur"), fOk);
  st.todo := JsonToStrList(Json.Get(n, "todo"));
  st.conflicts := JsonToStrList(Json.Get(n, "conflicts"));
  st.todoPos := 0;
  st.merged := "";
  mn := Json.Get(n, "merged");
  IF Json.Kind(mn) = 3 THEN
    st.merged := Json.Str(mn, fOk)
  END
END LoadRebase;

PROCEDURE HasMarkersFile(rel: STRING): BOOLEAN;

  VAR
    text: STRING;
    err: GO.Error;
    info: Files.Info;
    has: BOOLEAN;

BEGIN
  has := FALSE;
  (* larger than any merge of three texts can be *)
  IF (Files.Stat(rel, info) = NIL) & (info.Size <= 4 * Vmerge.
    MergeMaxBytes) THEN
    text := Files.ReadText(rel, err);
    IF (err = NIL) & Strings.ValidUtf8(text) THEN
      has := Vmerge.HasMarkers(text)
    END
  END;
  RETURN has
END HasMarkersFile;

PROCEDURE Resolved(st: RebaseState): Vcol.Map;

  VAR
    files, merged, out: Vcol.Map;
    err: GO.Error;
    c: Vcol.Cursor;
    p: STRING;

BEGIN
  files := Vscan.SnapshotTree(err);
  IF err # NIL THEN
    Vstore.Fail("Error: " + Vstore.FormatErr(err))
  END;
  IF st.merged = "" THEN
    out := files
  ELSE
    merged := Vstore.LoadTree(st.merged);
    IF merged = NIL THEN
      out := files
    ELSE
      out := Vcol.NewMap();
      IF Vcol.First(files, c) THEN
        REPEAT
          p := Vcol.CurKey(c);
          IF Vcol.Has(merged, p) THEN
            Vcol.Put(out, p, Vcol.CurVal(c))
          END
        UNTIL ~Vcol.Next(c)
      END
    END
  END;
  RETURN out
END Resolved;

PROCEDURE RebaseResume*(abort: BOOLEAN);

  VAR
    st: RebaseState;
    left: Vcol.StrList;
    i: INTEGER;
    p, sha: STRING;
    c: Vstore.Commit;

BEGIN
  IF ~Files.Exists(Vstore.RebaseFile) THEN
    Vstore.PrintLn("No pull rebase in progress.")
  ELSE
    LoadRebase(st);
    IF abort THEN
      Abort(st)
    ELSE
      IF (Vcol.ListLen(st.conflicts) > 0) & (Vstore.GetHead() #
        st.cur) THEN
        Vstore.Fail(Vcol.Cat(
          "Error: the conflict checkout did not finish ",
          "(interrupted). Run 'vcs pull --abort', then ") +
          "pull again.")
      END;
      left := Vcol.NewList();
      FOR i := 0 TO Vcol.ListLen(st.conflicts) - 1 DO
        p := Vcol.ListGet(st.conflicts, i);
        IF HasMarkersFile(p) THEN
          Vcol.ListAdd(left, p)
        END
      END;
      IF Vcol.ListLen(left) > 0 THEN
        Vstore.PrintLn("Error: conflict markers remain in:");
        FOR i := 0 TO Vcol.ListLen(left) - 1 DO
          Vstore.PrintLn("  " + Vcol.ListGet(left, i))
        END;
        Vstore.ExitWithSync(1)
      END;
      IF Vcol.ListLen(st.conflicts) > 0 THEN
        IF st.todoPos < Vcol.ListLen(st.todo) THEN
          sha := Vcol.ListGet(st.todo, st.todoPos);
          IF ~Vstore.LoadCommit(sha, c) THEN
            Vstore.FailCorrupt(sha)
          END;
          RebaseCommit(st, c, Vstore.StoreTree(Resolved(st)))
        END
      END;
      RebaseRun(st)
    END
  END
END RebaseResume;

END Vrebase.
