MODULE Spage;

(* Text and HTML helpers of the server pages, as Python does
   them: html.escape, urllib.parse.quote, str.strip and
   splitlines; the page shell with its CSS and script; the
   parts that several pages use. In literal HTML a backquote
   stands for the double quote. *)

IMPORT Json, Strings, Utf8, Vvalid;

VAR
  quote, lineSep, paraSep, nextLine: STRING;
  (* n / unit with one decimal, half to even, as Python formats
   the exact quotient. *)

PROCEDURE Tenths*(n, unit: INTEGER): STRING;

  VAR
    whole, d, r: INTEGER;

BEGIN
  whole := n DIV unit;
  r := n MOD unit * 10;
  d := r DIV unit;
  r := r MOD unit;
  IF (2 * r > unit) OR (2 * r = unit) & ODD(d) THEN
    INC(d)
  END;
  IF d = 10 THEN
    d := 0;
    INC(whole)
  END;
  RETURN Strings.IntToStr(whole) + "." + Strings.IntToStr(d)
END Tenths;

(* The dash of the titles. *)

PROCEDURE Dash*(): STRING;
  RETURN Utf8.Encode(2014H)
END Dash;

PROCEDURE IsSpace*(rune: INTEGER): BOOLEAN;
  RETURN Utf8.IsSpace(rune) OR (rune >= 1CH) & (rune <= 1FH)
END IsSpace;

(* The index of the first character of s from i that is no
   white space. *)

PROCEDURE SkipSpace*(s: STRING; i: INTEGER): INTEGER;

  VAR
    rune, size: INTEGER;
    more: BOOLEAN;

BEGIN
  more := TRUE;
  WHILE more & (i < LEN(s)) DO
    Utf8.Decode(s, i, rune, size);
    more := IsSpace(rune);
    IF more THEN
      i := i + size
    END
  END;
  RETURN i
END SkipSpace;

(* The start of the character that ends before i > 0. *)

PROCEDURE PrevChar*(s: STRING; i: INTEGER): INTEGER;
BEGIN
  DEC(i);
  WHILE (i > 0) & (ORD(s[i]) DIV 64 = 2) DO
    DEC(i)
  END;
  RETURN i
END PrevChar;

(* The length of s without the white space at its end. *)

PROCEDURE TextEnd*(s: STRING): INTEGER;

  VAR
    i, j, rune, size: INTEGER;
    more: BOOLEAN;

BEGIN
  i := LEN(s);
  more := TRUE;
  WHILE more & (i > 0) DO
    j := PrevChar(s, i);
    Utf8.Decode(s, j, rune, size);
    more := IsSpace(rune);
    IF more THEN
      i := j
    END
  END;
  RETURN i
END TextEnd;

PROCEDURE Strip*(s: STRING): STRING;
  RETURN Strings.Slice(s, SkipSpace(s, 0), TextEnd(s))
END Strip;

(* The length in bytes of the line break at s[i], or 0. *)

PROCEDURE BreakAt(s: STRING; i: INTEGER): INTEGER;

  VAR
    n, c: INTEGER;

BEGIN
  n := 0;
  c := ORD(s[i]);
  IF c = 13 THEN
    n := 1;
    IF (i + 1 < LEN(s)) & (ORD(s[i + 1]) = 10) THEN
      n := 2
    END
  ELSIF (c >= 10) & (c <= 12) OR (c >= 28) & (c <= 30) THEN
    n := 1
  ELSIF (c = 0C2H) & (Strings.Slice(s, i, i + 2) = nextLine) THEN
    n := 2
  ELSIF (c = 0E2H) & ((Strings.Slice(s, i, i + 3) = lineSep) OR (
    Strings.Slice(s, i, i + 3) = paraSep)) THEN
    n := 3
  END;
  RETURN n
END BreakAt;

(* The next line of s from pos, without its break, as
   str.splitlines gives them; FALSE at the end. *)

PROCEDURE NextLine*(s: STRING; VAR pos: INTEGER; VAR line: STRING
  ): BOOLEAN;

  VAR
    i, n: INTEGER;
    found: BOOLEAN;

