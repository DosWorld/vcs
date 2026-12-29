MODULE Vcs;

(* Entry point and CLI argument parser for the vcs client. *)

IMPORT GO, Os, Strings, Vcmd1, Vcmd2, Vcmd3, Vcol, Vroot, Vsig,
  Vstore, Vwork;

CONST
  Version = "0.4.0";

TYPE
  FlagSet = RECORD
    shortF, force, dryRun, clear: BOOLEAN;
    oneline, stat, reverse: BOOLEAN;
    soft, mixed, hard: BOOLEAN;
    cont, abort: BOOLEAN
  END;

PROCEDURE HelpLn(sb: Strings.Builder; s: STRING);
BEGIN
  Strings.Add(sb, s);
  Strings.AddChar(sb, 0AX)
END HelpLn;

PROCEDURE HelpLn2(sb: Strings.Builder; a, b: STRING);
BEGIN
  Strings.Add(sb, a);
  Strings.Add(sb, b);
  Strings.AddChar(sb, 0AX)
END HelpLn2;

PROCEDURE CmdHelp;

  VAR
    sb: Strings.Builder;
    q: STRING;

BEGIN
  q := "";
  q := q + 22X;
  sb := Strings.NewBuilder();
  Strings.Add(sb, "vcs ");
  Strings.AddChar(sb, CHR(0E2H));
  Strings.AddChar(sb, CHR(080H));
  Strings.AddChar(sb, CHR(094H));
  HelpLn(sb, " Lightweight cross-platform version control system"
    );
  Strings.AddChar(sb, 0AX);
  HelpLn(sb, "Usage:");
  HelpLn(sb, "  vcs <command> [arguments]");
  Strings.AddChar(sb, 0AX);
  HelpLn(sb, "Setup & Remote:");
  HelpLn2(sb, "  init                      ",
    "Initialize a new repository in the current directory");
  HelpLn2(sb, "  remote [<url>]            ",
    "Show or set repository server URL");
  HelpLn2(sb, "  token [<secret>|--clear]  ",
    "Show, set, or clear authentication token");
  HelpLn2(sb, "  user [<name>]             ",
    "Show or set commit author name");
  HelpLn2(sb, "  repos <server_url>        ",
    "List all repositories available on the server");
  HelpLn(sb, "  clone [--token <t>] <url> [dir]");
  HelpLn2(sb, "                            ",
    "Clone into a new directory.");
  HelpLn2(sb, "                            ",
    "A --token stays in the shell");
  HelpLn2(sb, "                            ",
    "history; VCS_TOKEN avoids it.");
  Strings.AddChar(sb, 0AX);
  HelpLn(sb, "Daily Workflow:");
  HelpLn2(sb, "  status [-s]               ",
    "Show new, modified, and deleted files (-s: short)");
  HelpLn2(sb, "  diff [<commit>]           ",
    "Show differences vs HEAD or vs a specific commit");
  HelpLn2(sb, "  commit [-m] " + q + "<message>" + q + "   ",
    "Commit the changes of the current folder");
  HelpLn(sb, "  log [--oneline] [--stat] [--reverse]");
  Strings.Add(sb, "                            ");
  Strings.Add(sb, "Show commit history oldest first ");
  HelpLn(sb, "(--reverse: newest first)");
  HelpLn2(sb, "  show <commit>             ",
    "Show commit metadata and file list");
  Strings.AddChar(sb, 0AX);
  HelpLn(sb, "History & Rollback:");
  HelpLn2(sb, "  reset [--soft|--mixed|--hard] [<commit>]",
    "   Reset to <commit>; none: HEAD");
  HelpLn2(sb, "                            ",
    "(--hard: the server HEAD)");
  HelpLn2(sb, "  checkout [-f] <commit>    ",
    "Restore workspace files to a commit");
  HelpLn2(sb, "                            ",
    "(<commit>: a tag or 4+ hash chars)");
  HelpLn2(sb, "  undo [-f]                 ",
    "Revert the last commit and restore previous files");
  HelpLn2(sb, "  tag [-f] [<name> [<commit>]]  ",
    "List or create tags (-f: move)");
  Strings.AddChar(sb, 0AX);
  HelpLn(sb, "Sync & Maintenance:");
  HelpLn2(sb, "  push [--force] [--dry-run]   ",
    "Upload missing objects in a single batch");
  HelpLn2(sb, "  pull [--dry-run]             ",
    "Download objects, rebase local commits on remote");
  HelpLn2(sb, "  pull --continue|--abort      ",
    "Finish or cancel a pull with conflicts");
  HelpLn2(sb, "  gc [N] [-f] [--dry-run]      ",
    "Prune unreachable objects or keep last N commits");
  HelpLn2(sb, "  fsck                         ",
    "Verify local repository integrity");
  HelpLn2(sb, "  clean [-f]                   ",
    "Remove untracked files of the current folder");
  Strings.AddChar(sb, 0AX);
  HelpLn(sb, "General:");
  HelpLn2(sb, "  help                      ",
    "Show this help message");
  Strings.Add(sb, "  version                   ");
  Strings.Add(sb, "Show client version");
  Vcol.PrintLn(Strings.Text(sb))
