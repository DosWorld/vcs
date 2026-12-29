MODULE Vcfg;

(* Repository configuration, auth token and commit author. *)

IMPORT Files, GO, Json, Os, Strings, Url, Vcol, Vstore;

PROCEDURE LoadConfig*(): Json.Node;

  VAR
    text: STRING;
    err, jerr: GO.Error;
    n: Json.Node;

BEGIN
  n := NIL;
  IF ~Files.Exists(Vstore.ConfigFile) THEN
    n := Json.NewObj()
  ELSE
    text := Files.ReadText(Vstore.ConfigFile, err);
    IF err = NIL THEN
      n := Json.Parse(text, jerr);
      IF jerr # NIL THEN
        n := NIL
      END
    END;
    IF (n = NIL) OR (Json.Kind(n) # 5) THEN
      Vstore.Fail(Vcol.Cat("Error: ", Vstore.ConfigFile) +
        " is damaged; fix or delete it (then set remote " +
        "and token again).")
    END
  END;
  RETURN n
END LoadConfig;

PROCEDURE SaveConfig*(cfg: Json.Node);

  VAR
    err: GO.Error;
    old: INTEGER;

BEGIN
  err := Files.Chmod(Vstore.ConfigFile, 180H);
  old := Os.Umask(3FH);
  err := Vstore.AtomicWriteText(Vstore.ConfigFile, Vstore.
    JsonEncodeAscii(cfg, {3}));
  old := Os.Umask(old);
  IF err # NIL THEN
    Vstore.Fail("Error: " + Vstore.FormatErr(err))
  END
END SaveConfig;

PROCEDURE GetRemote*(): STRING;

  VAR
    cfg: Json.Node;
    ok: BOOLEAN;
    res: STRING;

BEGIN
  res := "";
  cfg := LoadConfig();
  IF ~Json.Has(cfg, "remote") THEN
    Vstore.Fail(Vcol.Cat("Error: set remote first using ",
      "'vcs remote http://ip:42000/repo_name'"))
  ELSE
    res := Json.Str(Json.Get(cfg, "remote"), ok)
  END;
  RETURN res
END GetRemote;

PROCEDURE CheckToken*(secret: STRING);

  VAR
    i, n: INTEGER;
    c: CHAR;
    bad: BOOLEAN;

BEGIN
  n := LEN(secret);
  bad := n = 0;
  i := 0;
  WHILE ~bad & (i < n) DO
    c := secret[i];
    IF (c < "!") OR (c > "~") THEN
      bad := TRUE
    END;
    INC(i)
  END;
  IF bad THEN
    Vstore.Fail("Error: invalid token.")
  END
END CheckToken;

(* Scheme, host and port of url. *)

PROCEDURE Origin(url: STRING): STRING;

  VAR
    u: Url.URL;
    err: GO.Error;
    res: STRING;

BEGIN
  res := "";
  u := Url.Parse(url, err);
  IF err = NIL THEN
    res := Strings.Lower(Url.Scheme(u) + "://" + Url.Host(u))
  END;
  RETURN res
END Origin;

(* The token for a request to url: that of the copy goes to
   the server of its remote only, else VCS_TOKEN. *)

PROCEDURE Token*(url: STRING): STRING;

  VAR
    cfg, v: Json.Node;
    remote: STRING;
    tok: STRING;
    ok: BOOLEAN;

BEGIN
  cfg := LoadConfig();
  tok := "";
  remote := "";
  v := Json.Get(cfg, "remote");
  IF Json.Kind(v) = 3 THEN
    remote := Json.Str(v, ok)
  END;
  v := Json.Get(cfg, "token");
  IF (Json.Kind(v) = 3) & (remote # "") & (Origin(remote) =
    Origin(url)) THEN
    tok := Json.Str(v, ok)
  END;
  IF tok = "" THEN
    tok := Os.Getenv("VCS_TOKEN")
  END;
  tok := Strings.TrimSpace(tok);
  IF tok # "" THEN
    CheckToken(tok)
  END;
  RETURN tok
END Token;

PROCEDURE WarnInsecureHttp*;

  VAR
    cfg, v: Json.Node;
    remote: STRING;
    ok: BOOLEAN;

BEGIN
  cfg := LoadConfig();
  remote := "";
  v := Json.Get(cfg, "remote");
  IF Json.Kind(v) = 3 THEN
    remote := Json.Str(v, ok)
  END;
  IF (Token(remote) # "") & Strings.HasPrefix(remote, "http://")
    THEN
    Vstore.PrintLn(Vcol.Cat("Warning: sending token over ",
      "plain HTTP (use https:// or --cert on server)."))
  END
END WarnInsecureHttp;

PROCEDURE StripWinDomain(name: STRING): STRING;

  VAR
    pos: INTEGER;
    res: STRING;

BEGIN
  res := name;
  IF Os.Goos() = "windows" THEN
    pos := Strings.FindLast(name, 5CX);
    IF pos >= 0 THEN
      res := Strings.Slice(name, pos + 1, LEN(name))
    END
  END;
  RETURN res
END StripWinDomain;

PROCEDURE GetUser*(): STRING;

  VAR
    cfg, v: Json.Node;
    name: STRING;
    ok: BOOLEAN;

BEGIN
  cfg := LoadConfig();
  name := "";
  v := Json.Get(cfg, "user");
  IF Json.Kind(v) = 3 THEN
    name := Json.Str(v, ok)
  END;
  IF name = "" THEN
    name := Os.Getenv("VCS_USER")
  END;
  IF name = "" THEN
    name := Os.Getenv("LOGNAME")
  END;
  IF name = "" THEN
    name := Os.Getenv("USER")
  END;
  IF name = "" THEN
    name := Os.Getenv("LNAME")
  END;
  IF name = "" THEN
    name := Os.Getenv("USERNAME")
  END;
  IF name = "" THEN
    name := StripWinDomain(Os.User())
  END;
  IF name = "" THEN
    name := "unknown"
  END;
  RETURN name
END GetUser;

END Vcfg.
