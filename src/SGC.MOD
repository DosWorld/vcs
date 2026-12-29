MODULE Sgc;

(* Garbage collection of a repository archive: what HEAD
   reaches is written to a new one, every object checked. The
   caller holds the repository write lock. *)

IMPORT Files, GO, Hash, Flate, Json, Shist, Sidx, Sstore, Strings
  , Vcol;

CONST
  PrefixLen = 8;
  (* The names of all stored objects, as a set. *)

PROCEDURE AllNames*(z: Sidx.Archive): Vcol.Map;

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

PROCEDURE Collect*(path: STRING; z: Sidx.Archive; keepLast:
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

END Sgc.
