MODULE Shist;

(* Server history walk, incremental path index,
   and commit diff builder. *)

IMPORT Flate, GO, Json, Sblob, Sidx, Strings, Vcol, Vdiff, Vvalid
  ;

CONST
  DiffMaxBytes* = 1048576;
  DiffMaxLines* = 10000;

TYPE
  GetterCtx* = POINTER TO GetterCtxDesc;
  GetterCtxDesc* = RECORD
  END;
  ArchCtx* = POINTER TO ArchCtxDesc;
  ArchCtxDesc* = RECORD (GetterCtxDesc)
    z*: Sidx.Archive;
    (* the last failed read of the archive, NIL if none *)
    err*: GO.Error
  END;
  Getter* = PROCEDURE(ctx: GetterCtx; sha: STRING; VAR raw:
    STRING): BOOLEAN;
  Peeker* = PROCEDURE(ctx: GetterCtx; sha: STRING; limit: INTEGER
    ; VAR data: STRING; VAR more, missing, corrupt: BOOLEAN);
  Commit* = RECORD
    hash*, tree*, parent*, author*, timestamp*, message*: STRING;
    (* the commit has a timestamp field *)
    dated*: BOOLEAN
  END;
  CommitNode* = POINTER TO CommitNodeDesc;
  CommitNodeDesc* = RECORD
    c*: Commit;
    next*: CommitNode
  END;
  CommitList* = CommitNode;

PROCEDURE NewArchCtx*(z: Sidx.Archive): ArchCtx;

  VAR
    ac: ArchCtx;

BEGIN
  NEW(ac);
  ac.z := z;
  RETURN ac
END NewArchCtx;

PROCEDURE ArchGet*(ctx: GetterCtx; sha: STRING; VAR raw: STRING)
  : BOOLEAN;

  VAR
    ac: ArchCtx;
    found: BOOLEAN;
    info: Sidx.EntryInfo;
    err: GO.Error;

