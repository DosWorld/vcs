MODULE Vsig;

(* Stop signals (Ctrl+C, SIGTERM, SIGHUP, Ctrl+Break on
   Windows): one watcher and one goroutine read them, so a
   handler never has to unregister itself. Install is for
   the client, Watch for any program. *)

IMPORT GO, Os, Signal, Sync, Time, Vprog;

TYPE
  AbortProc* = PROCEDURE;
  SigProc* = PROCEDURE(name: STRING; code: INTEGER);

VAR
  stopped, done, said: Sync.AtomicBool;
  activePools: Sync.AtomicInt;
  mu: GO.Mutex;
  onAbort: AbortProc;
  onSignal: SigProc;
  (* said after the line about the signal *)
  note: STRING;

PROCEDURE EnterPool*;

  VAR
    n: INTEGER;

BEGIN
  n := Sync.AddInt(activePools, 1)
END EnterPool;

PROCEDURE LeavePool*;

  VAR
    n: INTEGER;

BEGIN
  n := Sync.AddInt(activePools, -1)
END LeavePool;

PROCEDURE SetOnAbort*(p: AbortProc);
BEGIN
  GO.Lock(mu);
  onAbort := p;
  GO.Unlock(mu)
END SetOnAbort;

(* For the abort handler: one more line for the user. *)

PROCEDURE SetNote*(s: STRING);
BEGIN
  note := s
END SetNote;

PROCEDURE Describe(sig: INTEGER; VAR name: STRING): INTEGER;

  VAR
    code: INTEGER;

BEGIN
  IF sig = Signal.Break() THEN
    code := 149;
    name := "Ctrl+Break"
  ELSIF sig = Signal.Term() THEN
    code := 143;
    name := "SIGTERM"
  ELSIF sig = Signal.Hup() THEN
    code := 129;
    name := "SIGHUP"
  ELSE
    code := 130;
    name := "Ctrl+C"
  END;
  RETURN code
END Describe;

PROCEDURE Serve(w: Signal.Watcher);

  VAR
    sig, code: INTEGER;
    name: STRING;

BEGIN
  REPEAT
    sig := Signal.Wait(w);
    IF sig # 0 THEN
      code := Describe(sig, name);
      onSignal(name, code)
    END
  UNTIL sig = 0
END Serve;

PROCEDURE Add(w: Signal.Watcher; sig: INTEGER; checkIgnored:
  BOOLEAN);

  VAR
    err: GO.Error;

BEGIN
  IF Signal.Supported(sig) & (~checkIgnored OR ~Signal.Ignored(
    sig)) THEN
    err := Signal.Notify(w, sig)
  END
END Add;

(* Call h for every stop signal from now on; SIGINT and
   SIGHUP ignored at start stay ignored. Call once. *)

PROCEDURE Watch*(h: SigProc);

  VAR
    w: Signal.Watcher;

BEGIN
  onSignal := h;
  w := Signal.New(8);
  Add(w, Signal.Int(), TRUE);
  Add(w, Signal.Term(), FALSE);
  Add(w, Signal.Hup(), TRUE);
  Add(w, Signal.Break(), FALSE);
  GO.Spawn1(Serve, w)
END Watch;

(* Erase the bar and say why the command ends. *)

PROCEDURE Say(name: STRING);

  VAR
    nl: STRING;

BEGIN
  Vprog.Abort;
  nl := "";
  nl := nl + 0AX;
  Os.WriteStdout(nl + "Operation cancelled (" + name +
    "). Local state preserved." + nl);
  IF note # "" THEN
    Os.WriteStdout(note + nl)
  END;
  Sync.StoreBool(said, TRUE)
END Say;

(* The client: the first signal ends the command; later
   ones, and any after Finished, are swallowed. *)

PROCEDURE Cancel(name: STRING; code: INTEGER);

  VAR
    waited: INTEGER;
    p: AbortProc;

BEGIN
  IF ~Sync.SwapBool(done, TRUE) THEN
    Sync.StoreBool(stopped, TRUE);
    waited := 0;
    WHILE (Sync.LoadInt(activePools) > 0) & (waited < 200) DO
      Time.Sleep(10);
      INC(waited)
    END;
    GO.Lock(mu);
    p := onAbort;
    onAbort := NIL;
    GO.Unlock(mu);
    IF p # NIL THEN
      p()
    END;
    (* a paused terminal blocks output: do not wait for it *)
    GO.Spawn1(Say, name);
    waited := 0;
    WHILE ~Sync.LoadBool(said) & (waited < 100) DO
      Time.Sleep(10);
      INC(waited)
    END;
    Os.Exit(code)
  END
END Cancel;

PROCEDURE Install*;
BEGIN
  Sync.StoreBool(done, FALSE);
  Sync.StoreBool(stopped, FALSE);
  Watch(Cancel)
END Install;

PROCEDURE Finished*;
BEGIN
  Sync.StoreBool(done, TRUE)
END Finished;

PROCEDURE Stopped*(): BOOLEAN;
BEGIN
  RETURN Sync.LoadBool(stopped)
END Stopped;

PROCEDURE AbortIfStopped*;
BEGIN
  IF Sync.LoadBool(stopped) THEN
    WHILE TRUE DO
      Time.Sleep(100)
    END
  END
END AbortIfStopped;

BEGIN
  stopped := Sync.NewAtomicBool(FALSE);
  done := Sync.NewAtomicBool(FALSE);
  said := Sync.NewAtomicBool(FALSE);
  activePools := Sync.NewAtomicInt(0);
  note := ""
END Vsig.
