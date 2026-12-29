MODULE Vdiff;

(* Myers O((N+M)D) line diff and unified_diff formatter. *)

IMPORT Json, Os, Strings, Term, Vcol;

CONST
  DiffMaxBytes* = 1048576;
  MaxEdits* = 2000;
  VOffset = 2002;
  RowChunk = 256;
  TagEqual = 0;
  TagDelete = 1;
  TagInsert = 2;
  TagReplace = 3;

TYPE
  PairNode* = POINTER TO PairNodeDesc;
  PairNodeDesc* = RECORD
    x*, y*: INTEGER;
    next*: PairNode
  END;
  PairList* = POINTER TO PairListDesc;
  PairListDesc* = RECORD
    head*, tail*: PairNode;
    cur: PairNode;
    curIdx, len: INTEGER
  END;
  VBuf = POINTER TO VBufDesc;
  VBufDesc = RECORD
    v: ARRAY 4005 OF INTEGER
  END;
  (* the values of one step of the search, d + 1 of them *)
  Row = POINTER TO RowDesc;
  RowDesc = RECORD
    v: ARRAY RowChunk OF INTEGER;
    next: Row
  END;
  TraceNode = POINTER TO TraceNodeDesc;
  TraceNodeDesc = RECORD
    d: INTEGER;
    row: Row;
    prev: TraceNode
  END;
  OpNode = POINTER TO OpNodeDesc;
  OpNodeDesc = RECORD
    tag, i1, i2, j1, j2: INTEGER;
    next: OpNode
  END;
  OpList = POINTER TO OpListDesc;
  OpListDesc = RECORD
    head, tail: OpNode;
    len: INTEGER;
    hasChange: BOOLEAN
  END;
  EmitCtx = RECORD
    toStdout: BOOLEAN;
    path, red, green, reset, nlStr, crlf: STRING;
    lastNl, emitted, truncated: BOOLEAN;
    budget, addCnt, delCnt: INTEGER;
    out: Vcol.StrList
  END;

PROCEDURE NewPairs*(): PairList;

  VAR
    p: PairList;

BEGIN
  NEW(p);
  RETURN p
END NewPairs;

PROCEDURE PairLen*(p: PairList): INTEGER;

  VAR
    n: INTEGER;

BEGIN
  n := 0;
  IF p # NIL THEN
    n := p.len
  END;
  RETURN n
END PairLen;

PROCEDURE PairAdd*(p: PairList; x, y: INTEGER);

  VAR
    nd: PairNode;