BEGIN
  found := pos < LEN(s);
  line := "";
  IF found THEN
    i := pos;
    n := 0;
    WHILE (n = 0) & (i < LEN(s)) DO
      n := BreakAt(s, i);
      IF n = 0 THEN
        INC(i)
      END
    END;
    line := Strings.Slice(s, pos, i);
    pos := i + n
  END;
  RETURN found
END NextLine;

PROCEDURE Escape*(s: STRING): STRING;
BEGIN
  s := Strings.Replace(s, "&", "&amp;");
  s := Strings.Replace(s, "<", "&lt;");
  s := Strings.Replace(s, ">", "&gt;");
  s := Strings.Replace(s, quote, "&quot;");
  RETURN Strings.Replace(s, "'", "&#x27;")
END Escape;

(* Percent encoding of the bytes of s; "/" stays. *)

PROCEDURE Quote*(s: STRING): STRING;

  VAR
    sb: Strings.Builder;
    i: INTEGER;
    ch: CHAR;

BEGIN
  sb := Strings.NewBuilder();
  FOR i := 0 TO LEN(s) - 1 DO
    ch := s[i];
    IF (ch >= "a") & (ch <= "z") OR (ch >= "A") & (ch <= "Z") OR
      (ch >= "0") & (ch <= "9") OR (ch = "_") OR (ch = ".") OR (
      ch = "-") OR (ch = "~") OR (ch = "/") THEN
      Strings.AddChar(sb, ch)
    ELSE
      Strings.AddChar(sb, "%");
      Strings.Add(sb, Strings.Upper(Strings.Hex(ORD(ch), 2)))
    END
  END;
  RETURN Strings.Text(sb)
END Quote;

(* A literal of a page: "`" is the double quote. *)

PROCEDURE Q*(s: STRING): STRING;
  RETURN Strings.Replace(s, "`", quote)
END Q;

(* Add a literal to a page. *)

PROCEDURE Put*(sb: Strings.Builder; s: STRING);
BEGIN
  Strings.Add(sb, Q(s))
END Put;

PROCEDURE PutLine*(sb: Strings.Builder; s: STRING);
BEGIN
  Put(sb, s);
  Strings.AddChar(sb, 0AX)
END PutLine;

PROCEDURE BaseStyle(sb: Strings.Builder);
BEGIN
  PutLine(sb, "  :root {");
  Put(sb, "    --bg: #0f172a; --card: #1e293b; --border: ");
  PutLine(sb, "#334155;");
  Put(sb, "    --text: #f1f5f9; --muted: #94a3b8; --accent: ");
  PutLine(sb, "#38bdf8;");
  PutLine(sb, "    --code-bg: #0b1120;");
  PutLine(sb, "  }");
  PutLine(sb, "  * { box-sizing: border-box; }");
  PutLine(sb, "  body {");
  Put(sb, "    margin: 0; font-family: -apple-system, ");
  Put(sb, "BlinkMacSystemFont, `Segoe UI`, Roboto, ");
  PutLine(sb, "sans-serif;");
  Put(sb, "    background: var(--bg); color: var(--text); ");
  PutLine(sb, "line-height: 1.6;");
  PutLine(sb, "  }");
  PutLine(sb, "  header {");
  Put(sb, "    background: var(--card); border-bottom: 1px ");
  PutLine(sb, "solid var(--border);");
  Put(sb, "    padding: 0 24px; display: flex; align-items: ");
  PutLine(sb, "center; gap: 24px; height: 56px;");
  PutLine(sb, "  }");
  Put(sb, "  header .brand { font-weight: 700; font-size: 18px;")
    ;
  PutLine(sb, " color: var(--accent); text-decoration: none; }");
  PutLine(sb, "  nav a {");
  Put(sb, "    color: var(--muted); text-decoration: none; ");
  PutLine(sb, "padding: 16px 8px;");
  Put(sb, "    border-bottom: 2px solid transparent; ");
  PutLine(sb, "font-weight: 500;");
  PutLine(sb, "  }");
  PutLine(sb, "  nav a:hover { color: var(--text); }");
  Put(sb, "  nav a.active { color: var(--text); ");
  PutLine(sb, "border-bottom-color: var(--accent); }");
  Put(sb, "  main { max-width: 980px; margin: 32px auto; ");
  PutLine(sb, "padding: 0 20px; }");
  Put(sb, "  .grid { display: grid; grid-template-columns: ");
  Put(sb, "repeat(auto-fill, minmax(300px, 1fr)); gap: 16px; ");
  PutLine(sb, "}")
