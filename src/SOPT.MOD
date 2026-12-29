MODULE Sopt;

(* The command line of the server, parsed as argparse does:
   --port 1, --port=1, -p 1, -p=1, -p1 and unique prefixes of
   long names. Bad usage: a message on stderr, exit 2. *)

IMPORT GO, Os, Regexp, Strings, Vcol;

CONST
  PortO = 0;
  StorageO = 1;
  ManualO = 2;
  BindO = 3;
  TokenO = 4;
  UsersO = 5;
  MaxBodyO = 6;
  MaxUnpackedO = 7;
  MaxConnO = 8;
  NotifyO = 9;
  CertO = 10;
  KeyO = 11;
  (* from here on: no value *)
  GenTokenO = 12;
  NoAuthorO = 13;
  PublicUiO = 14;
  ConvertO = 15;
  HelpO = 16;
  Count = 17;
  DefaultPort = 42000;
  PortMax = 65535;
  (* MB: the byte count must stay an integer *)
  MbMax = 8796093022207;

TYPE
  Options* = POINTER TO OptionsDesc;
  OptionsDesc* = RECORD
    port*, maxBody*, maxUnpacked*, maxConn*: INTEGER;
    storage*, manual*, bind*, token*, users*, notify*, cert*, key
      *: STRING;
    (* given, even with an empty value *)
    hasStorage*, hasManual*, hasUsers*, hasNotify*: BOOLEAN;
    genToken*, noAuthorCheck*, publicUi*, convert*: BOOLEAN;
    (* arguments of no option: the repositories to convert *)
    names*: Vcol.StrList
  END;

VAR
  long, short: ARRAY Count OF STRING;
  number: Regexp.Regexp;

PROCEDURE Line(sb: Strings.Builder; s: STRING);
BEGIN
  Strings.Add(sb, s);
  Strings.AddChar(sb, 0AX)
END Line;

PROCEDURE Usage(): STRING;

  VAR
    sb: Strings.Builder;

BEGIN
  sb := Strings.NewBuilder();
  Strings.Add(sb, "usage: vcs-server [-h] [-p PORT] ");
  Line(sb, "[-s STORAGE] [-m MANUAL]");
  Strings.Add(sb, "                  [-b BIND] [-t TOKEN] ");
  Line(sb, "[-u USERS] [--gen-token]");
  Strings.Add(sb, "                  [--no-author-check] ");
  Line(sb, "[--public-ui] [--max-body N]");
  Strings.Add(sb, "                  [--max-unpacked N] ");
  Line(sb, "[--max-conn N] [--notify FILE]");
  Line(sb, "                  [--cert CERT] [--key KEY]");
  Line(sb, "                  [--convert [NAME ...]]");
  RETURN Strings.Text(sb)
END Usage;

PROCEDURE Help;

  VAR
    sb: Strings.Builder;

BEGIN
  sb := Strings.NewBuilder();
  Strings.Add(sb, Usage());
  Line(sb, "");
  Line(sb, "Multi-repository ZIP server for vcs");
  Line(sb, "");
  Line(sb, "options:");
  Line(sb, "  -h, --help        show this help message and exit")
    ;
  Line(sb,
    "  -p, --port PORT   Port to listen on (default: 42000)");
  Line(sb,
    "  -s, --storage DIR Directory for .zip files (default:");
  Line(sb,
    "                    server_storage in the current folder)");
  Line(sb,
    "  -m, --manual PATH Path to MANUAL.md (default: beside");
  Line(sb, "                    the program, else in the current"
    );
  Line(sb, "                    folder)");
  Line(sb, "  -b, --bind BIND   Interface address to bind to");
  Line(sb, "                    (default: 0.0.0.0)");
  Line(sb, "  -t, --token TOKEN Optional Bearer token for API");
  Line(sb, "                    authentication");
  Line(sb, "  -u, --users FILE  Users file (JSON): name ->");
  Line(sb, "                    token_sha256, role");
  Line(sb,
    "  --gen-token       Print a new token and its sha256,");
  Line(sb, "                    then exit");
  Line(sb,
    "  --no-author-check Accept pushed commits by any author");
  Line(sb,
    "  --public-ui       Allow unauthenticated access to web");
  Line(sb, "                    UI (repo/blob/snapshot)");
  Line(sb,
    "  --max-body N      Largest request body in MB (default:");
  Line(sb,
    "                    4096); bodies are spooled to a temp");
  Line(sb, "                    file");
  Line(sb,
    "  --max-unpacked N  Most data in MB the objects of one");
  Line(sb,
    "                    push may unpack to (default: 16384)");
  Line(sb,
    "  --max-conn N      Connections served at once; more get");
  Line(sb, "                    503 (default: 64)");
  Line(sb,
    "  --notify FILE     Push notifications settings (JSON,");
  Line(sb, "                    ntfy)");
  Line(sb, "  --cert CERT       TLS certificate file (PEM)");
  Line(sb, "  --key KEY         TLS private key file (PEM)");
  Line(sb,
    "  --convert         Make the repositories NAME (default:");
  Line(sb,
    "                    all) of --storage readable by ZIP");
  Line(sb,
    "                    tools, then exit; no server may run");
  Os.WriteStdout(Strings.Text(sb));
  Os.Exit(0)
