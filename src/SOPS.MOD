MODULE Sops;

(* Server operations on a repository archive: repository
   locks, the cache of open archives, object negotiation,
   checks of a pushed pack and of a push, garbage collection.
   No HTTP here. *)

IMPORT Arc, Files, GO, Hash, Flate, Json, Shidx, Shist, Sidx,
  Sstore, Strings, Sync, Vcol, Vpack, Vvalid;

CONST
  ArchivesMax* = 8;
  HeadEntryMax = 256;
  PrefixLen = 8;

TYPE
  (* a many-readers or one-writer lock of one repository *)
  RepoLock* = POINTER TO RepoLockDesc;
  RepoLockDesc = RECORD
    key: STRING;
    refs, readers, waiting: INTEGER;
    writer: BOOLEAN;
    changed: GO.Chan;
    next: RepoLock
  END;
  (* an open archive; z and head are read-only *)
  Archive* = POINTER TO ArchiveDesc;
  ArchiveDesc = RECORD
    z*: Sidx.Archive;
    head*: STRING;
    key: STRING;
    (* of the file when it was opened *)
    mtimeNs, size*, refs: INTEGER;
    memo: Json.Node;
    memoMu: GO.Mutex
  END;
  (* a pushed pack *)
  Pack* = POINTER TO PackDesc;
  PackDesc = RECORD
    r: Arc.Reader;
    entries: Vcol.Map;
    objects: Vcol.Map
  END;
  (* reads the pack first, the stored archive second *)
  PackCtx* = POINTER TO PackCtxDesc;
  PackCtxDesc = RECORD (Shist.GetterCtxDesc)
    pack: Pack;
    stored: Shist.ArchCtx;
    err: GO.Error
  END;
  SinceCtx = POINTER TO SinceCtxDesc;
  SinceCtxDesc = RECORD (Vpack.CtxDesc)
    arch: Shist.ArchCtx
  END;

VAR
  mu: GO.Mutex;
  locks: RepoLock;
  closing: BOOLEAN;
  active: INTEGER;
  writes: Sync.WaitGroup;
  cache: ARRAY ArchivesMax OF Archive;
  cached, live: INTEGER;
  (* ---- repository locks ---- *)
  (* The lock of key with one more reference; mu is held. *)

PROCEDURE Ref(key: STRING): RepoLock;

  VAR
    l: RepoLock;

