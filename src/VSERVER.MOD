MODULE Vserver;

(* Entry point of vcs-server: the options, the start with its
   banner, the graceful stop and the run of --convert. One
   server per storage: it holds <storage>/server.lock and
   keeps its temporary files in a folder of its own, named in
   <storage>/server.run. *)

IMPORT Files, GO, Http, Net, Os, Sapi, Sauth, Sblob, Sconv,
  Signal, Sntfy, Sops, Sopt, Sreq, Sstore, Strings, Sync, Term,
  Time, Vcol, Vsig, Vvalid;

CONST
  HeaderTimeoutMs = 30000;
  (* seconds of silence inside a request body *)
  BodySilence = 60;
  (* rt.ogo has only limits of a whole request *)
  TransferTimeoutMs = 21600000;
  ShutdownMs = 2000;
  LockName = "server.lock";
  RunName = "server.run";
  (* of the private temporary folder *)
  FolderPrefix = "vcs-srv-";
  FolderPattern = "vcs-srv-*";
  (* tries to remove it while a request still ends *)
  RemoveTries = 20;
  RemovePauseMs = 50;
  KeepMs = 3600000;
  (* events of the main thread *)
  StopAsked = 1;
  ServeFailed = 2;

VAR
  events: GO.Chan;
  stopping: Sync.AtomicBool;
  server: Http.Server;
  failure: STRING;
  (* held until the process ends *)
  storageLock: Os.Lock;
  (* the temporary folder, "" before it is made, and the file
     that names it *)
  private, record: STRING;
  (* of KeepPrivate *)
  keepErr: GO.Error;

PROCEDURE PrintLn(s: STRING);

  VAR
    line: STRING;

BEGIN
  line := s + 0AX;
  Os.WriteStdout(line)
END PrintLn;

(* The record stays if the folder does: the next start tries
   again. Windows cannot remove files still open. *)

PROCEDURE DropPrivate;

  VAR
    i: INTEGER;
    err: GO.Error;

