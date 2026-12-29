MODULE Vcol;

(* Heap I/O buffer, linked StrList with MergeSort,
   and Json.Node-backed Map. *)

IMPORT Json, Strings;

TYPE
  IoBuf* = POINTER TO IoBufDesc;
  IoBufDesc* = RECORD
    b*: ARRAY 65536 OF BYTE
  END;
  StrNode = POINTER TO StrNodeDesc;
  StrNodeDesc = RECORD
    val: STRING;
    next: StrNode
  END;
  StrList* = POINTER TO StrListDesc;
  StrListDesc* = RECORD
    head, tail: StrNode;
    len: INTEGER;
    arr: Json.Node
  END;
  Map* = POINTER TO MapDesc;
  MapDesc* = RECORD
    obj: Json.Node;
    len: INTEGER
  END;
  Cursor* = RECORD
    m: Map;
    i: INTEGER;
    node: Json.Node
  END;

PROCEDURE NewBuf*(): IoBuf;

  VAR
    p: IoBuf;

BEGIN
  NEW(p);
  RETURN p
END NewBuf;

PROCEDURE Cat*(a, b: STRING): STRING;
  RETURN a + b
END Cat;

PROCEDURE NewList*(): StrList;

  VAR
    l: StrList;

BEGIN
  NEW(l);
  RETURN l
END NewList;

PROCEDURE ListLen*(l: StrList): INTEGER;

  VAR
    n: INTEGER;

BEGIN
  n := 0;
  IF l # NIL THEN
    n := l.len
  END;
  RETURN n
END ListLen;

PROCEDURE ListAdd*(l: StrList; s: STRING);

  VAR
    nd: StrNode;

