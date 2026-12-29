MODULE Sweb;

(* The web UI of the server: the dashboard, the manual, a
   directory, a file, a commit, the history of a file and the
   snapshot ZIP of HEAD. No HTTP here.

   A page is returned as text. notFound, when not "", is the
   text of a 404 answer. err tells that the page cannot be
   built; Sidx.IsBadZip(err): the archive is damaged.

   A repository is read under its read lock; Markdown is
   rendered and the page is put together after it is released.
   All procedures may run in parallel. *)

IMPORT Files, GO, Json, Sblob, Shidx, Shist, Sidx, Smd, Sops,
  Spage, Srepo, Strings, Utf8, Vcol, Vvalid;

CONST
  (* bytes of a file shown on a page *)
  ViewMax = 1048576;
  FileHistory = 16;
  HistoryLen = 50;
  PageNumberMax = 1000000000;
  DigitsMax = 4300;

VAR
  dash, bom: STRING;
  (* A file size; "?" for n < 0, a size not known. *)

PROCEDURE FmtSize*(n: INTEGER): STRING;

  VAR
    res: STRING;

BEGIN
  IF n < 0 THEN
    res := "?"
  ELSIF n < 1024 THEN
    res := Strings.IntToStr(n) + " B"
  ELSIF n < ViewMax THEN
    res := Spage.Tenths(n, 1024) + " KB"
  ELSE
    res := Spage.Tenths(n, ViewMax) + " MB"
  END;
  RETURN res
END FmtSize;

(* Without the UTF-8 character that the cut at the end of s has
   broken. *)

PROCEDURE WholeChars(s: STRING): STRING;

  VAR
    i, c, need: INTEGER;

BEGIN
  IF s # "" THEN
    i := Spage.PrevChar(s, LEN(s));
    c := ORD(s[i]);
    need := 1;
    IF c >= 0F0H THEN
      need := 4
    ELSIF c >= 0E0H THEN
      need := 3
    ELSIF c >= 0C0H THEN
      need := 2
    END;
    IF need > LEN(s) - i THEN
      s := Strings.Slice(s, 0, i)
    END
  END;
  RETURN s
END WholeChars;

(* ---- dashboard and manual ---- *)

PROCEDURE CardField(sb: Strings.Builder; info: Json.Node; key:
  STRING);
BEGIN
  Strings.Add(sb, Spage.Escape(Spage.Field(info, key)))
END CardField;

PROCEDURE Card(sb: Strings.Builder; info: Json.Node; base: STRING
  );

  VAR
    name, esc: STRING;
    ok: BOOLEAN;

BEGIN
  name := Spage.Field(info, "name");
  esc := Spage.Escape(name);
  Spage.PutLine(sb, "");
  Spage.PutLine(sb, "        <div class=`card`>");
  Spage.Put(sb, "          <div style=`display:flex; ");
  Spage.PutLine(sb,
    "justify-content:space-between; align-items:center;`>");
  Spage.Put(sb, "            <h2><a href=`/repo/");
  Strings.Add(sb, esc);
  Spage.Put(sb, "`>");
  Strings.Add(sb, esc);
  Spage.PutLine(sb, "</a></h2>");
  Spage.Put(sb, "            <span class=`badge`>");
  CardField(sb, info, "short_head");
  Spage.PutLine(sb, "</span>");
  Spage.PutLine(sb, "          </div>");
  Spage.Put(sb, "          <div>");
  CardField(sb, info, "last_msg");
  Spage.PutLine(sb, "</div>");
  Spage.Put(sb, "          <div class=`meta`>Commits: ");
  Strings.AddInt(sb, Json.Int(Json.Get(info, "commit_count"), ok)
    );
  Spage.Put(sb, " &bull; Size: ");
  CardField(sb, info, "size_kb");
  Spage.Put(sb, " KB &bull; Updated: ");
  CardField(sb, info, "last_time");
  Spage.PutLine(sb, "</div>");
  Spage.Put(sb, "          ");
  Strings.Add(sb, Spage.CloneBox("vcs clone " + base + "/" + name
    , ""));
  Spage.PutLine(sb, "");
  Spage.PutLine(sb, "        </div>");
  Spage.Put(sb, "        ")
END Card;

