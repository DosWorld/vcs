MODULE Shidx;

(* Server history index cache: "<repo>.zip.idx" and
   8-repo in-memory LRU. *)

IMPORT Files, Flate, GO, Json, Os, Shist, Sidx, Strings, Vcol,
  Vvalid;

CONST
  IdxSuffix* = ".idx";
  Magic* = "VCSIDX1 ";
  MagicLen = 8;
  HeaderMax = 200;
  RepoCacheMax* = 8;
  IdxMax* = 268435456;

TYPE
  CacheEntry = POINTER TO CacheEntryDesc;
  CacheEntryDesc = RECORD
    key, head: STRING;
    index: Json.Node;
    count: INTEGER;
    prev, next: CacheEntry
  END;

VAR
  cacheMu, seqMu: GO.Mutex;
  lruHead, lruTail: CacheEntry;
  lruLen, tmpSeq: INTEGER;

PROCEDURE NameKey*(path: STRING): STRING;

  VAR
    k: STRING;

BEGIN
  k := Files.Clean(path);
  IF Vvalid.CaseInsensitive() THEN
    k := Strings.Lower(k)
  END;
  RETURN k
END NameKey;

PROCEDURE IdxPath*(zpath: STRING): STRING;
  RETURN zpath + IdxSuffix
END IdxPath;

PROCEDURE NextSeq(): INTEGER;

  VAR
    s: INTEGER;

BEGIN
  GO.Lock(seqMu);
  INC(tmpSeq);
  s := tmpSeq;
  GO.Unlock(seqMu);
  RETURN s
END NextSeq;

PROCEDURE IsJsonInt(n: Json.Node; VAR val: INTEGER): BOOLEAN;

  VAR
    ok1, ok2: BOOLEAN;
    raw: STRING;

BEGIN
  val := 0;
  ok1 := (Json.Kind(n) = 2);
  IF ok1 THEN
    raw := Json.Raw(n, ok2);
    ok1 := ok2 & ~Strings.Contains(raw, ".") & ~Strings.Contains(
      raw, "e") & ~Strings.Contains(raw, "E");
    IF ok1 THEN
      val := Json.Int(n, ok2);
      ok1 := ok2
    END
  END;
  RETURN ok1
END IsJsonInt;

PROCEDURE Encode*(head: STRING; index: Json.Node; count: INTEGER
  ; VAR out: STRING): BOOLEAN;

  VAR
    numbers: Vcol.Map;
    commits, paths, infos, row, info, cArr, hdr, body: Json.Node;
    hn, an, tn, mn: Json.Node;
    i, j, n, nextNum: INTEGER;
    path, h, a, t, m, nl, packed: STRING;
    ok, ok1, ok2, ok3, ok4: BOOLEAN;
    err: GO.Error;

