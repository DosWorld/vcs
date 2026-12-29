MODULE Srepo;

(* The repositories as the web pages of the server read them:
   the open archive under its read lock, the summary of HEAD
   for a repository page and for the dashboard, blob sizes and
   the files of a snapshot. All procedures may run in
   parallel. *)

IMPORT Arc, Files, GO, Json, Os, Sblob, Shidx, Shist, Sidx, Sops
  , Spage, Strings, Vcol, Vvalid;

CONST
  (* commits listed on the repository page *)
  Recent* = 20;
  SizeCacheMax = 100000;

TYPE
  (* a repository under its read lock *)
  Repo* = RECORD
    path*: STRING;
    lock: Sops.RepoLock;
    a*: Sops.Archive
  END;

VAR
  (* guards the two caches; their values never change *)
  mu: GO.Mutex;
  (* blob hash -> unpacked size *)
  sizes: Json.Node;
  (* key of an archive -> stamp and dashboard summary *)
  summaries: Json.Node;
  dash: STRING;
  (* ---- repositories ---- *)

PROCEDURE NotZip*(err: GO.Error): BOOLEAN;
  RETURN Sidx.IsBadZip(err) & Strings.Contains(GO.Text(err),
    "not a zip file")
END NotZip;

(* Lock the repository and open its archive; end with
   CloseRepo. FALSE: nothing is held, notFound or err says
   why. *)

PROCEDURE OpenRepo*(storage, name: STRING; VAR r: Repo; VAR
  notFound: STRING; VAR err: GO.Error): BOOLEAN;

  VAR
    ok: BOOLEAN;

BEGIN
  notFound := "";
  err := NIL;
  ok := FALSE;
  r.a := NIL;
  IF Vvalid.IsSafeRepoName(name) THEN
    r.path := Files.Join(storage, name + ".zip");
    r.lock := Sops.LockRead(name);
    IF ~Files.IsDir(r.path) THEN
      Sops.Acquire(r.path, r.a, err)
    END;
    ok := r.a # NIL;
    IF ~ok THEN
      Sops.UnlockRead(r.lock);
      IF NotZip(err) OR Vvalid.NotExist(err) THEN
        err := NIL
      END
    END
  END;
  IF ~ok & (err = NIL) THEN
    notFound := "Repository not found"
  END;
  RETURN ok
END OpenRepo;

PROCEDURE CloseRepo*(VAR r: Repo);
BEGIN
  Sops.Release(r.a);
  Sops.UnlockRead(r.lock)
END CloseRepo;

(* The summary of an archive of size bytes before it is
   read. *)

PROCEDURE NewInfo(name: STRING; size: INTEGER): Json.Node;

  VAR
    info: Json.Node;

BEGIN
  info := Json.NewObj();
  Json.SetStr(info, "name", name);
  Json.SetStr(info, "size_kb", Spage.Tenths(size, 1024));
  Json.SetStr(info, "short_head", "empty");
  Json.SetInt(info, "commit_count", 0);
  Json.SetStr(info, "last_time", dash);
  Json.SetStr(info, "last_msg", "No commits yet");
  RETURN info
END NewInfo;

(* The HEAD commit and the commit count of the open archive z
   into info. full: also the Recent commits, the HEAD tree
   ("tree", path -> blob) and "tree_ok"; the count then comes
   from the history index, else from it only if it is at
   hand. *)

PROCEDURE Walk(z: Sidx.Archive; path: STRING; full: BOOLEAN; info
  : Json.Node; VAR err: GO.Error);

  VAR
    ctx: Shist.ArchCtx;
    list, nd: Shist.CommitList;
    commits, tree: Json.Node;
    head, treeSha: STRING;
    known, count, limit: INTEGER;
    ok: BOOLEAN;