BEGIN
  l := locks;
  WHILE (l # NIL) & (l.key # key) DO
    l := l.next
  END;
  IF l = NIL THEN
    NEW(l);
    l.key := key;
    GO.Open(l.changed, 0);
    l.next := locks;
    locks := l
  END;
  INC(l.refs);
  RETURN l
END Ref;

(* mu is held; an entry nobody uses is removed. *)

PROCEDURE Unref(l: RepoLock);

  VAR
    p: RepoLock;

BEGIN
  DEC(l.refs);
  IF l.refs = 0 THEN
    IF locks = l THEN
      locks := l.next
    ELSE
      p := locks;
      WHILE p.next # l DO
        p := p.next
      END;
      p.next := l.next
    END
  END
END Unref;

(* Wait for the next release; mu is held. *)

PROCEDURE Await(l: RepoLock);

  VAR
    ch: GO.Chan;
    x: INTEGER;
    open: BOOLEAN;

BEGIN
  ch := l.changed;
  GO.Unlock(mu);
  open := GO.Receive(ch, x);
  GO.Lock(mu)
END Await;

PROCEDURE Wake(l: RepoLock);
BEGIN
  GO.Close(l.changed);
  GO.Open(l.changed, 0)
END Wake;

(* Share the repository name; a waiting writer goes first. *)

PROCEDURE LockRead*(name: STRING): RepoLock;

  VAR
    l: RepoLock;

BEGIN
  GO.Lock(mu);
  l := Ref(Shidx.NameKey(name));
  WHILE l.writer OR (l.waiting > 0) DO
    Await(l)
  END;
  INC(l.readers);
  GO.Unlock(mu);
  RETURN l
END LockRead;

PROCEDURE UnlockRead*(l: RepoLock);
BEGIN
  GO.Lock(mu);
  ASSERT(l.readers > 0);
  DEC(l.readers);
  IF l.readers = 0 THEN
    Wake(l)
  END;
  Unref(l);
  GO.Unlock(mu)
END UnlockRead;

(* Own the repository name. FALSE, and l = NIL, once
   DrainWrites was called: the server is shutting down. *)

PROCEDURE LockWrite*(name: STRING; VAR l: RepoLock): BOOLEAN;

  VAR
    ok: BOOLEAN;

BEGIN
  l := NIL;
  GO.Lock(mu);
  ok := ~closing;
  IF ok THEN
    INC(active);
    Sync.Add(writes, 1);
    l := Ref(Shidx.NameKey(name));
    INC(l.waiting);
    WHILE l.writer OR (l.readers > 0) DO
      Await(l)
    END;
    DEC(l.waiting);
    l.writer := TRUE
  END;
  GO.Unlock(mu);
  RETURN ok
END LockWrite;

PROCEDURE UnlockWrite*(l: RepoLock);
BEGIN
  GO.Lock(mu);
  ASSERT(l.writer);
  l.writer := FALSE;
  Wake(l);
  Unref(l);
  DEC(active);
  GO.Unlock(mu);
  Sync.Done(writes)
END UnlockWrite;

(* State of the lock of name; FALSE if there is none. *)

PROCEDURE LockState*(name: STRING; VAR readers, waiting: INTEGER
  ; VAR writer: BOOLEAN): BOOLEAN;

  VAR
    l: RepoLock;
    key: STRING;

BEGIN
  readers := 0;
  waiting := 0;
  writer := FALSE;
  key := Shidx.NameKey(name);
  GO.Lock(mu);
  l := locks;
  WHILE (l # NIL) & (l.key # key) DO
    l := l.next
  END;
  IF l # NIL THEN
    readers := l.readers;
    waiting := l.waiting;
    writer := l.writer
  END;
  GO.Unlock(mu);
  RETURN l # NIL
END LockState;

(* Refuse new writes; wait until the running ones end. *)

PROCEDURE DrainWrites*;
BEGIN
  GO.Lock(mu);
  closing := TRUE;
  GO.Unlock(mu);
  Sync.Wait(writes)
END DrainWrites;

(* Writes running or waiting for their lock. *)

PROCEDURE ActiveWrites*(): INTEGER;

  VAR
    n: INTEGER;

BEGIN
  GO.Lock(mu);
  n := active;
  GO.Unlock(mu);
  RETURN n
END ActiveWrites;

(* ---- cache of open archives ---- *)

PROCEDURE CloseArchive(a: Archive);

  VAR
    err: GO.Error;

BEGIN
  IF a # NIL THEN
    err := Sidx.Close(a.z);
    GO.Lock(mu);
    DEC(live);
    GO.Unlock(mu)
  END
END CloseArchive;

(* Give up one reference (mu is held); the result is the
   archive to close after mu is released, or NIL. *)

PROCEDURE Deref(a: Archive): Archive;

  VAR
    dead: Archive;

BEGIN
  dead := NIL;
  DEC(a.refs);
  ASSERT(a.refs >= 0);
  IF a.refs = 0 THEN
    dead := a
  END;
  RETURN dead
END Deref;

(* Index of key in the cache, or -1; mu is held. *)

PROCEDURE Slot(key: STRING): INTEGER;

  VAR
    i, res: INTEGER;

BEGIN
  res := -1;
  i := 0;
  WHILE (res < 0) & (i < cached) DO
    IF cache[i].key = key THEN
      res := i
    END;
    INC(i)
  END;
  RETURN res
END Slot;

(* Put a first, over the slot i (mu is held). *)

PROCEDURE ToFront(i: INTEGER; a: Archive);
BEGIN
  WHILE i > 0 DO
    cache[i] := cache[i - 1];
    DEC(i)
  END;
  cache[0] := a
END ToFront;

(* The cached archive of key and stamp with a reference for
   the caller, or NIL; mu is held. *)

PROCEDURE Cached(key: STRING; mtimeNs, size: INTEGER): Archive;

  VAR
    i: INTEGER;
    a: Archive;

BEGIN
  a := NIL;
  i := Slot(key);
  IF (i >= 0) & (cache[i].mtimeNs = mtimeNs) & (cache[i].size =
    size) THEN
    a := cache[i];
    ToFront(i, a);
    INC(a.refs)
  END;
  RETURN a
END Cached;

PROCEDURE OpenArchive(path: STRING; VAR err: GO.Error): Archive;

  VAR
    a: Archive;
    z: Sidx.Archive;
    head: STRING;
    cerr: GO.Error;

BEGIN
  a := NIL;
  z := Sidx.Open(path, err);
  IF err = NIL THEN
    head := Sidx.ReadHead(z, err);
    IF err = NIL THEN
      NEW(a);
      a.z := z;
      a.head := head;
      a.memo := Json.NewObj();
      GO.Lock(mu);
      INC(live);
      GO.Unlock(mu)
    ELSE
      cerr := Sidx.Close(z)
    END
  END;
  RETURN a
END OpenArchive;

(* Cache the new archive a (one reference of the cache, one
   of the caller); the result is what another thread cached
   in between, else a. *)

PROCEDURE Insert(a: Archive): Archive;

  VAR
    i: INTEGER;
    res, dead: Archive;

BEGIN
  dead := NIL;
  GO.Lock(mu);
  res := Cached(a.key, a.mtimeNs, a.size);
  IF res = NIL THEN
    res := a;
    a.refs := 2;
    i := Slot(a.key);
    IF i >= 0 THEN
      dead := Deref(cache[i])
    ELSIF cached = ArchivesMax THEN
      i := cached - 1;
      dead := Deref(cache[i])
    ELSE
      i := cached;
      INC(cached)
    END;
    ToFront(i, a)
  END;
  GO.Unlock(mu);
  CloseArchive(dead);
  IF res # a THEN
    CloseArchive(a)
  END;
  RETURN res
END Insert;

(* The archive of path, reopened when its mtime or size
   changes; NIL with err NIL if there is no file. A damaged
   one gives an error for which Sidx.IsBadZip is TRUE. Call
   under the repository lock; end the use with Release. *)

PROCEDURE Acquire*(path: STRING; VAR a: Archive; VAR err: GO.
  Error);

  VAR
    info: Files.Info;
    key: STRING;

BEGIN
  a := NIL;
  err := Files.Stat(path, info);
  IF (err = NIL) & info.IsDir THEN
    err := Sidx.BadZip("file is not a zip file")
  ELSIF err = NIL THEN
    key := Shidx.NameKey(path);
    GO.Lock(mu);
    a := Cached(key, info.MtimeNs, info.Size);
    GO.Unlock(mu);
    IF a = NIL THEN
      a := OpenArchive(path, err);
      IF a # NIL THEN
        a.key := key;
        a.mtimeNs := info.MtimeNs;
        a.size := info.Size;
        a := Insert(a)
      END
    END
  ELSIF Vvalid.NotExist(err) THEN
    err := NIL
  END
END Acquire;

PROCEDURE Release*(a: Archive);

  VAR
    dead: Archive;

BEGIN
  IF a # NIL THEN
    GO.Lock(mu);
    dead := Deref(a);
    GO.Unlock(mu);
    CloseArchive(dead)
  END
END Release;

(* Forget the cached archive of path before it is written
   (Windows cannot replace an open file). Call under the
   repository write lock. *)

PROCEDURE DropArchive*(path: STRING);

  VAR
    i: INTEGER;
    dead: Archive;

BEGIN
  dead := NIL;
  GO.Lock(mu);
  i := Slot(Shidx.NameKey(path));
  IF i >= 0 THEN
    dead := Deref(cache[i]);
    DEC(cached);
    WHILE i < cached DO
      cache[i] := cache[i + 1];
      INC(i)
    END;
    cache[cached] := NIL
  END;
  GO.Unlock(mu);
  CloseArchive(dead)
END DropArchive;

(* Archives in the cache and archives open at all. *)

PROCEDURE CacheState*(VAR inCache, open: INTEGER);
BEGIN
  GO.Lock(mu);
  inCache := cached;
  open := live;
  GO.Unlock(mu)
END CacheState;

(* The value kept with the archive under key, or NIL; it is
   shared, so it must not be changed. *)

PROCEDURE MemoGet*(a: Archive; key: STRING): Json.Node;

  VAR
    v: Json.Node;

BEGIN
  GO.Lock(a.memoMu);
  v := Json.Get(a.memo, key);
  GO.Unlock(a.memoMu);
  RETURN v
END MemoGet;

PROCEDURE MemoPut*(a: Archive; key: STRING; v: Json.Node);
BEGIN
  GO.Lock(a.memoMu);
  Json.Set(a.memo, key, v);
  GO.Unlock(a.memoMu)
END MemoPut;

(* ---- negotiation ---- *)
(* The names of all stored objects, as a set. *)

PROCEDURE AllNames(z: Sidx.Archive): Vcol.Map;

  VAR
    names: Vcol.Map;
    lst: Vcol.StrList;
    name: STRING;
    i: INTEGER;

BEGIN
  names := Vcol.NewMap();
  lst := Sidx.ObjectNames(z);
  FOR i := 0 TO Vcol.ListLen(lst) - 1 DO
    Vcol.PutSet(names, Vcol.ListGet(lst, i))
  END;
  lst := Sidx.OtherNames(z);
  FOR i := 0 TO Vcol.ListLen(lst) - 1 DO
    name := Vcol.ListGet(lst, i);
    IF Strings.HasPrefix(name, Sidx.Prefix) & (LEN(name) >
      PrefixLen) THEN
      Vcol.PutSet(names, Strings.Slice(name, PrefixLen, LEN(name)
        ))
    END
  END;
  RETURN names
END AllNames;

(* The same, sorted. *)

PROCEDURE ObjectNames*(z: Sidx.Archive): Vcol.StrList;
  RETURN Vcol.SortedKeys(AllNames(z))
END ObjectNames;

PROCEDURE Stored(a: Archive; sha: STRING): BOOLEAN;
  RETURN (a # NIL) & Sidx.Has(a.z, Sidx.Prefix + sha)
END Stored;

(* Which of names the repository lacks; a may be NIL. *)

PROCEDURE Missing*(a: Archive; names: Vcol.StrList): Vcol.StrList
  ;

  VAR
    res: Vcol.StrList;
    i: INTEGER;

BEGIN
  res := Vcol.NewList();
  FOR i := 0 TO Vcol.ListLen(names) - 1 DO
    IF ~Stored(a, Vcol.ListGet(names, i)) THEN
      Vcol.ListAdd(res, Vcol.ListGet(names, i))
    END
  END;
  RETURN res
END Missing;

PROCEDURE SinceCommit(ctx: Vpack.Ctx; sha: STRING; VAR treeSha,
  parentSha: STRING): BOOLEAN;

  VAR
    c: Shist.Commit;
    ok: BOOLEAN;

BEGIN
  ok := Shist.LoadCommit(ctx(SinceCtx).arch, Shist.ArchGet, sha,
    c);
  treeSha := c.tree;
  parentSha := c.parent;
  RETURN ok
END SinceCommit;

PROCEDURE SinceTree(ctx: Vpack.Ctx; sha: STRING): Vcol.Map;
  RETURN Shist.LoadTree(ctx(SinceCtx).arch, Shist.ArchGet, sha)
END SinceTree;

(* Stored objects, sorted, of the commits from head back to
   the first one in have; a may be NIL. err: the archive
   could not be read. *)

PROCEDURE Since*(a: Archive; head: STRING; have: Vcol.StrList;
  VAR err: GO.Error): Vcol.StrList;

  VAR
    ctx: SinceCtx;
    set, objs: Vcol.Map;
    res: Vcol.StrList;
    c: Vcol.Cursor;
    base: STRING;
    i: INTEGER;

BEGIN
  err := NIL;
  res := Vcol.NewList();
  IF a # NIL THEN
    set := Vcol.NewMap();
    FOR i := 0 TO Vcol.ListLen(have) - 1 DO
      Vcol.PutSet(set, Vcol.ListGet(have, i))
    END;
    NEW(ctx);
    ctx.arch := Shist.NewArchCtx(a.z);
    Vpack.ObjectsSince(ctx, SinceCommit, SinceTree, head, set,
      objs, base);
    IF Vcol.First(objs, c) THEN
      REPEAT
        IF Stored(a, Vcol.CurKey(c)) THEN
          Vcol.ListAdd(res, Vcol.CurKey(c))
        END
      UNTIL ~Vcol.Next(c)
    END;
    Vcol.Sort(res);
    err := ctx.arch.err
  END;
  RETURN res
END Since;

(* ---- pushed pack ---- *)
(* A broken pack becomes an error of Sidx.IsBadZip. *)

PROCEDURE PackError(err: GO.Error): GO.Error;

  VAR
    s: STRING;

BEGIN
  IF err # NIL THEN
    s := GO.Text(err);
    IF Strings.Contains(s, "zip:") OR Strings.Contains(s,
      "flate:") OR Strings.Contains(s, "EOF") THEN
      err := Sidx.BadZip(s)
    END
  END;
  RETURN err
END PackError;

(* Open the pack file path; end with ClosePack. A name
   stored twice means its last entry. *)

PROCEDURE OpenPack*(path: STRING; VAR err: GO.Error): Pack;

  VAR
    p: Pack;
    r: Arc.Reader;
    i: INTEGER;
    name: STRING;

BEGIN
  p := NIL;
  r := Arc.Open(path, err);
  IF err = NIL THEN
    NEW(p);
    p.r := r;
    p.entries := Vcol.NewMap();
    p.objects := Vcol.NewMap();
    FOR i := 0 TO Arc.Count(r) - 1 DO
      name := Arc.Name(r, i);
      Vcol.PutInt(p.entries, name, i);
      IF Strings.HasPrefix(name, Sidx.Prefix) & (LEN(name) >
        PrefixLen) THEN
        Vcol.PutSet(p.objects, Strings.Slice(name, PrefixLen, LEN
          (name)))
      END
    END
  ELSE
    err := PackError(err)
  END;
  RETURN p
END OpenPack;

PROCEDURE ClosePack*(p: Pack);

  VAR
    err: GO.Error;

BEGIN
  IF p # NIL THEN
    err := Arc.CloseReader(p.r)
  END
END ClosePack;

(* Why a pack of size bytes is refused before it is read:
   its entries claim more data than it holds. *)

PROCEDURE PackProblem*(p: Pack; size: INTEGER): STRING;

  VAR
    i, n, total: INTEGER;
    msg: STRING;

BEGIN
  msg := "";
  total := 0;
  i := 0;
  WHILE (msg = "") & (i < Arc.Count(p.r)) DO
    n := Arc.Size(p.r, i);
    total := total + n;
    (* n < 0: a size beyond the integer range *)
    IF (n < 0) OR (n > size) OR (total > size) THEN
      msg := "Pack entries are larger than the pack"
    END;
    INC(i)
  END;
  RETURN msg
END PackProblem;

PROCEDURE PackHas*(p: Pack; sha: STRING): BOOLEAN;
  RETURN (sha # "") & Vcol.Has(p.objects, sha)
END PackHas;

PROCEDURE EntryOf(p: Pack; name: STRING): INTEGER;

  VAR
    i: INTEGER;

BEGIN
  IF ~Vcol.GetInt(p.entries, name, i) THEN
    i := -1
  END;
  RETURN i
END EntryOf;

(* Unpack entry i, which is known to be small. *)

PROCEDURE ReadPacked(p: Pack; i: INTEGER; VAR err: GO.Error):
  STRING;

  VAR
    e: Arc.Entry;
    buf: Vcol.IoBuf;
    sb: Strings.Builder;
    n: INTEGER;
    cerr: GO.Error;

BEGIN
  sb := Strings.NewBuilder();
  e := Arc.OpenEntry(p.r, i, err);
  IF err = NIL THEN
    buf := Vcol.NewBuf();
    REPEAT
      err := Arc.ReadBlock(e, buf.b, n);
      IF n > 0 THEN
        Strings.Add(sb, Strings.FromBytes(buf.b, n))
      END
    UNTIL (err # NIL) OR (n = 0);
    cerr := Arc.CloseEntry(e)
  END;
  err := PackError(err);
  RETURN Strings.Text(sb)
END ReadPacked;

(* Verify every "objects/..." entry, by blocks through the
   temporary file tmp. bad: the name of the first invalid
   one (at most 64 characters); tooLarge: the budget b ran
   out. *)

PROCEDURE Verify(p: Pack; tmp: STRING; VAR b: Vvalid.Budget; VAR
  bad: STRING; VAR tooLarge: BOOLEAN; VAR err: GO.Error);

  VAR
    names: Vcol.StrList;
    name: STRING;
    f: Files.File;
    i: INTEGER;
    ok: BOOLEAN;
    cerr: GO.Error;

BEGIN
  names := Vcol.SortedKeys(p.objects);
  i := 0;
  WHILE (err = NIL) & (bad = "") & ~tooLarge & (i < Vcol.ListLen(
    names)) DO
    name := Vcol.ListGet(names, i);
    ok := Vvalid.IsSha(name);
    IF ok THEN
      err := Arc.Extract(p.r, EntryOf(p, Sidx.Prefix + name), tmp
        );
      IF (err # NIL) & Strings.Contains(GO.Text(err),
        "unsupported compression") THEN
        err := NIL;
        ok := FALSE
      END;
      IF ok & (err = NIL) THEN
        f := Files.Open(tmp, err);
        IF err = NIL THEN
          ok := Vvalid.VerifyFile(name, f, b, TRUE, tooLarge);
          cerr := Files.Close(f)
        END
      END
    END;
    IF (err = NIL) & ~ok & ~tooLarge THEN
      bad := Vvalid.CutRunes(name, 64)
    END;
    INC(i)
  END
END Verify;

PROCEDURE CheckObjects*(p: Pack; VAR b: Vvalid.Budget; VAR bad:
  STRING; VAR tooLarge: BOOLEAN; VAR err: GO.Error);

  VAR
    f: Files.File;
    tmp: STRING;
    cerr: GO.Error;

BEGIN
  bad := "";
  tooLarge := FALSE;
  f := Files.TempFile("", "vcs-obj-*.bin", err);
  IF err = NIL THEN
    tmp := Files.Name(f);
    err := Files.Close(f);
    IF err = NIL THEN
      Verify(p, tmp, b, bad, tooLarge, err);
      err := PackError(err)
    END;
    IF Files.Exists(tmp) THEN
      cerr := Files.Remove(tmp)
    END
  END
END CheckObjects;

(* The HEAD the pack asks for, "" without one; the result is
   why the entry is refused, or "". *)

PROCEDURE PackHead*(p: Pack; VAR head: STRING; VAR err: GO.Error)
  : STRING;

  VAR
    i, n: INTEGER;
    msg: STRING;

BEGIN
  head := "";
  msg := "";
  err := NIL;
  i := EntryOf(p, "HEAD");
  IF i >= 0 THEN
    n := Arc.Size(p.r, i);
    IF (n < 0) OR (n > HeadEntryMax) THEN
      msg := "Invalid HEAD entry"
    ELSE
      head := Strings.TrimSpace(ReadPacked(p, i, err))
    END
  END;
  RETURN msg
END PackHead;

(* The objects of the pack that a (may be NIL) lacks,
   sorted. *)

PROCEDURE Fresh*(p: Pack; a: Archive): Vcol.StrList;
  RETURN Missing(a, Vcol.SortedKeys(p.objects))
END Fresh;

(* Let Sstore copy the object sha of the pack; the pack must
   stay open until the sources are written. *)

PROCEDURE AddSource*(p: Pack; sha: STRING; sl: Sstore.SourceList)
  ;
BEGIN
  ASSERT(PackHas(p, sha));
  Sstore.AddArcEntry(sl, sha, p.r, EntryOf(p, Sidx.Prefix + sha))
END AddSource;

(* ---- push check ---- *)
(* a: the stored archive, may be NIL. *)

PROCEDURE NewPackCtx*(p: Pack; a: Archive): PackCtx;

  VAR
    ctx: PackCtx;
    z: Sidx.Archive;

BEGIN
  NEW(ctx);
  ctx.pack := p;
  z := NIL;
  IF a # NIL THEN
    z := a.z
  END;
  ctx.stored := Shist.NewArchCtx(z);
  RETURN ctx
END NewPackCtx;

(* A Shist.Getter of a PackCtx. *)

PROCEDURE PackGet*(ctx: Shist.GetterCtx; sha: STRING; VAR raw:
  STRING): BOOLEAN;

  VAR
    pc: PackCtx;
    found: BOOLEAN;
    i, n: INTEGER;
    err: GO.Error;

BEGIN
  raw := "";
  pc := ctx(PackCtx);
  IF PackHas(pc.pack, sha) THEN
    i := EntryOf(pc.pack, Sidx.Prefix + sha);
    n := Arc.Size(pc.pack.r, i);
    found := (n >= 0) & (n <= Vvalid.MetaMax);
    IF found THEN
      raw := ReadPacked(pc.pack, i, err);
      IF err # NIL THEN
        pc.err := err;
        raw := "";
        found := FALSE
      END
    END
  ELSE
    found := Shist.ArchGet(pc.stored, sha, raw)
  END;
  RETURN found
END PackGet;

(* The object is stored or being pushed. *)

PROCEDURE Has*(ctx: PackCtx; sha: STRING): BOOLEAN;
  RETURN PackHas(ctx.pack, sha) OR (ctx.stored.z # NIL) & Sidx.
    Has(ctx.stored.z, Sidx.Prefix + sha)
END Has;

PROCEDURE HasAll(ctx: PackCtx; tree: Vcol.Map): BOOLEAN;

  VAR
    c: Vcol.Cursor;
    ok: BOOLEAN;

BEGIN
  ok := TRUE;
  IF Vcol.First(tree, c) THEN
    REPEAT
      ok := Has(ctx, Vcol.CurVal(c))
    UNTIL ~ok OR ~Vcol.Next(c)
  END;
  RETURN ok
END HasAll;

(* Status and msg if the new commit c is invalid, else 0;
   own: its author must be user. *)

PROCEDURE CommitProblem(ctx: PackCtx; c: Shist.Commit; own:
  BOOLEAN; user: STRING; VAR msg: STRING): INTEGER;

  VAR
    status: INTEGER;
    tree: Vcol.Map;
    problem, absent, name: STRING;
    pc: Shist.Commit;

BEGIN
  status := 400;
  msg := "";
  name := "Commit " + Strings.Slice(c.hash, 0, 8);
  absent := name + " refers to objects missing on the server";
  tree := NIL;
  IF ~Has(ctx, c.tree) THEN
    msg := absent
  ELSE
    tree := Shist.ReadTreeMap(ctx, PackGet, c.tree);
    IF tree = NIL THEN
      msg := name + ": tree " + Vvalid.CutRunes(c.tree, 8) +
        " is not a tree"
    ELSE
      problem := Vvalid.TreeProblem(tree, TRUE);
      IF problem # "" THEN
        msg := name + ": " + problem
      ELSIF ~HasAll(ctx, tree) THEN
        msg := absent
      ELSIF (c.parent # "") & Has(ctx, c.parent) & ~Shist.
        LoadCommit(ctx, PackGet, c.parent, pc) THEN
        msg := name + ": parent is not a valid commit"
      ELSIF own & (c.author # user) THEN
        status := 403;
        msg := name + " author is not '" + user +
          "' (set 'vcs user')"
      END
    END
  END;
  IF msg = "" THEN
    status := 0
  END;
  RETURN status
END CommitProblem;

PROCEDURE CheckNew(ctx: PackCtx; list: Shist.CommitList; own:
  BOOLEAN; user: STRING; VAR msg: STRING): INTEGER;

  VAR
    status: INTEGER;

BEGIN
  status := 0;
  msg := "";
  WHILE (status = 0) & (list # NIL) DO
    status := CommitProblem(ctx, list.c, own, user, msg);
    list := list.next
  END;
  RETURN status
END CheckNew;

(* 0 if the push of newHead over oldHead is allowed, else the
   HTTP status, with its text in msg. role "admin" may push
   any author and overwrite history (force). *)

PROCEDURE CheckPush*(ctx: PackCtx; newHead, oldHead: STRING;
  force: BOOLEAN; user, role: STRING; authorCheck: BOOLEAN; VAR
  msg: STRING): INTEGER;

  VAR
    status: INTEGER;
    list: Shist.CommitList;
    head: Shist.Commit;
    reached: BOOLEAN;

BEGIN
  status := 0;
  msg := "";
  IF (newHead # "") & ~Shist.LoadCommit(ctx, PackGet, newHead,
    head) THEN
    status := 400;
    msg := "Invalid push: HEAD is not a commit"
  ELSE
    list := Shist.WalkTo(ctx, PackGet, newHead, oldHead, 0,
      reached);
    IF ~reached & (oldHead # "") THEN
      IF ~force THEN
        status := 409;
        msg := "Conflict: remote HEAD is ahead. ";
        msg := msg + "Pull first or use --force."
      ELSIF role # "admin" THEN
        status := 403;
        msg := "Forbidden: a force push that overwrites ";
        msg := msg + "remote history needs the 'admin' role"
      ELSE
        list := Shist.CutAt(list, ctx, PackGet, oldHead, 0)
      END
    END;
    IF status = 0 THEN
      status := CheckNew(ctx, list, authorCheck & (role # "admin"
        ), user, msg)
    END
  END;
  (* an unreadable archive is not a fault of the push *)
  IF (ctx.err # NIL) OR (ctx.stored.err # NIL) THEN
    status := 500;
    msg := "Repository archive is damaged; ";
    msg := msg + "the administrator must restore it."
  END;
  RETURN status
END CheckPush;

(* ---- garbage collection ---- *)
(* Keep the object sha if the archive holds it. *)

PROCEDURE Keep(names, keep: Vcol.Map; sha: STRING);
BEGIN
  IF Vcol.Has(names, sha) THEN
    Vcol.PutSet(keep, sha)
  END
END Keep;

(* An object that is stored but cannot be read as a commit or
   a tree: what it refers to is unknown, so nothing may be
   removed. *)

PROCEDURE Unreadable(sha: STRING): GO.Error;
  RETURN Sidx.BadZip("object " + sha +
    " is not a commit or tree; nothing removed")
END Unreadable;

(* The walk of chain ended at a stored parent that is no
   commit, not at the root, a lost object or the limit. *)

PROCEDURE CheckEnd(chain: Shist.CommitList; keepLast: INTEGER;
  names: Vcol.Map; VAR err: GO.Error);

  VAR
    n: INTEGER;

BEGIN
  IF chain # NIL THEN
    n := 1;
    WHILE chain.next # NIL DO
      chain := chain.next;
      INC(n)
    END;
    IF ((keepLast <= 0) OR (n < keepLast)) & Vcol.Has(names,
      chain.c.parent) THEN
      err := Unreadable(chain.c.parent)
    END
  END
END CheckEnd;

(* Add the kept part of the chain (oldest first) to keep and
   the commits that need a new parent to rebuilt (hash ->
   zlib data, in sl); the result is the new head. *)

PROCEDURE Rebuild(ctx: Shist.ArchCtx; chain: Shist.CommitList;
  names, keep, rebuilt: Vcol.Map; sl: Sstore.SourceList; VAR err
  : GO.Error): STRING;

  VAR
    oldest, nd, nx: Shist.CommitList;
    tree: Vcol.Map;
    c: Vcol.Cursor;
    parent, raw, packed: STRING;
    obj: Json.Node;

BEGIN
  oldest := NIL;
  nd := chain;
  WHILE nd # NIL DO
    nx := nd.next;
    nd.next := oldest;
    oldest := nd;
    nd := nx
  END;
  parent := "";
  nd := oldest;
  WHILE (err = NIL) & (nd # NIL) DO
    Keep(names, keep, nd.c.tree);
    tree := Shist.ReadTreeMap(ctx, Shist.ArchGet, nd.c.tree);
    IF tree = NIL THEN
      IF Vcol.Has(names, nd.c.tree) THEN
        err := Unreadable(nd.c.tree)
      END
    ELSIF Vcol.First(tree, c) THEN
      REPEAT
        Keep(names, keep, Vcol.CurVal(c))
      UNTIL ~Vcol.Next(c)
    END;
    IF nd.c.parent = parent THEN
      Keep(names, keep, nd.c.hash);
      parent := nd.c.hash
    ELSE
      obj := Shist.LoadJsonObj(ctx, Shist.ArchGet, nd.c.hash);
      IF obj # NIL THEN
        Json.SetStr(obj, "parent", parent);
        raw := Shist.PyJson(obj);
        parent := Hash.Sha256Hex(raw);
        packed := Flate.Compress(raw, -1, err);
        IF err = NIL THEN
          Vcol.PutSet(rebuilt, parent);
          Sstore.AddBytes(sl, parent, packed)
        END
      END
    END;
    IF ctx.err # NIL THEN
      err := ctx.err
    END;
    nd := nd.next
  END;
  RETURN parent
END Rebuild;

(* Commits of head, newest first, at most keepLast (> 0). *)

PROCEDURE Chain(ctx: Shist.ArchCtx; head: STRING; keepLast:
  INTEGER): Shist.CommitList;

  VAR
    reached: BOOLEAN;

BEGIN
  IF keepLast < 0 THEN
    keepLast := 0
  END;
  RETURN Shist.WalkTo(ctx, Shist.ArchGet, head, "", keepLast,
    reached)
END Chain;

(* Rewrite path with what z, open on it, keeps; z is closed
   here before the file is replaced. *)

PROCEDURE Collect(path: STRING; z: Sidx.Archive; keepLast:
  INTEGER; VAR removed, kept: INTEGER; VAR newHead: STRING; VAR
  err: GO.Error);

  VAR
    ctx: Shist.ArchCtx;
    names, keep, rebuilt: Vcol.Map;
    chain: Shist.CommitList;
    sl: Sstore.SourceList;
    order: Vcol.StrList;
    head, parent: STRING;
    c: Vcol.Cursor;
    i, gone: INTEGER;
    cerr: GO.Error;

BEGIN
  head := Sidx.ReadHead(z, err);
  IF err = NIL THEN
    ctx := Shist.NewArchCtx(z);
    names := AllNames(z);
    chain := Chain(ctx, head, keepLast);
    err := ctx.err;
    IF err = NIL THEN
      CheckEnd(chain, keepLast, names, err)
    END
  END;
  IF err # NIL THEN
    cerr := Sidx.Close(z)
  ELSIF (head # "") & (chain = NIL) THEN
    (* corrupted history: nothing is touched *)
    kept := Vcol.MapLen(names);
    newHead := head;
    err := Sidx.Close(z)
  ELSE
    keep := Vcol.NewMap();
    rebuilt := Vcol.NewMap();
    sl := Sstore.NewSources();
    Sstore.OwnArchive(sl, z);
    parent := Rebuild(ctx, chain, names, keep, rebuilt, sl, err);
    IF err # NIL THEN
      Sstore.CloseSources(sl)
    ELSE
      order := Vcol.SortedKeys(keep);
      FOR i := 0 TO Vcol.ListLen(order) - 1 DO
        Sstore.AddFromArchive(sl, Vcol.ListGet(order, i), z)
      END;
      gone := 0;
      IF Vcol.First(names, c) THEN
        REPEAT
          IF ~Vcol.Has(keep, Vcol.CurKey(c)) & ~Vcol.Has(rebuilt
            , Vcol.CurKey(c)) THEN
            INC(gone)
          END
        UNTIL ~Vcol.Next(c)
      END;
      err := Sstore.Rewrite(path, sl, parent);
      IF err = NIL THEN
        removed := gone;
        kept := Vcol.MapLen(keep) + Vcol.MapLen(rebuilt);
        newHead := parent
      END
    END
  END
END Collect;

(* Keep the objects reachable from HEAD (of the last keepLast
   commits only, if > 0, with a new parent for the oldest).
   An absent file or one that is no ZIP is left alone. A
   journal left by a failed append is applied first: later it
   would damage the new archive. On an error nothing is
   removed. Call under the repository
   write lock. *)

PROCEDURE CollectGarbage*(path: STRING; keepLast: INTEGER; VAR
  removed, kept: INTEGER; VAR newHead: STRING): GO.Error;

  VAR
    z: Sidx.Archive;
    info: Files.Info;
    repaired: BOOLEAN;
    err: GO.Error;

BEGIN
  removed := 0;
  kept := 0;
  newHead := "";
  DropArchive(path);
  err := Sstore.Recover(path, repaired);
  IF err = NIL THEN
    err := Files.Stat(path, info)
  END;
  IF err = NIL THEN
    z := Sidx.Open(path, err);
    IF err = NIL THEN
      Collect(path, z, keepLast, removed, kept, newHead, err)
    ELSIF Strings.Contains(GO.Text(err), "not a zip file") THEN
      err := NIL
    END
  ELSIF Vvalid.NotExist(err) THEN
    err := NIL
  END;
  RETURN err
END CollectGarbage;

BEGIN
  writes := Sync.NewWG()
END Sops.