BEGIN
  out := "";
  ok := (index # NIL) & (Json.Kind(index) = 5);
  IF ok THEN
    numbers := Vcol.NewMap();
    commits := Json.NewArr();
    paths := Json.NewObj();
    nextNum := 0;
    i := 0;
    WHILE ok & (i < Json.KeyCount(index)) DO
      path := Json.KeyAt(index, i);
      infos := Json.Get(index, path);
      IF Json.Kind(infos) # 4 THEN
        ok := FALSE
      ELSE
        row := Json.NewArr();
        j := 0;
        WHILE ok & (j < Json.Len(infos)) DO
          info := Json.At(infos, j);
          IF Json.Kind(info) # 5 THEN
            ok := FALSE
          ELSE
            hn := Json.Get(info, "hash");
            an := Json.Get(info, "author");
            tn := Json.Get(info, "timestamp");
            mn := Json.Get(info, "message");
            IF (Json.Kind(hn) # 3) OR (Json.Kind(an) # 3) OR (
              Json.Kind(tn) # 3) OR (Json.Kind(mn) # 3) THEN
              ok := FALSE
            ELSE
              h := Json.Str(hn, ok1);
              a := Json.Str(an, ok2);
              t := Json.Str(tn, ok3);
              m := Json.Str(mn, ok4);
              IF ~(ok1 & ok2 & ok3 & ok4) THEN
                ok := FALSE
              ELSE
                IF ~Vcol.GetInt(numbers, h, n) THEN
                  n := nextNum;
                  INC(nextNum);
                  Vcol.PutInt(numbers, h, n);
                  cArr := Json.NewArr();
                  Json.Add(cArr, Json.NewStr(h));
                  Json.Add(cArr, Json.NewStr(a));
                  Json.Add(cArr, Json.NewStr(t));
                  Json.Add(cArr, Json.NewStr(m));
                  Json.Add(commits, cArr)
                END;
                Json.Add(row, Json.NewInt(n))
              END
            END
          END;
          INC(j)
        END;
        IF ok THEN
          Json.Set(paths, path, row)
        END
      END;
      INC(i)
    END
  END;
  IF ok THEN
    hdr := Json.NewObj();
    Json.SetStr(hdr, "head", head);
    Json.SetInt(hdr, "count", count);
    body := Json.NewObj();
    Json.Set(body, "commits", commits);
    Json.Set(body, "paths", paths);
    packed := Flate.Compress(Json.Text(body, {1}), -1, err);
    IF err # NIL THEN
      ok := FALSE
    ELSE
      nl := "";
      nl := nl + 0AX;
      out := Magic + Json.Text(hdr, {}) + nl + packed
    END
  END;
  RETURN ok
END Encode;

PROCEDURE ParseHeader*(line: STRING; VAR head: STRING; VAR count
  : INTEGER): BOOLEAN;

  VAR
    rest: STRING;
    doc, hn, cn: Json.Node;
    err: GO.Error;
    ok, okStr: BOOLEAN;

BEGIN
  head := "";
  count := 0;
  ok := FALSE;
  IF Strings.HasPrefix(line, Magic) THEN
    rest := Strings.Slice(line, MagicLen, LEN(line));
    IF Strings.ValidUtf8(rest) THEN
      doc := Json.Parse(rest, err);
      IF (err = NIL) & (Json.Kind(doc) = 5) & Json.Has(doc,
        "head") & Json.Has(doc, "count") THEN
        hn := Json.Get(doc, "head");
        cn := Json.Get(doc, "count");
        IF (Json.Kind(hn) = 3) & IsJsonInt(cn, count) & (count
          >= 0) THEN
          head := Json.Str(hn, okStr);
          ok := okStr & Vvalid.IsSha(head)
        END
      END
    END
  END;
  IF ~ok THEN
    head := "";
    count := 0
  END;
  RETURN ok
END ParseHeader;

PROCEDURE DecodeCommits(commitsNode: Json.Node; VAR infos: Json.
  Node): BOOLEAN;

  VAR
    i, j: INTEGER;
    cn, info, v: Json.Node;
    vals: ARRAY 4 OF STRING;
    ok, strOk: BOOLEAN;

BEGIN
  infos := Json.NewArr();
  ok := Json.Kind(commitsNode) = 4;
  i := 0;
  WHILE ok & (i < Json.Len(commitsNode)) DO
    cn := Json.At(commitsNode, i);
    IF (Json.Kind(cn) # 4) OR (Json.Len(cn) # 4) THEN
      ok := FALSE
    ELSE
      j := 0;
      WHILE ok & (j < 4) DO
        v := Json.At(cn, j);
        IF Json.Kind(v) # 3 THEN
          ok := FALSE
        ELSE
          vals[j] := Json.Str(v, strOk);
          ok := strOk
        END;
        INC(j)
      END;
      IF ok THEN
        info := Json.NewObj();
        Json.SetStr(info, "hash", vals[0]);
        Json.SetStr(info, "author", vals[1]);
        Json.SetStr(info, "timestamp", vals[2]);
        Json.SetStr(info, "message", vals[3]);
        Json.Add(infos, info)
      END
    END;
    INC(i)
  END;
  RETURN ok
END DecodeCommits;

PROCEDURE Decode*(data: STRING; VAR head: STRING; VAR index: Json
  .Node; VAR count: INTEGER): BOOLEAN;

  VAR
    nl, line, body, raw, p: STRING;
    pos, i, j, n, nInfos: INTEGER;
    doc, commitsNode, pathsNode, infos, row, arr: Json.Node;
    err: GO.Error;
    ok: BOOLEAN;

BEGIN
  head := "";
  index := NIL;
  count := 0;
  nl := "";
  nl := nl + 0AX;
  pos := Strings.Find(data, nl, 0);
  ok := pos >= 0;
  IF ok THEN
    line := Strings.Slice(data, 0, pos);
    body := Strings.Slice(data, pos + 1, LEN(data));
    ok := ParseHeader(line, head, count)
  END;
  IF ok THEN
    raw := Flate.Expand(body, IdxMax, err);
    ok := (err = NIL) & Strings.ValidUtf8(raw)
  END;
  IF ok THEN
    doc := Json.Parse(raw, err);
    ok := (err = NIL) & (Json.Kind(doc) = 5) & Json.Has(doc,
      "commits") & Json.Has(doc, "paths")
  END;
  IF ok THEN
    commitsNode := Json.Get(doc, "commits");
    pathsNode := Json.Get(doc, "paths");
    ok := (Json.Kind(pathsNode) = 5) & DecodeCommits(commitsNode
      , infos)
  END;
  IF ok THEN
    nInfos := Json.Len(infos);
    index := Json.NewObj();
    i := 0;
    WHILE ok & (i < Json.KeyCount(pathsNode)) DO
      p := Json.KeyAt(pathsNode, i);
      row := Json.Get(pathsNode, p);
      IF Json.Kind(row) # 4 THEN
        ok := FALSE
      ELSE
        arr := Json.NewArr();
        j := 0;
        WHILE ok & (j < Json.Len(row)) DO
          IF IsJsonInt(Json.At(row, j), n) & (n >= 0) & (n <
            nInfos) THEN
            Json.Add(arr, Json.At(infos, n))
          ELSE
            ok := FALSE
          END;
          INC(j)
        END;
        IF ok THEN
          Json.Set(index, p, arr)
        END
      END;
      INC(i)
    END
  END;
  IF ~ok THEN
    head := "";
    index := NIL;
    count := 0
  END;
  RETURN ok
END Decode;

PROCEDURE Load*(zpath: STRING; VAR head: STRING; VAR index: Json.
  Node; VAR count: INTEGER): BOOLEAN;

  VAR
    f, data: STRING;
    st: Files.Info;
    err: GO.Error;
    ok: BOOLEAN;

BEGIN
  head := "";
  index := NIL;
  count := 0;
  ok := FALSE;
  f := IdxPath(zpath);
  IF (Files.Stat(f, st) = NIL) & (st.Size <= IdxMax) THEN
    data := Files.ReadText(f, err);
    IF err = NIL THEN
      ok := Decode(data, head, index, count)
    END
  END;
  RETURN ok
END Load;

PROCEDURE Save*(zpath, head: STRING; index: Json.Node; count:
  INTEGER);

  VAR
    f, tmp, encoded: STRING;
    err, rerr: GO.Error;

BEGIN
  IF Encode(head, index, count, encoded) THEN
    f := IdxPath(zpath);
    tmp := Files.Join(Files.Dir(f), "." + Files.Base(f) + "." +
      Strings.IntToStr(Os.Pid()) + "." + Strings.IntToStr(NextSeq
      ()) + ".tmp");
    err := Files.WriteText(tmp, encoded);
    IF err = NIL THEN
      err := Files.ReplaceFile(tmp, f)
    END;
    IF err # NIL THEN
      rerr := Files.Remove(tmp)
    END
  END
END Save;

PROCEDURE UnlinkEntry(e: CacheEntry);
BEGIN
  IF e.prev # NIL THEN
    e.prev.next := e.next
  ELSE
    lruHead := e.next
  END;
  IF e.next # NIL THEN
    e.next.prev := e.prev
  ELSE
    lruTail := e.prev
  END;
  e.prev := NIL;
  e.next := NIL;
  DEC(lruLen)
END UnlinkEntry;

PROCEDURE PushFront(e: CacheEntry);
BEGIN
  e.prev := NIL;
  e.next := lruHead;
  IF lruHead # NIL THEN
    lruHead.prev := e
  ELSE
    lruTail := e
  END;
  lruHead := e;
  INC(lruLen)
END PushFront;

PROCEDURE FindEntry(key: STRING): CacheEntry;

  VAR
    cur: CacheEntry;

BEGIN
  cur := lruHead;
  WHILE (cur # NIL) & (cur.key # key) DO
    cur := cur.next
  END;
  RETURN cur
END FindEntry;

PROCEDURE ClearCache*;
BEGIN
  GO.Lock(cacheMu);
  lruHead := NIL;
  lruTail := NIL;
  lruLen := 0;
  GO.Unlock(cacheMu)
END ClearCache;

PROCEDURE InsertCache(key, head: STRING; index: Json.Node; count
  : INTEGER);

  VAR
    e: CacheEntry;

BEGIN
  GO.Lock(cacheMu);
  e := FindEntry(key);
  IF e # NIL THEN
    e.head := head;
    e.index := index;
    e.count := count;
    UnlinkEntry(e);
    PushFront(e)
  ELSE
    NEW(e);
    e.key := key;
    e.head := head;
    e.index := index;
    e.count := count;
    PushFront(e);
    WHILE lruLen > RepoCacheMax DO
      UnlinkEntry(lruTail)
    END
  END;
  GO.Unlock(cacheMu)
END InsertCache;

PROCEDURE CountOf*(zpath, head: STRING; VAR count: INTEGER):
  BOOLEAN;

  VAR
    key, s, nl, line, hdrHead: STRING;
    e: CacheEntry;
    f: Files.File;
    buf: ARRAY HeaderMax OF BYTE;
    n, pos, hdrCount: INTEGER;
    err, cerr: GO.Error;
    found: BOOLEAN;

BEGIN
  count := 0;
  found := FALSE;
  key := NameKey(zpath);
  GO.Lock(cacheMu);
  e := FindEntry(key);
  IF (e # NIL) & (e.head = head) THEN
    count := e.count;
    found := TRUE
  END;
  GO.Unlock(cacheMu);
  IF ~found THEN
    f := Files.Open(IdxPath(zpath), err);
    IF err = NIL THEN
      Files.ReadFull(f, buf, n, err);
      cerr := Files.Close(f);
      IF (err = NIL) & (n > 0) THEN
        s := Strings.FromBytes(buf, n);
        nl := "";
        nl := nl + 0AX;
        pos := Strings.Find(s, nl, 0);
        IF pos >= 0 THEN
          line := Strings.Slice(s, 0, pos)
        ELSIF n < HeaderMax THEN
          line := s
        ELSE
          line := ""
        END;
        IF (line # "") & ParseHeader(line, hdrHead, hdrCount) & (
          hdrHead = head) THEN
          count := hdrCount;
          found := TRUE
        END
      END
    END
  END;
  RETURN found
END CountOf;

(* The index and count of zpath at head. err: the archive
   could not be read; what was built is then not kept. *)

PROCEDURE RepoEntry(zpath: STRING; z: Sidx.Archive; head: STRING
  ; VAR outIndex: Json.Node; VAR outCount: INTEGER; VAR err: GO.
  Error);

  VAR
    key, baseHead: STRING;
    e: CacheEntry;
    hasMem, hasBase: BOOLEAN;
    baseIndex: Json.Node;
    baseCount: INTEGER;
    ctx: Shist.ArchCtx;

BEGIN
  err := NIL;
  key := NameKey(zpath);
  hasMem := FALSE;
  baseHead := "";
  baseIndex := NIL;
  baseCount := 0;
  GO.Lock(cacheMu);
  e := FindEntry(key);
  IF e # NIL THEN
    UnlinkEntry(e);
    PushFront(e);
    hasMem := TRUE;
    baseHead := e.head;
    baseIndex := e.index;
    baseCount := e.count
  END;
  GO.Unlock(cacheMu);
  IF hasMem & (baseHead = head) THEN
    outIndex := baseIndex;
    outCount := baseCount
  ELSE
    hasBase := hasMem;
    IF ~hasBase THEN
      hasBase := Load(zpath, baseHead, baseIndex, baseCount)
    END;
    IF hasBase & (baseHead = head) THEN
      outIndex := baseIndex;
      outCount := baseCount
    ELSE
      IF ~hasBase THEN
        baseHead := "";
        baseIndex := NIL;
        baseCount := 0
      END;
      ctx := Shist.NewArchCtx(z);
      Shist.BuildIndex(ctx, Shist.ArchGet, head, baseHead,
        baseIndex, baseCount, outIndex, outCount);
      err := ctx.err;
      IF (err = NIL) & (head # "") THEN
        Save(zpath, head, outIndex, outCount)
      END
    END;
    IF err = NIL THEN
      InsertCache(key, head, outIndex, outCount)
    ELSE
      outIndex := NIL;
      outCount := 0
    END
  END
END RepoEntry;

PROCEDURE RepoIndex*(zpath: STRING; z: Sidx.Archive; head: STRING
  ; VAR err: GO.Error): Json.Node;

  VAR
    idx: Json.Node;
    cnt: INTEGER;

BEGIN
  RepoEntry(zpath, z, head, idx, cnt, err);
  RETURN idx
END RepoIndex;

PROCEDURE RepoCount*(zpath: STRING; z: Sidx.Archive; head: STRING
  ; VAR err: GO.Error): INTEGER;

  VAR
    idx: Json.Node;
    cnt: INTEGER;

BEGIN
  RepoEntry(zpath, z, head, idx, cnt, err);
  RETURN cnt
END RepoCount;

END Shidx.