END BaseStyle;

PROCEDURE CardStyle(sb: Strings.Builder);
BEGIN
  PutLine(sb, "  .card {");
  Put(sb, "    background: var(--card); border: 1px solid ");
  PutLine(sb, "var(--border); border-radius: 10px;");
  Put(sb, "    padding: 18px; display: flex; flex-direction: ");
  PutLine(sb, "column; gap: 10px;");
  PutLine(sb, "  }");
  Put(sb, "  .card h2 { margin: 0; font-size: 18px; color: ");
  PutLine(sb, "var(--accent); }");
  Put(sb, "  .card h2 a { color: var(--accent); ");
  PutLine(sb, "text-decoration: none; }");
  PutLine(sb,
    "  .card h2 a:hover { text-decoration: underline; }");
  PutLine(sb, "  .meta { font-size: 13px; color: var(--muted); }"
    );
  PutLine(sb, "  .badge {");
  Put(sb, "    display: inline-block; background: ");
  PutLine(sb, "var(--code-bg); border: 1px solid var(--border);")
    ;
  Put(sb, "    padding: 2px 8px; border-radius: 6px; ");
  Put(sb, "font-family: monospace; font-size: 12px; color: ");
  PutLine(sb, "var(--accent);");
  PutLine(sb, "  }");
  PutLine(sb, "  .clone-box {");
  Put(sb, "    background: var(--code-bg); border: 1px solid ");
  PutLine(sb, "var(--border); border-radius: 6px;");
  Put(sb, "    padding: 6px 6px 6px 10px; font-family: ");
  PutLine(sb, "monospace; font-size: 12px; white-space: nowrap;")
    ;
  PutLine(sb, "    display: flex; align-items: center; gap: 8px;"
    );
  PutLine(sb, "  }");
  PutLine(sb, "  .clone-box .cmd { flex: 1; overflow-x: auto; }")
    ;
  PutLine(sb, "  .copy-btn {");
  Put(sb, "    background: var(--card); color: var(--accent); ");
  PutLine(sb, "border: 1px solid var(--border);");
  Put(sb, "    border-radius: 5px; padding: 3px 10px; ");
  PutLine(sb, "font-size: 12px; cursor: pointer; flex: none;");
  PutLine(sb, "  }");
  PutLine(sb,
    "  .copy-btn:hover { border-color: var(--accent); }");
  Put(sb, "  td.meta-col { white-space: nowrap; color: ");
  PutLine(sb, "var(--muted); font-size: 13px; }")
END CardStyle;

PROCEDURE DiffStyle(sb: Strings.Builder);
BEGIN
  PutLine(sb, "  pre.diff .add { color: #4ade80; }");
  PutLine(sb, "  pre.diff .del { color: #f87171; }");
  PutLine(sb, "  pre.diff .hunk { color: var(--accent); }");
  Put(sb, "  .st-A { color: #4ade80; } .st-D { color: #f87171; ")
    ;
  PutLine(sb, "} .st-M { color: #facc15; }");
  PutLine(sb, "  .diff-file h4 { margin: 18px 0 6px 0; }");
  PutLine(sb, "  .btn {");
  Put(sb, "    display: inline-block; background: ");
  PutLine(sb, "var(--accent); color: #0f172a; font-weight: 600;")
    ;
  Put(sb, "    padding: 6px 14px; border-radius: 6px; ");
  PutLine(sb, "text-decoration: none; font-size: 13px;");
  PutLine(sb, "  }");
  PutLine(sb, "  .btn:hover { opacity: 0.9; }");
  PutLine(sb, "  .panel {");
  Put(sb, "    background: var(--card); border: 1px solid ");
  PutLine(sb, "var(--border); border-radius: 10px;");
  PutLine(sb, "    padding: 20px; margin-bottom: 20px;");
  PutLine(sb, "  }");
  PutLine(sb, "  .manual {");
  Put(sb, "    background: var(--card); border: 1px solid ");
  PutLine(sb,
    "var(--border); border-radius: 10px; padding: 28px;");
  PutLine(sb, "  }");
  Put(sb, "  .manual h1, .manual h2, .manual h3 { color: ");
  PutLine(sb, "var(--accent); margin-top: 1.4em; }");
  PutLine(sb, "  .manual h1 { margin-top: 0; }")
