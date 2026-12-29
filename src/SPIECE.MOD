MODULE Spiece;

(* Objects uploaded in pieces. A stream is the zlib form of
   one object, named by its SHA-256 and size; its pieces lie
   in <storage>/pieces/<repo>/<stream>-<size>/<n> until they
   are joined or grow old. Bodies and joined streams are
   temporary files in <storage>/pieces, renamed or removed. A
   stream is changed under its own lock (a Sops lock, so a
   stop waits for it); the repository lock is taken inside it,
   only to look into the archive and to append. *)

IMPORT Files, GO, Hash, Http, Json, Os, Sblob, Sidx, Sops, Sreq,
  Sstore, Strings, Time, Vcol, Vvalid;

CONST
  PieceSize* = 8388608;
  Folder = "pieces";
  MaxStreams = 100;
  (* defaults of VCS_PIECES_MAX (bytes), VCS_PIECES_DAYS *)
  TotalMax = 8589934592;
  Days = 7;
  DaysMax = 100000;
  DaySec = 86400;
  SweepSec = 3600;

TYPE
  Stream = RECORD
    repo, sha, name: STRING;
    size, count: INTEGER;
    (* its folder and the key of its lock *)
    dir, key: STRING
  END;

VAR
  root: STRING;
  totalMax, maxAge: INTEGER;
  (* guards lastSweep and the making and removing of folders *)
  mu: GO.Mutex;
  lastSweep: INTEGER;
  (* ---- the folders ---- *)
  (* Windows changes or refuses a name with a trailing dot or
   of a device: "+", which no repository name has, around it. *)

PROCEDURE RepoDir(repo: STRING): STRING;
BEGIN
  IF ~Vvalid.IsSafePath(repo) THEN
    repo := "+" + repo + "+"
  END;
  RETURN Files.Join(root, repo)
END RepoDir;

(* The size in the name "<stream>-<size>" of a folder; FALSE:
   it is no stream. *)

PROCEDURE SizeOf(name: STRING; VAR size: INTEGER): BOOLEAN;
  RETURN (LEN(name) > 65) & (name[64] = "-") & Vvalid.IsSha(
    Strings.Slice(name, 0, 64)) & Sreq.Number(Strings.Slice(name
    , 65, LEN(name)), size)
END SizeOf;

PROCEDURE Entries(dir: STRING): Files.List;

  VAR
    err: GO.Error;

BEGIN
  RETURN Files.ListDir(dir, err)
END Entries;

(* The streams of repoDir into count, their declared sizes
   added to total. *)

PROCEDURE CountRepo(repoDir: STRING; VAR count, total: INTEGER);

  VAR
    list: Files.List;
    i, size: INTEGER;

BEGIN
  count := 0;
  list := Entries(repoDir);
  FOR i := 0 TO Files.Count(list) - 1 DO
    IF Files.EntryIsDir(list, i) & SizeOf(Files.EntryName(list, i
      ), size) THEN
      INC(count);
      total := total + size
    END
  END
END CountRepo;

(* Why the stream s cannot begin, "" if it can. A stream that
   is there has begun. *)

PROCEDURE NoRoom(VAR s: Stream): STRING;

  VAR
    list: Files.List;
    i, count, own, total, sum, free: INTEGER;
    msg: STRING;
    err: GO.Error;

BEGIN
  msg := "";
  IF ~Files.IsDir(s.dir) THEN
    total := 0;
    sum := 0;
    list := Entries(root);
    FOR i := 0 TO Files.Count(list) - 1 DO
      IF Files.EntryIsDir(list, i) THEN
        CountRepo(Files.Join(root, Files.EntryName(list, i)),
          count, total)
      END
    END;
    CountRepo(RepoDir(s.repo), own, sum);
    free := Files.FreeSpace(Sreq.cfg.storage, err);
    IF own >= MaxStreams THEN
      msg := "Too many unfinished uploads of this repository"
    ELSIF s.size > totalMax - total THEN
      msg := "Too much data in unfinished uploads"
    ELSIF (err = NIL) & (s.size > free DIV 3) THEN
      msg := "Not enough free space on the server"
    END
  END;
  RETURN msg
END NoRoom;

PROCEDURE PiecePath(VAR s: Stream; n: INTEGER): STRING;
  RETURN Files.Join(s.dir, Strings.IntToStr(n))
END PiecePath;

PROCEDURE PieceLen(VAR s: Stream; n: INTEGER): INTEGER;

  VAR
    res: INTEGER;

