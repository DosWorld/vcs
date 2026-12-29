MODULE Sapi;

(* The routes of the server and their handlers: the web
   pages, then the API of the client. The statuses and texts
   are those of vcs-server.py. No answer is sent while a
   repository lock is held. *)

IMPORT Files, GO, Http, Json, Sblob, Sidx, Sntfy, Sops, Sreq,
  Spiece, Srepo, Sstore, Strings, Sweb, Vcol, Vvalid;

CONST
  (* JSON bodies: negotiation, fetch and gc *)
  (* bytes of a JSON body; a client sends up to 100000 names,
     7 MB *)
  JsonMax = 16777216;
  (* routes of GET *)
  Other = 0;
  Index = 1;
  Manual = 2;
  RepoP = 3;
  BlobP = 4;
  CommitP = 5;
  HistoryP = 6;
  SnapshotP = 7;
  (* ---- web pages ---- *)

PROCEDURE Route(x: Sreq.Request): INTEGER;

  VAR
    first: STRING;
    n, res: INTEGER;

BEGIN
  first := Sreq.Part(x, 0);
  n := Vcol.ListLen(x.parts);
  res := Other;
  IF n = 0 THEN
    res := Index
  ELSIF (n = 1) & (first = "manual") THEN
    res := Manual
  ELSIF (n = 2) & (first = "repo") THEN
    res := RepoP
  ELSIF (n = 2) & (first = "blob") THEN
    res := BlobP
  ELSIF (n = 3) & (first = "commit") THEN
    res := CommitP
  ELSIF (n = 2) & (first = "history") THEN
    res := HistoryP
  ELSIF (n = 2) & (first = "snapshot") THEN
    res := SnapshotP
  END;
  RETURN res
END Route;

(* The scheme and host the request was sent to. *)

PROCEDURE Base(x: Sreq.Request): STRING;

  VAR
    host: STRING;

BEGIN
  host := Http.ReqHost(x.r);
  IF host = "" THEN
    host := Sreq.cfg.hostDefault
  END;
  RETURN Sreq.cfg.scheme + "://" + host
END Base;

PROCEDURE Snapshot(x: Sreq.Request; repo: STRING);

  VAR
    t: Sreq.Temp;
    name, notFound: STRING;
    err: GO.Error;

BEGIN
  name := Sweb.Snapshot(Sreq.cfg.storage, repo, notFound, err);
  IF err # NIL THEN
    Sreq.Broken(x, err)
  ELSIF notFound # "" THEN
    Sreq.Fail(x, 404, notFound)
  ELSE
    t := Sreq.AdoptTemp(name);
    Sreq.SendFile(x, t, "application/zip", repo + "-snapshot.zip"
      , FALSE);
    Sreq.DropTemp(t)
  END
END Snapshot;

PROCEDURE Page(x: Sreq.Request; route: INTEGER);

  VAR
    storage, repo, path, num, page, notFound: STRING;
    n: INTEGER;
    err: GO.Error;