END DiffStyle;

PROCEDURE TextStyle(sb: Strings.Builder);
BEGIN
  PutLine(sb, "  pre {");
  Put(sb, "    background: var(--code-bg); border: 1px solid ");
  PutLine(sb, "var(--border); border-radius: 8px;");
  Put(sb, "    padding: 14px; overflow-x: auto; font-size: ");
  PutLine(sb, "13px; line-height: 1.45;");
  PutLine(sb, "  }");
  PutLine(sb, "  code {");
  Put(sb, "    font-family: ui-monospace, SFMono-Regular, ");
  PutLine(sb, "Menlo, Consolas, monospace;");
  Put(sb, "    background: var(--code-bg); padding: 2px 5px; ");
  PutLine(sb, "border-radius: 4px; font-size: 0.9em;");
  PutLine(sb, "  }");
  PutLine(sb, "  pre code { background: none; padding: 0; }");
  Put(sb, "  table { width: 100%; border-collapse: collapse; ");
  PutLine(sb, "margin: 12px 0; font-size: 14px; }");
  Put(sb, "  th, td { border: 1px solid var(--border); ");
  PutLine(sb, "padding: 8px 12px; text-align: left; }");
  Put(sb, "  th { background: var(--code-bg); color: ");
  PutLine(sb, "var(--accent); }");
  PutLine(sb,
    "  .table-wrap { overflow-x: auto; margin: 12px 0; }");
  PutLine(sb, "  .table-wrap table { margin: 0; }");
  PutLine(sb, "  table.md td { vertical-align: top; }");
  PutLine(sb,
    "  table.md td:first-child { white-space: nowrap; }");
  PutLine(sb, "  table.md code { white-space: nowrap; }");
  PutLine(sb, "  a { color: var(--accent); }");
  Put(sb, "  td a { color: var(--accent); text-decoration: ");
  PutLine(sb, "none; }");
  PutLine(sb, "  td a:hover { text-decoration: underline; }");
  Put(sb, "  hr { border: 0; border-top: 1px solid ");
  PutLine(sb, "var(--border); margin: 24px 0; }")
END TextStyle;

PROCEDURE ReadmeStyle(sb: Strings.Builder);
BEGIN
  PutLine(sb, "  .empty {");
  Put(sb, "    background: var(--card); border: 1px dashed ");
  PutLine(sb, "var(--border); border-radius: 10px;");
  Put(sb, "    padding: 40px; text-align: center; color: ");
  PutLine(sb, "var(--muted);");
  PutLine(sb, "  }");
  Put(sb, "  .breadcrumbs { font-size: 14px; margin-bottom: ");
  PutLine(sb, "14px; color: var(--muted); }");
  Put(sb, "  .breadcrumbs a { color: var(--accent); ");
  PutLine(sb, "text-decoration: none; }");
  Put(sb, "  .breadcrumbs a:hover { text-decoration: ");
  PutLine(sb, "underline; }");
  Put(sb, "  .breadcrumbs .sep { margin: 0 6px; color: ");
  PutLine(sb, "var(--muted); }");
  PutLine(sb, "  .readme {");
  Put(sb, "    background: var(--card); border: 1px solid ");
  PutLine(sb, "var(--border); border-radius: 10px;");
  PutLine(sb, "    padding: 22px; margin-top: 20px;");
  PutLine(sb, "  }");
  Put(sb, "  .readme h1, .readme h2, .readme h3 { color: ");
  PutLine(sb, "var(--accent); }");
  Put(sb, "  .readme h3:first-child { color: var(--muted); ");
  Put(sb, "font-size: 14px; font-weight: 500; margin-bottom: ");
  PutLine(sb, "14px; }")
END ReadmeStyle;