BEGIN
  res := s.size - n * PieceSize;
  IF res > PieceSize THEN
    res := PieceSize
  END;
  RETURN res
END PieceLen;

(* The numbers of the pieces that are whole (have) or are not;
   the stream lock is held, or the answer is a hint. *)

PROCEDURE Numbers(VAR s: Stream; have: BOOLEAN): Json.Node;

  VAR
    arr: Json.Node;
    info: Files.Info;
    n: INTEGER;
    there: BOOLEAN;

BEGIN
  arr := Json.NewArr();
  IF ~have OR Files.IsDir(s.dir) THEN
    FOR n := 0 TO s.count - 1 DO
      there := (Files.Stat(PiecePath(s, n), info) = NIL) & (info.
        Size = PieceLen(s, n));
      IF there = have THEN
        Json.Add(arr, Json.NewInt(n))
      END
    END
  END;
  RETURN arr
END Numbers;

(* Remove the stream; its lock is held, or no request runs. *)

PROCEDURE Remove(dir: STRING);

  VAR
    err: GO.Error;

BEGIN
  GO.Lock(mu);
  err := Files.RemoveAll(dir);
  (* of the repository, if it is empty now *)
  err := Files.Remove(Files.Dir(dir));
  GO.Unlock(mu)
END Remove;

(* ---- age ---- *)

PROCEDURE Stale(dir: STRING): BOOLEAN;

  VAR
    info: Files.Info;

BEGIN
  RETURN (Files.Stat(dir, info) = NIL) & (Time.Unix() - info.
    Mtime > maxAge)
END Stale;

PROCEDURE SweepRepo(repoDir: STRING);

  VAR
    list: Files.List;
    lock: Sops.RepoLock;
    dir: STRING;
    i: INTEGER;

BEGIN
  list := Entries(repoDir);
  FOR i := 0 TO Files.Count(list) - 1 DO
    dir := Files.Join(repoDir, Files.EntryName(list, i));
    IF Stale(dir) & Sops.LockWrite(dir, lock) THEN
      (* again: a join or a piece may have ended meanwhile *)
      IF Stale(dir) THEN
        Remove(dir)
      END;
      Sops.UnlockWrite(lock)
    END
  END
END SweepRepo;

(* Remove the old streams of the storage. *)

PROCEDURE Sweep;

  VAR
    list: Files.List;
    i: INTEGER;

BEGIN
  list := Entries(root);
  FOR i := 0 TO Files.Count(list) - 1 DO
    IF Files.EntryIsDir(list, i) THEN
      SweepRepo(Files.Join(root, Files.EntryName(list, i)))
    END
  END
END Sweep;

(* Pieces arrive: sweep if the last one of them was an hour
   ago. *)

PROCEDURE SweepHourly;

  VAR
    now: INTEGER;
    due: BOOLEAN;

BEGIN
  now := Time.Unix();
  GO.Lock(mu);
  due := now - lastSweep >= SweepSec;
  IF due THEN
    lastSweep := now
  END;
  GO.Unlock(mu);
  IF due THEN
    Sweep
  END
END SweepHourly;

(* The environment variable name, from min on, else def. *)

PROCEDURE Setting(name: STRING; min, def: INTEGER): INTEGER;

  VAR
    n: INTEGER;

BEGIN
  IF ~Sreq.Number(Os.Getenv(name), n) OR (n < min) THEN
    n := def
  END;
  RETURN n
END Setting;

(* At the start of the server, before the first request: what
   a killed one was writing goes, and the old streams. *)

PROCEDURE Start*;

  VAR
    list: Files.List;
    days, i: INTEGER;
    err: GO.Error;

BEGIN
  root := Files.Join(Sreq.cfg.storage, Folder);
  totalMax := Setting("VCS_PIECES_MAX", 0, TotalMax);
  days := Setting("VCS_PIECES_DAYS", 1, Days);
  IF days > DaysMax THEN
    days := DaysMax
  END;
  maxAge := days * DaySec;
  list := Entries(root);
  FOR i := 0 TO Files.Count(list) - 1 DO
    IF ~Files.EntryIsDir(list, i) & Strings.HasSuffix(Files.
      EntryName(list, i), ".tmp") THEN
      err := Files.Remove(Files.Join(root, Files.EntryName(list,
        i)))
    END
  END;
  Sweep
END Start;

(* ---- requests ---- *)
(* Fill s from the values of a request; FALSE: they are bad. *)

PROCEDURE NewStream(repo, sha, name, size: STRING; VAR s: Stream)
  : BOOLEAN;

  VAR
    ok: BOOLEAN;