BEGIN
  ASSERT(l # NIL);
  NEW(nd);
  nd.val := s;
  IF l.head = NIL THEN
    l.head := nd;
    l.tail := nd
  ELSE
    l.tail.next := nd;
    l.tail := nd
  END;
  INC(l.len);
  IF l.arr # NIL THEN
    Json.Add(l.arr, Json.NewStr(s))
  END
END ListAdd;

PROCEDURE ListGet*(l: StrList; i: INTEGER): STRING;

  VAR
    nd: StrNode;
    ok: BOOLEAN;

BEGIN
  ASSERT((l # NIL) & (i >= 0) & (i < l.len));
  IF l.arr = NIL THEN
    l.arr := Json.NewArr();
    nd := l.head;
    WHILE nd # NIL DO
      Json.Add(l.arr, Json.NewStr(nd.val));
      nd := nd.next
    END
  END;
  RETURN Json.Str(Json.At(l.arr, i), ok)
END ListGet;

PROCEDURE ListSet*(l: StrList; i: INTEGER; s: STRING);

  VAR
    nd: StrNode;
    k: INTEGER;

BEGIN
  ASSERT((l # NIL) & (i >= 0) & (i < l.len));
  nd := l.head;
  k := 0;
  WHILE k < i DO
    nd := nd.next;
    INC(k)
  END;
  nd.val := s;
  l.arr := NIL
END ListSet;

PROCEDURE LessStr(a, b: STRING; byDepth: BOOLEAN): BOOLEAN;

  VAR
    sa, sb: INTEGER;
    res: BOOLEAN;

BEGIN
  IF byDepth THEN
    sa := Strings.CountSub(a, "/");
    sb := Strings.CountSub(b, "/");
    IF sa # sb THEN
      res := sa > sb
    ELSE
      res := a < b
    END
  ELSE
    res := a < b
  END;
  RETURN res
END LessStr;

PROCEDURE SplitList(head: StrNode; step: INTEGER): StrNode;

  VAR
    i: INTEGER;
    rest: StrNode;

BEGIN
  i := 1;
  WHILE (i < step) & (head # NIL) DO
    head := head.next;
    INC(i)
  END;
  rest := NIL;
  IF head # NIL THEN
    rest := head.next;
    head.next := NIL
  END;
  RETURN rest
END SplitList;

PROCEDURE MergeNodes(a, b: StrNode; byDepth: BOOLEAN; VAR head,
  tail: StrNode);

  VAR
    pick: StrNode;

BEGIN
  head := NIL;
  tail := NIL;
  WHILE (a # NIL) OR (b # NIL) DO
    IF (b = NIL) OR ((a # NIL) & ~LessStr(b.val, a.val, byDepth)
      ) THEN
      pick := a;
      a := a.next
    ELSE
      pick := b;
      b := b.next
    END;
    pick.next := NIL;
    IF head = NIL THEN
      head := pick
    ELSE
      tail.next := pick
    END;
    tail := pick
  END
END MergeNodes;

PROCEDURE MergeSort(l: StrList; byDepth: BOOLEAN);

  VAR
    step: INTEGER;
    curr, a, b, mHead, mTail, newHead, newTail: StrNode;

BEGIN
  IF (l # NIL) & (l.len > 1) THEN
    step := 1;
    WHILE step < l.len DO
      curr := l.head;
      newHead := NIL;
      newTail := NIL;
      WHILE curr # NIL DO
        a := curr;
        b := SplitList(a, step);
        curr := SplitList(b, step);
        MergeNodes(a, b, byDepth, mHead, mTail);
        IF newHead = NIL THEN
          newHead := mHead
        ELSE
          newTail.next := mHead
        END;
        newTail := mTail
      END;
      l.head := newHead;
      l.tail := newTail;
      step := step * 2
    END;
    l.arr := NIL
  END
END MergeSort;

PROCEDURE Sort*(l: StrList);
BEGIN
  MergeSort(l, FALSE)
END Sort;

PROCEDURE SortDepthDesc*(l: StrList);
BEGIN
  MergeSort(l, TRUE)
END SortDepthDesc;

PROCEDURE NewMap*(): Map;

  VAR
    m: Map;

BEGIN
  NEW(m);
  m.obj := Json.NewObj();
  RETURN m
END NewMap;

PROCEDURE MapLen*(m: Map): INTEGER;

  VAR
    n: INTEGER;

BEGIN
  n := 0;
  IF m # NIL THEN
    n := m.len
  END;
  RETURN n
END MapLen;

PROCEDURE Has*(m: Map; k: STRING): BOOLEAN;
BEGIN
  RETURN (m # NIL) & (Json.Kind(Json.Get(m.obj, k)) # 0)
END Has;

PROCEDURE DecodeNode(n: Json.Node; VAR v: STRING; VAR iv, iv2:
  INTEGER);

  VAR
    kind, len: INTEGER;
    ok: BOOLEAN;

BEGIN
  v := "";
  iv := 0;
  iv2 := 0;
  IF n # NIL THEN
    kind := Json.Kind(n);
    IF kind = 3 THEN
      v := Json.Str(n, ok)
    ELSIF kind = 2 THEN
      iv := Json.Int(n, ok)
    ELSIF kind = 4 THEN
      len := Json.Len(n);
      IF len >= 1 THEN
        v := Json.Str(Json.At(n, 0), ok)
      END;
      IF len >= 2 THEN
        iv := Json.Int(Json.At(n, 1), ok)
      END;
      IF len >= 3 THEN
        iv2 := Json.Int(Json.At(n, 2), ok)
      END
    END
  END
END DecodeNode;

PROCEDURE Get*(m: Map; k: STRING; VAR v: STRING): BOOLEAN;

  VAR
    iv, iv2: INTEGER;
    ok: BOOLEAN;

BEGIN
  ok := Has(m, k);
  IF ok THEN
    DecodeNode(Json.Get(m.obj, k), v, iv, iv2)
  ELSE
    v := ""
  END;
  RETURN ok
END Get;

PROCEDURE GetOr*(m: Map; k, def: STRING): STRING;

  VAR
    v: STRING;

BEGIN
  IF ~Get(m, k, v) THEN
    v := def
  END;
  RETURN v
END GetOr;

PROCEDURE GetInt*(m: Map; k: STRING; VAR iv: INTEGER): BOOLEAN;

  VAR
    v: STRING;
    iv2: INTEGER;
    ok: BOOLEAN;

BEGIN
  ok := Has(m, k);
  IF ok THEN
    DecodeNode(Json.Get(m.obj, k), v, iv, iv2)
  ELSE
    iv := 0
  END;
  RETURN ok
END GetInt;

PROCEDURE GetValInt*(m: Map; k: STRING; VAR v: STRING; VAR iv:
  INTEGER): BOOLEAN;

  VAR
    iv2: INTEGER;
    ok: BOOLEAN;

BEGIN
  ok := Has(m, k);
  IF ok THEN
    DecodeNode(Json.Get(m.obj, k), v, iv, iv2)
  ELSE
    v := "";
    iv := 0
  END;
  RETURN ok
END GetValInt;

PROCEDURE GetStat*(m: Map; k: STRING; VAR sha: STRING; VAR sz, mt
  : INTEGER): BOOLEAN;

  VAR
    ok: BOOLEAN;

BEGIN
  ok := Has(m, k);
  IF ok THEN
    DecodeNode(Json.Get(m.obj, k), sha, sz, mt)
  ELSE
    sha := "";
    sz := 0;
    mt := 0
  END;
  RETURN ok
END GetStat;

PROCEDURE TouchKey(m: Map; k: STRING);
BEGIN
  ASSERT(m # NIL);
  IF ~Has(m, k) THEN
    INC(m.len)
  END
END TouchKey;

PROCEDURE Put*(m: Map; k, v: STRING);
BEGIN
  TouchKey(m, k);
  Json.SetStr(m.obj, k, v)
END Put;

PROCEDURE PutSet*(m: Map; k: STRING);
BEGIN
  TouchKey(m, k);
  Json.SetInt(m.obj, k, 1)
END PutSet;

PROCEDURE PutInt*(m: Map; k: STRING; iv: INTEGER);
BEGIN
  TouchKey(m, k);
  Json.SetInt(m.obj, k, iv)
END PutInt;

PROCEDURE PutValInt*(m: Map; k, v: STRING; iv: INTEGER);

  VAR
    a: Json.Node;

BEGIN
  TouchKey(m, k);
  a := Json.NewArr();
  Json.Add(a, Json.NewStr(v));
  Json.Add(a, Json.NewInt(iv));
  Json.Set(m.obj, k, a)
END PutValInt;

PROCEDURE PutStat*(m: Map; k, sha: STRING; sz, mt: INTEGER);

  VAR
    a: Json.Node;

BEGIN
  TouchKey(m, k);
  a := Json.NewArr();
  Json.Add(a, Json.NewStr(sha));
  Json.Add(a, Json.NewInt(sz));
  Json.Add(a, Json.NewInt(mt));
  Json.Set(m.obj, k, a)
END PutStat;

PROCEDURE Delete*(m: Map; k: STRING): BOOLEAN;

  VAR
    ok: BOOLEAN;

BEGIN
  ok := Has(m, k);
  IF ok THEN
    Json.Set(m.obj, k, Json.NewNull());
    DEC(m.len)
  END;
  RETURN ok
END Delete;

PROCEDURE AdvanceCur(VAR c: Cursor): BOOLEAN;

  VAR
    n: INTEGER;
    nd: Json.Node;
    found: BOOLEAN;

BEGIN
  found := FALSE;
  IF c.m # NIL THEN
    n := Json.KeyCount(c.m.obj);
    WHILE ~found & (c.i < n) DO
      nd := Json.Get(c.m.obj, Json.KeyAt(c.m.obj, c.i));
      IF Json.Kind(nd) # 0 THEN
        c.node := nd;
        found := TRUE
      ELSE
        INC(c.i)
      END
    END
  END;
  RETURN found
END AdvanceCur;

PROCEDURE First*(m: Map; VAR c: Cursor): BOOLEAN;
BEGIN
  c.m := m;
  c.i := 0;
  c.node := NIL;
  RETURN AdvanceCur(c)
END First;

PROCEDURE Next*(VAR c: Cursor): BOOLEAN;
BEGIN
  INC(c.i);
  c.node := NIL;
  RETURN AdvanceCur(c)
END Next;

PROCEDURE CurKey*(c: Cursor): STRING;
BEGIN
  RETURN Json.KeyAt(c.m.obj, c.i)
END CurKey;

PROCEDURE CurVal*(c: Cursor): STRING;

  VAR
    v: STRING;
    iv, iv2: INTEGER;

BEGIN
  DecodeNode(c.node, v, iv, iv2);
  RETURN v
END CurVal;

PROCEDURE CurInt*(c: Cursor): INTEGER;

  VAR
    v: STRING;
    iv, iv2: INTEGER;

BEGIN
  DecodeNode(c.node, v, iv, iv2);
  RETURN iv
END CurInt;

PROCEDURE CurInt2*(c: Cursor): INTEGER;

  VAR
    v: STRING;
    iv, iv2: INTEGER;

BEGIN
  DecodeNode(c.node, v, iv, iv2);
  RETURN iv2
END CurInt2;

PROCEDURE Keys*(m: Map): StrList;

  VAR
    l: StrList;
    c: Cursor;

BEGIN
  l := NewList();
  IF First(m, c) THEN
    REPEAT
      ListAdd(l, CurKey(c))
    UNTIL ~Next(c)
  END;
  RETURN l
END Keys;

PROCEDURE SortedKeys*(m: Map): StrList;

  VAR
    l: StrList;

BEGIN
  l := Keys(m);
  Sort(l);
  RETURN l
END SortedKeys;

PROCEDURE EqualStat*(a, b: Map): BOOLEAN;

  VAR
    c: Cursor;
    bsha: STRING;
    bsz, bmt: INTEGER;
    eq: BOOLEAN;

BEGIN
  eq := (a = b);
  IF ~eq & (MapLen(a) = MapLen(b)) THEN
    eq := TRUE;
    IF First(a, c) THEN
      REPEAT
        IF ~GetStat(b, CurKey(c), bsha, bsz, bmt) OR (bsha #
          CurVal(c)) OR (bsz # CurInt(c)) OR (bmt # CurInt2(c))
          THEN
          eq := FALSE
        END
      UNTIL ~eq OR ~Next(c)
    END
  END;
  RETURN eq
END EqualStat;

END Vcol.