END CmdHelp;

PROCEDURE MaxPos(cmd: STRING): INTEGER;

  VAR
    n: INTEGER;

BEGIN
  n := -1;
  IF (cmd = "version") OR (cmd = "init") OR (cmd = "status") OR (
    cmd = "log") OR (cmd = "undo") OR (cmd = "push") OR (cmd =
    "pull") OR (cmd = "fsck") OR (cmd = "clean") THEN
    n := 0
  ELSIF (cmd = "remote") OR (cmd = "user") OR (cmd = "token") OR
    (cmd = "repos") OR (cmd = "diff") OR (cmd = "commit") OR (
    cmd = "show") OR (cmd = "reset") OR (cmd = "checkout") OR (
    cmd = "gc") THEN
    n := 1
  ELSIF (cmd = "clone") OR (cmd = "tag") THEN
    n := 2
  END;
  RETURN n
END MaxPos;

PROCEDURE NeedPos(cmd: STRING): INTEGER;

  VAR
    n: INTEGER;

BEGIN
  n := 0;
  IF (cmd = "repos") OR (cmd = "clone") OR (cmd = "show") OR (
    cmd = "checkout") THEN
    n := 1
  END;
  RETURN n
END NeedPos;

PROCEDURE AllowFlag(cmd, f: STRING; VAR fs: FlagSet): BOOLEAN;

  VAR
    ok: BOOLEAN;

BEGIN
  ok := FALSE;
  IF (cmd = "token") & (f = "--clear") THEN
    fs.clear := TRUE;
    ok := TRUE
  ELSIF (cmd = "status") & ((f = "-s") OR (f = "--short")) THEN
    fs.shortF := TRUE;
    ok := TRUE
  ELSIF (cmd = "log") & (f = "--oneline") THEN
    fs.oneline := TRUE;
    ok := TRUE
  ELSIF (cmd = "log") & (f = "--stat") THEN
    fs.stat := TRUE;
    ok := TRUE
  ELSIF (cmd = "log") & (f = "--reverse") THEN
    fs.reverse := TRUE;
    ok := TRUE
  ELSIF (cmd = "reset") & (f = "--soft") THEN
    fs.soft := TRUE;
    ok := TRUE
  ELSIF (cmd = "reset") & (f = "--mixed") THEN
    fs.mixed := TRUE;
    ok := TRUE
  ELSIF (cmd = "reset") & (f = "--hard") THEN
    fs.hard := TRUE;
    ok := TRUE
  ELSIF ((cmd = "checkout") OR (cmd = "undo") OR (cmd = "tag")
    OR (cmd = "push") OR (cmd = "gc") OR (cmd = "clean")) & ((f
    = "-f") OR (f = "--force")) THEN
    fs.force := TRUE;
    ok := TRUE
  ELSIF ((cmd = "push") OR (cmd = "pull") OR (cmd = "gc")) & (f
    = "--dry-run") THEN
    fs.dryRun := TRUE;
    ok := TRUE
  ELSIF (cmd = "pull") & (f = "--continue") THEN
    fs.cont := TRUE;
    ok := TRUE
  ELSIF (cmd = "pull") & (f = "--abort") THEN
    fs.abort := TRUE;
    ok := TRUE
  END;
  RETURN ok
END AllowFlag;

PROCEDURE ParseArgs(cmd: STRING; pos: Vcol.StrList; VAR fs:
  FlagSet; VAR hasTok: BOOLEAN; VAR tok: STRING);

  VAR
    i, n, most, eq: INTEGER;
    a, optName: STRING;