BEGIN
  head := Sidx.ReadHead(z, err);
  known := -1;
  IF (err = NIL) & (head # "") THEN
    Json.SetStr(info, "head", head);
    Json.SetStr(info, "short_head", Vvalid.CutRunes(head, 8));
    IF full THEN
      known := Shidx.RepoCount(path, z, head, err)
    ELSIF Shidx.CountOf(path, head, count) THEN
      known := count
    END
  END;
  IF err = NIL THEN
    ctx := Shist.NewArchCtx(z);
    limit := 0;
    IF known >= 0 THEN
      limit := Recent
    END;
    list := Shist.History(ctx, Shist.ArchGet, head, limit);
    treeSha := "";
    IF list # NIL THEN
      treeSha := list.c.tree;
      Json.SetStr(info, "last_msg", list.c.message);
      IF list.c.dated THEN
        Json.SetStr(info, "last_time", list.c.timestamp)
      END
    ELSIF head # "" THEN
      Json.SetStr(info, "last_msg", "Corrupted commit object")
    END;
    commits := Json.NewArr();
    count := 0;
    nd := list;
    WHILE nd # NIL DO
      IF count < Recent THEN
        Json.Add(commits, Shist.CommitInfoJson(nd.c))
      END;
      INC(count);
      nd := nd.next
    END;
    IF (count > 0) & (known >= 0) THEN
      count := known
    END;
    Json.SetInt(info, "commit_count", count);
    IF full THEN
      ok := Shist.ReadTree(ctx, Shist.ArchGet, treeSha, tree);
      IF ~ok THEN
        tree := Json.NewObj()
      END;
      Json.Set(info, "commits", commits);
      Json.Set(info, "tree", tree);
      Json.SetBool(info, "tree_ok", ok OR (head = ""))
    END;
    err := ctx.err
  END
END Walk;

(* The full summary of an open repository, kept with its
   archive. *)

PROCEDURE Details*(VAR r: Repo; name: STRING; VAR err: GO.Error)
  : Json.Node;

  VAR
    info: Json.Node;

BEGIN
  err := NIL;
  info := Sops.MemoGet(r.a, "details");
  IF info = NIL THEN
    info := NewInfo(name, r.a.size);
    Walk(r.a.z, r.path, TRUE, info, err);
    IF err = NIL THEN
      Sops.MemoPut(r.a, "details", info)
    END
  END;
  RETURN info
END Details;

PROCEDURE CachedSummary(key, stamp: STRING): Json.Node;

  VAR
    entry, info: Json.Node;

BEGIN
  info := NIL;
  GO.Lock(mu);
  entry := Json.Get(summaries, key);
  GO.Unlock(mu);
  IF (entry # NIL) & (Spage.Field(entry, "stamp") = stamp) THEN
    info := Json.Get(entry, "info")
  END;
  RETURN info
END CachedSummary;

PROCEDURE KeepSummary(key, stamp: STRING; info: Json.Node);

  VAR
    entry: Json.Node;

BEGIN
  entry := Json.NewObj();
  Json.SetStr(entry, "stamp", stamp);
  Json.Set(entry, "info", info);
  GO.Lock(mu);
  Json.Set(summaries, key, entry);
  GO.Unlock(mu)
END KeepSummary;

(* The dashboard data of the archive path, kept while its time
   and size stay; the archive cache is not used. NIL: the file
   is gone. Call under the repository lock. *)

PROCEDURE Summary*(path, name: STRING): Json.Node;

  VAR
    st: Files.Info;
    z: Sidx.Archive;
    info: Json.Node;
    key, stamp, why: STRING;
    size: INTEGER;
    err, cerr: GO.Error;

BEGIN
  info := NIL;
  stamp := "";
  size := 0;
  err := Files.Stat(path, st);
  IF err = NIL THEN
    key := Shidx.NameKey(path);
    size := st.Size;
    stamp := Strings.IntToStr(st.MtimeNs) + " " + Strings.
      IntToStr(size);
    info := CachedSummary(key, stamp)
  END;
  IF (info = NIL) & (err = NIL) THEN
    info := NewInfo(name, size);
    IF st.IsDir THEN
      err := Sidx.BadZip("a folder")
    ELSE
      z := Sidx.Open(path, err);
      IF err = NIL THEN
        Walk(z, path, FALSE, info, err);
        cerr := Sidx.Close(z)
      END
    END;
    IF err = NIL THEN
      KeepSummary(key, stamp, info)
    END
  END;
  IF Vvalid.NotExist(err) THEN
    info := NIL
  ELSIF err # NIL THEN
    why := "Archive cannot be read";
    IF Sidx.IsBadZip(err) THEN
      why := "Corrupted archive (remove or push --force)"
    END;
    info := NewInfo(name, size);
    Json.SetStr(info, "last_msg", why);
    IF Sidx.IsBadZip(err) THEN
      KeepSummary(key, stamp, info)
    END
  END;
  RETURN info
END Summary;

(* ---- blobs ---- *)
(* The unpacked size of blob, -1 if it cannot be read. A
   deflated entry of the server tells it itself. f: a
   temporary file, made at the first use; err: it cannot be. *)

PROCEDURE BlobSize(z: Sidx.Archive; blob: STRING; VAR f: Files.
  File; VAR err: GO.Error): INTEGER;

  VAR
    node: Json.Node;
    n: INTEGER;
    ok, stopped: BOOLEAN;
    info: Sidx.EntryInfo;
    rerr: GO.Error;

BEGIN
  n := -1;
  err := NIL;
  GO.Lock(mu);
  node := Json.Get(sizes, blob);
  GO.Unlock(mu);
  IF Sidx.FindEntry(z, Sidx.Prefix + blob, info) & info.hasZ THEN
    n := info.fsize
  ELSIF node # NIL THEN
    n := Json.Int(node, ok)
  ELSE
    IF f = NIL THEN
      f := Files.TempFile("", "vcs-size-*.bin", err)
    END;
    IF (err = NIL) & (Sblob.ObjectToFile(z, blob, f, NIL, stopped
      ) = NIL) THEN
      n := Vvalid.UnpackedSize(f, rerr);
      IF rerr # NIL THEN
        n := -1
      ELSE
        GO.Lock(mu);
        IF Json.KeyCount(sizes) >= SizeCacheMax THEN
          sizes := Json.NewObj()
        END;
        Json.SetInt(sizes, blob, n);
        GO.Unlock(mu)
      END
    END
  END;
  RETURN n
END BlobSize;

(* Path -> size of the files. *)

PROCEDURE FileSizes*(z: Sidx.Archive; tree: Json.Node; files:
  Vcol.StrList; VAR err: GO.Error): Vcol.Map;

  VAR
    res: Vcol.Map;
    f: Files.File;
    path: STRING;
    i: INTEGER;

BEGIN
  res := Vcol.NewMap();
  f := NIL;
  err := NIL;
  i := 0;
  WHILE (err = NIL) & (i < Vcol.ListLen(files)) DO
    path := Vcol.ListGet(files, i);
    Vcol.PutInt(res, path, BlobSize(z, Spage.Field(tree, path), f
      , err));
    INC(i)
  END;
  Sblob.DropTemp(f);
  RETURN res
END FileSizes;

(* The archives of storage in the order of the Python server:
   sort key -> file name. *)

PROCEDURE Archives*(storage: STRING; VAR err: GO.Error): Vcol.Map
  ;

  VAR
    res: Vcol.Map;
    list: Files.List;
    name, key: STRING;
    i: INTEGER;

BEGIN
  res := Vcol.NewMap();
  list := Files.ListDir(storage, err);
  IF Vvalid.NotExist(err) THEN
    err := NIL
  END;
  FOR i := 0 TO Files.Count(list) - 1 DO
    name := Files.EntryName(list, i);
    key := name;
    IF Os.Goos() = "windows" THEN
      key := Strings.Lower(name)
    END;
    IF Strings.HasSuffix(key, ".zip") & Vvalid.IsSafeRepoName(
      Strings.Slice(name, 0, LEN(name) - 4)) THEN
      Vcol.Put(res, key, name)
    END
  END;
  RETURN res
END Archives;

(* Add the unpacked blob to w as name, checked against its
   hash. packed, plain: temporary files. *)

PROCEDURE AddEntry(w: Arc.Writer; z: Sidx.Archive; blob, name:
  STRING; packed, plain: Files.File): GO.Error;

  VAR
    corrupted, stopped: BOOLEAN;
    err: GO.Error;

BEGIN
  err := Sblob.Rewind(plain);
  IF err = NIL THEN
    err := Sblob.Unpack(z, blob, packed, plain, NIL, corrupted,
      stopped);
    IF (err = NIL) & corrupted THEN
      err := Sidx.BadZip("object " + blob + " is corrupted")
    END
  END;
  IF err = NIL THEN
    err := Arc.AddFile(w, name, Files.Name(plain), FALSE, 0)
  END;
  RETURN err
END AddEntry;

(* Write the files of tree, under the folder repo, into the ZIP
   file name. *)

PROCEDURE FillZip*(name, repo: STRING; z: Sidx.Archive; tree:
  Json.Node): GO.Error;

  VAR
    w: Arc.Writer;
    packed, plain: Files.File;
    path: STRING;
    i: INTEGER;
    err, cerr: GO.Error;

BEGIN
  packed := NIL;
  plain := NIL;
  w := Arc.Create(name, err);
  IF err = NIL THEN
    packed := Files.TempFile("", "vcs-obj-*.bin", err);
    IF err = NIL THEN
      plain := Files.TempFile("", "vcs-file-*.bin", err)
    END;
    i := 0;
    WHILE (err = NIL) & (i < Json.KeyCount(tree)) DO
      path := Json.KeyAt(tree, i);
      IF Vvalid.IsSafePath(path) THEN
        err := AddEntry(w, z, Spage.Field(tree, path), repo +
          "/" + path, packed, plain)
      END;
      INC(i)
    END;
    cerr := Arc.Close(w);
    IF err = NIL THEN
      err := cerr
    END
  END;
  Sblob.DropTemp(packed);
  Sblob.DropTemp(plain);
  RETURN err
END FillZip;

BEGIN
  sizes := Json.NewObj();
  summaries := Json.NewObj();
  dash := Spage.Dash()
END Srepo.
