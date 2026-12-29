MODULE Sauth;

(* Users of the server. The users file (JSON) is reloaded
   when its mtime or size changes:
     {"alice": {"token_sha256": "<hex>", "role": "write"}}
   Roles: read < write < admin. Only SHA-256 hashes of the
   tokens are stored; a legacy single token means "admin". *)

IMPORT Files, GO, Hash, Json, Os, Strings, Utf8, Vcol, Vvalid;

CONST
  TokenBytes = 24;

TYPE
  Users* = POINTER TO UsersDesc;
  UsersDesc = RECORD
    path, legacy, stamp, error: STRING;
    mu: GO.Mutex;
    (* token hash -> name and role rank *)
    table: Vcol.Map
  END;

PROCEDURE TokenHash*(token: STRING): STRING;
  RETURN Hash.Sha256Hex(token)
END TokenHash;

(* A new random token and its hash. *)

PROCEDURE GenToken*(VAR token, digest: STRING; VAR err: GO.Error)
  ;

  VAR
    buf: ARRAY TokenBytes OF BYTE;

BEGIN
  token := "";
  digest := "";
  err := Hash.RandomBytes(buf, TokenBytes);
  IF err = NIL THEN
    token := Hash.Base64RawUrl(Strings.FromBytes(buf, TokenBytes)
      );
    digest := TokenHash(token)
  END
END GenToken;

PROCEDURE Rank(role: STRING): INTEGER;

  VAR
    n: INTEGER;

BEGIN
  n := 0;
  IF role = "read" THEN
    n := 1
  ELSIF role = "write" THEN
    n := 2
  ELSIF role = "admin" THEN
    n := 3
  END;
  RETURN n
END Rank;

PROCEDURE RoleName(rank: INTEGER): STRING;

  VAR
    s: STRING;

BEGIN
  s := "read";
  IF rank = 2 THEN
    s := "write"
  ELSIF rank = 3 THEN
    s := "admin"
  END;
  RETURN s
END RoleName;

(* role includes need, which is one of the three roles. *)

PROCEDURE RoleOk*(role, need: STRING): BOOLEAN;
  RETURN (Rank(need) > 0) & (Rank(role) >= Rank(need))
END RoleOk;

PROCEDURE PrintLn(s: STRING);

  VAR
    line: STRING;

BEGIN
  line := s + 0AX;
  Os.WriteStdout(line)
END PrintLn;

PROCEDURE AddRecord(table: Vcol.Map; name: STRING; rec: Json.Node
  );

  VAR
    role, digest: STRING;
    okRole, okDigest: BOOLEAN;

BEGIN
  (* Str gives FALSE for NIL, so for a rec without fields *)
  role := Json.Str(Json.Get(rec, "role"), okRole);
  digest := Json.Str(Json.Get(rec, "token_sha256"), okDigest);
  IF okRole & (Rank(role) > 0) & okDigest & (Utf8.RuneCount(
    digest) = 64) THEN
    Vcol.PutValInt(table, Strings.Lower(digest), name, Rank(role)
      )
  ELSE
    PrintLn("users file: bad record '" + name +
      "' skipped (needs role, token_sha256)")
  END
END AddRecord;

(* The table of data; problem says why there is none. *)

PROCEDURE ParseUsers(data: STRING; VAR problem: STRING): Vcol.Map
  ;

  VAR
    doc: Json.Node;
    table: Vcol.Map;
    i: INTEGER;
    name: STRING;
    err: GO.Error;

BEGIN
  table := NIL;
  IF ~Strings.ValidUtf8(data) THEN
    problem := "users file: not UTF-8"
  ELSE
    doc := Json.Parse(data, err);
    IF err # NIL THEN
      problem := GO.Text(err)
    ELSIF Json.Kind(doc) # 5 THEN
      problem := "users file: object expected"
    ELSE
      table := Vcol.NewMap();
      FOR i := 0 TO Json.KeyCount(doc) - 1 DO
        name := Json.KeyAt(doc, i);
        AddRecord(table, name, Json.Get(doc, name))
      END
    END
  END;
  RETURN table