BEGIN
  IF private # "" THEN
    i := 0;
    err := Files.RemoveAll(private);
    WHILE (err # NIL) & (i < RemoveTries) DO
      Time.Sleep(RemovePauseMs);
      err := Files.RemoveAll(private);
      INC(i)
    END;
    IF err = NIL THEN
      err := Files.Remove(record)
    END
  END
END DropPrivate;

PROCEDURE Die(msg: STRING);

  VAR
    line: STRING;

BEGIN
  line := "Error: " + msg + 0AX;
  Os.WriteStderr(line);
  DropPrivate;
  Os.Exit(1)
END Die;

PROCEDURE Check(err: GO.Error);
BEGIN
  IF err # NIL THEN
    Die(GO.Text(err))
  END
END Check;

(* The first request stops the server; later ones only report
   the writes still running. *)

PROCEDURE Stop(why: STRING);

  VAR
    nl: STRING;

BEGIN
  IF Sync.SwapBool(stopping, TRUE) THEN
    PrintLn("Still stopping: " + Strings.IntToStr(Sops.
      ActiveWrites()) + " push/gc write(s) in progress...")
  ELSE
    nl := "";
    nl := nl + 0AX;
    PrintLn(nl + why + ": shutting down server gracefully " +
      "(waiting for active file writes)...");
    GO.Send(events, StopAsked)
  END
END Stop;

PROCEDURE OnSignal(name: STRING; code: INTEGER);
BEGIN
  Stop(name)
END OnSignal;

PROCEDURE OnEsc;
BEGIN
  Stop("Esc")
END OnEsc;

(* Http.Start hides an error of serving; this returns it. A
   stop signal ends it with no error. *)

PROCEDURE Serve;

  VAR
    err: GO.Error;

BEGIN
  err := Http.ServeOnSignal(server, 0);
  IF (err # NIL) & ~Sync.LoadBool(stopping) THEN
    failure := GO.Text(err);
    GO.Send(events, ServeFailed)
  END
END Serve;

(* The absolute path, links resolved when it is there; "" is
   the current folder. *)

PROCEDURE Resolve(path: STRING): STRING;

  VAR
    full, real: STRING;
    err: GO.Error;

BEGIN
  IF path = "" THEN
    path := "."
  END;
  full := Files.Abs(path, err);
  Check(err);
  real := Files.EvalSymlinks(full, err);
  IF err = NIL THEN
    full := real
  END;
  RETURN full
END Resolve;

PROCEDURE DefaultManual(): STRING;

  VAR
    exe, res: STRING;
    err: GO.Error;

BEGIN
  res := "";
  exe := Os.Executable(err);
  IF err = NIL THEN
    res := Files.Join(Files.Dir(exe), "MANUAL.md")
  END;
  IF (res = "") OR ~Files.Exists(res) THEN
    res := "MANUAL.md"
  END;
  RETURN res
END DefaultManual;

(* Temporary files that a killed write left in storage. *)

PROCEDURE CleanStaleTemps(storage: STRING);

  VAR
    list: Files.List;
    name: STRING;
    i: INTEGER;
    err: GO.Error;

BEGIN
  list := Files.ListDir(storage, err);
  FOR i := 0 TO Files.Count(list) - 1 DO
    name := Files.EntryName(list, i);
    IF Vvalid.CaseInsensitive() THEN
      name := Strings.Lower(name)
    END;
    IF Strings.HasSuffix(name, ".tmp") & ~Files.EntryIsDir(list,
      i) THEN
      err := Files.Remove(Files.Join(storage, Files.EntryName(
        list, i)))
    END
  END
END CleanStaleTemps;

(* The address this machine uses for the Internet; nothing is
   sent. *)

PROCEDURE LocalIp(): STRING;

  VAR
    c: Net.Conn;
    ip, port: STRING;
    err, cerr: GO.Error;

BEGIN
  ip := "";
  c := Net.Dial("udp", "8.8.8.8:80", 500, err);
  IF err = NIL THEN
    err := Net.SplitHostPort(Net.LocalAddr(c), ip, port);
    cerr := Net.Close(c)
  END;
  IF (err # NIL) OR (ip = "") THEN
    ip := "127.0.0.1"
  END;
  RETURN ip
END LocalIp;

(* HTTP/2 streams would bypass --max-conn. *)

PROCEDURE NoHttp2;

  VAR
    v: STRING;
    err: GO.Error;

BEGIN
  v := Os.Getenv("GODEBUG");
  IF v # "" THEN
    v := v + ","
  END;
  err := Os.Setenv("GODEBUG", v + "http2server=0");
  Check(err)
END NoHttp2;

(* The certificate is loaded first, so a bad one stops before
   the banner. *)

PROCEDURE CheckCert(cert, key: STRING);

  VAR
    l: Net.Listener;
    err: GO.Error;

BEGIN
  l := Net.ListenTLS("127.0.0.1:0", cert, key, err);
  Check(err);
  err := Net.CloseListener(l)
END CheckCert;

(* systemd-tmpfiles removes what lies unchanged in /tmp for
   days: a file made and removed keeps the folder fresh. *)

PROCEDURE KeepPrivate;

  VAR
    f: Files.File;

BEGIN
  WHILE TRUE DO
    Time.Sleep(KeepMs);
    f := Files.TempFile(private, "vcs-keep-*.tmp", keepErr);
    IF keepErr = NIL THEN
      Sblob.DropTemp(f)
    END
  END
END KeepPrivate;

PROCEDURE Address(o: Sopt.Options): STRING;
  RETURN Net.JoinHostPort(o.bind, Strings.IntToStr(o.port))
END Address;

(* The errors of a lock held elsewhere: Windows, then Unix. *)

PROCEDURE LockStorage(storage: STRING);

  VAR
    text: STRING;
    err: GO.Error;

BEGIN
  storageLock := Os.AcquireLock(Files.Join(storage, LockName),
    err);
  IF err # NIL THEN
    text := GO.Text(err);
    IF (Strings.Find(text, "locked a portion", 0) >= 0) OR (
      Strings.Find(text, "resource temporarily unavailable", 0)
      >= 0) THEN
      text := "storage " + storage +
        " is in use by another vcs-server"
    END;
    Die(text)
  END
END LockStorage;

(* A vcs-server.py takes no lock: a busy address stops the
   start before the storage is touched. *)

PROCEDURE ProbeAddress(addr: STRING);

  VAR
    l: Net.Listener;
    err: GO.Error;

BEGIN
  l := Net.Listen("tcp", addr, err);
  Check(err);
  err := Net.CloseListener(l)
END ProbeAddress;

(* The second line of server.run is the storage it was written
   in: a copy of a storage must not remove the folder of the
   original server. *)

PROCEDURE RecordTail(storage: STRING): STRING;

  VAR
    s: STRING;

BEGIN
  s := "";
  s := s + 0AX;
  s := s + storage + 0AX;
  RETURN s
END RecordTail;

(* The folder of a server of this storage that was killed: only
   a real folder with our name and an absolute path is
   removed. *)

PROCEDURE RemoveLeftFolder(storage: STRING);

  VAR
    text, tail, path, full: STRING;
    info: Files.Info;
    err: GO.Error;

BEGIN
  text := Files.ReadText(record, err);
  tail := RecordTail(storage);
  IF (err = NIL) & Strings.HasSuffix(text, tail) THEN
    path := Strings.Slice(text, 0, LEN(text) - LEN(tail));
    full := Files.Abs(path, err);
    IF (err = NIL) & (full = path) & Strings.HasPrefix(Files.Base
      (path), FolderPrefix) & (Files.Lstat(path, info) = NIL) &
      info.IsDir & ~info.IsLink THEN
      err := Files.RemoveAll(path)
    END
  END
END RemoveLeftFolder;

(* Every TempFile("") of the process is made in the private
   folder from now on. *)

PROCEDURE MakePrivate(storage: STRING);

  VAR
    dir, line: STRING;
    err: GO.Error;

BEGIN
  dir := Files.TempDir("", FolderPattern, err);
  Check(err);
  private := Files.Abs(dir, err);
  Check(err);
  err := Os.Setenv("TMP", private);
  Check(err);
  err := Os.Setenv("TEMP", private);
  Check(err);
  err := Os.Setenv("TMPDIR", private);
  Check(err);
  (* Windows ignores the variables for the SYSTEM account *)
  IF Files.Clean(Os.TempDir()) # private THEN
    line := "Warning: temporary files stay in " + Os.TempDir() +
      0AX;
    Os.WriteStderr(line)
  END;
  line := private + RecordTail(storage);
  err := Files.WriteText(record + ".tmp", line);
  Check(err);
  err := Files.Rename(record + ".tmp", record);
  Check(err);
  GO.Spawn(KeepPrivate)
END MakePrivate;

PROCEDURE StoragePath(o: Sopt.Options): STRING;

  VAR
    s: STRING;

BEGIN
  IF o.hasStorage THEN
    s := Resolve(o.storage)
  ELSE
    s := Resolve("server_storage")
  END;
  RETURN s
END StoragePath;

(* The storage is locked: make the private folder, remove
   what killed runs left and undo interrupted writes. *)

PROCEDURE OpenStorage(storage: STRING);

  VAR
    fixed: Vcol.StrList;
    i: INTEGER;
    err: GO.Error;

BEGIN
  record := Files.Join(storage, RunName);
  RemoveLeftFolder(storage);
  MakePrivate(storage);
  CleanStaleTemps(storage);
  fixed := Sstore.RecoverAll(storage, err);
  FOR i := 0 TO Vcol.ListLen(fixed) - 1 DO
    PrintLn("Recovered interrupted write: " + Files.Base(Vcol.
      ListGet(fixed, i)))
  END;
  Check(err)
END OpenStorage;

PROCEDURE Convert(o: Sopt.Options);

  VAR
    storage: STRING;
    code: INTEGER;

BEGIN
  storage := StoragePath(o);
  IF ~Files.IsDir(storage) THEN
    Die("no storage directory " + storage)
  END;
  LockStorage(storage);
  OpenStorage(storage);
  code := Sconv.Run(storage, o.names);
  DropPrivate;
  Os.Exit(code)
END Convert;

PROCEDURE Prepare(o: Sopt.Options): Sreq.Config;

  VAR
    c: Sreq.Config;
    users, problem: STRING;
    err: GO.Error;

BEGIN
  NEW(c);
  c.storage := StoragePath(o);
  err := Files.MakeDirAll(c.storage);
  Check(err);
  c.storage := Resolve(c.storage);
  (* nothing in the storage is touched before these two *)
  LockStorage(c.storage);
  ProbeAddress(Address(o));
  OpenStorage(c.storage);
  IF o.hasManual THEN
    c.manual := Resolve(o.manual)
  ELSE
    c.manual := Resolve(DefaultManual())
  END;
  users := "";
  IF o.hasUsers THEN
    users := Resolve(o.users)
  END;
  c.users := Sauth.NewUsers(users, o.token, problem);
  IF c.users = NIL THEN
    Die("cannot load users file: " + problem)
  END;
  c.authorCheck := ~o.noAuthorCheck;
  c.publicUi := o.publicUi;
  c.maxBody := o.maxBody * 1048576;
  c.maxUnpacked := o.maxUnpacked * 1048576;
  IF o.hasNotify THEN
    c.notify := Sntfy.NewNotifier(Resolve(o.notify))
  ELSE
    c.notify := Sntfy.NewNotifier("")
  END;
  c.scheme := "http";
  IF o.cert # "" THEN
    c.scheme := "https"
  END;
  RETURN c
END Prepare;

PROCEDURE Banner(o: Sopt.Options; c: Sreq.Config; ip: STRING; esc
  : BOOLEAN);

  VAR
    url, access, hint: STRING;

BEGIN
  url := c.scheme + "://" + ip + ":" + Strings.IntToStr(o.port);
  PrintLn("Multi-repo ZIP server is running:");
  PrintLn("  Web UI (Repos):  " + url + "/");
  PrintLn("  Web UI (Manual): " + url + "/manual");
  PrintLn("  Local URL:       " + c.scheme + "://127.0.0.1:" +
    Strings.IntToStr(o.port));
  PrintLn("Storage directory: " + c.storage);
  IF ~Sauth.OpenMode(c.users) THEN
    PrintLn("API Authentication: ENABLED (Bearer token required)"
      );
    IF o.hasUsers THEN
      PrintLn("Users file: " + Files.Clean(o.users))
    END;
    access := "PROTECTED (login: user name + token)";
    IF c.publicUi THEN
      access := "PUBLIC (--public-ui)"
    END;
    PrintLn("Web UI: " + access)
  END;
  IF o.hasNotify THEN
    PrintLn("Notifications: ntfy " + Sntfy.Status(c.notify))
  END;
  IF o.cert # "" THEN
    PrintLn("TLS: ENABLED (" + o.cert + ")")
  END;
  hint := "";
  IF esc THEN
    hint := " or Esc"
  END;
  PrintLn("Press Ctrl+C" + hint + " to stop.")
END Banner;

(* VCS_BODY_SILENCE, 1 to 3600 seconds, else the default: a
   client that stalls longer loses its connection, else a few
   silent ones would use up --max-conn. *)

PROCEDURE SilenceMs(): INTEGER;

  VAR
    n: INTEGER;
    err: GO.Error;

BEGIN
  n := Strings.StrToInt(Os.Getenv("VCS_BODY_SILENCE"), err);
  IF (err # NIL) OR (n < 1) OR (n > 3600) THEN
    n := BodySilence
  END;
  RETURN n * 1000
END SilenceMs;

PROCEDURE Run(o: Sopt.Options);

  VAR
    c: Sreq.Config;
    ip, host, port: STRING;
    event: INTEGER;
    esc, open: BOOLEAN;
    err: GO.Error;

BEGIN
  c := Prepare(o);
  ip := LocalIp();
  c.hostDefault := ip + ":" + Strings.IntToStr(o.port);
  Sreq.Configure(c);
  NoHttp2;
  server := Http.NewServer(Address(o));
  Http.SetHandler(server, Sapi.Handle);
  Http.SetMaxConns(server, o.maxConn);
  Http.SetReadHeaderTimeout(server, HeaderTimeoutMs);
  Http.SetReadTimeout(server, TransferTimeoutMs);
  Http.SetBodyIdleTimeout(server, SilenceMs());
  Http.SetWriteTimeout(server, TransferTimeoutMs);
  IF o.cert # "" THEN
    CheckCert(o.cert, o.key);
    Http.SetTLS(server, o.cert, o.key)
  END;
  err := Http.Start(server);
  Check(err);
  IF o.port = 0 THEN
    err := Net.SplitHostPort(Http.Addr(server), host, port);
    c.hostDefault := ip + ":" + port
  END;
  Vsig.Watch(OnSignal);
  (* ServeOnSignal would stop on a SIGINT ignored at start *)
  IF ~Signal.Ignored(Signal.Int()) THEN
    GO.Spawn(Serve)
  END;
  esc := Term.WatchEsc(OnEsc);
  Banner(o, c, ip, esc);
  open := GO.Receive(events, event);
  IF event = ServeFailed THEN
    Term.StopEsc;
    Die(failure)
  END;
  Sops.DrainWrites;
  (* answers that are ready still leave *)
  err := Http.Shutdown(server, ShutdownMs);
  Sreq.CloseTemps;
  DropPrivate;
  CleanStaleTemps(c.storage);
  Term.StopEsc;
  PrintLn("Server stopped cleanly.")
END Run;

PROCEDURE Main;

  VAR
    o: Sopt.Options;
    token, digest: STRING;
    err: GO.Error;

BEGIN
  o := Sopt.Parse();
  IF o.genToken THEN
    Sauth.GenToken(token, digest, err);
    Check(err);
    PrintLn("token:        " + token);
    PrintLn("token_sha256: " + digest)
  ELSIF o.convert THEN
    Convert(o)
  ELSE
    IF (o.cert = "") # (o.key = "") THEN
      Sopt.Fail("--cert and --key must be given together")
    END;
    Run(o)
  END
END Main;

BEGIN
  GO.Open(events, 2);
  stopping := Sync.NewAtomicBool(FALSE);
  private := "";
  Main
END Vserver.
