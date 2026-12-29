MODULE Vroot;

(* The root of the working copy and the scope of commit and
   clean: the folder vcs was started in, as a path from the root
   with "/", "" at the root. *)

IMPORT Files, GO, Os, Strings, Vcol, Vscan, Vstore, Vvalid;

VAR
  scope*: STRING;
  linked: BOOLEAN;
  (* a folder of the scope is a link *)

PROCEDURE Fold(s: STRING): STRING;

  VAR
    res: STRING;

BEGIN
  res := s;
  IF Vvalid.CaseInsensitive() THEN
    res := Strings.Lower(s)
  END;
  RETURN res
END Fold;

PROCEDURE HasMeta(dir: STRING): BOOLEAN;

  VAR
    info: Files.Info;

BEGIN
  RETURN Files.Lstat(Files.Join(dir, Vstore.VcsDir), info) = NIL
END HasMeta;

(* The entry of dir that name means: real is its name on disk;
   plain is FALSE for a link, which the scan does not enter. *)

PROCEDURE DiskName(dir, name: STRING; VAR real: STRING; VAR plain
  : BOOLEAN);

  VAR
    lst: Files.List;
    err: GO.Error;
    i, hit: INTEGER;
    wanted: STRING;

BEGIN
  lst := Files.ListDir(dir, err);
  IF err # NIL THEN
    Vstore.Fail("Error: cannot read directory '" + dir + "': " +
      Vstore.FormatErr(err))
  END;
  hit := -1;
  i := 0;
  WHILE (hit < 0) & (i < Files.Count(lst)) DO
    IF Files.EntryName(lst, i) = name THEN
      hit := i
    END;
    INC(i)
  END;
  (* another case or a short name of the same folder *)
  wanted := Files.Join(dir, name);
  i := 0;
  WHILE (hit < 0) & (i < Files.Count(lst)) DO
    IF ~Files.EntryIsLink(lst, i) & Files.SameFile(Files.Join(dir
      , Files.EntryName(lst, i)), wanted) THEN
      hit := i
    END;
    INC(i)
  END;
  real := name;
  plain := FALSE;
  IF hit >= 0 THEN
    real := Files.EntryName(lst, hit);
    plain := Files.EntryIsDir(lst, hit) & ~Files.EntryIsLink(lst
      , hit)
  END
END DiskName;

(* Relative paths of the environment must stay valid after the
   change of the current folder. *)

PROCEDURE AbsEnv(key: STRING);

  VAR
    val, full: STRING;
    err: GO.Error;

BEGIN
  val := Os.Getenv(key);
  IF val # "" THEN
    full := Files.Abs(val, err);
    IF err = NIL THEN
      err := Os.Setenv(key, full)
    END
  END
END AbsEnv;

(* The search goes neither into the folder VCS_CEILING nor
   above it: tests in a folder of a working copy need that. *)

PROCEDURE IsCeiling(dir, ceiling: STRING): BOOLEAN;
  RETURN (ceiling # "") & Files.SameFile(dir, ceiling)
END IsCeiling;

(* Find the nearest folder with .myvcs, from the current one up
   to the root of the volume, make it current and set scope.
   Without one nothing changes. *)

PROCEDURE Enter*;

  VAR
    dir, real, first, ceiling: STRING;
    names: Vcol.StrList;
    found, plain: BOOLEAN;
    err: GO.Error;
    i: INTEGER;

BEGIN
  names := Vcol.NewList();
  ceiling := Os.Getenv("VCS_CEILING");
  found := FALSE;
  dir := Files.Getwd(err);
  IF err = NIL THEN
    found := HasMeta(dir);
    WHILE ~found & (Files.Dir(dir) # dir) & ~IsCeiling(Files.Dir(
      dir), ceiling) DO
      Vcol.ListAdd(names, Files.Base(dir));
      dir := Files.Dir(dir);
      found := HasMeta(dir)
    END
  END;
  IF found & (Vcol.ListLen(names) > 0) THEN
    AbsEnv("SSL_CERT_FILE");
    AbsEnv("SSL_CERT_DIR");
    err := Files.Chdir(dir);
    IF err # NIL THEN
      Vstore.Fail("Error: " + Vstore.FormatErr(err))
    END;
    FOR i := Vcol.ListLen(names) - 1 TO 0 BY -1 DO
      IF scope = "" THEN
        DiskName(".", Vcol.ListGet(names, i), real, plain);
        first := real;
        scope := real
      ELSE
        DiskName(scope, Vcol.ListGet(names, i), real, plain);
        scope := scope + "/" + real
      END;
      linked := linked OR ~plain
    END;
    IF Fold(first) = Vvalid.MetaDir THEN
      Vstore.Fail(Vcol.Cat("Error: the current folder is inside "
        , ".myvcs; run vcs in the working copy."))
    END
  END
END Enter;

(* Stop unless the files of the scope belong to the working
   copy: no link and no ignored folder on the way. *)

PROCEDURE CheckScope*;

  VAR
    m: Vscan.IgnoreMatcher;
    dirs: Vcol.Map;
    c: Vcol.Cursor;
    ignored: BOOLEAN;