(* All repositories as cards; base: scheme://host. *)

PROCEDURE IndexPage*(storage, base: STRING; VAR err: GO.Error):
  STRING;

  VAR
    found: Vcol.Map;
    keys: Vcol.StrList;
    cards: Strings.Builder;
    lock: Sops.RepoLock;
    info: Json.Node;
    file, name, body, res: STRING;
    i, n: INTEGER;

BEGIN
  res := "";
  found := Srepo.Archives(storage, err);
  IF err = NIL THEN
    cards := Strings.NewBuilder();
    n := 0;
    keys := Vcol.SortedKeys(found);
    FOR i := 0 TO Vcol.ListLen(keys) - 1 DO
      file := Vcol.GetOr(found, Vcol.ListGet(keys, i), "");
      name := Strings.Slice(file, 0, LEN(file) - 4);
      lock := Sops.LockRead(name);
      info := Srepo.Summary(Files.Join(storage, file), name);
      Sops.UnlockRead(lock);
      IF info # NIL THEN
        Card(cards, info, base);
        INC(n)
      END
    END;
    IF n > 0 THEN
      body := Spage.Q("<h1 style=`margin-top:0;`>Repositories ("
        ) + Strings.IntToStr(n) + Spage.Q(
        ")</h1><div class=`grid`>") + Strings.Text(cards) +
        "</div>"
    ELSE
      body := Spage.Q(
        "<div class=`empty`><h2>No repositories yet</h2>") +
        "<p>Push your first project using <code>vcs push" +
        "</code> to see it appear here.</p></div>"
    END;
    res := Spage.WrapPage("Repositories " + dash + " vcs-server"
      , "repos", body)
  END;
  RETURN res
END IndexPage;

(* The full path of name, links in its folder resolved. *)

PROCEDURE FullPath(name: STRING): STRING;

  VAR
    full, dir: STRING;
    err: GO.Error;

BEGIN
  full := Files.Abs(name, err);
  IF err # NIL THEN
    full := name
  END;
  dir := Files.EvalSymlinks(Files.Dir(full), err);
  IF err = NIL THEN
    full := Files.Join(dir, Files.Base(full))
  END;
  RETURN full
END FullPath;

(* The Markdown file manual as a page. *)

PROCEDURE ManualPage*(manual: STRING; VAR err: GO.Error): STRING;

  VAR
    text, body, res: STRING;
    n: INTEGER;

BEGIN
  err := NIL;
  res := "";
  IF Files.Exists(manual) THEN
    text := Files.ReadText(manual, err);
    IF (err = NIL) & ~Strings.ValidUtf8(text) THEN
      n := Strings.StrToInt("the manual is not UTF-8", err)
    END;
    body := "";
    IF err = NIL THEN
      body := Spage.Q("<div class=`manual`>") + Smd.ToHtml(
        Strings.TrimPrefix(text, bom)) + "</div>"
    END
  ELSE
    body := Spage.Q(
      "<div class=`empty`><h2>MANUAL.md not found</h2>") +
      "<p>Place <code>MANUAL.md</code> at <code>" + Spage.Escape(
      FullPath(manual)) + "</code>.</p></div>"
  END;
  IF err = NIL THEN
    res := Spage.WrapPage("Manual " + dash + " vcs-server",
      "manual", body)
  END;
  RETURN res
END ManualPage;

(* ---- repository page ---- *)
(* A folder path as "src/" or "src/sub/", "" for the root. *)

PROCEDURE NormalizeDir(raw: STRING): STRING;

  VAR
    parts: Strings.List;
    sb: Strings.Builder;
    part: STRING;
    i: INTEGER;

BEGIN
  parts := Strings.Split(Strings.Replace(raw, "\", "/"), "/");
  sb := Strings.NewBuilder();
  FOR i := 0 TO Strings.Count(parts) - 1 DO
    part := Strings.Item(parts, i);
    IF (part # "") & (part # ".") & (part # "..") THEN
      Strings.Add(sb, part);
      Strings.AddChar(sb, "/")
    END
  END;
  RETURN Strings.Text(sb)
END NormalizeDir;

(* The folder names, sorted, and the file paths, sorted by name
   without case, directly under prefix. found: a path of the
   tree starts with prefix. *)

PROCEDURE Children(tree: Json.Node; prefix: STRING; VAR dirs,
  files: Vcol.StrList; VAR found: BOOLEAN);

  VAR
    dirSet, byName: Vcol.Map;
    keys: Vcol.StrList;
    path, rest, key: STRING;
    i, slash: INTEGER;

BEGIN
  dirSet := Vcol.NewMap();
  byName := Vcol.NewMap();
  found := FALSE;
  FOR i := 0 TO Json.KeyCount(tree) - 1 DO
    path := Json.KeyAt(tree, i);
    IF Strings.HasPrefix(path, prefix) THEN
      found := TRUE;
      rest := Strings.Slice(path, LEN(prefix), LEN(path));
      slash := Strings.Find(rest, "/", 0);
      IF slash >= 0 THEN
        Vcol.PutSet(dirSet, Strings.Slice(rest, 0, slash))
      ELSIF rest # "" THEN
        (* equal names stay in the order of the tree *)
        key := Strings.Lower(rest) + Utf8.Encode(0) + Strings.
          IntToStr(PageNumberMax + i);
        Vcol.Put(byName, key, path)
      END
    END
  END;
  dirs := Vcol.SortedKeys(dirSet);
  files := Vcol.NewList();
  keys := Vcol.SortedKeys(byName);
  FOR i := 0 TO Vcol.ListLen(keys) - 1 DO
    Vcol.ListAdd(files, Vcol.GetOr(byName, Vcol.ListGet(keys, i)
      , ""))
  END
END Children;

(* The first VIEW bytes of README.md or README.txt among the
   files; FALSE if there is none or it cannot be read. *)

PROCEDURE Readme(z: Sidx.Archive; tree: Json.Node; files: Vcol.
  StrList; prefix: STRING; VAR name, data: STRING): BOOLEAN;

  VAR
    path, low: STRING;
    i: INTEGER;
    more, missing, corrupt, ok, done: BOOLEAN;

BEGIN
  ok := FALSE;
  done := FALSE;
  i := 0;
  WHILE ~done & (i < Vcol.ListLen(files)) DO
    path := Vcol.ListGet(files, i);
    name := Strings.Slice(path, LEN(prefix), LEN(path));
    low := Strings.Lower(name);
    IF (low = "readme.md") OR (low = "readme.txt") THEN
      done := TRUE;
      Sblob.PeekObject(z, Spage.Field(tree, path), ViewMax, data
        , more, missing, corrupt);
      ok := ~missing & ~corrupt;
      IF more THEN
        data := WholeChars(data)
      END
    END;
    INC(i)
  END;
  RETURN ok
END Readme;

PROCEDURE ReadmeHtml(name, data: STRING): STRING;

  VAR
    body, res: STRING;

BEGIN
  res := "";
  IF Strings.ValidUtf8(data) THEN
    IF Strings.HasSuffix(Strings.Lower(name), ".md") THEN
      body := Smd.ToHtml(Strings.TrimPrefix(data, bom))
    ELSE
      body := "<pre><code>" + Spage.Escape(data) +
        "</code></pre>"
    END;
    res := Spage.Q(
      "<div class=`readme`><h3 style=`margin-top:0;`>") + Spage.
      Escape(name) + "</h3>" + body + "</div>"
  END;
  RETURN res
END ReadmeHtml;

PROCEDURE Breadcrumbs(repo, prefix: STRING): STRING;

  VAR
    parts: Strings.List;
    sb: Strings.Builder;
    esc, acc, part: STRING;
    i: INTEGER;

BEGIN
  esc := Spage.Escape(repo);
  sb := Strings.NewBuilder();
  Strings.Add(sb, Spage.Q("<div class=`breadcrumbs`>"));
  Strings.Add(sb, Spage.Q("<a href=`/repo/") + esc + Spage.Q("`>"
    ) + esc + "</a>");
  IF prefix # "" THEN
    acc := "";
    parts := Strings.Split(Strings.TrimSuffix(prefix, "/"), "/");
    FOR i := 0 TO Strings.Count(parts) - 1 DO
      part := Strings.Item(parts, i);
      acc := acc + part + "/";
      Strings.Add(sb, Spage.Q(" <span class=`sep`>/</span> "));
      Strings.Add(sb, Spage.Q("<a href=`/repo/") + esc +
        "?path=" + Spage.Quote(acc) + Spage.Q("`>") + Spage.
        Escape(part) + "</a>")
    END
  END;
  Strings.Add(sb, "</div>");
  RETURN Strings.Text(sb)
END Breadcrumbs;

PROCEDURE MetaCell(sb: Strings.Builder; html: STRING);
BEGIN
  Strings.Add(sb, Spage.Q("<td class=`meta-col`>"));
  Strings.Add(sb, html);
  Strings.Add(sb, "</td>")
END MetaCell;

(* The table of a folder; index: the history of its files. *)

PROCEDURE FolderHtml(repo, prefix: STRING; dirs, files: Vcol.
  StrList; size: Vcol.Map; index: Json.Node): STRING;

  VAR
    sb: Strings.Builder;
    last: Json.Node;
    esc, name, path, shown, res: STRING;
    i, n: INTEGER;
    ok: BOOLEAN;

BEGIN
  esc := Spage.Escape(repo);
  res := "<p class='meta'>This folder is empty.</p>";
  IF (Vcol.ListLen(dirs) > 0) OR (Vcol.ListLen(files) > 0) THEN
    sb := Strings.NewBuilder();
    shown := "/";
    IF prefix # "" THEN
      shown := Spage.Escape(prefix)
    END;
    Strings.Add(sb, "<table><thead><tr><th>" + shown + " &bull; "
      );
    Strings.AddInt(sb, Vcol.ListLen(dirs));
    Strings.Add(sb, " dirs, ");
    Strings.AddInt(sb, Vcol.ListLen(files));
    Strings.Add(sb, " files</th><th>Size</th><th>Date</th>");
    Strings.Add(sb, "<th>Commit</th><th>Author</th></tr></thead>"
      );
    Strings.Add(sb, "<tbody>");
    FOR i := 0 TO Vcol.ListLen(dirs) - 1 DO
      name := Vcol.ListGet(dirs, i);
      Strings.Add(sb, "<tr><td>" + Utf8.Encode(1F4C1H) + " ");
      Strings.Add(sb, Spage.Q("<a href=`/repo/") + esc +
        "?path=" + Spage.Quote(prefix + name + "/") + Spage.Q(
        "`>"));
      Strings.Add(sb, Spage.Escape(name) + "/</a></td>");
      FOR n := 1 TO 4 DO
        MetaCell(sb, "")
      END;
      Strings.Add(sb, "</tr>")
    END;
    FOR i := 0 TO Vcol.ListLen(files) - 1 DO
      path := Vcol.ListGet(files, i);
      name := Strings.Slice(path, LEN(prefix), LEN(path));
      Strings.Add(sb, "<tr><td>" + Utf8.Encode(1F4C4H) + " ");
      Strings.Add(sb, Spage.Q("<a href=`") + Spage.Escape(
        "/blob/" + repo + "?path=" + Spage.Quote(path)) + Spage.Q
        ("`>"));
      Strings.Add(sb, Spage.Escape(name) + "</a></td>");
      n := -1;
      ok := Vcol.GetInt(size, path, n);
      IF ~ok THEN
        n := -1
      END;
      last := NIL;
      IF Json.Len(Json.Get(index, path)) > 0 THEN
        last := Json.At(Json.Get(index, path), 0)
      END;
      MetaCell(sb, Spage.Escape(FmtSize(n)));
      MetaCell(sb, Spage.Escape(Spage.Field(last, "timestamp")));
      MetaCell(sb, Spage.CommitLink(repo, Spage.Field(last,
        "hash"), 8));
      MetaCell(sb, Spage.Escape(Spage.Field(last, "author")));
      Strings.Add(sb, "</tr>")
    END;
    Strings.Add(sb, "</tbody></table>");
    res := Strings.Text(sb)
  END;
  RETURN res
END FolderHtml;

(* The body of a repository page; table: its folder. *)

PROCEDURE RepoBody(repo, prefix, base, table, readme: STRING;
  info: Json.Node): STRING;

  VAR
    sb: Strings.Builder;
    esc: STRING;
    ok: BOOLEAN;

BEGIN
  esc := Spage.Escape(repo);
  sb := Strings.NewBuilder();
  Spage.PutLine(sb, "");
  Spage.PutLine(sb, "    <div class=`panel`>");
  Spage.Put(sb, "      <div style=`display:flex; ");
  Spage.Put(sb,
    "justify-content:space-between; align-items:center; ");
  Spage.PutLine(sb, "flex-wrap:wrap; gap:12px;`>");
  Spage.PutLine(sb, "        <div>");
  Spage.Put(sb, "          <h1 style=`margin:0; ");
  Spage.Put(sb, "color:var(--accent);`>");
  Strings.Add(sb, esc);
  Spage.PutLine(sb, "</h1>");
  Spage.Put(sb, "          <div class=`meta`>HEAD: <code>");
  Strings.Add(sb, Spage.Escape(Spage.Field(info, "short_head")));
  Spage.Put(sb, "</code> &bull; Commits: ");
  Strings.AddInt(sb, Json.Int(Json.Get(info, "commit_count"), ok)
    );
  Spage.Put(sb, " &bull; Archive: ");
  Strings.Add(sb, Spage.Field(info, "size_kb"));
  Spage.PutLine(sb, " KB</div>");
  Spage.PutLine(sb, "        </div>");
  Spage.Put(sb, "        <a class=`btn` href=`/snapshot/");
  Strings.Add(sb, esc);
  Spage.PutLine(sb, "`>Download Snapshot (.zip)</a>");
  Spage.PutLine(sb, "      </div>");
  Spage.Put(sb, "      ");
  Strings.Add(sb, Spage.CloneBox("vcs clone " + base + "/" + repo
    , "margin-top:14px;"));
  Spage.PutLine(sb, "");
  Spage.PutLine(sb, "    </div>");
  Spage.PutLine(sb, "    <div class=`panel`>");
  Spage.Put(sb, "      ");
  Strings.Add(sb, Breadcrumbs(repo, prefix));
  Spage.PutLine(sb, "");
  Spage.Put(sb, "      ");
  Strings.Add(sb, table);
  Spage.PutLine(sb, "");
  Spage.Put(sb, "      ");
  Strings.Add(sb, readme);
  Spage.PutLine(sb, "");
  Spage.PutLine(sb, "    </div>");
  Spage.Put(sb, "    <div class=`panel`>");
  Spage.Put(sb, "<h3 style=`margin-top:0;`>Recent Commits</h3>");
  Strings.Add(sb, Spage.CommitsTable(repo, Json.Get(info,
    "commits"), 0, Srepo.Recent));
  Spage.PutLine(sb, "</div>");
  Spage.Put(sb, "    ");
  RETURN Strings.Text(sb)
END RepoBody;

(* The files of a folder of HEAD (path), its README and the
   last commits. *)

PROCEDURE RepoPage*(storage, repo, path, base: STRING; VAR
  notFound: STRING; VAR err: GO.Error): STRING;

  VAR
    r: Srepo.Repo;
    info, tree, index: Json.Node;
    dirs, files: Vcol.StrList;
    size: Vcol.Map;
    prefix, name, data, readme, res: STRING;
    found, hasReadme: BOOLEAN;

BEGIN
  res := "";
  prefix := NormalizeDir(path);
  IF Srepo.OpenRepo(storage, repo, r, notFound, err) THEN
    info := Srepo.Details(r, repo, err);
    index := NIL;
    size := NIL;
    hasReadme := FALSE;
    IF err = NIL THEN
      tree := Json.Get(info, "tree");
      Children(tree, prefix, dirs, files, found);
      IF Json.KeyCount(tree) > 0 THEN
        hasReadme := Readme(r.a.z, tree, files, prefix, name,
          data);
        index := Shidx.RepoIndex(r.path, r.a.z, Spage.Field(info
          , "head"), err);
        IF err = NIL THEN
          size := Srepo.FileSizes(r.a.z, tree, files, err)
        END
      END
    END;
    Srepo.CloseRepo(r);
    IF (err = NIL) & (prefix # "") & ~found THEN
      notFound := "Directory not found"
    ELSIF err = NIL THEN
      readme := "";
      IF hasReadme THEN
        readme := ReadmeHtml(name, data)
      END;
      res := Spage.WrapPage(repo + " " + dash + " vcs-server",
        "repos", RepoBody(repo, prefix, base, FolderHtml(repo,
        prefix, dirs, files, size, index), readme, info))
    END
  END;
  RETURN res
END RepoPage;

(* ---- file, commit and history pages ---- *)

PROCEDURE Numbered(text: STRING): STRING;

  VAR
    sb: Strings.Builder;
    line, num: STRING;
    pos, n: INTEGER;

BEGIN
  sb := Strings.NewBuilder();
  Strings.Add(sb, "<pre><code>");
  pos := 0;
  n := 0;
  WHILE Spage.NextLine(text, pos, line) DO
    INC(n);
    IF n > 1 THEN
      Strings.AddChar(sb, 0AX)
    END;
    num := Strings.IntToStr(n);
    IF LEN(num) < 4 THEN
      Strings.Add(sb, Strings.Repeat(" ", 4 - LEN(num)))
    END;
    Strings.Add(sb, num);
    Strings.Add(sb, " | ");
    Strings.Add(sb, Spage.Escape(line))
  END;
  Strings.Add(sb, "</code></pre>");
  RETURN Strings.Text(sb)
END Numbered;

PROCEDURE HistoryUrl(repo, path: STRING): STRING;
  RETURN "/history/" + Spage.Escape(repo) + "?path=" + Spage.
    Quote(path)
END HistoryUrl;

(* A file of HEAD (its first ViewMax bytes) and its last
   changes. *)

PROCEDURE BlobPage*(storage, repo, path: STRING; VAR notFound:
  STRING; VAR err: GO.Error): STRING;

  VAR
    r: Srepo.Repo;
    info, index, changes: Json.Node;
    blob, data, content, link, body, res: STRING;
    more, missing, corrupt, ok: BOOLEAN;

BEGIN
  res := "";
  blob := "";
  notFound := "";
  err := NIL;
  IF path = "" THEN
    notFound := "File not found"
  ELSIF Srepo.OpenRepo(storage, repo, r, notFound, err) THEN
    info := Srepo.Details(r, repo, err);
    IF err = NIL THEN
      blob := Spage.Field(Json.Get(info, "tree"), path);
      IF blob = "" THEN
        notFound := "File not in HEAD"
      ELSE
        Sblob.PeekObject(r.a.z, blob, ViewMax, data, more,
          missing, corrupt);
        index := Shidx.RepoIndex(r.path, r.a.z, Spage.Field(info
          , "head"), err)
      END
    END;
    Srepo.CloseRepo(r)
  END;
  IF (blob # "") & (err = NIL) THEN
    changes := Json.Get(index, path);
    link := "";
    IF Json.Len(changes) > FileHistory THEN
      link := Spage.Q("<p><a href=`") + HistoryUrl(repo, path) +
        Spage.Q("`>All history (") + Strings.IntToStr(Json.Len(
        changes)) + " commits)</a></p>"
    END;
    IF more THEN
      data := WholeChars(data)
    END;
    IF missing THEN
      content := "<p class='meta'>Object is missing.</p>"
    ELSIF corrupt THEN
      content := "<p class='meta'>Object is corrupted.</p>"
    ELSIF Strings.ValidUtf8(data) THEN
      content := Numbered(data)
    ELSE
      content := "<p class='meta'>Binary file.</p>"
    END;
    IF more THEN
      content := "<p class='meta'>Large file: only the first " +
        FmtSize(ViewMax) + " is shown.</p>" + content
    END;
    body := Utf8.Encode(10) + Spage.Q("    <div class=`panel`>")
      + Utf8.Encode(10) + "      " + Spage.PageHeader(repo, path
      , "") + Utf8.Encode(10) + "      " + content + Utf8.Encode(
      10) + "    </div>" + Utf8.Encode(10);
    body := body + Spage.Q("    <div class=`panel`>") + Spage.Q(
      "<h3 style=`margin-top:0;`>History (last ") + Strings.
      IntToStr(FileHistory) + " changes)</h3>" + Spage.
      CommitsTable(repo, changes, 0, FileHistory) + link +
      "</div>" + Utf8.Encode(10) + "    ";
    res := Spage.WrapPage(path + " " + dash + " " + repo, "repos"
      , body)
  END;
  RETURN res
END BlobPage;

PROCEDURE MetaRow(sb: Strings.Builder; key, value: STRING);
BEGIN
  Strings.Add(sb, "<tr><th>" + key + "</th><td>" + value +
    "</td></tr>")
END MetaRow;

(* The integer under key of the object node. *)
(* The number key of node, "?" if it was not counted. *)

PROCEDURE IntText(node: Json.Node; key: STRING): STRING;

  VAR
    text: STRING;
    ok: BOOLEAN;

BEGIN
  text := "?";
  IF Json.Has(node, key) THEN
    text := Strings.IntToStr(Json.Int(Json.Get(node, key), ok))
  END;
  RETURN text
END IntText;

PROCEDURE CommitBody(repo, sha: STRING; d: Json.Node): STRING;

  VAR
    sb, rows, diffs: Strings.Builder;
    c, files, f, lines: Json.Node;
    parent, title, status, path, note, nl, num: STRING;
    i: INTEGER;

BEGIN
  nl := Utf8.Encode(10);
  c := Json.Get(d, "commit");
  files := Json.Get(d, "files");
  parent := Spage.CommitLink(repo, Spage.Field(d, "parent"), 10);
  IF parent = "" THEN
    parent := "(none)"
  END;
  title := Spage.Field(c, "message");
  IF title = "" THEN
    title := Vvalid.CutRunes(sha, 10)
  END;
  rows := Strings.NewBuilder();
  diffs := Strings.NewBuilder();
  FOR i := 0 TO Json.Len(files) - 1 DO
    f := Json.At(files, i);
    status := Spage.Field(f, "status");
    path := Spage.Field(f, "path");
    num := Strings.IntToStr(i);
    Strings.Add(rows, Spage.Q("<tr><td class=`st-") + status +
      Spage.Q("`>") + status + Spage.Q("</td><td><a href=`#f") +
      num + Spage.Q("`>") + Spage.Escape(path));
    Strings.Add(rows, Spage.Q(
      "</a></td><td class=`meta-col st-A`>+") + IntText(f, "add"
      ) + Spage.Q("</td><td class=`meta-col st-D`>&minus;") +
      IntText(f, "del") + "</td></tr>");
    Strings.Add(diffs, Spage.Q("<div class=`diff-file` id=`f") +
      num + Spage.Q("`><h4><span class=`st-") + status + Spage.Q(
      "`>") + status + "</span> ");
    Strings.Add(diffs, Spage.Escape(path) + Spage.Q(
      " <a class=`meta` href=`") + HistoryUrl(repo, path) + Spage
      .Q("`>history</a></h4>"));
    lines := Json.Get(f, "lines");
    IF Json.Len(lines) > 0 THEN
      Strings.Add(diffs, Spage.DiffHtml(lines))
    END;
    note := Spage.Field(f, "note");
    IF note # "" THEN
      Strings.Add(diffs, Spage.Q("<p class=`meta`>") + Spage.
        Escape(note) + "</p>")
    END;
    Strings.Add(diffs, "</div>")
  END;
  sb := Strings.NewBuilder();
  Strings.Add(sb, nl + Spage.Q("        <div class=`panel`>") +
    nl);
  Strings.Add(sb, "          " + Spage.PageHeader(repo, title,
    "Commit") + nl);
  Strings.Add(sb, Spage.Q("          <table class=`md`>"));
  MetaRow(sb, "Commit", "<code>" + Spage.Escape(sha) + "</code>")
    ;
  MetaRow(sb, "Parent", parent);
  MetaRow(sb, "Author", Spage.Escape(Spage.Field(c, "author")));
  MetaRow(sb, "Date", Spage.Escape(Spage.Field(c, "timestamp")));
  MetaRow(sb, "Message", Spage.Escape(Spage.Field(c, "message")))
    ;
  Strings.Add(sb, "</table>" + nl + "        </div>" + nl);
  Strings.Add(sb, Spage.Q("        <div class=`panel`>"));
  IF Json.Len(files) > 0 THEN
    Strings.Add(sb, "<table><thead><tr><th></th><th>File</th>");
    Strings.Add(sb, "<th>+</th><th>&minus;</th></tr></thead>");
    Strings.Add(sb, "<tbody>" + Strings.Text(rows) +
      "</tbody></table>")
  ELSE
    Strings.Add(sb, "<p class='meta'>No file changes.</p>")
  END;
  Strings.Add(sb, Strings.Text(diffs));
  Strings.Add(sb, "</div>" + nl + "        ");
  RETURN Strings.Text(sb)
END CommitBody;

(* Commit data, changed files and their diffs. *)

PROCEDURE CommitPage*(storage, repo, sha: STRING; VAR notFound:
  STRING; VAR err: GO.Error): STRING;

  VAR
    r: Srepo.Repo;
    ctx: Shist.ArchCtx;
    d: Json.Node;
    res: STRING;

BEGIN
  res := "";
  d := NIL;
  notFound := "";
  err := NIL;
  IF ~Vvalid.IsSha(sha) THEN
    notFound := "Commit not found"
  ELSIF Srepo.OpenRepo(storage, repo, r, notFound, err) THEN
    ctx := Shist.NewArchCtx(r.a.z);
    d := Shist.CommitDiff(ctx, Shist.ArchGet, Shist.ArchPeek, sha
      );
    err := ctx.err;
    Srepo.CloseRepo(r);
    IF (err = NIL) & (d = NIL) THEN
      notFound := "Commit not found"
    END
  END;
  IF (d # NIL) & (err = NIL) THEN
    res := Spage.WrapPage(Vvalid.CutRunes(sha, 10) + " " + dash
      + " " + repo, "repos", CommitBody(repo, sha, d))
  END;
  RETURN res
END CommitPage;

(* The page number text as Python int() reads it, 1 at least;
   1 if it is no number. *)

PROCEDURE PageNumber(s: STRING): INTEGER;

  VAR
    i, n, rune, size, k, digits: INTEGER;
    ok, neg, digit: BOOLEAN;

BEGIN
  s := Spage.Strip(s);
  i := 0;
  neg := Strings.HasPrefix(s, "-");
  IF neg OR Strings.HasPrefix(s, "+") THEN
    i := 1
  END;
  n := 0;
  digits := 0;
  ok := TRUE;
  digit := FALSE;
  WHILE ok & (i < LEN(s)) DO
    Utf8.Decode(s, i, rune, size);
    IF Utf8.IsDigit(rune) THEN
      (* the digits of a script come in tens, from its zero *)
      k := 0;
      WHILE (k < 59) & Utf8.IsDigit(rune - k - 1) DO
        INC(k)
      END;
      IF n < PageNumberMax THEN
        n := n * 10 + k MOD 10
      END;
      INC(digits);
      digit := TRUE
    ELSE
      ok := (rune = ORD("_")) & digit;
      digit := FALSE
    END;
    i := i + size
  END;
  IF ~ok OR ~digit OR neg OR (digits > DigitsMax) OR (n < 1) THEN
    n := 1
  END;
  RETURN n
END PageNumber;

PROCEDURE PageLink(repo, path: STRING; n: INTEGER; text: STRING)
  : STRING;
  RETURN Spage.Q("<a href=`") + HistoryUrl(repo, path) +
    "&amp;page=" + Strings.IntToStr(n) + Spage.Q("`>") + text +
    "</a>"
END PageLink;

(* The history of one file, HistoryLen commits a page. *)

PROCEDURE HistoryPage*(storage, repo, path, page: STRING; VAR
  notFound: STRING; VAR err: GO.Error): STRING;

  VAR
    r: Srepo.Repo;
    commits: Json.Node;
    head, nav, body, nl, res: STRING;
    n, total, pages, first, last: INTEGER;

BEGIN
  res := "";
  commits := NIL;
  IF Srepo.OpenRepo(storage, repo, r, notFound, err) THEN
    head := Sidx.ReadHead(r.a.z, err);
    IF err = NIL THEN
      commits := Json.Get(Shidx.RepoIndex(r.path, r.a.z, head,
        err), path)
    END;
    Srepo.CloseRepo(r);
    total := Json.Len(commits);
    IF (err = NIL) & (total = 0) THEN
      notFound := "No history for this path"
    ELSIF err = NIL THEN
      pages := (total + HistoryLen - 1) DIV HistoryLen;
      n := PageNumber(page);
      IF n > pages THEN
        n := pages
      END;
      first := (n - 1) * HistoryLen;
      last := first + HistoryLen;
      IF last > total THEN
        last := total
      END;
      nav := "";
      IF n > 1 THEN
        nav := PageLink(repo, path, n - 1, "&larr; Newer") +
          " &bull; "
      END;
      nav := nav + "Commits " + Strings.IntToStr(first + 1) +
        "&ndash;" + Strings.IntToStr(last) + " of " + Strings.
        IntToStr(total);
      IF n < pages THEN
        nav := nav + " &bull; " + PageLink(repo, path, n + 1,
          "Older &rarr;")
      END;
      nl := Utf8.Encode(10);
      body := nl + Spage.Q("        <div class=`panel`>") + nl +
        "          " + Spage.PageHeader(repo, path, "History") +
        nl;
      body := body + Spage.Q("          <p class=`meta`>") + nav
        + "</p>" + nl + "          " + Spage.CommitsTable(repo,
        commits, first, last) + nl + "        </div>" + nl +
        "        ";
      res := Spage.WrapPage("History of " + path + " " + dash +
        " " + repo, "repos", body)
    END
  END;
  RETURN res
END HistoryPage;

(* ---- snapshot ---- *)
(* The files of HEAD as a deflated ZIP in a temporary file,
   whose name is returned: the caller sends and removes it.
   "" with notFound or err: no file is left. *)

PROCEDURE Snapshot*(storage, repo: STRING; VAR notFound: STRING;
  VAR err: GO.Error): STRING;

  VAR
    r: Srepo.Repo;
    info: Json.Node;
    f: Files.File;
    name: STRING;
    ok, got: BOOLEAN;
    cerr: GO.Error;

BEGIN
  name := "";
  IF Srepo.OpenRepo(storage, repo, r, notFound, err) THEN
    info := Srepo.Details(r, repo, err);
    IF err = NIL THEN
      ok := Json.Bool(Json.Get(info, "tree_ok"), got);
      IF ~ok THEN
        err := Sidx.BadZip("HEAD commit or tree is unreadable")
      END
    END;
    IF err = NIL THEN
      f := Files.TempFile("", "vcs-snap-*.zip", err)
    END;
    IF err = NIL THEN
      name := Files.Name(f);
      err := Files.Close(f);
      IF err = NIL THEN
        err := Srepo.FillZip(name, repo, r.a.z, Json.Get(info,
          "tree"))
      END;
      IF err # NIL THEN
        cerr := Files.Remove(name);
        name := ""
      END
    END;
    Srepo.CloseRepo(r)
  END;
  RETURN name
END Snapshot;

BEGIN
  dash := Spage.Dash();
  bom := Utf8.Encode(0FEFFH)
END Sweb.