END Help;

PROCEDURE Fail*(msg: STRING);

  VAR
    text: STRING;

BEGIN
  text := Usage() + "vcs-server: error: " + msg + 0AX;
  Os.WriteStderr(text);
  Os.Exit(2)
END Fail;

(* "-p/--port", the name of an option in messages. *)

PROCEDURE Title(k: INTEGER): STRING;

  VAR
    s: STRING;

BEGIN
  s := long[k];
  IF short[k] # "" THEN
    s := short[k] + "/" + s
  END;
  RETURN s
END Title;

(* The option whose long name is name, or starts with it. *)

PROCEDURE FindLong(name: STRING): INTEGER;

  VAR
    i, res, n: INTEGER;
    all: STRING;

BEGIN
  res := -1;
  n := 0;
  all := "";
  FOR i := 0 TO Count - 1 DO
    IF long[i] = name THEN
      res := i;
      n := Count
    ELSIF (n < Count) & (LEN(name) > 2) & Strings.HasPrefix(long[
      i], name) THEN
      res := i;
      IF n > 0 THEN
        all := all + ", "
      END;
      all := all + long[i];
      INC(n)
    END
  END;
  IF (n > 1) & (n < Count) THEN
    Fail("ambiguous option: " + name + " could match " + all)
  END;
  RETURN res
END FindLong;

PROCEDURE FindShort(name: STRING): INTEGER;

  VAR
    i, res: INTEGER;

BEGIN
  res := -1;
  FOR i := 0 TO Count - 1 DO
    IF short[i] = name THEN
      res := i
    END
  END;
  RETURN res
END FindShort;

PROCEDURE Int(k: INTEGER; s: STRING; min, max: INTEGER): INTEGER;

  VAR
    n: INTEGER;
    err: GO.Error;

BEGIN
  n := Strings.StrToInt(Strings.TrimSpace(s), err);
  IF err # NIL THEN
    Fail("argument " + Title(k) + ": invalid int value: '" + s +
      "'")
  ELSIF (n < min) OR (n > max) THEN
    Fail("argument " + Title(k) + ": out of range: " + s)
  END;
  RETURN n
END Int;

PROCEDURE Store(o: Options; k: INTEGER; v: STRING);
BEGIN
  IF k = PortO THEN
    o.port := Int(k, v, 0, PortMax)
  ELSIF k = StorageO THEN
    o.storage := v;
    o.hasStorage := TRUE
  ELSIF k = ManualO THEN
    o.manual := v;
    o.hasManual := TRUE
  ELSIF k = BindO THEN
    o.bind := v
  ELSIF k = TokenO THEN
    o.token := v
  ELSIF k = UsersO THEN
    o.users := v;
    o.hasUsers := TRUE
  ELSIF k = MaxBodyO THEN
    o.maxBody := Int(k, v, 0, MbMax)
  ELSIF k = MaxUnpackedO THEN
    o.maxUnpacked := Int(k, v, 0, MbMax)
  ELSIF k = MaxConnO THEN
    (* below 1 means 1, as in vcs-server.py *)
    o.maxConn := Int(k, v, -MbMax, MbMax);
    IF o.maxConn < 1 THEN
      o.maxConn := 1
    END
  ELSIF k = NotifyO THEN
    o.notify := v;
    o.hasNotify := TRUE
  ELSIF k = CertO THEN
    o.cert := v
  ELSIF k = KeyO THEN
    o.key := v
  ELSIF k = GenTokenO THEN
    o.genToken := TRUE
  ELSIF k = NoAuthorO THEN
    o.noAuthorCheck := TRUE
  ELSIF k = PublicUiO THEN
    o.publicUi := TRUE
  ELSIF k = ConvertO THEN
    o.convert := TRUE
  ELSE
    Help
  END
END Store;