PROCEDURE CopyScript(sb: Strings.Builder);
BEGIN
  PutLine(sb, "<script>");
  PutLine(sb, "function copyCmd(btn) {");
  PutLine(sb,
    "  var text = btn.previousElementSibling.textContent;");
  PutLine(sb, "  function done() {");
  PutLine(sb, "    btn.textContent = `Copied`;");
  Put(sb, "    setTimeout(function () { btn.textContent = ");
  PutLine(sb, "`Copy`; }, 1500);");
  PutLine(sb, "  }");
  PutLine(sb, "  function fallback() {");
  Put(sb, "    /* navigator.clipboard needs https or ");
  PutLine(sb, "localhost */");
  PutLine(sb, "    var ta = document.createElement(`textarea`);")
    ;
  PutLine(sb, "    ta.value = text;");
  PutLine(sb, "    ta.style.position = `fixed`;");
  PutLine(sb, "    ta.style.opacity = `0`;");
  PutLine(sb, "    document.body.appendChild(ta);");
  PutLine(sb, "    ta.select();");
  Put(sb, "    try { if (document.execCommand(`copy`)) done(); ")
    ;
  PutLine(sb, "} catch (e) {}");
  PutLine(sb, "    document.body.removeChild(ta);");
  PutLine(sb, "  }");
  PutLine(sb,
    "  if (navigator.clipboard && window.isSecureContext)");
  Put(sb, "    navigator.clipboard.writeText(text).then(done, ");
  PutLine(sb, "fallback);");
  PutLine(sb, "  else");
  PutLine(sb, "    fallback();");
  PutLine(sb, "}");
  PutLine(sb, "</script>")
END CopyScript;

PROCEDURE Tab(sb: Strings.Builder; on: BOOLEAN; link: STRING);
BEGIN
  Put(sb, "    <a class=`");
  IF on THEN
    Put(sb, "active")
  END;
  PutLine(sb, link)
END Tab;

(* A whole page; tab: "repos" or "manual". *)

PROCEDURE WrapPage*(title, tab, body: STRING): STRING;

  VAR
    sb: Strings.Builder;

BEGIN
  sb := Strings.NewBuilder();
  PutLine(sb, "<!DOCTYPE html>");
  PutLine(sb, "<html lang=`en`>");
  PutLine(sb, "<head>");
  PutLine(sb, "<meta charset=`utf-8`>");
  Put(sb, "<meta name=`viewport` content=`width=device-width, ");
  PutLine(sb, "initial-scale=1`>");
  Put(sb, "<title>");
  Strings.Add(sb, Escape(title));
  PutLine(sb, "</title>");
  PutLine(sb, "<style>");
  BaseStyle(sb);
  CardStyle(sb);
  DiffStyle(sb);
  TextStyle(sb);
  ReadmeStyle(sb);
  PutLine(sb, "</style>");
  PutLine(sb, "</head>");
  PutLine(sb, "<body>");
  PutLine(sb, "<header>");
  PutLine(sb, "  <a class=`brand` href=`/`>vcs-server</a>");
  PutLine(sb, "  <nav>");
  Tab(sb, tab = "repos", "` href=`/`>Repositories</a>");
  Tab(sb, tab = "manual", "` href=`/manual`>Manual</a>");
  PutLine(sb, "  </nav>");
  PutLine(sb, "</header>");
  PutLine(sb, "<main>");
  Strings.Add(sb, body);
  Strings.AddChar(sb, 0AX);
  PutLine(sb, "</main>");
  CopyScript(sb);
  PutLine(sb, "</body>");
  Put(sb, "</html>");
  RETURN Strings.Text(sb)
END WrapPage;

(* The clone command with a Copy button; style may be "". *)

PROCEDURE CloneBox*(cmd, style: STRING): STRING;

  VAR
    attr: STRING;

BEGIN
  attr := "";
  IF style # "" THEN
    attr := Q(" style=`") + style + quote
  END;
  RETURN Q("<div class=`clone-box`") + attr + Q(
    "><span class=`cmd`>") + Escape(cmd) + Q(
    "</span><button type=`button` class=`copy-btn` ") + Q(
    "onclick=`copyCmd(this)`>Copy</button></div>")
END CloneBox;

(* The back link to the repository and the page title. *)

PROCEDURE PageHeader*(repo, title, sub: STRING): STRING;

  VAR
    subHtml: STRING;