BEGIN
  storage := Sreq.cfg.storage;
  repo := Sreq.Part(x, 1);
  notFound := "";
  err := NIL;
  page := "";
  n := Sreq.Query(x, "path", path);
  IF (repo # "") & ~Vvalid.IsSafeRepoName(repo) THEN
    Sreq.Fail(x, 400, "Invalid repository name")
  ELSIF route = SnapshotP THEN
    Snapshot(x, repo)
  ELSE
    IF route = Index THEN
      page := Sweb.IndexPage(storage, Base(x), err)
    ELSIF route = Manual THEN
      page := Sweb.ManualPage(Sreq.cfg.manual, err)
    ELSIF route = RepoP THEN
      page := Sweb.RepoPage(storage, repo, path, Base(x),
        notFound, err)
    ELSIF route = BlobP THEN
      page := Sweb.BlobPage(storage, repo, path, notFound, err)
    ELSIF route = CommitP THEN
      page := Sweb.CommitPage(storage, repo, Sreq.Part(x, 2),
        notFound, err)
    ELSE
      IF Sreq.Query(x, "page", num) = 0 THEN
        num := "1"
      END;
      page := Sweb.HistoryPage(storage, repo, path, num, notFound
        , err)
    END;
    IF err # NIL THEN
      Sreq.Broken(x, err)
    ELSIF notFound # "" THEN
      Sreq.Fail(x, 404, notFound)
    ELSE
      Sreq.SendHtml(x, page)
    END
  END
END Page;

(* ---- API: GET ---- *)

PROCEDURE ShortHead(name: STRING; VAR err: GO.Error): STRING;

  VAR
    lock: Sops.RepoLock;
    a: Sops.Archive;
    head: STRING;

BEGIN
  head := "";
  lock := Sops.LockRead(name);
  Sops.Acquire(Sreq.ZipPath(name), a, err);
  IF a # NIL THEN
    head := Vvalid.CutRunes(a.head, 8);
    Sops.Release(a)
  END;
  Sops.UnlockRead(lock);
  IF Sidx.IsBadZip(err) THEN
    head := "damaged";
    err := NIL
  ELSIF head = "" THEN
    head := "empty"
  END;
  RETURN head
END ShortHead;

PROCEDURE Repos(x: Sreq.Request);

  VAR
    found: Vcol.Map;
    keys: Vcol.StrList;
    res, list, item: Json.Node;
    file, name, head: STRING;
    i: INTEGER;
    err: GO.Error;

BEGIN
  list := Json.NewArr();
  found := Srepo.Archives(Sreq.cfg.storage, err);
  IF err = NIL THEN
    keys := Vcol.SortedKeys(found);
    i := 0;
    WHILE (err = NIL) & (i < Vcol.ListLen(keys)) DO
      file := Vcol.GetOr(found, Vcol.ListGet(keys, i), "");
      name := Strings.Slice(file, 0, LEN(file) - 4);
      head := ShortHead(name, err);
      item := Json.NewObj();
      Json.SetStr(item, "name", name);
      Json.SetStr(item, "head", head);
      Json.Add(list, item);
      INC(i)
    END
  END;
  IF err # NIL THEN
    Sreq.Internal(x, GO.Text(err))
  ELSE
    res := Json.NewObj();
    Json.Set(res, "repos", list);
    Sreq.SendJson(x, res)
  END
END Repos;

PROCEDURE StrArray(list: Vcol.StrList): Json.Node;

  VAR
    arr: Json.Node;
    i: INTEGER;

BEGIN
  arr := Json.NewArr();
  FOR i := 0 TO Vcol.ListLen(list) - 1 DO
    Json.Add(arr, Json.NewStr(Vcol.ListGet(list, i)))
  END;
  RETURN arr
END StrArray;

(* objects=0 (and only that) leaves the list out. *)

PROCEDURE Info(x: Sreq.Request; repo: STRING);

  VAR
    lock: Sops.RepoLock;
    a: Sops.Archive;
    res: Json.Node;
    path, head, value: STRING;
    names: Vcol.StrList;
    there, full: BOOLEAN;
    err: GO.Error;

BEGIN
  path := Sreq.ZipPath(repo);
  full := (Sreq.Query(x, "objects", value) # 1) OR (value # "0");
  head := "";
  names := Vcol.NewList();
  a := NIL;
  err := NIL;
  lock := Sops.LockRead(repo);
  there := Files.Exists(path);
  IF there THEN
    Sops.Acquire(path, a, err)
  END;
  IF a # NIL THEN
    head := a.head;
    IF full THEN
      names := Sops.ObjectNames(a.z)
    END;
    Sops.Release(a)
  END;
  Sops.UnlockRead(lock);
  IF Srepo.NotZip(err) OR (err # NIL) & Files.IsDir(path) THEN
    Sreq.Damaged(x, repo)
  ELSIF err # NIL THEN
    Sreq.Broken(x, err)
  ELSE
    res := Json.NewObj();
    Json.SetStr(res, "head", head);
    IF full OR ~there THEN
      Json.Set(res, "objects", StrArray(names))
    END;
    Sreq.SendJson(x, res)
  END
END Info;

(* The stored form of the object sha, copied under the lock
   and sent without it. *)

PROCEDURE Object(x: Sreq.Request; repo, sha: STRING);

  VAR
    lock: Sops.RepoLock;
    a: Sops.Archive;
    t: Sreq.Temp;
    found, stopped: BOOLEAN;
    err: GO.Error;

BEGIN
  t := NIL;
  found := FALSE;
  lock := Sops.LockRead(repo);
  Sops.Acquire(Sreq.ZipPath(repo), a, err);
  IF a # NIL THEN
    found := Sidx.Has(a.z, Sidx.Prefix + sha);
    IF found THEN
      t := Sreq.NewTemp(err);
      IF err = NIL THEN
        err := Sblob.ObjectToFile(a.z, sha, t.f, NIL, stopped)
      END;
      IF err = NIL THEN
        err := Sreq.CloseTemp(t)
      END
    END;
    Sops.Release(a)
  END;
  Sops.UnlockRead(lock);
  IF err # NIL THEN
    Sreq.Broken(x, err)
  ELSIF ~found THEN
    Sreq.Fail(x, 404, "Object not found")
  ELSE
    Sreq.SendFile(x, t, "application/octet-stream", "", TRUE)
  END;
  Sreq.DropTemp(t)
END Object;

PROCEDURE Get(x: Sreq.Request);

  VAR
    route, n: INTEGER;
    public: BOOLEAN;
    repo, op: STRING;

BEGIN
  route := Route(x);
  n := Vcol.ListLen(x.parts);
  public := (route = Index) OR (route = Manual);
  x.ui := ~public & (route # Other);
  repo := Sreq.Part(x, 0);
  op := Sreq.Part(x, 1);
  IF public OR Sreq.cfg.publicUi & x.ui OR Sreq.Auth(x, "read")
    THEN
    IF public OR x.ui THEN
      Page(x, route)
    ELSIF (n = 1) & (repo = "repos") THEN
      Repos(x)
    ELSIF (n < 2) OR ~Vvalid.IsSafeRepoName(repo) THEN
      Sreq.Fail(x, 400, "Invalid repository name")
    ELSIF op = "info" THEN
      Info(x, repo)
    ELSIF (op = "objects") & (n = 3) & Vvalid.IsSha(Sreq.Part(x,
      2)) THEN
      Object(x, repo, Sreq.Part(x, 2))
    ELSE
      Sreq.Fail(x, 404, "Not found")
    END
  END
END Get;

(* ---- API: push ---- *)
(* TRUE unless path is there and is no ZIP at all. *)

PROCEDURE ZipOrAbsent(repo: STRING): BOOLEAN;

  VAR
    lock: Sops.RepoLock;
    path: STRING;
    z: Sidx.Archive;
    res: BOOLEAN;
    err, cerr: GO.Error;

BEGIN
  path := Sreq.ZipPath(repo);
  lock := Sops.LockRead(repo);
  res := ~Files.Exists(path);
  IF ~res & ~Files.IsDir(path) THEN
    z := Sidx.Open(path, err);
    res := ~Srepo.NotZip(err);
    IF err = NIL THEN
      cerr := Sidx.Close(z)
    END
  END;
  Sops.UnlockRead(lock);
  RETURN res
END ZipOrAbsent;

(* The pushed pack cannot be read. *)

PROCEDURE BadPack(x: Sreq.Request; repo: STRING; err: GO.Error);
BEGIN
  IF ~Sidx.IsBadZip(err) THEN
    Sreq.Internal(x, GO.Text(err))
  ELSIF ZipOrAbsent(repo) THEN
    Sreq.Fail(x, 400, "Push body is not a ZIP")
  ELSE
    Sreq.Damaged(x, repo)
  END
END BadPack;

(* Append the objects of p and set HEAD; the repository write
   lock is held. The result is 0, else the status of msg. *)

PROCEDURE Update(x: Sreq.Request; repo: STRING; p: Sops.Pack;
  objectsOnly, force: BOOLEAN; VAR head, msg: STRING; VAR count:
  INTEGER; VAR job: Sntfy.Job; VAR err: GO.Error): INTEGER;

  VAR
    a: Sops.Archive;
    ctx: Sops.PackCtx;
    fresh: Vcol.StrList;
    sl: Sstore.SourceList;
    path, oldHead: STRING;
    status, i: INTEGER;

BEGIN
  status := 0;
  msg := "";
  count := 0;
  job := NIL;
  fresh := NIL;
  oldHead := "";
  path := Sreq.ZipPath(repo);
  Sops.Acquire(path, a, err);
  IF err = NIL THEN
    IF a # NIL THEN
      oldHead := a.head
    END;
    ctx := Sops.NewPackCtx(p, a);
    IF objectsOnly THEN
      head := oldHead
    ELSE
      status := Sops.CheckPush(ctx, head, oldHead, force, x.user
        , x.role, Sreq.cfg.authorCheck, msg)
    END;
    IF status = 0 THEN
      fresh := Sops.Fresh(p, a);
      count := Vcol.ListLen(fresh);
      IF head # oldHead THEN
        job := Sntfy.Prepare(Sreq.cfg.notify, ctx, Sops.PackGet,
          repo, x.user, head, oldHead, force)
      END
    END;
    Sops.Release(a)
  END;
  IF (err = NIL) & (status = 0) THEN
    (* release before appending *)
    Sops.DropArchive(path);
    IF (count > 0) OR (head # oldHead) THEN
      sl := Sstore.NewSources();
      FOR i := 0 TO count - 1 DO
        Sops.AddSource(p, Vcol.ListGet(fresh, i), sl)
      END;
      err := Sstore.Append(path, sl, head)
    END
  END;
  RETURN status
END Update;

PROCEDURE Store(x: Sreq.Request; repo: STRING; p: Sops.Pack; head
  : STRING; objectsOnly, force: BOOLEAN);

  VAR
    lock: Sops.RepoLock;
    job: Sntfy.Job;
    res: Json.Node;
    msg: STRING;
    status, count: INTEGER;
    err: GO.Error;

BEGIN
  IF ~Sops.LockWrite(repo, lock) THEN
    Sreq.Fail(x, 503, "Server is shutting down")
  ELSE
    status := Update(x, repo, p, objectsOnly, force, head, msg,
      count, job, err);
    Sops.UnlockWrite(lock);
    IF Sidx.IsBadZip(err) THEN
      Sreq.Damaged(x, repo)
    ELSIF err # NIL THEN
      Sreq.Internal(x, GO.Text(err))
    ELSIF status # 0 THEN
      Sreq.Fail(x, status, msg)
    ELSE
      (* after a successful append *)
      Sntfy.Send(job);
      res := Json.NewObj();
      Json.SetInt(res, "uploaded", count);
      Json.SetStr(res, "head", head);
      Sreq.SendJson(x, res)
    END
  END
END Store;

(* Check the pack of size bytes by blocks, then store it. *)

PROCEDURE CheckPack(x: Sreq.Request; repo: STRING; p: Sops.Pack;
  size: INTEGER; objectsOnly, force: BOOLEAN);

  VAR
    b: Vvalid.Budget;
    problem, bad, head: STRING;
    tooLarge: BOOLEAN;
    err: GO.Error;

BEGIN
  problem := Sops.PackProblem(p, size);
  IF problem # "" THEN
    Sreq.Fail(x, 413, problem)
  ELSE
    Vvalid.BudgetInit(b, Sreq.cfg.maxUnpacked);
    Sops.CheckObjects(p, b, bad, tooLarge, err);
    IF err # NIL THEN
      BadPack(x, repo, err)
    ELSIF tooLarge THEN
      Sreq.Fail(x, 413, "Objects unpack to more than " + Strings.
        IntToStr(Sreq.cfg.maxUnpacked DIV 1048576) + " MB")
    ELSIF bad # "" THEN
      Sreq.Fail(x, 400, "Invalid object '" + bad +
        "': bad name or hash")
    ELSE
      problem := Sops.PackHead(p, head, err);
      IF err # NIL THEN
        BadPack(x, repo, err)
      ELSIF problem # "" THEN
        Sreq.Fail(x, 400, problem)
      ELSE
        Store(x, repo, p, head, objectsOnly, force)
      END
    END
  END
END CheckPack;

(* objectsOnly: store objects, keep HEAD (big pushes come in
   several packs, HEAD in the last). *)

PROCEDURE Push(x: Sreq.Request; repo: STRING; body: Sreq.Temp;
  size: INTEGER; objectsOnly: BOOLEAN);

  VAR
    p: Sops.Pack;
    value: STRING;
    n: INTEGER;
    force: BOOLEAN;
    err: GO.Error;

BEGIN
  n := Sreq.Query(x, "force", value);
  value := Strings.Lower(value);
  force := (value = "1") OR (value = "true") OR (value = "yes")
    OR (value = "on");
  p := Sops.OpenPack(body.name, err);
  IF err # NIL THEN
    BadPack(x, repo, err)
  ELSE
    CheckPack(x, repo, p, size, objectsOnly, force);
    Sops.ClosePack(p)
  END
END Push;

(* ---- API: JSON requests ---- *)
(* More values than names of objects can give: a node takes 50
   times the memory of the shortest value. *)

PROCEDURE TooDense(text: STRING): BOOLEAN;

  VAR
    i, n: INTEGER;

BEGIN
  n := 0;
  FOR i := 0 TO LEN(text) - 1 DO
    IF (text[i] = ",") OR (text[i] = "[") OR (text[i] = "{") THEN
      INC(n)
    END
  END;
  RETURN n > LEN(text) DIV 32 + 64
END TooDense;

(* The body as a JSON object, {} if empty; NIL: 400 sent. *)

PROCEDURE Payload(x: Sreq.Request; body: Sreq.Temp): Json.Node;

  VAR
    res: Json.Node;
    text: STRING;
    err, jerr: GO.Error;

BEGIN
  res := NIL;
  text := Files.ReadText(body.name, err);
  IF err # NIL THEN
    Sreq.Internal(x, GO.Text(err))
  ELSE
    IF text = "" THEN
      res := Json.NewObj()
    ELSIF Strings.ValidUtf8(text) & ~TooDense(text) THEN
      res := Json.Parse(text, jerr);
      IF (jerr # NIL) OR (Json.Kind(res) # 5) THEN
        res := NIL
      END
    END;
    IF res = NIL THEN
      Sreq.Fail(x, 400, "Body must be a JSON object")
    END
  END;
  RETURN res
END Payload;

(* payload[key], a list of strings; NIL: 400 sent. *)

PROCEDURE StrList(x: Sreq.Request; payload: Json.Node; key:
  STRING): Vcol.StrList;

  VAR
    res: Vcol.StrList;
    v: Json.Node;
    s: STRING;
    i: INTEGER;
    ok: BOOLEAN;

BEGIN
  res := Vcol.NewList();
  IF Json.Has(payload, key) THEN
    v := Json.Get(payload, key);
    ok := Json.Kind(v) = 4;
    i := 0;
    WHILE ok & (i < Json.Len(v)) DO
      s := Json.Str(Json.At(v, i), ok);
      Vcol.ListAdd(res, s);
      INC(i)
    END;
    IF ~ok THEN
      Sreq.Fail(x, 400, "'" + key + "' must be a list of strings"
        );
      res := NIL
    END
  END;
  RETURN res
END StrList;

(* missing: which of names the repository lacks. since:
   objects of the commits from payload["head"] back to the
   first one in names. *)

PROCEDURE Negotiate(x: Sreq.Request; repo, op: STRING; payload:
  Json.Node; names: Vcol.StrList);

  VAR
    lock: Sops.RepoLock;
    a: Sops.Archive;
    out: Vcol.StrList;
    res, v: Json.Node;
    head: STRING;
    ok: BOOLEAN;
    err, serr: GO.Error;

BEGIN
  head := "";
  ok := TRUE;
  IF Json.Has(payload, "head") THEN
    v := Json.Get(payload, "head");
    head := Json.Str(v, ok)
  END;
  out := Vcol.NewList();
  serr := NIL;
  lock := Sops.LockRead(repo);
  Sops.Acquire(Sreq.ZipPath(repo), a, err);
  IF err = NIL THEN
    IF op = "missing" THEN
      out := Sops.Missing(a, names)
    ELSIF ok THEN
      out := Sops.Since(a, head, names, serr)
    END;
    Sops.Release(a)
  END;
  Sops.UnlockRead(lock);
  IF err = NIL THEN
    err := serr
  END;
  IF err # NIL THEN
    Sreq.Broken(x, err)
  ELSE
    res := Json.NewObj();
    IF op = "missing" THEN
      Json.Set(res, "missing", StrArray(out))
    ELSE
      Json.Set(res, "objects", StrArray(out))
    END;
    Sreq.SendJson(x, res)
  END
END Negotiate;

(* A ZIP of the stored objects among names, built under the
   lock and sent without it. *)

PROCEDURE Fetch(x: Sreq.Request; repo: STRING; names: Vcol.
  StrList);

  VAR
    lock: Sops.RepoLock;
    a: Sops.Archive;
    t: Sreq.Temp;
    sl: Sstore.SourceList;
    seen: Vcol.Map;
    sha: STRING;
    i: INTEGER;
    err: GO.Error;

BEGIN
  seen := Vcol.NewMap();
  sl := Sstore.NewSources();
  Sstore.AsPack(sl);
  a := NIL;
  t := Sreq.NewTemp(err);
  IF err = NIL THEN
    err := Sreq.CloseTemp(t)
  END;
  lock := Sops.LockRead(repo);
  IF err = NIL THEN
    Sops.Acquire(Sreq.ZipPath(repo), a, err)
  END;
  IF a # NIL THEN
    FOR i := 0 TO Vcol.ListLen(names) - 1 DO
      sha := Vcol.ListGet(names, i);
      IF ~Vcol.Has(seen, sha) & Sidx.Has(a.z, Sidx.Prefix + sha)
        THEN
        Vcol.PutSet(seen, sha);
        Sstore.AddFromArchive(sl, sha, a.z)
      END
    END
  END;
  IF err = NIL THEN
    err := Sstore.Rewrite(t.name, sl, "")
  END;
  Sops.Release(a);
  Sops.UnlockRead(lock);
  IF err # NIL THEN
    Sreq.Broken(x, err)
  ELSE
    Sreq.SendFile(x, t, "application/zip", "", FALSE)
  END;
  Sreq.DropTemp(t)
END Fetch;

(* The number "keep" of payload, 0 without one; FALSE: it is
   not an integer >= 0. *)

PROCEDURE Keep(payload: Json.Node; VAR keep: INTEGER): BOOLEAN;

  VAR
    s: STRING;
    i: INTEGER;
    ok, zero: BOOLEAN;
    err: GO.Error;

BEGIN
  keep := 0;
  ok := TRUE;
  IF Json.Has(payload, "keep") THEN
    s := Json.Raw(Json.Get(payload, "keep"), ok);
    ok := ok & (Json.Kind(Json.Get(payload, "keep")) = 2) & (s #
      "");
    zero := TRUE;
    i := 0;
    WHILE ok & (i < LEN(s)) DO
      ok := (s[i] >= "0") & (s[i] <= "9") OR (i = 0) & (s[i] =
        "-");
      zero := zero & ((s[i] = "0") OR (s[i] = "-"));
      INC(i)
    END;
    ok := ok & (zero OR (s[0] # "-"));
    IF ok THEN
      keep := Strings.StrToInt(s, err);
      (* beyond the integer range: more than any history *)
      IF err # NIL THEN
        keep := 9223372036854775807
      END
    END
  END;
  RETURN ok
END Keep;

PROCEDURE Gc(x: Sreq.Request; repo: STRING; payload: Json.Node);

  VAR
    lock: Sops.RepoLock;
    res: Json.Node;
    head: STRING;
    keep, removed, kept: INTEGER;
    err: GO.Error;

BEGIN
  IF ~Keep(payload, keep) THEN
    Sreq.Fail(x, 400, "'keep' must be an integer >= 0")
  ELSIF ~Sops.LockWrite(repo, lock) THEN
    Sreq.Fail(x, 503, "Server is shutting down")
  ELSE
    err := Sops.CollectGarbage(Sreq.ZipPath(repo), keep, removed
      , kept, head);
    Sops.UnlockWrite(lock);
    IF err # NIL THEN
      Sreq.Broken(x, err)
    ELSE
      res := Json.NewObj();
      Json.SetInt(res, "removed", removed);
      Json.SetInt(res, "kept", kept);
      Json.SetStr(res, "head", head);
      Sreq.SendJson(x, res)
    END
  END
END Gc;

PROCEDURE JsonRequest(x: Sreq.Request; repo, op: STRING; body:
  Sreq.Temp);

  VAR
    payload: Json.Node;
    names: Vcol.StrList;
    key: STRING;

BEGIN
  payload := Payload(x, body);
  IF payload # NIL THEN
    IF op = "gc" THEN
      Gc(x, repo, payload)
    ELSIF op = "pieces" THEN
      Spiece.Pieces(x, repo, payload)
    ELSIF op = "join" THEN
      Spiece.Join(x, repo, payload)
    ELSE
      key := "objects";
      IF op = "since" THEN
        key := "have"
      END;
      names := StrList(x, payload, key);
      IF names # NIL THEN
        IF op = "fetch" THEN
          Fetch(x, repo, names)
        ELSE
          Negotiate(x, repo, op, payload, names)
        END
      END
    END
  END
END JsonRequest;

PROCEDURE IsPieceOp(op: STRING): BOOLEAN;
  RETURN (op = "pieces") OR (op = "piece") OR (op = "join")
END IsPieceOp;

(* The role a POST operation needs, "" for no operation. *)

PROCEDURE PostRole(op: STRING): STRING;

  VAR
    role: STRING;

BEGIN
  role := "";
  IF (op = "push") OR (op = "objects") OR (op = "missing") OR
    IsPieceOp(op) THEN
    role := "write"
  ELSIF (op = "fetch") OR (op = "since") THEN
    role := "read"
  ELSIF op = "gc" THEN
    role := "admin"
  END;
  RETURN role
END PostRole;

(* A POST whose body is read before it is looked at. *)

PROCEDURE BodyRequest(x: Sreq.Request; repo, op: STRING);

  VAR
    body: Sreq.Temp;
    size, limit: INTEGER;
    pack: BOOLEAN;

BEGIN
  pack := (op = "push") OR (op = "objects");
  limit := JsonMax;
  IF pack THEN
    limit := Sreq.cfg.maxBody
  END;
  body := Sreq.ReadBody(x, limit, size);
  IF body # NIL THEN
    IF pack THEN
      Push(x, repo, body, size, op = "objects")
    ELSE
      JsonRequest(x, repo, op, body)
    END;
    Sreq.DropTemp(body)
  END
END BodyRequest;

PROCEDURE Post(x: Sreq.Request);

  VAR
    repo, op, need: STRING;

BEGIN
  repo := Sreq.Part(x, 0);
  op := Sreq.Part(x, 1);
  need := PostRole(op);
  IF Http.ReqHeader(x.r, "Origin") # "" THEN
    (* only browsers send it: a page of another site must not
       write to a server without tokens *)
    Sreq.Fail(x, 403, "Requests of web pages are not allowed")
  ELSIF (Vcol.ListLen(x.parts) < 2) OR ~Vvalid.IsSafeRepoName(
    repo) THEN
    Sreq.Fail(x, 400, "Invalid repository name")
  ELSIF need = "" THEN
    Sreq.Fail(x, 404, "Not found")
  ELSIF Sreq.Auth(x, need) THEN
    IF op = "piece" THEN
      (* it reads its body itself *)
      Spiece.Piece(x, repo)
    ELSE
      BodyRequest(x, repo, op)
    END
  END
END Post;

(* The handler of every request. Python closes each
   connection too: an idle one would use up --max-conn. *)

PROCEDURE Handle*(r: Http.InReq; w: Http.OutResp);

  VAR
    x: Sreq.Request;
    method: STRING;

BEGIN
  Http.RespHeader(w, "Connection", "close");
  x := Sreq.NewRequest(r, w);
  method := Http.ReqMethod(r);
  IF method = "GET" THEN
    Get(x)
  ELSIF method = "POST" THEN
    Post(x)
  ELSE
    Sreq.Fail(x, 501, "Unsupported method ('" + method + "')")
  END
END Handle;

END Sapi.
