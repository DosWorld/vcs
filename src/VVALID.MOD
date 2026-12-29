MODULE Vvalid;

(* Validation shared for object names, compressed streams,
   repository names and working-copy tree paths. *)

IMPORT Files, Flate, GO, Hash, Os, Regexp, Strings, Utf8, Vcol;

CONST
  MetaDir* = ".myvcs";
  BlockSize* = 65536;
  MetaMax* = 268435456;

TYPE
  Budget* = RECORD
    left*: INTEGER
  END;

VAR
  noFile, noFolder: STRING;
  shaRx, repoRx, badCharsRx, deviceRx, metaShortRx: Regexp.Regexp
    ;

PROCEDURE CaseInsensitive*(): BOOLEAN;

  VAR
    g: STRING;

BEGIN
  g := Os.Goos();
  RETURN (g = "windows") OR (g = "darwin")
END CaseInsensitive;

(* The system text, in its language, of a failed Stat of name,
   a file that does not exist. *)

PROCEDURE StatText(name: STRING): STRING;

  VAR
    info: Files.Info;
    s: STRING;
    i: INTEGER;
    err: GO.Error;

BEGIN
  s := "";
  err := Files.Stat(name, info);
  IF err # NIL THEN
    s := GO.Text(err);
    i := Strings.Find(s, name, 0);
    ASSERT(i >= 0);
    s := Strings.Slice(s, i + LEN(name), LEN(s))
  END;
  RETURN s
END StatText;

(* The system says that there is no such file or folder. *)

PROCEDURE NotExist*(err: GO.Error): BOOLEAN;

  VAR
    s: STRING;