BEGIN
  most := MaxPos(cmd);
  hasTok := FALSE;
  tok := "";
  n := Os.ArgCount();
  i := 2;
  WHILE i <= n DO
    a := Os.Arg(i);
    IF (a = "-m") & (cmd = "commit") THEN
      IF i + 1 > n THEN
        Vstore.Fail("Error: -m needs a message.")
      END;
      INC(i);
      Vcol.ListAdd(pos, Os.Arg(i))
    ELSIF (cmd = "clone") & ((a = "--token") OR Strings.HasPrefix
      (a, "--token=")) THEN
      IF a = "--token" THEN
        IF i + 1 > n THEN
          tok := ""
        ELSE
          INC(i);
          tok := Os.Arg(i)
        END
      ELSE
        tok := Strings.Slice(a, 8, LEN(a))
      END;
      IF tok = "" THEN
        Vstore.Fail("Error: --token needs a value.")
      END;
      hasTok := TRUE
    ELSIF Strings.HasPrefix(a, "-") & (LEN(a) > 1) THEN
      IF ~AllowFlag(cmd, a, fs) THEN
        IF cmd = "token" THEN
          optName := ""
        ELSIF cmd = "clone" THEN
          eq := Strings.Find(a, "=", 0);
          IF eq >= 0 THEN
            optName := " '" + Strings.Slice(a, 0, eq) + "'"
          ELSE
            optName := " '" + a + "'"
          END
        ELSE
          optName := " '" + a + "'"
        END;
        Vstore.Fail("Error: unknown option" + optName + " for '"
          + cmd + "'. Run 'vcs help'.")
      END
    ELSE
      Vcol.ListAdd(pos, a)
    END;
    INC(i)
  END;
  IF Vcol.ListLen(pos) > most THEN
    Vstore.Fail("Error: too many arguments for '" + cmd +
      "'. Run 'vcs help'.")
  END
END ParseArgs;

PROCEDURE IsNoCopy(cmd: STRING): BOOLEAN;
  RETURN (cmd = "version") OR (cmd = "init") OR (cmd = "clone")
    OR (cmd = "repos")
END IsNoCopy;

PROCEDURE IsNoResume(cmd: STRING): BOOLEAN;
  RETURN IsNoCopy(cmd) OR (cmd = "remote") OR (cmd = "user") OR (
    cmd = "token") OR (cmd = "reset") OR (cmd = "fsck")
END IsNoResume;

PROCEDURE IsDigits(s: STRING): BOOLEAN;

  VAR
    i, n: INTEGER;
    ok: BOOLEAN;

BEGIN
  n := LEN(s);
  ok := n > 0;
  i := 0;
  WHILE ok & (i < n) DO
    IF (s[i] < "0") OR (s[i] > "9") THEN
      ok := FALSE
    END;
    INC(i)
  END;
  RETURN ok
END IsDigits;

PROCEDURE Dispatch(cmd: STRING; pos: Vcol.StrList; fs: FlagSet;
  hasTok: BOOLEAN; tok: STRING);

  VAR
    arg0, arg1, mode: STRING;
    nPos, modes, keepN: INTEGER;
    has0, has1: BOOLEAN;
    err: GO.Error;

BEGIN
  nPos := Vcol.ListLen(pos);
  has0 := nPos >= 1;
  has1 := nPos >= 2;
  IF has0 THEN
    arg0 := Vcol.ListGet(pos, 0)
  ELSE
    arg0 := ""
  END;
  IF has1 THEN
    arg1 := Vcol.ListGet(pos, 1)
  ELSE
    arg1 := ""
  END;
  IF cmd = "version" THEN
    Vcol.PrintLn(Vcol.Cat("vcs ", Version))
  ELSIF cmd = "init" THEN
    Vcmd1.Init()
  ELSIF cmd = "remote" THEN
    Vcmd1.Remote(has0, arg0)
  ELSIF cmd = "user" THEN
    Vcmd1.User(has0, arg0)
  ELSIF cmd = "token" THEN
    Vcmd1.Token(has0, arg0, fs.clear)
  ELSIF cmd = "repos" THEN
    Vcmd1.Repos(arg0)
  ELSIF cmd = "clone" THEN
    Vcmd3.Clone(arg0, has1, arg1, hasTok, tok)
  ELSIF cmd = "status" THEN
    Vcmd2.Status(fs.shortF)
  ELSIF cmd = "diff" THEN
    Vcmd2.Diff(has0, arg0)
  ELSIF cmd = "commit" THEN
    IF ~has0 OR (arg0 = "") THEN
      arg0 := "Update"
    END;
    Vcmd2.Commit(arg0)
  ELSIF cmd = "reset" THEN
    modes := 0;
    IF fs.soft THEN
      INC(modes)
    END;
    IF fs.mixed THEN
      INC(modes)
    END;
    IF fs.hard THEN
      INC(modes)
    END;
    IF modes > 1 THEN
      Vstore.Fail(
        "Error: reset: use one of --soft, --mixed, --hard.")
    END;
    IF fs.soft THEN
      mode := "soft"
    ELSIF fs.hard THEN
      mode := "hard"
    ELSE
      mode := "mixed"
    END;
    Vcmd3.Reset(mode, has0, arg0)
  ELSIF cmd = "log" THEN
    Vcmd2.Log(fs.oneline, fs.stat, fs.reverse)
  ELSIF cmd = "show" THEN
    Vcmd2.Show(arg0)
  ELSIF cmd = "checkout" THEN
    Vcmd2.Checkout(arg0, fs.force)
  ELSIF cmd = "undo" THEN
    Vcmd2.Undo(fs.force)
  ELSIF cmd = "tag" THEN
    Vcmd2.Tag(has0, arg0, has1, arg1, fs.force)
  ELSIF cmd = "push" THEN
    Vcmd3.Push(fs.force, fs.dryRun)
  ELSIF cmd = "pull" THEN
    IF fs.cont THEN
      mode := "continue"
    ELSIF fs.abort THEN
      mode := "abort"
    ELSE
      mode := ""
    END;
    Vcmd3.Pull(fs.dryRun, mode)
  ELSIF cmd = "gc" THEN
    keepN := 0;
    IF has0 THEN
      IF ~IsDigits(arg0) THEN
        Vstore.Fail("Error: gc [N]: N must be a number.")
      END;
      keepN := Strings.StrToInt(arg0, err);
      IF err # NIL THEN
        Vstore.Fail("Error: gc [N]: N must be a number.")
      END
    END;
    Vcmd3.Gc(keepN, fs.dryRun, fs.force)
  ELSIF cmd = "fsck" THEN
    Vcmd2.Fsck()
  ELSIF cmd = "clean" THEN
    Vcmd2.Clean(fs.force)
  END