BEGIN
  s.repo := repo;
  s.sha := sha;
  s.name := name;
  ok := (LEN(sha) = 64) & Vvalid.IsSha(sha) & (LEN(name) = 64) &
    Vvalid.IsSha(name) & Sreq.Number(size, s.size);
  ok := ok & (s.size > 0) & (s.size <= Sreq.cfg.maxBody);
  IF ok THEN
    s.count := (s.size - 1) DIV PieceSize + 1;
    s.dir := Files.Join(RepoDir(repo), name + "-" + Strings.
      IntToStr(s.size));
    s.key := s.dir
  END;
  RETURN ok
END NewStream;

(* The repository has the object. err: it cannot be read. *)

PROCEDURE Stored(VAR s: Stream; VAR err: GO.Error): BOOLEAN;

  VAR
    lock: Sops.RepoLock;
    a: Sops.Archive;
    res: BOOLEAN;

BEGIN
  res := FALSE;
  lock := Sops.LockRead(s.repo);
  Sops.Acquire(Sreq.ZipPath(s.repo), a, err);
  IF a # NIL THEN
    res := Sidx.Has(a.z, Sidx.Prefix + s.sha);
    Sops.Release(a)
  END;
  Sops.UnlockRead(lock);
  RETURN res
END Stored;

PROCEDURE SendFlag(x: Sreq.Request; key: STRING);

  VAR
    res: Json.Node;

BEGIN
  res := Json.NewObj();
  Json.SetBool(res, key, TRUE);
  Sreq.SendJson(x, res)
END SendFlag;

(* The string (or with number the number) payload[key], else
   "". *)

PROCEDURE Field(payload: Json.Node; key: STRING; number: BOOLEAN)
  : STRING;

  VAR
    v: Json.Node;
    s: STRING;
    ok: BOOLEAN;

BEGIN
  s := "";
  IF Json.Has(payload, key) THEN
    v := Json.Get(payload, key);
    IF ~number THEN
      s := Json.Str(v, ok)
    ELSIF Json.Kind(v) = 2 THEN
      s := Json.Raw(v, ok)
    END
  END;
  RETURN s
END Field;

(* The stream a JSON request names; FALSE: 400 sent. *)

PROCEDURE Named(x: Sreq.Request; repo: STRING; payload: Json.Node
  ; VAR s: Stream): BOOLEAN;

  VAR
    ok: BOOLEAN;

BEGIN
  ok := NewStream(repo, Field(payload, "sha", FALSE), Field(
    payload, "stream", FALSE), Field(payload, "size", TRUE), s);
  IF ~ok THEN
    Sreq.Fail(x, 400, "Bad 'sha', 'stream' or 'size'")
  END;
  RETURN ok
END Named;

(* POST /<repo>/pieces: what is there of a stream. *)

PROCEDURE Pieces*(x: Sreq.Request; repo: STRING; payload: Json.
  Node);

  VAR
    s: Stream;
    res: Json.Node;
    msg: STRING;
    there: BOOLEAN;
    err: GO.Error;

BEGIN
  IF Named(x, repo, payload, s) THEN
    there := Stored(s, err);
    msg := "";
    IF (err = NIL) & ~there THEN
      msg := NoRoom(s)
    END;
    IF err # NIL THEN
      Sreq.Broken(x, err)
    ELSIF msg # "" THEN
      Sreq.Fail(x, 507, msg)
    ELSE
      res := Json.NewObj();
      Json.SetBool(res, "stored", there);
      IF ~there THEN
        Json.SetInt(res, "piece", PieceSize);
        Json.Set(res, "have", Numbers(s, TRUE))
      END;
      Sreq.SendJson(x, res)
    END
  END
END Pieces;

(* Put the synced file name in its place as piece n, under the
   stream lock. msg: why the stream cannot begin. *)

PROCEDURE Place(VAR s: Stream; n: INTEGER; name: STRING; VAR msg
  : STRING; VAR err: GO.Error);
BEGIN
  msg := "";
  IF ~Stored(s, err) & (err = NIL) THEN
    GO.Lock(mu);
    msg := NoRoom(s);
    IF msg = "" THEN
      err := Files.MakeDirAll(s.dir);
      IF err = NIL THEN
        err := Sidx.MoveOver(name, PiecePath(s, n))
      END;
      IF err = NIL THEN
        (* the age counts from here *)
        err := Files.SetTime(s.dir, Time.Unix())
      END
    END;
    GO.Unlock(mu)
  END