(* s can be the value of the option before it. *)

PROCEDURE IsValue(s: STRING): BOOLEAN;
  RETURN (LEN(s) < 2) OR (s[0] # "-") OR Regexp.FullMatch(number
    , s) OR (Strings.Find(s, " ", 0) >= 0)
END IsValue;

(* The option of argument a: its index or -1, and the value
   written in the same argument. *)

PROCEDURE Split(a: STRING; VAR value: STRING; VAR has: BOOLEAN):
  INTEGER;

  VAR
    k, eq: INTEGER;

BEGIN
  k := -1;
  value := "";
  has := FALSE;
  IF Strings.HasPrefix(a, "--") & (LEN(a) > 2) THEN
    eq := Strings.Find(a, "=", 0);
    IF eq >= 0 THEN
      value := Strings.Slice(a, eq + 1, LEN(a));
      has := TRUE;
      a := Strings.Slice(a, 0, eq)
    END;
    k := FindLong(a)
  ELSIF (LEN(a) > 1) & (a[0] = "-") & (a[1] # "-") THEN
    k := FindShort(Strings.Slice(a, 0, 2));
    IF (k >= 0) & (LEN(a) > 2) THEN
      value := Strings.TrimPrefix(Strings.Slice(a, 2, LEN(a)),
        "=");
      has := TRUE
    END
  END;
  RETURN k
END Split;

PROCEDURE Parse*(): Options;

  VAR
    o: Options;
    i, n, k: INTEGER;
    a, value, rest: STRING;
    loose: Vcol.StrList;
    has: BOOLEAN;

BEGIN
  NEW(o);
  o.port := DefaultPort;
  o.bind := "0.0.0.0";
  o.maxBody := 4096;
  o.maxUnpacked := 16384;
  o.maxConn := 64;
  rest := "";
  o.names := Vcol.NewList();
  loose := Vcol.NewList();
  n := Os.ArgCount();
  i := 1;
  WHILE i <= n DO
    a := Os.Arg(i);
    k := Split(a, value, has);
    IF a = "--" THEN
      WHILE i < n DO
        INC(i);
        rest := rest + " " + Os.Arg(i);
        Vcol.ListAdd(loose, Os.Arg(i))
      END
    ELSIF k < 0 THEN
      rest := rest + " " + a;
      Vcol.ListAdd(loose, a)
    ELSIF k >= GenTokenO THEN
      IF has THEN
        Fail("argument " + Title(k) +
          ": ignored explicit argument '" + value + "'")
      END;
      Store(o, k, "")
    ELSE
      IF ~has THEN
        IF (i = n) OR ~IsValue(Os.Arg(i + 1)) THEN
          Fail("argument " + Title(k) + ": expected one argument"
            )
        END;
        INC(i);
        value := Os.Arg(i)
      END;
      Store(o, k, value)
    END;
    INC(i)
  END;
  IF o.convert THEN
    (* a name is no option *)
    FOR i := 0 TO Vcol.ListLen(loose) - 1 DO
      a := Vcol.ListGet(loose, i);
      IF Strings.HasPrefix(a, "-") THEN
        Fail("unrecognized arguments: " + a)
      END
    END;
    o.names := loose
  ELSIF rest # "" THEN
    Fail("unrecognized arguments:" + rest)
  END;
  RETURN o
END Parse;

PROCEDURE Name(k: INTEGER; l, s: STRING);
BEGIN
  long[k] := l;
  short[k] := s
END Name;

PROCEDURE Init;

  VAR
    err: GO.Error;

BEGIN
  Name(PortO, "--port", "-p");
  Name(StorageO, "--storage", "-s");
  Name(ManualO, "--manual", "-m");
  Name(BindO, "--bind", "-b");
  Name(TokenO, "--token", "-t");
  Name(UsersO, "--users", "-u");
  Name(MaxBodyO, "--max-body", "");
  Name(MaxUnpackedO, "--max-unpacked", "");
  Name(MaxConnO, "--max-conn", "");
  Name(NotifyO, "--notify", "");
  Name(CertO, "--cert", "");
  Name(KeyO, "--key", "");
  Name(GenTokenO, "--gen-token", "");
  Name(NoAuthorO, "--no-author-check", "");
  Name(PublicUiO, "--public-ui", "");
  Name(ConvertO, "--convert", "");
  Name(HelpO, "--help", "-h");
  number := Regexp.Compile("-[0-9]+|-[0-9]*[.][0-9]+", err);
  ASSERT(err = NIL)
END Init;

BEGIN
  Init
END Sopt.
