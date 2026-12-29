MODULE Vmerge;

(* Three-way line and tree merge with Myers diff hunks. *)

IMPORT GO, Strings, Vcol, Vdiff, Vscan, Vstore;

CONST
  MergeMaxBytes* = 8388608;
  MarkOurs* = "<<<<<<< remote";
  MarkSep* = "=======";
  MarkTheirs* = ">>>>>>> local";

TYPE
  HunkNode = POINTER TO HunkNodeDesc;
  HunkNodeDesc = RECORD
    i1, i2: INTEGER;
    lines: Vcol.StrList;
    next: HunkNode
  END;
  HunkList = POINTER TO HunkListDesc;
  HunkListDesc = RECORD
    head, tail: HunkNode;
    len: INTEGER
  END;

PROCEDURE NewHunkList(): HunkList;

  VAR
    l: HunkList;

BEGIN
  NEW(l);
  RETURN l
END NewHunkList;

PROCEDURE HunkAdd(l: HunkList; i1, i2: INTEGER; lines: Vcol.
  StrList);

  VAR
    nd: HunkNode;

BEGIN
  NEW(nd);
  nd.i1 := i1;
  nd.i2 := i2;
  nd.lines := lines;
  IF l.head = NIL THEN
    l.head := nd;
    l.tail := nd
  ELSE
    l.tail.next := nd;
    l.tail := nd
  END;
  INC(l.len)
END HunkAdd;

PROCEDURE ComputeHunks(base, other: Vcol.StrList): HunkList;

  VAR
    hl: HunkList;
    lenA, lenB, end, p, s, midA, midB, cx, cy, mx, my, i: INTEGER
      ;
    ma, mb: Vcol.StrList;
    pairs: Vdiff.PairList;
    ok: BOOLEAN;

BEGIN
  hl := NewHunkList();
  lenA := Vcol.ListLen(base);
  lenB := Vcol.ListLen(other);
  end := lenA;
  IF lenB < end THEN
    end := lenB
  END;
  p := 0;
  WHILE (p < end) & (Vcol.ListGet(base, p) = Vcol.ListGet(other,
    p)) DO
    INC(p)
  END;
  s := 0;
  WHILE (s < end - p) & (Vcol.ListGet(base, lenA - 1 - s) = Vcol.
    ListGet(other, lenB - 1 - s)) DO
    INC(s)
  END;
  midA := lenA - s - p;
  midB := lenB - s - p;
  IF (midA > 0) OR (midB > 0) THEN
    ma := Vdiff.SliceList(base, p, lenA - s);
    mb := Vdiff.SliceList(other, p, lenB - s);
    ok := Vdiff.MatchPairs(ma, mb, pairs);
    IF ~ok THEN
      HunkAdd(hl, p, p + midA, mb)
    ELSE
      cx := 0;
      cy := 0;
      FOR i := 0 TO Vdiff.PairLen(pairs) - 1 DO
        Vdiff.PairGet(pairs, i, mx, my);
        IF (mx > cx) OR (my > cy) THEN
          HunkAdd(hl, p + cx, p + mx, Vdiff.SliceList(mb, cy, my)
            )
        END;
        cx := mx + 1;
        cy := my + 1
      END;
      IF (midA > cx) OR (midB > cy) THEN
        HunkAdd(hl, p + cx, p + midA, Vdiff.SliceList(mb, cy,
          midB))
      END
    END
  END;
  RETURN hl
END ComputeHunks;

PROCEDURE AppendRange(dst, src: Vcol.StrList; from, to: INTEGER);

  VAR
    i: INTEGER;

BEGIN
  FOR i := from TO to - 1 DO
    Vcol.ListAdd(dst, Vcol.ListGet(src, i))
  END
END AppendRange;

PROCEDURE ApplyHunks(base: Vcol.StrList; grp: HunkList; lo, hi:
  INTEGER): Vcol.StrList;

  VAR
    out: Vcol.StrList;
    pos: INTEGER;
    h: HunkNode;

BEGIN
  out := Vcol.NewList();
  pos := lo;
  h := grp.head;
  WHILE h # NIL DO
    AppendRange(out, base, pos, h.i1);
    AppendRange(out, h.lines, 0, Vcol.ListLen(h.lines));
    pos := h.i2;
    h := h.next
  END;
  AppendRange(out, base, pos, hi);
  RETURN out
END ApplyHunks;

PROCEDURE ListsEqual(a, b: Vcol.StrList): BOOLEAN;

  VAR
    n, i: INTEGER;
    eq: BOOLEAN;

BEGIN
  n := Vcol.ListLen(a);
  eq := n = Vcol.ListLen(b);
  i := 0;
  WHILE eq & (i < n) DO
    IF Vcol.ListGet(a, i) # Vcol.ListGet(b, i) THEN
      eq := FALSE
    END;
    INC(i)
  END;
  RETURN eq