BEGIN
  IF linked THEN
    Vstore.Fail("Error: '" + scope + "' is reached through a " +
      "link, which is not a part of the working copy; " +
      "nothing done.")
  END;
  IF scope # "" THEN
    m := Vscan.NewIgnoreMatcher();
    dirs := Vcol.NewMap();
    Vcol.PutSet(dirs, scope);
    Vscan.Parents(scope, dirs);
    ignored := FALSE;
    IF Vcol.First(dirs, c) THEN
      REPEAT
        IF Vscan.IsIgnored(m, Files.Base(Vcol.CurKey(c)), Vcol.
          CurKey(c)) THEN
          ignored := TRUE
        END
      UNTIL ~Vcol.Next(c)
    END;
    IF ignored THEN
      Vstore.Fail("Error: folder '" + scope + "' is ignored " +
        "(.myvcsignore or a default rule); nothing done.")
    END
  END
END CheckScope;

(* The number of leading components of rel, at most those of
   the scope, that spell the same folders; len is the length
   of that part of rel. *)

PROCEDURE Shared(rel: STRING; VAR len: INTEGER): INTEGER;

  VAR
    n, a, b, s, t: INTEGER;
    same: BOOLEAN;

BEGIN
  n := 0;
  len := 0;
  a := 0;
  s := 0;
  same := TRUE;
  WHILE same & (s < LEN(scope)) DO
    b := Strings.Find(rel, "/", a);
    IF b < 0 THEN
      b := LEN(rel)
    END;
    t := Strings.Find(scope, "/", s);
    IF t < 0 THEN
      t := LEN(scope)
    END;
    same := (a < LEN(rel)) & (Fold(Strings.Slice(rel, a, b)) =
      Fold(Strings.Slice(scope, s, t)));
    IF same THEN
      INC(n);
      len := b;
      a := b + 1;
      s := t + 1
    END
  END;
  RETURN n
END Shared;

PROCEDURE Depth(path: STRING): INTEGER;

  VAR
    n, i: INTEGER;

BEGIN
  n := 1;
  FOR i := 0 TO LEN(path) - 1 DO
    IF path[i] = "/" THEN
      INC(n)
    END
  END;
  RETURN n
END Depth;

(* The tree of a commit made in the scope: the files of head
   outside of it and the scanned ones. A file of head that is
   now a folder on the way to the scope is dropped. Folders
   above the scope keep the spelling of head. *)

PROCEDURE Merge*(head, scanned: Vcol.Map): Vcol.Map;

  VAR
    res: Vcol.Map;
    c: Vcol.Cursor;
    rel, above, rest: STRING;
    n, len, depth, best, cut, i, p: INTEGER;

BEGIN
  res := Vcol.NewMap();
  depth := Depth(scope);
  best := 0;
  above := "";
  IF Vcol.First(head, c) THEN
    REPEAT
      rel := Vcol.CurKey(c);
      n := Shared(rel, len);
      (* kept: not below the scope, not a file on its way *)
      IF (n < depth) & (len < LEN(rel)) THEN
        Vcol.Put(res, rel, Vcol.CurVal(c));
        IF n > best THEN
          best := n;
          above := Strings.Slice(rel, 0, len)
        END
      END
    UNTIL ~Vcol.Next(c)
  END;
  IF Vcol.First(scanned, c) THEN
    REPEAT
      rel := Vcol.CurKey(c);
      IF best > 0 THEN
        cut := -1;
        p := 0;
        FOR i := 1 TO best DO
          cut := Strings.Find(rel, "/", p);
          p := cut + 1
        END;
        rest := Strings.Slice(rel, cut, LEN(rel));
        rel := above + rest
      END;
      Vcol.Put(res, rel, Vcol.CurVal(c))
    UNTIL ~Vcol.Next(c)
  END;
  RETURN res
END Merge;

(* Bring back a file of .myvcs that a process killed inside
   ReplaceFileW left as <name>~RF<hex>.TMP only: the newest
   one. *)

PROCEDURE Restore(path: STRING);

  VAR
    lst: Files.List;
    name, best: STRING;
    info: Files.Info;
    i, newest: INTEGER;
    err: GO.Error;

BEGIN
  IF ~Files.Exists(path) THEN
    best := "";
    newest := 0;
    lst := Files.ListDir(Vstore.VcsDir, err);
    IF err = NIL THEN
      FOR i := 0 TO Files.Count(lst) - 1 DO
        name := Files.Join(Vstore.VcsDir, Files.EntryName(lst, i)
          );
        IF Strings.HasPrefix(Files.Base(name), Files.Base(path)
          + "~RF") & (Files.Stat(name, info) = NIL) THEN
          IF (best = "") OR (info.MtimeNs > newest) THEN
            best := name;
            newest := info.MtimeNs
          END
        END
      END
    END;
    IF best # "" THEN
      err := Vstore.Rename(best, path);
      IF err # NIL THEN
        Vstore.Fail("Error: " + Vstore.FormatErr(err))
      END
    END
  END
END Restore;

(* HEAD and the settings after a killed command; the lock is
   held. Without HEAD the next commit would start a new
   history: refuse if there are objects. *)

PROCEDURE CheckFiles*;

  VAR
    lst: Files.List;
    err: GO.Error;

BEGIN
  Restore(Vstore.HeadFile);
  Restore(Vstore.ConfigFile);
  IF ~Files.Exists(Vstore.HeadFile) THEN
    lst := Files.ListDir(Vstore.ObjectsDir, err);
    IF (err # NIL) OR (Files.Count(lst) > 0) THEN
      Vstore.Fail(Vcol.Cat("Error: .myvcs/HEAD is missing. ",
        "Write the hash of the last commit into it, ") +
        "or clone the repository again.")
    END
  END
END CheckFiles;

BEGIN
  scope := "";
  linked := FALSE
END Vroot.