END Place;

(* The body of a good /piece request into a file, then into
   its place. there: the object is stored, nothing is kept. *)

PROCEDURE Receive(x: Sreq.Request; VAR s: Stream; n: INTEGER;
  there: BOOLEAN);

  VAR
    t: Sreq.Temp;
    lock: Sops.RepoLock;
    dir, msg: STRING;
    size: INTEGER;
    err: GO.Error;

BEGIN
  dir := "";
  err := NIL;
  IF ~there THEN
    dir := root;
    err := Files.MakeDirAll(root)
  END;
  IF err # NIL THEN
    Sreq.WriteFailed(x, Sreq.cfg.storage, PieceSize, err)
  ELSE
    t := Sreq.ReadBodyIn(x, dir, PieceSize, size);
    IF (t # NIL) & there THEN
      SendFlag(x, "ok")
    ELSIF t # NIL THEN
      IF ~Sops.LockWrite(s.key, lock) THEN
        Sreq.Fail(x, 503, "Server is shutting down")
      ELSE
        Place(s, n, t.name, msg, err);
        Sops.UnlockWrite(lock);
        IF err # NIL THEN
          Sreq.WriteFailed(x, root, PieceSize, err)
        ELSIF msg # "" THEN
          Sreq.Fail(x, 507, msg)
        ELSE
          SendFlag(x, "ok")
        END
      END
    END;
    Sreq.DropTemp(t)
  END
END Receive;

(* The only value of key in the query, else "". *)

PROCEDURE One(x: Sreq.Request; key: STRING): STRING;

  VAR
    value: STRING;

BEGIN
  IF Sreq.Query(x, key, value) # 1 THEN
    value := ""
  END;
  RETURN value
END One;

(* POST /<repo>/piece?sha=&stream=&size=&n= *)

PROCEDURE Piece*(x: Sreq.Request; repo: STRING);

  VAR
    s: Stream;
    n, length: INTEGER;
    msg: STRING;
    there, ok: BOOLEAN;
    err: GO.Error;

BEGIN
  SweepHourly;
  ok := NewStream(repo, One(x, "sha"), One(x, "stream"), One(x,
    "size"), s);
  ok := ok & Sreq.Number(One(x, "n"), n) & (n < s.count);
  length := Http.ReqLength(x.r);
  IF ~ok THEN
    Sreq.Fail(x, 400, "Bad 'sha', 'stream', 'size' or 'n'")
  ELSIF length < 0 THEN
    Sreq.Fail(x, 411, "Length Required")
  ELSIF length # PieceLen(s, n) THEN
    Sreq.Fail(x, 400, "Wrong length of the piece")
  ELSE
    there := Stored(s, err);
    msg := "";
    IF (err = NIL) & ~there THEN
      msg := NoRoom(s)
    END;
    IF err # NIL THEN
      Sreq.Broken(x, err)
    ELSIF msg # "" THEN
      Sreq.Fail(x, 507, msg)
    ELSE
      Receive(x, s, n, there)
    END
  END
END Piece;

(* ---- join ---- *)
(* Copy the piece n to f, hashed. *)

PROCEDURE AddPiece(VAR s: Stream; n: INTEGER; f: Files.File; h:
  Hash.Hash; buf: Vcol.IoBuf): GO.Error;

  VAR
    src: Files.File;
    len: INTEGER;
    err, cerr: GO.Error;

BEGIN
  src := Files.Open(PiecePath(s, n), err);
  IF err = NIL THEN
    REPEAT
      Files.ReadBlock(src, buf.b, len, err);
      IF (err = NIL) & (len > 0) THEN
        Hash.Write(h, buf.b, len);
        err := Files.WriteBlock(f, buf.b, len)
      END
    UNTIL (err # NIL) OR (len = 0);
    cerr := Files.Close(src)
  END;
  RETURN err
END AddPiece;

(* The pieces one after another in f; the result is the
   SHA-256 of them. *)

PROCEDURE Concat(VAR s: Stream; f: Files.File; VAR err: GO.Error)
  : STRING;

  VAR
    h: Hash.Hash;
    buf: Vcol.IoBuf;
    n: INTEGER;

BEGIN
  h := Hash.Sha256();
  buf := Vcol.NewBuf();
  err := NIL;
  n := 0;
  WHILE (err = NIL) & (n < s.count) DO
    err := AddPiece(s, n, f, h, buf);
    INC(n)
  END;
  RETURN Hash.SumHex(h)
END Concat;

(* Append the checked stream of the file name, unless the
   object is there by now; HEAD stays. The result is FALSE at
   a stop of the server. *)

PROCEDURE Append(VAR s: Stream; name: STRING; meta: Sblob.Meta;
  VAR err: GO.Error): BOOLEAN;

  VAR
    lock: Sops.RepoLock;
    a: Sops.Archive;
    sl: Sstore.SourceList;
    path, head: STRING;
    there, ok: BOOLEAN;

BEGIN
  ok := Sops.LockWrite(s.repo, lock);
  IF ok THEN
    path := Sreq.ZipPath(s.repo);
    head := "";
    there := FALSE;
    Sops.Acquire(path, a, err);
    IF a # NIL THEN
      head := a.head;
      there := Sidx.Has(a.z, Sidx.Prefix + s.sha);
      Sops.Release(a)
    END;
    IF (err = NIL) & ~there THEN
      Sops.DropArchive(path);
      sl := Sstore.NewSources();
      Sstore.AddFile(sl, s.sha, name, meta);
      err := Sstore.Append(path, sl, head)
    END;
    Sops.UnlockWrite(lock)
  END;
  RETURN ok
END Append;

(* All pieces are there: join, check and store them. The
   result is the status, with its text in msg, or 0 when err
   says what failed. *)

PROCEDURE Assemble(VAR s: Stream; VAR msg: STRING; VAR err: GO.
  Error): INTEGER;

  VAR
    t: Sreq.Temp;
    b: Vvalid.Budget;
    meta: Sblob.Meta;
    digest: STRING;
    status: INTEGER;
    ok, tooLarge: BOOLEAN;

BEGIN
  status := 0;
  t := Sreq.NewTempIn(root, err);
  IF err = NIL THEN
    digest := Concat(s, t.f, err);
    IF (err = NIL) & (digest # s.name) THEN
      status := 400;
      msg := "The pieces do not make the stream"
    ELSIF err = NIL THEN
      Vvalid.BudgetInit(b, Sreq.cfg.maxUnpacked);
      ok := Sblob.Check(s.sha, t.f, b, TRUE, meta, tooLarge, err)
        ;
      IF tooLarge THEN
        status := 413;
        msg := "Objects unpack to more than " + Strings.IntToStr(
          Sreq.cfg.maxUnpacked DIV 1048576) + " MB"
      ELSIF (err = NIL) & ~ok THEN
        status := 400;
        msg := "Invalid object '" + s.sha + "': bad name or hash"
      END
    END;
    (* a stream that cannot be stored is not kept *)
    IF status # 0 THEN
      Remove(s.dir)
    ELSIF err = NIL THEN
      (* the pieces are on the disk, the join need not be *)
      IF ~Append(s, t.name, meta, err) THEN
        status := 503;
        msg := "Server is shutting down"
      ELSIF err = NIL THEN
        status := 200
      END
    END;
    Sreq.DropTemp(t)
  END;
  RETURN status
END Assemble;

(* POST /<repo>/join *)

PROCEDURE Join*(x: Sreq.Request; repo: STRING; payload: Json.Node
  );

  VAR
    s: Stream;
    lock: Sops.RepoLock;
    lacking, res: Json.Node;
    msg: STRING;
    status: INTEGER;
    err: GO.Error;

BEGIN
  IF Named(x, repo, payload, s) THEN
    IF ~Sops.LockWrite(s.key, lock) THEN
      Sreq.Fail(x, 503, "Server is shutting down")
    ELSE
      status := 200;
      lacking := NIL;
      IF ~Stored(s, err) & (err = NIL) THEN
        lacking := Numbers(s, FALSE);
        IF Json.Len(lacking) > 0 THEN
          status := 409
        ELSE
          status := Assemble(s, msg, err)
        END
      END;
      IF (status = 200) & (err = NIL) THEN
        Remove(s.dir)
      END;
      Sops.UnlockWrite(lock);
      IF Sidx.IsBadZip(err) THEN
        Sreq.Damaged(x, repo)
      ELSIF err # NIL THEN
        Sreq.WriteFailed(x, Sreq.cfg.storage, s.size, err)
      ELSIF status = 200 THEN
        SendFlag(x, "stored")
      ELSIF status = 409 THEN
        res := Json.NewObj();
        Json.Set(res, "missing", lacking);
        Sreq.SendJsonAs(x, 409, res)
      ELSE
        Sreq.Fail(x, status, msg)
      END
    END
  END
END Join;

END Spiece.