BEGIN
  raw := "";
  found := FALSE;
  IF (ctx # NIL) & (ctx IS ArchCtx) & (sha # "") THEN
    ac := ctx(ArchCtx);
    (* an object over MetaMax is absent, not an error *)
    IF (ac.z # NIL) & Sidx.FindEntry(ac.z, Sidx.Prefix + sha,
      info) & (Sidx.ZSize(info) <= Vvalid.MetaMax) THEN
      Sblob.ReadObjectSmall(ac.z, sha, Vvalid.MetaMax, raw, found
        , err);
      IF err # NIL THEN
        ac.err := err;
        raw := "";
        found := FALSE
      END
    END
  END;
  RETURN found
END ArchGet;

PROCEDURE ArchPeek*(ctx: GetterCtx; sha: STRING; limit: INTEGER;
  VAR data: STRING; VAR more, missing, corrupt: BOOLEAN);
BEGIN
  data := "";
  more := FALSE;
  missing := FALSE;
  corrupt := FALSE;
  IF (ctx # NIL) & (ctx IS ArchCtx) & (ctx(ArchCtx).z # NIL) THEN
    Sblob.PeekObject(ctx(ArchCtx).z, sha, limit, data, more,
      missing, corrupt)
  ELSE
    missing := TRUE
  END
END ArchPeek;

PROCEDURE LoadJsonObj*(ctx: GetterCtx; get: Getter; sha: STRING)
  : Json.Node;

  VAR
    raw, data: STRING;
    err, jerr: GO.Error;
    n, res: Json.Node;

BEGIN
  res := NIL;
  IF (get # NIL) & (sha # "") THEN
    IF get(ctx, sha, raw) & (raw # "") & (LEN(raw) <= Vvalid.
      MetaMax) THEN
      data := Flate.Expand(raw, Vvalid.MetaMax, err);
      IF (err = NIL) & Strings.ValidUtf8(data) THEN
        n := Json.Parse(data, jerr);
        IF (jerr = NIL) & (Json.Kind(n) = 5) THEN
          res := n
        END
      END
    END
  END;
  RETURN res
END LoadJsonObj;

PROCEDURE ClearCommit(VAR c: Commit);
BEGIN
  c.hash := "";
  c.tree := "";
  c.parent := "";
  c.author := "";
  c.timestamp := "";
  c.message := "";
  c.dated := FALSE
END ClearCommit;

PROCEDURE ReadCommitField(n: Json.Node; key: STRING; VAR val:
  STRING; VAR valid: BOOLEAN);

  VAR
    v: Json.Node;
    ok: BOOLEAN;

BEGIN
  val := "";
  IF Json.Has(n, key) THEN
    v := Json.Get(n, key);
    IF Json.Kind(v) = 3 THEN
      val := Json.Str(v, ok)
    ELSE
      valid := FALSE
    END
  END
END ReadCommitField;

PROCEDURE LoadCommit*(ctx: GetterCtx; get: Getter; sha: STRING;
  VAR c: Commit): BOOLEAN;

  VAR
    n: Json.Node;
    valid: BOOLEAN;

BEGIN
  ClearCommit(c);
  valid := FALSE;
  n := LoadJsonObj(ctx, get, sha);
  IF (n # NIL) & Json.Has(n, "tree") & Json.Has(n, "message")
    THEN
    valid := TRUE;
    ReadCommitField(n, "tree", c.tree, valid);
    ReadCommitField(n, "parent", c.parent, valid);
    ReadCommitField(n, "author", c.author, valid);
    ReadCommitField(n, "timestamp", c.timestamp, valid);
    ReadCommitField(n, "message", c.message, valid);
    IF valid THEN
      c.hash := sha;
      c.dated := Json.Has(n, "timestamp")
    ELSE
      ClearCommit(c)
    END
  END;
  RETURN valid
END LoadCommit;

PROCEDURE ReadTree*(ctx: GetterCtx; get: Getter; sha: STRING;
  VAR rawJson: Json.Node): BOOLEAN;
BEGIN
  rawJson := LoadJsonObj(ctx, get, sha);
  RETURN rawJson # NIL
END ReadTree;

PROCEDURE ReadTreeMap*(ctx: GetterCtx; get: Getter; sha: STRING)
  : Vcol.Map;

  VAR
    n, v: Json.Node;
    m: Vcol.Map;
    i: INTEGER;
    k, sv: STRING;
    ok: BOOLEAN;

BEGIN
  m := NIL;
  IF ReadTree(ctx, get, sha, n) THEN
    m := Vcol.NewMap();
    FOR i := 0 TO Json.KeyCount(n) - 1 DO
      k := Json.KeyAt(n, i);
      v := Json.Get(n, k);
      IF Json.Kind(v) = 3 THEN
        sv := Json.Str(v, ok);
        Vcol.Put(m, k, sv)
      ELSE
        (* Non-string value fails Vvalid.IsSha downstream. *)
        Vcol.Put(m, k, "")
      END
    END
  END;
  RETURN m
END ReadTreeMap;

PROCEDURE LoadTree*(ctx: GetterCtx; get: Getter; sha: STRING):
  Vcol.Map;

  VAR
    m: Vcol.Map;

BEGIN
  m := ReadTreeMap(ctx, get, sha);
  IF m = NIL THEN
    m := Vcol.NewMap()
  END;
  RETURN m
END LoadTree;

(* Commits from head towards the root, newest first: at most
   limit are read (limit <= 0: all). The walk ends before the
   commit stop (reached is then TRUE; stop "" is none), at an
   object that is no commit, or at a loop. *)

PROCEDURE WalkTo*(ctx: GetterCtx; get: Getter; head, stop: STRING
  ; limit: INTEGER; VAR reached: BOOLEAN): CommitList;

  VAR
    seen: Vcol.Map;
    cur: STRING;
    cnt: INTEGER;
    c: Commit;
    res, tail, nd: CommitNode;

BEGIN
  reached := FALSE;
  seen := Vcol.NewMap();
  cur := head;
  cnt := 0;
  res := NIL;
  tail := NIL;
  WHILE (cur # "") & ~Vcol.Has(seen, cur) & ((limit <= 0) OR (
    cnt < limit)) DO
    Vcol.PutSet(seen, cur);
    IF ~LoadCommit(ctx, get, cur, c) THEN
      cur := ""
    ELSIF (stop # "") & (cur = stop) THEN
      reached := TRUE;
      cur := ""
    ELSE
      NEW(nd);
      nd.c := c;
      IF res = NIL THEN
        res := nd
      ELSE
        tail.next := nd
      END;
      tail := nd;
      INC(cnt);
      cur := c.parent
    END
  END;
  RETURN res
END WalkTo;

PROCEDURE History*(ctx: GetterCtx; get: Getter; head: STRING;
  limit: INTEGER): CommitList;

  VAR
    reached: BOOLEAN;

BEGIN
  RETURN WalkTo(ctx, get, head, "", limit, reached)
END History;

(* The head of list up to the first commit that is in the
   history of other (at most limit commits of it are read). *)

PROCEDURE CutAt*(list: CommitList; ctx: GetterCtx; get: Getter;
  other: STRING; limit: INTEGER): CommitList;

  VAR
    set: Vcol.Map;
    nd, prev: CommitNode;

BEGIN
  set := Vcol.NewMap();
  nd := History(ctx, get, other, limit);
  WHILE nd # NIL DO
    Vcol.PutSet(set, nd.c.hash);
    nd := nd.next
  END;
  prev := NIL;
  nd := list;
  WHILE (nd # NIL) & ~Vcol.Has(set, nd.c.hash) DO
    prev := nd;
    nd := nd.next
  END;
  IF prev = NIL THEN
    list := NIL
  ELSE
    prev.next := NIL
  END;
  RETURN list
END CutAt;

(* Python repr of the finite float that g, the shortest "%g"
   form of it, stands for. *)

PROCEDURE FloatRepr(g: STRING): STRING;

  VAR
    sign, digits, res: STRING;
    i, exp, point: INTEGER;
    err: GO.Error;

BEGIN
  sign := "";
  IF Strings.HasPrefix(g, "-") THEN
    sign := "-";
    g := Strings.Slice(g, 1, LEN(g))
  END;
  exp := 0;
  i := Strings.Find(g, "e", 0);
  IF i >= 0 THEN
    exp := Strings.StrToInt(Strings.TrimPrefix(Strings.Slice(g,
      i + 1, LEN(g)), "+"), err);
    g := Strings.Slice(g, 0, i)
  END;
  point := Strings.Find(g, ".", 0);
  IF point < 0 THEN
    point := LEN(g)
  END;
  digits := Strings.Replace(g, ".", "");
  (* value = 0.d1d2d3... * 10 ^ point *)
  point := point + exp;
  WHILE (LEN(digits) > 1) & (digits[0] = "0") DO
    digits := Strings.Slice(digits, 1, LEN(digits));
    DEC(point)
  END;
  WHILE (LEN(digits) > 1) & (digits[LEN(digits) - 1] = "0") DO
    digits := Strings.Slice(digits, 0, LEN(digits) - 1)
  END;
  IF digits = "0" THEN
    res := "0.0"
  ELSIF (point < -3) OR (point > 16) THEN
    res := Strings.Slice(digits, 0, 1);
    IF LEN(digits) > 1 THEN
      res := res + "." + Strings.Slice(digits, 1, LEN(digits))
    END;
    exp := point - 1;
    IF exp < 0 THEN
      res := res + "e-";
      exp := -exp
    ELSE
      res := res + "e+"
    END;
    IF exp < 10 THEN
      res := res + "0"
    END;
    res := res + Strings.IntToStr(exp)
  ELSIF point <= 0 THEN
    res := "0." + Strings.Repeat("0", -point) + digits
  ELSIF point >= LEN(digits) THEN
    res := digits + Strings.Repeat("0", point - LEN(digits)) +
      ".0"
  ELSE
    res := Strings.Slice(digits, 0, point) + "." + Strings.Slice(
      digits, point, LEN(digits))
  END;
  RETURN sign + res
END FloatRepr;

(* n with the numbers written as Python writes them. *)

PROCEDURE PyNumbers(n: Json.Node): Json.Node;

  VAR
    res, num: Json.Node;
    i, kind: INTEGER;
    raw, text: STRING;
    x: REAL;
    ok: BOOLEAN;
    err: GO.Error;

BEGIN
  res := n;
  kind := Json.Kind(n);
  IF kind = 5 THEN
    res := Json.NewObj();
    FOR i := 0 TO Json.KeyCount(n) - 1 DO
      Json.Set(res, Json.KeyAt(n, i), PyNumbers(Json.Get(n, Json.
        KeyAt(n, i))))
    END
  ELSIF kind = 4 THEN
    res := Json.NewArr();
    FOR i := 0 TO Json.Len(n) - 1 DO
      Json.Add(res, PyNumbers(Json.At(n, i)))
    END
  ELSIF kind = 2 THEN
    raw := Json.Raw(n, ok);
    IF Strings.IndexAny(raw, ".eE") >= 0 THEN
      x := Json.Float(n, ok);
      IF ok THEN
        num := Json.NewFloat(x);
        text := FloatRepr(Json.Raw(num, ok));
        num := Json.NewNum(text, err);
        IF err = NIL THEN
          res := num
        END
      END
    ELSIF raw = "-0" THEN
      res := Json.NewInt(0)
    END
  END;
  RETURN res
END PyNumbers;

(* The text of Python json.dumps(n, ensure_ascii=False):
   keys keep their order, {1} leaves non-ASCII text as is. *)

PROCEDURE PyJson*(n: Json.Node): STRING;
  RETURN Json.Text(PyNumbers(n), {1})
END PyJson;

PROCEDURE CommitInfoJson*(c: Commit): Json.Node;

  VAR
    obj: Json.Node;

BEGIN
  obj := Json.NewObj();
  Json.SetStr(obj, "hash", c.hash);
  Json.SetStr(obj, "author", c.author);
  Json.SetStr(obj, "timestamp", c.timestamp);
  Json.SetStr(obj, "message", c.message);
  RETURN obj
END CommitInfoJson;

PROCEDURE AddPathInfo(index: Json.Node; path: STRING; info: Json.
  Node);

  VAR
    arr: Json.Node;

BEGIN
  IF Json.Has(index, path) THEN
    arr := Json.Get(index, path)
  ELSE
    arr := Json.NewArr();
    Json.Set(index, path, arr)
  END;
  Json.Add(arr, info)
END AddPathInfo;

PROCEDURE EmitChanges(index: Json.Node; c: Commit; newerTree,
  oldTree: Vcol.Map);

  VAR
    info: Json.Node;
    cur: Vcol.Cursor;
    path, ov: STRING;

BEGIN
  info := CommitInfoJson(c);
  IF Vcol.First(newerTree, cur) THEN
    REPEAT
      path := Vcol.CurKey(cur);
      IF (oldTree = NIL) OR ~Vcol.Get(oldTree, path, ov) OR (ov
        # Vcol.CurVal(cur)) THEN
        AddPathInfo(index, path, info)
      END
    UNTIL ~Vcol.Next(cur)
  END;
  IF (oldTree # NIL) & Vcol.First(oldTree, cur) THEN
    REPEAT
      path := Vcol.CurKey(cur);
      IF ~Vcol.Has(newerTree, path) THEN
        AddPathInfo(index, path, info)
      END
    UNTIL ~Vcol.Next(cur)
  END
END EmitChanges;

PROCEDURE MergeBaseIndex(index, baseIndex: Json.Node): Json.Node;

  VAR
    merged, newerArr, baseArr, combined: Json.Node;
    i, j: INTEGER;
    k: STRING;

BEGIN
  merged := Json.NewObj();
  FOR i := 0 TO Json.KeyCount(baseIndex) - 1 DO
    k := Json.KeyAt(baseIndex, i);
    baseArr := Json.Get(baseIndex, k);
    IF Json.Has(index, k) THEN
      newerArr := Json.Get(index, k);
      combined := Json.NewArr();
      FOR j := 0 TO Json.Len(newerArr) - 1 DO
        Json.Add(combined, Json.At(newerArr, j))
      END;
      FOR j := 0 TO Json.Len(baseArr) - 1 DO
        Json.Add(combined, Json.At(baseArr, j))
      END;
      Json.Set(merged, k, combined)
    ELSE
      Json.Set(merged, k, baseArr)
    END
  END;
  FOR i := 0 TO Json.KeyCount(index) - 1 DO
    k := Json.KeyAt(index, i);
    IF ~Json.Has(baseIndex, k) THEN
      Json.Set(merged, k, Json.Get(index, k))
    END
  END;
  RETURN merged
END MergeBaseIndex;

PROCEDURE BuildIndex*(ctx: GetterCtx; get: Getter; head, base:
  STRING; baseIndex: Json.Node; baseCount: INTEGER; VAR outIndex
  : Json.Node; VAR outCount: INTEGER);

  VAR
    seen: Vcol.Map;
    cur: STRING;
    c, newerC, lastC: Commit;
    tree, newerTree: Vcol.Map;
    hasNewer, hasLast, stopWalk: BOOLEAN;

BEGIN
  outIndex := Json.NewObj();
  outCount := 0;
  seen := Vcol.NewMap();
  cur := head;
  newerTree := NIL;
  hasNewer := FALSE;
  hasLast := FALSE;
  stopWalk := FALSE;
  WHILE ~stopWalk & (cur # "") & ~Vcol.Has(seen, cur) DO
    Vcol.PutSet(seen, cur);
    IF ~LoadCommit(ctx, get, cur, c) THEN
      stopWalk := TRUE
    ELSE
      IF hasNewer & (newerC.tree = c.tree) THEN
        tree := newerTree
      ELSE
        tree := LoadTree(ctx, get, c.tree)
      END;
      IF hasNewer THEN
        EmitChanges(outIndex, newerC, newerTree, tree);
        lastC := newerC;
        hasLast := TRUE;
        INC(outCount)
      END;
      IF (base # "") & (cur = base) THEN
        stopWalk := TRUE;
        hasNewer := FALSE
      ELSE
        newerC := c;
        newerTree := tree;
        hasNewer := TRUE;
        cur := c.parent
      END
    END
  END;
  IF hasNewer THEN
    EmitChanges(outIndex, newerC, newerTree, NIL);
    lastC := newerC;
    hasLast := TRUE;
    INC(outCount)
  END;
  IF (baseIndex # NIL) & (Json.Kind(baseIndex) = 5) & (base # ""
    ) & hasLast & (lastC.parent = base) THEN
    outIndex := MergeBaseIndex(outIndex, baseIndex);
    outCount := outCount + baseCount
  END
END BuildIndex;

PROCEDURE PeekViaGet(ctx: GetterCtx; get: Getter; sha: STRING;
  limit: INTEGER; VAR data: STRING; VAR more, missing, corrupt:
  BOOLEAN);

  VAR
    raw: STRING;

BEGIN
  data := "";
  more := FALSE;
  missing := FALSE;
  corrupt := FALSE;
  IF (get = NIL) OR ~get(ctx, sha, raw) THEN
    missing := TRUE
  ELSE
    Sblob.PeekZlib(raw, limit, data, more, corrupt)
  END
END PeekViaGet;

PROCEDURE PeekText(ctx: GetterCtx; get: Getter; peek: Peeker;
  hasSha: BOOLEAN; sha: STRING; VAR data, note: STRING);

  VAR
    more, missing, corrupt: BOOLEAN;

BEGIN
  data := "";
  note := "";
  IF hasSha THEN
    IF peek # NIL THEN
      peek(ctx, sha, DiffMaxBytes, data, more, missing, corrupt)
    ELSE
      PeekViaGet(ctx, get, sha, DiffMaxBytes, data, more, missing
        , corrupt)
    END;
    IF missing THEN
      note := "object is missing"
    ELSIF corrupt THEN
      note := "object is corrupted"
    ELSIF more THEN
      note := "file too large for diff (over " + Strings.IntToStr
        (DiffMaxBytes) + " bytes)"
    ELSIF ~Strings.ValidUtf8(data) THEN
      note := "binary file"
    END
  END
END PeekText;

PROCEDURE AddUnionKeys(u, m: Vcol.Map);

  VAR
    cur: Vcol.Cursor;

BEGIN
  IF Vcol.First(m, cur) THEN
    REPEAT
      Vcol.PutSet(u, Vcol.CurKey(cur))
    UNTIL ~Vcol.Next(cur)
  END
END AddUnionKeys;

PROCEDURE CommitDiff*(ctx: GetterCtx; get: Getter; peek: Peeker;
  sha: STRING): Json.Node;

  VAR
    c, pc: Commit;
    newTree, oldTree, union: Vcol.Map;
    keys, linesList: Vcol.StrList;
    filesArr, linesArr, fObj, res: Json.Node;
    i, j, budget, addCnt, delCnt: INTEGER;
    path, a, b, status, dataA, dataB, noteA, noteB, note: STRING;
    hasA, hasB, compared, truncated, ok: BOOLEAN;

BEGIN
  res := NIL;
  IF LoadCommit(ctx, get, sha, c) THEN
    newTree := LoadTree(ctx, get, c.tree);
    IF (c.parent # "") & LoadCommit(ctx, get, c.parent, pc) THEN
      oldTree := LoadTree(ctx, get, pc.tree)
    ELSE
      oldTree := Vcol.NewMap()
    END;
    union := Vcol.NewMap();
    AddUnionKeys(union, newTree);
    AddUnionKeys(union, oldTree);
    keys := Vcol.SortedKeys(union);
    filesArr := Json.NewArr();
    budget := DiffMaxLines;
    FOR i := 0 TO Vcol.ListLen(keys) - 1 DO
      path := Vcol.ListGet(keys, i);
      hasA := Vcol.Get(oldTree, path, a);
      hasB := Vcol.Get(newTree, path, b);
      IF ~(hasA & hasB & (a = b)) THEN
        IF ~hasA THEN
          status := "A"
        ELSIF ~hasB THEN
          status := "D"
        ELSE
          status := "M"
        END;
        compared := budget > 0;
        IF compared THEN
          PeekText(ctx, get, peek, hasA, a, dataA, noteA);
          PeekText(ctx, get, peek, hasB, b, dataB, noteB);
          note := noteA;
          IF note = "" THEN
            note := noteB
          END
        ELSE
          (* no line would be shown: the file is not read *)
          note := "diff truncated"
        END;
        addCnt := 0;
        delCnt := 0;
        linesArr := Json.NewArr();
        IF note = "" THEN
          linesList := Vcol.NewList();
          ok := Vdiff.UnifiedLines(dataA, dataB, budget,
            linesList, addCnt, delCnt, truncated);
          FOR j := 0 TO Vcol.ListLen(linesList) - 1 DO
            Json.Add(linesArr, Json.NewStr(Vcol.ListGet(linesList
              , j)))
          END;
          IF truncated THEN
            note := "diff truncated"
          END
        END;
        fObj := Json.NewObj();
        Json.SetStr(fObj, "path", path);
        IF compared THEN
          Json.SetInt(fObj, "add", addCnt);
          Json.SetInt(fObj, "del", delCnt)
        END;
        Json.Set(fObj, "lines", linesArr);
        Json.SetStr(fObj, "status", status);
        Json.SetStr(fObj, "note", note);
        Json.Add(filesArr, fObj)
      END
    END;
    res := Json.NewObj();
    Json.Set(res, "commit", CommitInfoJson(c));
    Json.SetStr(res, "parent", c.parent);
    Json.Set(res, "files", filesArr)
  END;
  RETURN res
END CommitDiff;

END Shist.