END Dispatch;

PROCEDURE OnSignalAbort;

  VAR
    err: GO.Error;

BEGIN
  Vstore.CleanupTempObjects;
  Vstore.RunBeforeExit;
  err := Vstore.TrySync(FALSE)
END OnSignalAbort;

PROCEDURE Main;

  VAR
    arg1, cmd, problem, tok: STRING;
    pos: Vcol.StrList;
    fs: FlagSet;
    hasTok: BOOLEAN;
    n: INTEGER;

BEGIN
  Vsig.SetOnAbort(OnSignalAbort);
  Vsig.Install;
  IF Os.ArgCount() < 1 THEN
    CmdHelp;
    Vstore.ExitWithSync(0)
  END;
  arg1 := Os.Arg(1);
  IF (arg1 = "help") OR (arg1 = "-h") OR (arg1 = "--help") THEN
    CmdHelp;
    Vstore.ExitWithSync(0)
  END;
  IF arg1 = "--version" THEN
    cmd := "version"
  ELSE
    cmd := arg1
  END;
  IF MaxPos(cmd) < 0 THEN
    Vstore.Fail("Error: unknown command '" + cmd +
      "'. Run 'vcs help'.")
  END;
  pos := Vcol.NewList();
  ParseArgs(cmd, pos, fs, hasTok, tok);
  (* init, clone and version act in the current folder; repos
     takes the token of the copy it is run in *)
  IF ~IsNoCopy(cmd) OR (cmd = "repos") THEN
    Vroot.Enter
  END;
  problem := Vstore.RepoProblem();
  IF (problem # "") & ~IsNoCopy(cmd) THEN
    Vstore.Fail(problem)
  END;
  IF (cmd = "commit") OR (cmd = "clean") THEN
    Vroot.CheckScope
  END;
  (* version reads and changes nothing; clone locks and checks
     the folder it makes *)
  IF (problem = "") & (cmd # "version") & (cmd # "clone") THEN
    IF ~Vstore.LockRepo() THEN
      Vstore.Fail(Vcol.Cat("Error: another vcs command is ",
        "running in this working copy; wait for it to ") +
        "finish.")
    END;
    Vroot.CheckFiles;
    n := Vstore.MigrateObjects();
    IF n > 0 THEN
      Vcol.PrintLn("Moved " + Strings.IntToStr(n) +
        " objects to the new layout " +
        "(.myvcs/objects/ab/<hash>).")
    END;
    n := Vstore.CheckUnsynced();
    IF n > 0 THEN
      Vcol.PrintLn("Removed " + Strings.IntToStr(n) +
        " objects damaged by an interrupted run; they are " +
        "stored again by the next commit or pull.")
    END;
    IF ~IsNoResume(cmd) THEN
      Vwork.ResumeMaterialize()
    END
  END;
  IF Vcol.ListLen(pos) < NeedPos(cmd) THEN
    Vstore.Fail("Error: '" + cmd +
      "' needs an argument. Run 'vcs help'.")
  END;
  Dispatch(cmd, pos, fs, hasTok, tok);
  Vstore.SyncObjects(FALSE);
  Vsig.Finished
END Main;

BEGIN
  Main
END Vcs.
