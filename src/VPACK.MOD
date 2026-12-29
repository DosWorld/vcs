MODULE Vpack;

(* Pack negotiation shared between client and server. *)

IMPORT Vcol;

TYPE
  (* What the loaders work on; extended by the caller. *)
  Ctx* = POINTER TO CtxDesc;
  CtxDesc* = RECORD
  END;
  CommitLoader* = PROCEDURE(ctx: Ctx; sha: STRING; VAR treeSha,
    parentSha: STRING): BOOLEAN;
  TreeLoader* = PROCEDURE(ctx: Ctx; treeSha: STRING): Vcol.Map;

PROCEDURE AddTree(ctx: Ctx; loadTree: TreeLoader; treeSha: STRING
  ; objs: Vcol.Map);

  VAR
    tree: Vcol.Map;
    c: Vcol.Cursor;

BEGIN
  IF treeSha # "" THEN
    Vcol.PutSet(objs, treeSha);
    tree := loadTree(ctx, treeSha);
    IF (tree # NIL) & Vcol.First(tree, c) THEN
      REPEAT
        Vcol.PutSet(objs, Vcol.CurVal(c))
      UNTIL ~Vcol.Next(c)
    END
  END
END AddTree;

PROCEDURE DropTree(ctx: Ctx; loadTree: TreeLoader; treeSha:
  STRING; objs: Vcol.Map);

  VAR
    tree: Vcol.Map;
    c: Vcol.Cursor;
    ok: BOOLEAN;

BEGIN
  IF treeSha # "" THEN
    ok := Vcol.Delete(objs, treeSha);
    tree := loadTree(ctx, treeSha);
    IF (tree # NIL) & Vcol.First(tree, c) THEN
      REPEAT
        ok := Vcol.Delete(objs, Vcol.CurVal(c))
      UNTIL ~Vcol.Next(c)
    END
  END
END DropTree;

PROCEDURE ObjectsSince*(ctx: Ctx; loadCommit: CommitLoader;
  loadTree: TreeLoader; head: STRING; have: Vcol.Map; VAR objs:
  Vcol.Map; VAR base: STRING);

  VAR
    seen: Vcol.Map;
    curr, treeSha, parentSha: STRING;
    stop, ok: BOOLEAN;

BEGIN
  objs := Vcol.NewMap();
  seen := Vcol.NewMap();
  base := "";
  curr := head;
  stop := FALSE;
  WHILE ~stop & (curr # "") & ((have = NIL) OR ~Vcol.Has(have,
    curr)) & ~Vcol.Has(seen, curr) DO
    Vcol.PutSet(seen, curr);
    IF ~loadCommit(ctx, curr, treeSha, parentSha) THEN
      stop := TRUE
    ELSE
      Vcol.PutSet(objs, curr);
      AddTree(ctx, loadTree, treeSha, objs);
      curr := parentSha
    END
  END;
  IF ~stop & (curr # "") & (have # NIL) & Vcol.Has(have, curr)
    THEN
    base := curr;
    IF loadCommit(ctx, base, treeSha, parentSha) THEN
      DropTree(ctx, loadTree, treeSha, objs)
    END
  END;
  ok := Vcol.Delete(objs, "")
END ObjectsSince;

END Vpack.