BEGIN
  s := "";
  IF err # NIL THEN
    s := GO.Text(err)
  END;
  RETURN (noFile # "") & Strings.HasSuffix(s, noFile) OR (
    noFolder # "") & Strings.HasSuffix(s, noFolder)
END NotExist;

(* The first n characters of s, as s[:n] in Python. *)

PROCEDURE CutRunes*(s: STRING; n: INTEGER): STRING;

  VAR
    i, rune, size: INTEGER;

BEGIN
  i := 0;
  WHILE (i < LEN(s)) & (n > 0) DO
    Utf8.Decode(s, i, rune, size);
    i := i + size;
    DEC(n)
  END;
  RETURN Strings.Slice(s, 0, i)
END CutRunes;

PROCEDURE IsSha*(name: STRING): BOOLEAN;
  RETURN Regexp.FullMatch(shaRx, name)
END IsSha;

PROCEDURE IsSafeRepoName*(name: STRING): BOOLEAN;

  VAR
    ok: BOOLEAN;
    low: STRING;

BEGIN
  ok := Regexp.FullMatch(repoRx, name) & ~Strings.Contains(name,
    "..");
  IF ok THEN
    low := Strings.Lower(name);
    IF (low = "repo") OR (low = "blob") OR (low = "history") OR (
      low = "snapshot") OR (low = "commit") THEN
      ok := FALSE
    END
  END;
  RETURN ok
END IsSafeRepoName;

PROCEDURE BadPart(part: STRING): BOOLEAN;

  VAR
    n: INTEGER;
    bad: BOOLEAN;
    last: CHAR;

BEGIN
  n := LEN(part);
  bad := (n = 0) OR (part = ".") OR (part = "..");
  IF ~bad THEN
    last := part[n - 1];
    bad := (last = ".") OR (last = " ") OR Regexp.FullMatch(
      deviceRx, part) OR Regexp.MatchString(badCharsRx, part)
  END;
  RETURN bad
END BadPart;

PROCEDURE IsSafePath*(rel: STRING): BOOLEAN;

  VAR
    i, start, n: INTEGER;
    part, low: STRING;
    ok: BOOLEAN;

BEGIN
  n := LEN(rel);
  ok := (n > 0) & (rel[0] # "/");
  start := 0;
  i := 0;
  WHILE ok & (i <= n) DO
    IF (i = n) OR (rel[i] = "/") THEN
      part := Strings.Slice(rel, start, i);
      low := Strings.Lower(part);
      IF (low = MetaDir) OR Regexp.FullMatch(metaShortRx, part)
        THEN
        ok := FALSE
      END;
      IF ok & BadPart(part) THEN
        ok := FALSE
      END;
      start := i + 1
    END;
    INC(i)
  END;
  RETURN ok
END IsSafePath;

PROCEDURE CheckPrefixes(seen: Vcol.Map; path: STRING; foldCase:
  BOOLEAN): STRING;

  VAR
    i, n, isDir, oldDir: INTEGER;
    sub, key, oldSub, msg: STRING;

BEGIN
  msg := "";
  n := LEN(path);
  i := 1;
  WHILE (msg = "") & (i <= n) DO
    IF (i = n) OR (path[i] = "/") THEN
      sub := Strings.Slice(path, 0, i);
      IF i < n THEN
        isDir := 1
      ELSE
        isDir := 0
      END;
      key := sub;
      IF foldCase THEN
        key := Strings.Lower(sub)
      END;
      IF Vcol.GetValInt(seen, key, oldSub, oldDir) THEN
        IF oldSub # sub THEN
          msg := "'" + oldSub + "' and '" + sub +
            "' differ only in letter case"
        ELSIF oldDir # isDir THEN
          msg := "'" + sub + "' is both a file and a directory"
        END
      ELSE
        Vcol.PutValInt(seen, key, sub, isDir)
      END
    END;
    INC(i)
  END;
  RETURN msg
END CheckPrefixes;

PROCEDURE TreeProblem*(tree: Vcol.Map; foldCase: BOOLEAN): STRING
  ;

  VAR
    seen: Vcol.Map;
    c: Vcol.Cursor;
    path, sha, msg: STRING;

BEGIN
  msg := "";
  IF tree = NIL THEN
    msg := "not a tree"
  ELSIF Vcol.First(tree, c) THEN
    seen := Vcol.NewMap();
    REPEAT
      path := Vcol.CurKey(c);
      sha := Vcol.CurVal(c);
      IF ~IsSafePath(path) THEN
        msg := "unsafe path '" + path + "'"
      ELSIF ~IsSha(sha) THEN
        msg := "bad object name for '" + path + "'"
      ELSE
        msg := CheckPrefixes(seen, path, foldCase)
      END
    UNTIL (msg # "") OR ~Vcol.Next(c)
  END;
  RETURN msg
END TreeProblem;

PROCEDURE BudgetInit*(VAR b: Budget; limit: INTEGER);
BEGIN
  b.left := limit
END BudgetInit;

PROCEDURE Spend*(VAR b: Budget; n: INTEGER): BOOLEAN;
BEGIN
  b.left := b.left - n;
  RETURN b.left >= 0
END Spend;

(* f, from its position, begins with a zlib stream of data
   whose SHA-256 is sha. With useBudget the data count against
   b. size, crc: of the data; used: bytes of the stream. *)

PROCEDURE VerifyFile*(sha: STRING; f: Files.File; VAR b: Budget;
  useBudget: BOOLEAN; VAR tooLarge: BOOLEAN; VAR size, crc, used
  : INTEGER): BOOLEAN;

  VAR
    r: Flate.Reader;
    err, cerr: GO.Error;
    buf: Vcol.IoBuf;
    h: Hash.Hash;
    n: INTEGER;
    ok: BOOLEAN;

BEGIN
  tooLarge := FALSE;
  size := 0;
  crc := 0;
  used := 0;
  ok := FALSE;
  IF IsSha(sha) & (f # NIL) THEN
    r := Flate.NewReader(f, err);
    IF err = NIL THEN
      h := Hash.Sha256();
      buf := Vcol.NewBuf();
      REPEAT
        err := Flate.Read(r, buf.b, n);
        IF (err = NIL) & (n > 0) THEN
          Hash.Write(h, buf.b, n);
          crc := Hash.Crc32(buf.b, n, crc);
          size := size + n;
          IF useBudget & ~Spend(b, n) THEN
            tooLarge := TRUE
          END
        END
      UNTIL (err # NIL) OR (n = 0) OR tooLarge;
      used := Flate.Consumed(r);
      cerr := Flate.CloseReader(r);
      ok := ~tooLarge & (err = NIL) & (cerr = NIL) & (Hash.SumHex
        (h) = sha)
    END
  END;
  RETURN ok
END VerifyFile;

PROCEDURE StreamOk*(sha: STRING; f: Files.File): BOOLEAN;

  VAR
    b: Budget;
    size, crc, used: INTEGER;
    tooLarge: BOOLEAN;

BEGIN
  BudgetInit(b, 0);
  RETURN VerifyFile(sha, f, b, FALSE, tooLarge, size, crc, used)
END StreamOk;

PROCEDURE ReadSmallFile*(f: Files.File; limit: INTEGER; VAR data
  : STRING; VAR tooBig: BOOLEAN; VAR err: GO.Error);

  VAR
    r: Flate.Reader;
    buf: Vcol.IoBuf;
    sb: Strings.Builder;
    n, total: INTEGER;
    cerr: GO.Error;

BEGIN
  data := "";
  tooBig := FALSE;
  r := Flate.NewReader(f, err);
  IF err = NIL THEN
    buf := Vcol.NewBuf();
    sb := Strings.NewBuilder();
    total := 0;
    REPEAT
      err := Flate.Read(r, buf.b, n);
      IF (err = NIL) & (n > 0) THEN
        IF total + n > limit THEN
          Strings.Add(sb, Strings.FromBytes(buf.b, limit - total
            + 1));
          total := limit + 1;
          tooBig := TRUE
        ELSE
          Strings.Add(sb, Strings.FromBytes(buf.b, n));
          total := total + n
        END
      END
    UNTIL (err # NIL) OR (n = 0) OR tooBig;
    cerr := Flate.CloseReader(r);
    IF tooBig THEN
      data := Strings.Slice(Strings.Text(sb), 0, limit);
      err := NIL
    ELSIF err = NIL THEN
      err := cerr;
      IF err = NIL THEN
        data := Strings.Text(sb)
      END
    END
  END
END ReadSmallFile;

PROCEDURE UnpackedSize*(f: Files.File; VAR err: GO.Error):
  INTEGER;

  VAR
    r: Flate.Reader;
    buf: Vcol.IoBuf;
    n, total: INTEGER;
    cerr: GO.Error;

BEGIN
  total := 0;
  r := Flate.NewReader(f, err);
  IF err = NIL THEN
    buf := Vcol.NewBuf();
    REPEAT
      err := Flate.Read(r, buf.b, n);
      IF (err = NIL) & (n > 0) THEN
        total := total + n
      END
    UNTIL (err # NIL) OR (n = 0);
    cerr := Flate.CloseReader(r);
    IF err = NIL THEN
      err := cerr
    END;
    IF err # NIL THEN
      total := 0
    END
  END;
  RETURN total
END UnpackedSize;

PROCEDURE InitRx;

  VAR
    err: GO.Error;
    q, bs: STRING;

BEGIN
  q := "";
  q := q + 22X;
  bs := "";
  bs := bs + 5CX;
  shaRx := Regexp.Compile("[0-9a-f]{64}", err);
  ASSERT(err = NIL);
  repoRx := Regexp.Compile("[a-zA-Z0-9][a-zA-Z0-9._-]*", err);
  ASSERT(err = NIL);
  badCharsRx := Regexp.Compile("[<>:" + q + "|?*" + bs + bs + bs
    + "x00-" + bs + "x1f]", err);
  ASSERT(err = NIL);
  deviceRx := Regexp.Compile(
    "(?i)(con|prn|aux|nul|com[0-9]|lpt[0-9])(" + bs + "..*)?",
    err);
  ASSERT(err = NIL);
  metaShortRx := Regexp.Compile("(?i)myvcs~[0-9]+", err);
  ASSERT(err = NIL)
END InitRx;

PROCEDURE InitTexts;

  VAR
    name: STRING;

BEGIN
  name := Files.Join(Os.TempDir(), "vcs-absent-" + Strings.
    IntToStr(Os.Pid()));
  noFile := StatText(name);
  noFolder := StatText(Files.Join(name, "x"))
END InitTexts;

BEGIN
  InitRx;
  InitTexts
END Vvalid.
