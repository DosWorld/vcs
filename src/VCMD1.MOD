MODULE Vcmd1;

(* Setup and remote: init, remote, token, user, repos. *)

IMPORT Files, GO, Json, Os, Strings, Url, Vcfg, Vcol, Vnet,
  Vstore;

PROCEDURE JoinComma(l: Vcol.StrList): STRING;

  VAR
    sb: Strings.Builder;
    i: INTEGER;

BEGIN
  sb := Strings.NewBuilder();
  FOR i := 0 TO Vcol.ListLen(l) - 1 DO
    IF i > 0 THEN
      Strings.Add(sb, ", ")
    END;
    Strings.Add(sb, Vcol.ListGet(l, i))
  END;
  RETURN Strings.Text(sb)
END JoinComma;

PROCEDURE Init*;

  VAR
    newRepo, canRepair: BOOLEAN;
    problem: STRING;
    made: Vcol.StrList;
    err: GO.Error;

BEGIN
  (* a clone makes .myvcs and its marker first *)
  newRepo := ~Files.Exists(Vstore.VcsDir) OR Files.Exists(Vstore.
    CloneFile) & ~Files.IsDir(Vstore.ObjectsDir);
  canRepair := TRUE;
  IF ~newRepo THEN
    problem := Vstore.RepoProblem();
    IF problem = "" THEN
      Vcol.PrintLn("Repository is already initialized.");
      canRepair := FALSE
    ELSIF (Files.Exists(Vstore.VcsDir) & ~Files.IsDir(Vstore.
      VcsDir)) OR (Files.Exists(Vstore.ObjectsDir) & ~Files.IsDir
      (Vstore.ObjectsDir)) OR (Files.Exists(Vstore.TagsDir) & ~
      Files.IsDir(Vstore.TagsDir)) OR (Vstore.GetHead() # "")
      THEN
      Vstore.Fail(problem)
    END
  END;
  IF canRepair THEN
    made := Vcol.NewList();
    IF ~Files.IsDir(Vstore.ObjectsDir) THEN
      err := Files.MakeDirAll(Vstore.ObjectsDir);
      IF err # NIL THEN
        Vstore.Fail("Error: " + Vstore.FormatErr(err))
      END;
      Vcol.ListAdd(made, "objects/")
    END;
    IF ~Files.IsDir(Vstore.TagsDir) THEN
      err := Files.MakeDirAll(Vstore.TagsDir);
      IF err # NIL THEN
        Vstore.Fail("Error: " + Vstore.FormatErr(err))
      END;
      Vcol.ListAdd(made, "tags/")
    END;
    IF ~Files.Exists(Vstore.HeadFile) THEN
      err := Vstore.AtomicWriteText(Vstore.HeadFile, "");
      IF err # NIL THEN
        Vstore.Fail("Error: " + Vstore.FormatErr(err))
      END;
      Vcol.ListAdd(made, "HEAD")
    END;
    IF newRepo THEN
      Vcol.PrintLn("Initialized empty repository in .myvcs/")
    ELSE
      Vcol.PrintLn("Repaired .myvcs (created " + JoinComma(made)
        + ").")
    END
  END
END Init;

PROCEDURE ValidHttpUrl(url: STRING): BOOLEAN;

  VAR
    u: Url.URL;
    err: GO.Error;
    sch: STRING;
    ok: BOOLEAN;

BEGIN
  ok := FALSE;
  u := Url.Parse(url, err);
  IF err = NIL THEN
    sch := Strings.Lower(Url.Scheme(u));
    ok := ((sch = "http") OR (sch = "https")) & (Url.Host(u) # ""
      )
  END;
  RETURN ok
END ValidHttpUrl;

PROCEDURE Remote*(hasUrl: BOOLEAN; url: STRING);

  VAR
    cfg: Json.Node;
    clean: STRING;
    ok: BOOLEAN;

BEGIN
  cfg := Vcfg.LoadConfig();
  IF ~hasUrl THEN
    IF Json.Has(cfg, "remote") THEN
      Vcol.PrintLn(Json.Str(Json.Get(cfg, "remote"), ok))
    ELSE
      Vcol.PrintLn(
        "No remote configured. Use 'vcs remote <url>'.")
    END
  ELSIF ~ValidHttpUrl(url) THEN
    Vstore.Fail("Error: invalid remote URL '" + url +
      "'. Expected http(s)://host[:port]/path.")
  ELSE
    clean := Strings.TrimRight(url, "/");
    Json.SetStr(cfg, "remote", clean);
    Vcfg.SaveConfig(cfg);
    Vcol.PrintLn("Remote set to: " + clean)
  END
END Remote;

PROCEDURE SaveToken*(secret: STRING);

  VAR
    cfg: Json.Node;

BEGIN
  Vcfg.CheckToken(secret);
  cfg := Vcfg.LoadConfig();
  Json.SetStr(cfg, "token", secret);
  Vcfg.SaveConfig(cfg);
  Vcol.PrintLn("Authentication token saved to .myvcs/config.json"
    )
END SaveToken;

PROCEDURE Token*(hasArg: BOOLEAN; secret: STRING; clear: BOOLEAN)
  ;

  VAR
    cfg, v: Json.Node;
    tok: STRING;
    ok: BOOLEAN;

BEGIN
  IF ~clear & hasArg THEN
    SaveToken(secret)
  ELSE
    cfg := Vcfg.LoadConfig();
    IF ~clear THEN
      v := Json.Get(cfg, "token");
      tok := "";
      IF Json.Kind(v) = 3 THEN
        tok := Json.Str(v, ok)
      END;
      IF tok # "" THEN
        Vcol.PrintLn("Token is set.")
      ELSIF Os.Getenv("VCS_TOKEN") # "" THEN
        Vcol.PrintLn(
          "Token is set via VCS_TOKEN environment variable.")
      ELSE
        Vcol.PrintLn("No token configured.")
      END
    ELSE
      Json.Del(cfg, "token");
      Vcfg.SaveConfig(cfg);
      Vcol.PrintLn("Token cleared.")
    END
  END
END Token;

PROCEDURE User*(hasName: BOOLEAN; name: STRING);

  VAR
    cfg: Json.Node;
    clean: STRING;

BEGIN
  IF ~hasName THEN
    Vcol.PrintLn(Vcfg.GetUser())
  ELSE
    cfg := Vcfg.LoadConfig();
    clean := Strings.TrimSpace(name);
    Json.SetStr(cfg, "user", clean);
    Vcfg.SaveConfig(cfg);
    Vcol.PrintLn("Commit author set to: " + clean)
  END
END User;

PROCEDURE Repos*(serverUrl: STRING);

  VAR
    base, body, nm, hd: STRING;
    status, i: INTEGER;
    err, jerr: GO.Error;
    n, arr, item: Json.Node;
    ok, ok1, ok2: BOOLEAN;

BEGIN
  base := Strings.TrimRight(serverUrl, "/");
  Vnet.Get(base + "/repos", 30000, NIL, status, body, err);
  IF err # NIL THEN
    Vstore.Fail("Network error: " + Vnet.NetworkReason(err))
  ELSIF status >= 400 THEN
    Vstore.Fail(Vnet.ServerError(status, body))
  END;
  n := Json.Parse(body, jerr);
  ok := (jerr = NIL) & (Json.Kind(n) = 5);
  IF ok THEN
    arr := Json.Get(n, "repos");
    ok := Json.Kind(arr) = 4;
    i := 0;
    WHILE ok & (i < Json.Len(arr)) DO
      item := Json.At(arr, i);
      IF (Json.Kind(item) # 5) OR (Json.Kind(Json.Get(item,
        "name")) # 3) OR (Json.Kind(Json.Get(item, "head")) # 3)
        THEN
        ok := FALSE
      END;
      INC(i)
    END
  END;
  IF ~ok THEN
    Vstore.Fail(Vcol.Cat("Error: unexpected answer from the ",
      "server (check the URL and token)."))
  END;
  IF Json.Len(arr) = 0 THEN
    Vcol.PrintLn("No repositories found on the server.")
  ELSE
    Vcol.PrintLn("Repositories on server:");
    FOR i := 0 TO Json.Len(arr) - 1 DO
      item := Json.At(arr, i);
      nm := Json.Str(Json.Get(item, "name"), ok1);
      hd := Json.Str(Json.Get(item, "head"), ok2);
      Vcol.PrintLn(Vstore.Plain("  - " + nm + " (HEAD: " + hd +
        ")"))
    END
  END
END Repos;

END Vcmd1.