BEGIN
  ASSERT(p # NIL);
  NEW(nd);
  nd.x := x;
  nd.y := y;
  IF p.head = NIL THEN
    p.head := nd;
    p.tail := nd
  ELSE
    p.tail.next := nd;
    p.tail := nd
  END;
  INC(p.len)
END PairAdd;

PROCEDURE PairPrepend(p: PairList; x, y: INTEGER);

  VAR
    nd: PairNode;

BEGIN
  ASSERT(p # NIL);
  NEW(nd);
  nd.x := x;
  nd.y := y;
  nd.next := p.head;
  p.head := nd;
  IF p.tail = NIL THEN
    p.tail := nd
  END;
  p.cur := NIL;
  INC(p.len)
END PairPrepend;

PROCEDURE PairGet*(p: PairList; i: INTEGER; VAR x, y: INTEGER);
BEGIN
  ASSERT((p # NIL) & (i >= 0) & (i < p.len));
  IF (p.cur = NIL) OR (i < p.curIdx) THEN
    p.cur := p.head;
    p.curIdx := 0
  END;
  WHILE p.curIdx < i DO
    p.cur := p.cur.next;
    INC(p.curIdx)
  END;
  x := p.cur.x;
  y := p.cur.y
END PairGet;

PROCEDURE SaveTrace(VAR top: TraceNode; d: INTEGER; vb: VBuf);

  VAR
    tn: TraceNode;
    row, last: Row;
    i: INTEGER;

BEGIN
  NEW(tn);
  tn.d := d;
  last := NIL;
  FOR i := 0 TO d DO
    IF i MOD RowChunk = 0 THEN
      NEW(row);
      IF last = NIL THEN
        tn.row := row
      ELSE
        last.next := row
      END;
      last := row
    END;
    last.v[i MOD RowChunk] := vb.v[2 * i - d + VOffset]
  END;
  tn.prev := top;
  top := tn
END SaveTrace;

PROCEDURE TraceGet(tn: TraceNode; k: INTEGER): INTEGER;

  VAR
    row: Row;
    i: INTEGER;

BEGIN
  row := tn.row;
  i := (k + tn.d) DIV 2;
  WHILE i >= RowChunk DO
    row := row.next;
    i := i - RowChunk
  END;
  RETURN row.v[i]
END TraceGet;

PROCEDURE MapOneList(l: Vcol.StrList; m: Vcol.Map; VAR nextId:
  INTEGER): Json.Node;

  VAR
    arr: Json.Node;
    i, id: INTEGER;
    s: STRING;

BEGIN
  arr := Json.NewArr();
  FOR i := 0 TO Vcol.ListLen(l) - 1 DO
    s := Vcol.ListGet(l, i);
    IF ~Vcol.GetInt(m, s, id) THEN
      id := nextId;
      INC(nextId);
      Vcol.PutInt(m, s, id)
    END;
    Json.Add(arr, Json.NewInt(id))
  END;
  RETURN arr
END MapOneList;

PROCEDURE IdAt(arr: Json.Node; i: INTEGER): STRING;

  VAR
    ok: BOOLEAN;

BEGIN
  RETURN Json.Raw(Json.At(arr, i), ok)
END IdAt;

PROCEDURE MatchPairs*(a, b: Vcol.StrList; VAR out: PairList):
  BOOLEAN;

  VAR
    lenA, lenB, limit, d, k, x, y, foundD: INTEGER;
    prevK, prevX, prevY, nextId: INTEGER;
    idsA, idsB: Json.Node;
    m: Vcol.Map;
    vb: VBuf;
    top: TraceNode;
    found: BOOLEAN;

BEGIN
  out := NewPairs();
  lenA := Vcol.ListLen(a);
  lenB := Vcol.ListLen(b);
  IF (lenA = 0) OR (lenB = 0) THEN
    found := (lenA + lenB) <= MaxEdits
  ELSE
    m := Vcol.NewMap();
    nextId := 0;
    idsA := MapOneList(a, m, nextId);
    idsB := MapOneList(b, m, nextId);
    limit := lenA + lenB;
    IF limit > MaxEdits THEN
      limit := MaxEdits
    END;
    NEW(vb);
    top := NIL;
    x := 0;
    y := 0;
    WHILE (x < lenA) & (y < lenB) & (IdAt(idsA, x) = IdAt(idsB, y
      )) DO
      INC(x);
      INC(y)
    END;
    vb.v[VOffset] := x;
    SaveTrace(top, 0, vb);
    found := (x = lenA) & (y = lenB);
    foundD := 0;
    d := 1;
    WHILE ~found & (d <= limit) DO
      k := -d;
      WHILE ~found & (k <= d) DO
        IF (k = -d) OR ((k # d) & (vb.v[k - 1 + VOffset] < vb.v[
          k + 1 + VOffset])) THEN
          x := vb.v[k + 1 + VOffset]
        ELSE
          x := vb.v[k - 1 + VOffset] + 1
        END;
        y := x - k;
        WHILE (x < lenA) & (y < lenB) & (IdAt(idsA, x) = IdAt(
          idsB, y)) DO
          INC(x);
          INC(y)
        END;
        vb.v[k + VOffset] := x;
        IF (x = lenA) & (y = lenB) THEN
          found := TRUE;
          foundD := d
        END;
        k := k + 2
      END;
      IF ~found THEN
        SaveTrace(top, d, vb)
      END;
      INC(d)
    END;
    IF found THEN
      x := lenA;
      y := lenB;
      d := foundD;
      WHILE d >= 1 DO
        k := x - y;
        IF (k = -d) OR ((k # d) & (TraceGet(top, k - 1) <
          TraceGet(top, k + 1))) THEN
          prevK := k + 1
        ELSE
          prevK := k - 1
        END;
        prevX := TraceGet(top, prevK);
        prevY := prevX - prevK;
        WHILE (x > prevX) & (y > prevY) DO
          DEC(x);
          DEC(y);
          PairPrepend(out, x, y)
        END;
        x := prevX;
        y := prevY;
        top := top.prev;
        DEC(d)
      END;
      WHILE (x > 0) & (y > 0) DO
        DEC(x);
        DEC(y);
        PairPrepend(out, x, y)
      END
    END
  END;
  RETURN found
END MatchPairs;

PROCEDURE NewOpList(): OpList;

  VAR
    ol: OpList;

BEGIN
  NEW(ol);
  RETURN ol
END NewOpList;

PROCEDURE AddOp(ol: OpList; tag, i1, i2, j1, j2: INTEGER);

  VAR
    nd: OpNode;

BEGIN
  IF tag # TagEqual THEN
    ol.hasChange := TRUE
  END;
  IF (tag = TagEqual) & (ol.tail # NIL) & (ol.tail.tag = TagEqual
    ) & (ol.tail.i2 = i1) & (ol.tail.j2 = j1) THEN
    ol.tail.i2 := i2;
    ol.tail.j2 := j2
  ELSE
    NEW(nd);
    nd.tag := tag;
    nd.i1 := i1;
    nd.i2 := i2;
    nd.j1 := j1;
    nd.j2 := j2;
    IF ol.head = NIL THEN
      ol.head := nd;
      ol.tail := nd
    ELSE
      ol.tail.next := nd;
      ol.tail := nd
    END;
    INC(ol.len)
  END
END AddOp;

PROCEDURE SplitLinesList*(s: STRING): Vcol.StrList;

  VAR
    sl: Strings.List;
    out: Vcol.StrList;
    i: INTEGER;

BEGIN
  sl := Strings.SplitLines(s);
  out := Vcol.NewList();
  FOR i := 0 TO Strings.Count(sl) - 1 DO
    Vcol.ListAdd(out, Strings.Item(sl, i))
  END;
  RETURN out
END SplitLinesList;

PROCEDURE SliceList*(l: Vcol.StrList; from, to: INTEGER): Vcol.
  StrList;

  VAR
    out: Vcol.StrList;
    i: INTEGER;

BEGIN
  out := Vcol.NewList();
  FOR i := from TO to - 1 DO
    Vcol.ListAdd(out, Vcol.ListGet(l, i))
  END;
  RETURN out
END SliceList;

PROCEDURE BuildOps(a, b: Vcol.StrList): OpList;

  VAR
    lenA, lenB, p, s, midA, midB, cx, cy, px, py, i: INTEGER;
    ops: OpList;
    ma, mb: Vcol.StrList;
    pairs: PairList;
    ok: BOOLEAN;

BEGIN
  ops := NewOpList();
  lenA := Vcol.ListLen(a);
  lenB := Vcol.ListLen(b);
  p := 0;
  WHILE (p < lenA) & (p < lenB) & (Vcol.ListGet(a, p) = Vcol.
    ListGet(b, p)) DO
    INC(p)
  END;
  s := 0;
  WHILE (p + s < lenA) & (p + s < lenB) & (Vcol.ListGet(a, lenA
    - 1 - s) = Vcol.ListGet(b, lenB - 1 - s)) DO
    INC(s)
  END;
  IF p > 0 THEN
    AddOp(ops, TagEqual, 0, p, 0, p)
  END;
  midA := lenA - s - p;
  midB := lenB - s - p;
  IF (midA > 0) OR (midB > 0) THEN
    ma := SliceList(a, p, lenA - s);
    mb := SliceList(b, p, lenB - s);
    ok := MatchPairs(ma, mb, pairs);
    IF ~ok THEN
      IF (midA > 0) & (midB > 0) THEN
        AddOp(ops, TagReplace, p, lenA - s, p, lenB - s)
      ELSIF midA > 0 THEN
        AddOp(ops, TagDelete, p, lenA - s, p, p)
      ELSE
        AddOp(ops, TagInsert, p, p, p, lenB - s)
      END
    ELSE
      cx := 0;
      cy := 0;
      FOR i := 0 TO PairLen(pairs) - 1 DO
        PairGet(pairs, i, px, py);
        IF (px > cx) & (py > cy) THEN
          AddOp(ops, TagReplace, p + cx, p + px, p + cy, p + py)
        ELSIF px > cx THEN
          AddOp(ops, TagDelete, p + cx, p + px, p + cy, p + cy)
        ELSIF py > cy THEN
          AddOp(ops, TagInsert, p + cx, p + cx, p + cy, p + py)
        END;
        AddOp(ops, TagEqual, p + px, p + px + 1, p + py, p + py
          + 1);
        cx := px + 1;
        cy := py + 1
      END;
      IF (midA > cx) & (midB > cy) THEN
        AddOp(ops, TagReplace, p + cx, lenA - s, p + cy, lenB - s
          )
      ELSIF midA > cx THEN
        AddOp(ops, TagDelete, p + cx, lenA - s, p + cy, p + cy)
      ELSIF midB > cy THEN
        AddOp(ops, TagInsert, p + cx, p + cx, p + cy, lenB - s)
      END
    END
  END;
  IF s > 0 THEN
    AddOp(ops, TagEqual, lenA - s, lenA, lenB - s, lenB)
  END;
  RETURN ops
END BuildOps;

PROCEDURE FormatRange(start, stop: INTEGER): STRING;

  VAR
    beg, n: INTEGER;
    res: STRING;

BEGIN
  beg := start + 1;
  n := stop - start;
  IF n = 1 THEN
    res := Strings.IntToStr(beg)
  ELSIF n = 0 THEN
    res := Strings.IntToStr(beg - 1) + ",0"
  ELSE
    res := Strings.IntToStr(beg) + "," + Strings.IntToStr(n)
  END;
  RETURN res
END FormatRange;

PROCEDURE EmitStr(VAR ctx: EmitCtx; s: STRING);
BEGIN
  IF ctx.budget > 0 THEN
    IF ctx.out # NIL THEN
      Vcol.ListAdd(ctx.out, s)
    END;
    DEC(ctx.budget)
  ELSE
    ctx.truncated := TRUE
  END
END EmitStr;

PROCEDURE EmitLine(VAR ctx: EmitCtx; kind: INTEGER; ln: STRING);

  VAR
    pref, col: STRING;

BEGIN
  IF kind = 0 THEN
    pref := " ";
    col := ""
  ELSIF kind = 1 THEN
    pref := "-";
    col := ctx.red;
    INC(ctx.delCnt)
  ELSE
    pref := "+";
    col := ctx.green;
    INC(ctx.addCnt)
  END;
  IF ctx.toStdout THEN
    IF col # "" THEN
      Os.WriteStdout(col + pref + ln + ctx.reset)
    ELSE
      Os.WriteStdout(pref + ln)
    END;
    ctx.lastNl := Strings.HasSuffix(ln, ctx.nlStr)
  ELSE
    EmitStr(ctx, pref + Strings.TrimRight(ln, ctx.crlf))
  END
END EmitLine;

PROCEDURE EmitHunk(grp: OpList; a, b: Vcol.StrList; VAR ctx:
  EmitCtx);

  VAR
    op: OpNode;
    idx: INTEGER;
    r1, r2, hdr: STRING;

BEGIN
  r1 := FormatRange(grp.head.i1, grp.tail.i2);
  r2 := FormatRange(grp.head.j1, grp.tail.j2);
  hdr := "@@ -" + r1 + " +" + r2 + " @@";
  IF ctx.toStdout THEN
    Os.WriteStdout(hdr + 0AX)
  ELSE
    EmitStr(ctx, hdr)
  END;
  op := grp.head;
  WHILE op # NIL DO
    IF op.tag = TagEqual THEN
      FOR idx := op.i1 TO op.i2 - 1 DO
        EmitLine(ctx, 0, Vcol.ListGet(a, idx))
      END
    ELSE
      IF (op.tag = TagDelete) OR (op.tag = TagReplace) THEN
        FOR idx := op.i1 TO op.i2 - 1 DO
          EmitLine(ctx, 1, Vcol.ListGet(a, idx))
        END
      END;
      IF (op.tag = TagInsert) OR (op.tag = TagReplace) THEN
        FOR idx := op.j1 TO op.j2 - 1 DO
          EmitLine(ctx, 2, Vcol.ListGet(b, idx))
        END
      END
    END;
    op := op.next
  END
END EmitHunk;

PROCEDURE RunUnified(oldData, newData: STRING; VAR ctx: EmitCtx)
  : BOOLEAN;

  VAR
    ok: BOOLEAN;
    a, b: Vcol.StrList;
    ops, grp: OpList;
    op: OpNode;
    cyan: STRING;

BEGIN
  ok := Strings.ValidUtf8(oldData) & Strings.ValidUtf8(newData);
  IF ok THEN
    a := SplitLinesList(oldData);
    b := SplitLinesList(newData);
    ops := BuildOps(a, b);
    IF ops.hasChange & (ops.len > 0) THEN
      op := ops.head;
      IF op.tag = TagEqual THEN
        IF op.i2 - 3 > op.i1 THEN
          op.i1 := op.i2 - 3
        END;
        IF op.j2 - 3 > op.j1 THEN
          op.j1 := op.j2 - 3
        END
      END;
      op := ops.tail;
      IF op.tag = TagEqual THEN
        IF op.i1 + 3 < op.i2 THEN
          op.i2 := op.i1 + 3
        END;
        IF op.j1 + 3 < op.j2 THEN
          op.j2 := op.j1 + 3
        END
      END;
      IF ctx.toStdout THEN
        cyan := "";
        IF ctx.red # "" THEN
          cyan := "";
          cyan := cyan + 1BX + "[36m"
        END;
        Os.WriteStdout(cyan + "--- a/" + ctx.path + 0AX + ctx.
          reset);
        Os.WriteStdout(cyan + "+++ b/" + ctx.path + 0AX + ctx.
          reset)
      END;
      grp := NewOpList();
      ctx.emitted := FALSE;
      ctx.lastNl := TRUE;
      op := ops.head;
      WHILE op # NIL DO
        IF (op.tag = TagEqual) & (op.i2 - op.i1 > 6) THEN
          AddOp(grp, TagEqual, op.i1, op.i1 + 3, op.j1, op.j1 + 3
            );
          EmitHunk(grp, a, b, ctx);
          ctx.emitted := TRUE;
          grp := NewOpList();
          AddOp(grp, TagEqual, op.i2 - 3, op.i2, op.j2 - 3, op.j2
            )
        ELSE
          AddOp(grp, op.tag, op.i1, op.i2, op.j1, op.j2)
        END;
        op := op.next
      END;
      IF grp.len > 0 THEN
        EmitHunk(grp, a, b, ctx);
        ctx.emitted := TRUE
      END;
      IF ctx.toStdout & ctx.emitted & ~ctx.lastNl THEN
        Os.WriteStdout(ctx.nlStr)
      END
    END
  END;
  RETURN ok
END RunUnified;

PROCEDURE PrintUnified*(path, oldData, newData: STRING): BOOLEAN;

  VAR
    ctx: EmitCtx;
    esc: STRING;

BEGIN
  ctx.toStdout := TRUE;
  ctx.path := path;
  ctx.nlStr := "";
  ctx.nlStr := ctx.nlStr + 0AX;
  IF Term.IsTerminal(1) THEN
    esc := "";
    esc := esc + 1BX;
    ctx.red := esc + "[31m";
    ctx.green := esc + "[32m";
    ctx.reset := esc + "[0m"
  ELSE
    ctx.red := "";
    ctx.green := "";
    ctx.reset := ""
  END;
  RETURN RunUnified(oldData, newData, ctx)
END PrintUnified;

PROCEDURE UnifiedLines*(oldData, newData: STRING; VAR budget:
  INTEGER; outLines: Vcol.StrList; VAR addCnt, delCnt: INTEGER;
  VAR truncated: BOOLEAN): BOOLEAN;

  VAR
    ctx: EmitCtx;
    ok: BOOLEAN;

BEGIN
  IF budget < 0 THEN
    budget := 0
  END;
  ctx.toStdout := FALSE;
  ctx.crlf := "";
  ctx.crlf := ctx.crlf + 0DX + 0AX;
  ctx.budget := budget;
  ctx.out := outLines;
  ctx.addCnt := 0;
  ctx.delCnt := 0;
  ctx.truncated := FALSE;
  ok := RunUnified(oldData, newData, ctx);
  budget := ctx.budget;
  addCnt := ctx.addCnt;
  delCnt := ctx.delCnt;
  truncated := ctx.truncated;
  RETURN ok
END UnifiedLines;

END Vdiff.