BEGIN
  subHtml := "";
  IF sub # "" THEN
    subHtml := Q("<div class=`meta`>") + Escape(sub) + "</div>"
  END;
  repo := Escape(repo);
  RETURN Q("<div style=`margin-bottom:12px;`><a href=`/repo/") +
    repo + Q("` style=`color:var(--accent); ") + Q(
    "text-decoration:none;`>&larr; Back to ") + repo + Q(
    "</a><h2 style=`margin:8px 0 0 0;`>") + Escape(title) +
    "</h2>" + subHtml + "</div>"
END PageHeader;

(* A link to the commit sha showing n characters of it; "" for
   no commit. *)

PROCEDURE CommitLink*(repo, sha: STRING; n: INTEGER): STRING;

  VAR
    res: STRING;

BEGIN
  res := "";
  IF sha # "" THEN
    res := Q("<a href=`/commit/") + Escape(repo) + "/" + Escape(
      sha) + Q("`><code>") + Escape(Vvalid.CutRunes(sha, n)) +
      "</code></a>"
  END;
  RETURN res
END CommitLink;

(* The string under key of the object node, or "". *)

PROCEDURE Field*(node: Json.Node; key: STRING): STRING;

  VAR
    s: STRING;
    ok: BOOLEAN;

BEGIN
  s := Json.Str(Json.Get(node, key), ok);
  RETURN s
END Field;

(* The table of the commits from .. to - 1 of the array list
   (hash, author, timestamp, message); to is cut to its end. *)

PROCEDURE CommitsTable*(repo: STRING; list: Json.Node; from, to:
  INTEGER): STRING;

  VAR
    sb: Strings.Builder;
    c: Json.Node;
    i: INTEGER;
    res: STRING;

BEGIN
  IF to > Json.Len(list) THEN
    to := Json.Len(list)
  END;
  IF from >= to THEN
    res := "<p class='meta'>No commits yet.</p>"
  ELSE
    sb := Strings.NewBuilder();
    Put(sb, "<table><thead><tr><th>Commit</th><th>Date</th>");
    Put(sb, "<th>Author</th><th>Message</th></tr></thead><tbody>"
      );
    FOR i := from TO to - 1 DO
      c := Json.At(list, i);
      Put(sb, "<tr><td>");
      Strings.Add(sb, CommitLink(repo, Field(c, "hash"), 10));
      Put(sb, "</td><td>");
      Strings.Add(sb, Escape(Field(c, "timestamp")));
      Put(sb, "</td><td>");
      Strings.Add(sb, Escape(Field(c, "author")));
      Put(sb, "</td><td>");
      Strings.Add(sb, Escape(Field(c, "message")));
      Put(sb, "</td></tr>")
    END;
    Put(sb, "</tbody></table>");
    res := Strings.Text(sb)
  END;
  RETURN res
END CommitsTable;

(* Unified diff lines (an array of strings), colored by their
   first character. *)

PROCEDURE DiffHtml*(lines: Json.Node): STRING;

  VAR
    sb: Strings.Builder;
    i: INTEGER;
    line, cls: STRING;
    ok: BOOLEAN;

BEGIN
  sb := Strings.NewBuilder();
  Put(sb, "<pre class=`diff`><code>");
  FOR i := 0 TO Json.Len(lines) - 1 DO
    line := Json.Str(Json.At(lines, i), ok);
    cls := "";
    IF Strings.HasPrefix(line, "+") THEN
      cls := "add"
    ELSIF Strings.HasPrefix(line, "-") THEN
      cls := "del"
    ELSIF Strings.HasPrefix(line, "@") THEN
      cls := "hunk"
    END;
    IF i > 0 THEN
      Strings.AddChar(sb, 0AX)
    END;
    Put(sb, "<span class=`");
    Strings.Add(sb, cls);
    Put(sb, "`>");
    Strings.Add(sb, Escape(line));
    Put(sb, "</span>")
  END;
  Put(sb, "</code></pre>");
  RETURN Strings.Text(sb)
END DiffHtml;

BEGIN
  quote := "";
  quote := quote + 22X;
  lineSep := Utf8.Encode(2028H);
  paraSep := Utf8.Encode(2029H);
  nextLine := Utf8.Encode(85H)
END Spage.