END ListsEqual;

PROCEDURE AppendEol(out, side: Vcol.StrList);

  VAR
    n: INTEGER;
    last: STRING;

BEGIN
  n := Vcol.ListLen(side);
  IF n > 0 THEN
    AppendRange(out, side, 0, n - 1);
    last := Vcol.ListGet(side, n - 1);
    IF (LEN(last) = 0) OR (last[LEN(last) - 1] # 0AX) THEN
      last := last + 0AX
    END;
    Vcol.ListAdd(out, last)
  END
END AppendEol;

PROCEDURE MergeLines*(base, ours, theirs: Vcol.StrList; VAR out:
  Vcol.StrList; VAR conflicts: INTEGER);

  VAR
    ho, ht, go, gt: HunkList;
    co, ct: HunkNode;
    pos, first, lo, hi: INTEGER;
    grew: BOOLEAN;
    a, b: Vcol.StrList;
    nl: STRING;

BEGIN
  nl := "";
  nl := nl + 0AX;
  ho := ComputeHunks(base, ours);
  ht := ComputeHunks(base, theirs);
  co := ho.head;
  ct := ht.head;
  out := Vcol.NewList();
  pos := 0;
  conflicts := 0;
  WHILE (co # NIL) OR (ct # NIL) DO
    IF (co # NIL) & (ct # NIL) THEN
      first := co.i1;
      IF ct.i1 < first THEN
        first := ct.i1
      END
    ELSIF co # NIL THEN
      first := co.i1
    ELSE
      first := ct.i1
    END;
    lo := first;
    hi := first;
    go := NewHunkList();
    gt := NewHunkList();
    grew := TRUE;
    WHILE grew DO
      grew := FALSE;
      WHILE (co # NIL) & (co.i1 <= hi) DO
        HunkAdd(go, co.i1, co.i2, co.lines);
        IF co.i2 > hi THEN
          hi := co.i2
        END;
        co := co.next;
        grew := TRUE
      END;
      WHILE (ct # NIL) & (ct.i1 <= hi) DO
        HunkAdd(gt, ct.i1, ct.i2, ct.lines);
        IF ct.i2 > hi THEN
          hi := ct.i2
        END;
        ct := ct.next;
        grew := TRUE
      END
    END;
    AppendRange(out, base, pos, lo);
    a := ApplyHunks(base, go, lo, hi);
    b := ApplyHunks(base, gt, lo, hi);
    IF (gt.len = 0) OR ListsEqual(a, b) THEN
      AppendRange(out, a, 0, Vcol.ListLen(a))
    ELSIF go.len = 0 THEN
      AppendRange(out, b, 0, Vcol.ListLen(b))
    ELSE
      INC(conflicts);
      Vcol.ListAdd(out, Vcol.Cat(MarkOurs, nl));
      AppendEol(out, a);
      Vcol.ListAdd(out, Vcol.Cat(MarkSep, nl));
      AppendEol(out, b);
      Vcol.ListAdd(out, Vcol.Cat(MarkTheirs, nl))
    END;
    pos := hi
  END;
  AppendRange(out, base, pos, Vcol.ListLen(base))
END MergeLines;

PROCEDURE HasMarkers*(text: STRING): BOOLEAN;

  VAR
    sl: Strings.List;
    i, n: INTEGER;
    ln, crlf: STRING;
    found: BOOLEAN;

BEGIN
  crlf := "";
  crlf := crlf + 0DX + 0AX;
  sl := Strings.SplitLines(text);
  n := Strings.Count(sl);
  found := FALSE;
  i := 0;
  WHILE ~found & (i < n) DO
    ln := Strings.TrimRight(Strings.Item(sl, i), crlf);
    IF (ln = MarkOurs) OR (ln = MarkTheirs) THEN
      found := TRUE
    END;
    INC(i)
  END;
  RETURN found
END HasMarkers;

PROCEDURE LoadLines(sha: STRING; VAR lines: Vcol.StrList):
  BOOLEAN;

  VAR
    data: STRING;
    tooBig, ok: BOOLEAN;
    err: GO.Error;

BEGIN
  IF sha = "" THEN
    lines := Vcol.NewList();
    ok := TRUE
  ELSE
    Vstore.ReadSmall(sha, MergeMaxBytes, data, tooBig, err);
    IF err # NIL THEN
      Vstore.FailCorrupt(sha)
    END;
    ok := ~tooBig & Strings.ValidUtf8(data);
    IF ok THEN
      lines := Vdiff.SplitLinesList(data)
    ELSE
      lines := NIL
    END
  END;
  RETURN ok
END LoadLines;

PROCEDURE JoinStrList(l: Vcol.StrList): STRING;

  VAR
    sb: Strings.Builder;
    i: INTEGER;

BEGIN
  sb := Strings.NewBuilder();
  FOR i := 0 TO Vcol.ListLen(l) - 1 DO
    Strings.Add(sb, Vcol.ListGet(l, i))
  END;
  RETURN Strings.Text(sb)
END JoinStrList;

PROCEDURE MergeBlob(b, o, t: STRING; VAR outSha: STRING; VAR
  conflict: BOOLEAN);

  VAR
    lb, lo, lt, merged: Vcol.StrList;
    n: INTEGER;

BEGIN
  conflict := FALSE;
  IF (o = "") OR (t = "") THEN
    conflict := TRUE;
    IF o # "" THEN
      outSha := o
    ELSE
      outSha := t
    END
  ELSIF ~LoadLines(b, lb) OR ~LoadLines(o, lo) OR ~LoadLines(t,
    lt) THEN
    conflict := TRUE;
    outSha := t
  ELSE
    MergeLines(lb, lo, lt, merged, n);
    outSha := Vstore.HashAndStore(JoinStrList(merged));
    conflict := n > 0
  END
END MergeBlob;

PROCEDURE AddMapKeys(src, dst: Vcol.Map);

  VAR
    c: Vcol.Cursor;

BEGIN
  IF (src # NIL) & Vcol.First(src, c) THEN
    REPEAT
      Vcol.PutSet(dst, Vcol.CurKey(c))
    UNTIL ~Vcol.Next(c)
  END
END AddMapKeys;

PROCEDURE FilterList(l: Vcol.StrList; drop: STRING): Vcol.StrList
  ;

  VAR
    out: Vcol.StrList;
    i: INTEGER;
    s: STRING;

BEGIN
  out := Vcol.NewList();
  FOR i := 0 TO Vcol.ListLen(l) - 1 DO
    s := Vcol.ListGet(l, i);
    IF s # drop THEN
      Vcol.ListAdd(out, s)
    END
  END;
  RETURN out
END FilterList;

PROCEDURE SplitFileDir(result: Vcol.Map; VAR conflicts: Vcol.
  StrList);

  VAR
    dirs: Vcol.Map;
    clashes: Vcol.StrList;
    c: Vcol.Cursor;
    i: INTEGER;
    p, newName, sha: STRING;
    ok: BOOLEAN;

BEGIN
  dirs := Vcol.NewMap();
  IF Vcol.First(result, c) THEN
    REPEAT
      Vscan.Parents(Vcol.CurKey(c), dirs)
    UNTIL ~Vcol.Next(c)
  END;
  clashes := Vcol.NewList();
  IF Vcol.First(result, c) THEN
    REPEAT
      p := Vcol.CurKey(c);
      IF Vcol.Has(dirs, p) THEN
        Vcol.ListAdd(clashes, p)
      END
    UNTIL ~Vcol.Next(c)
  END;
  Vcol.Sort(clashes);
  FOR i := 0 TO Vcol.ListLen(clashes) - 1 DO
    p := Vcol.ListGet(clashes, i);
    newName := p + "~conflict";
    WHILE Vcol.Has(result, newName) OR Vcol.Has(dirs, newName) DO
      newName := newName + "~"
    END;
    ok := Vcol.Get(result, p, sha);
    ok := Vcol.Delete(result, p);
    Vcol.Put(result, newName, sha);
    conflicts := FilterList(conflicts, p);
    Vcol.ListAdd(conflicts, newName)
  END
END SplitFileDir;

PROCEDURE MergeTrees*(base, ours, theirs: Vcol.Map; VAR result:
  Vcol.Map; VAR conflicts: Vcol.StrList);

  VAR
    allMap: Vcol.Map;
    paths: Vcol.StrList;
    i: INTEGER;
    p, b, o, t, pick: STRING;
    conf: BOOLEAN;

BEGIN
  allMap := Vcol.NewMap();
  AddMapKeys(base, allMap);
  AddMapKeys(ours, allMap);
  AddMapKeys(theirs, allMap);
  paths := Vcol.SortedKeys(allMap);
  result := Vcol.NewMap();
  conflicts := Vcol.NewList();
  FOR i := 0 TO Vcol.ListLen(paths) - 1 DO
    p := Vcol.ListGet(paths, i);
    b := Vcol.GetOr(base, p, "");
    o := Vcol.GetOr(ours, p, "");
    t := Vcol.GetOr(theirs, p, "");
    IF (o = t) OR (b = t) THEN
      pick := o
    ELSIF b = o THEN
      pick := t
    ELSE
      MergeBlob(b, o, t, pick, conf);
      IF conf THEN
        Vcol.ListAdd(conflicts, p)
      END
    END;
    IF pick # "" THEN
      Vcol.Put(result, p, pick)
    END
  END;
  SplitFileDir(result, conflicts)
END MergeTrees;

END Vmerge.