END ParseUsers;

(* Load the file if its stamp changed; u.mu is held or u is
   not yet shared. problem is "" if the table is current;
   missing: there is no file. *)

PROCEDURE Reload(u: Users; VAR problem: STRING; VAR missing:
  BOOLEAN);

  VAR
    info: Files.Info;
    stamp, data: STRING;
    table: Vcol.Map;
    err: GO.Error;

BEGIN
  problem := "";
  stamp := "";
  err := Files.Stat(u.path, info);
  IF err = NIL THEN
    stamp := Strings.IntToStr(info.MtimeNs) + ":" + Strings.
      IntToStr(info.Size);
    IF stamp # u.stamp THEN
      data := Files.ReadText(u.path, err);
      IF err = NIL THEN
        table := ParseUsers(data, problem);
        IF problem = "" THEN
          u.table := table;
          u.stamp := stamp
        END
      END
    END
  END;
  missing := Vvalid.NotExist(err);
  IF err # NIL THEN
    problem := GO.Text(err)
  END
END Reload;

(* path "": no users file; legacy "": no legacy token. NIL
   and problem if the file cannot be loaded now. *)

PROCEDURE NewUsers*(path, legacy: STRING; VAR problem: STRING):
  Users;

  VAR
    u: Users;
    missing: BOOLEAN;

BEGIN
  problem := "";
  NEW(u);
  u.path := path;
  u.table := Vcol.NewMap();
  IF legacy # "" THEN
    u.legacy := TokenHash(legacy)
  END;
  IF path # "" THEN
    Reload(u, problem, missing);
    IF problem # "" THEN
      u := NIL
    END
  END;
  RETURN u
END NewUsers;

(* Nothing is configured: everyone is admin. *)

PROCEDURE OpenMode*(u: Users): BOOLEAN;
  RETURN (u.path = "") & (u.legacy = "")
END OpenMode;

(* Print a reload problem once, not per request. *)

PROCEDURE Report(u: Users; msg: STRING);
BEGIN
  IF msg # u.error THEN
    PrintLn(msg);
    u.error := msg
  END
END Report;

PROCEDURE Find(u: Users; digest: STRING; VAR name, role: STRING)
  : BOOLEAN;

  VAR
    rank: INTEGER;
    ok, missing: BOOLEAN;
    problem, why: STRING;

BEGIN
  GO.Lock(u.mu);
  Reload(u, problem, missing);
  IF problem = "" THEN
    u.error := ""
  ELSIF missing THEN
    u.table := Vcol.NewMap();
    u.stamp := "";
    why := "users file missing: all tokens refused ";
    Report(u, why + "until it is back")
  ELSE
    why := "users file not reloaded: ";
    Report(u, why + problem)
  END;
  ok := Vcol.GetValInt(u.table, digest, name, rank);
  GO.Unlock(u.mu);
  IF ok THEN
    role := RoleName(rank)
  END;
  RETURN ok
END Find;

(* The name and role of token; FALSE if it is refused. *)

PROCEDURE Lookup*(u: Users; token: STRING; VAR name, role: STRING
  ): BOOLEAN;

  VAR
    ok: BOOLEAN;
    digest: STRING;

BEGIN
  name := "";
  role := "";
  ok := FALSE;
  IF OpenMode(u) THEN
    role := "admin";
    ok := TRUE
  ELSIF token # "" THEN
    digest := TokenHash(token);
    IF (u.legacy # "") & Hash.Equal(digest, u.legacy) THEN
      name := "admin";
      role := "admin";
      ok := TRUE
    ELSIF u.path # "" THEN
      ok := Find(u, digest, name, role)
    END
  END;
  RETURN ok
END Lookup;

END Sauth.
