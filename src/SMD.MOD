MODULE Smd;

(* Markdown to HTML for the server pages: ATX headings,
   paragraphs, fenced code (also in list items), nested lists,
   "---" rules, GFM tables; code spans, bold, italic, links and
   backslash escapes. All text is HTML-escaped. The time is
   linear in the size of the text.

   While a line is formatted, 0X n 0X stands for the kept text
   n and 01X n 01X for the code span n; both bytes are removed
   from the input. *)

IMPORT Json, Regexp, Spage, Strings, GO, Utf8, Vcol;

CONST
  (* empty cells added to the short rows of a text, at most: a
     wide head over many short rows must not fill the memory *)
  PadMax = 100000;
  Punct = "\`*_{}[]()#+-.!|<>";

TYPE
  (* the backtick runs of a text; next: per run length, the
     first start not yet passed; end: that of the current
     run *)
  Ticks = RECORD
    starts: Json.Node;
    next: Vcol.Map;
    end: INTEGER
  END;
  (* an open list *)
  List = POINTER TO ListDesc;
  ListDesc = RECORD
    indent: INTEGER;
    tag: STRING;
    up: List
  END;
  Renderer = RECORD
    src: STRING;
    pos: INTEGER;
    out, para: Strings.Builder;
    nOut, nPara, pad: INTEGER;
    top: List
  END;

VAR
  nul, soh: STRING;
  wordRx: Regexp.Regexp;
  (* Python "\w". *)

PROCEDURE IsWord(s: STRING; i: INTEGER): BOOLEAN;

  VAR
    rune, size: INTEGER;

BEGIN
  Utf8.Decode(s, i, rune, size);
  RETURN Regexp.FullMatch(wordRx, Strings.Slice(s, i, i + size))
END IsWord;

PROCEDURE SpaceAt(s: STRING; i: INTEGER): BOOLEAN;

  VAR
    rune, size: INTEGER;

BEGIN
  Utf8.Decode(s, i, rune, size);
  RETURN Spage.IsSpace(rune)
END SpaceAt;

(* ---- code spans ---- *)

PROCEDURE RunEnd(s: STRING; i: INTEGER): INTEGER;
BEGIN
  WHILE (i < LEN(s)) & (s[i] = "`") DO
    INC(i)
  END;
  RETURN i
END RunEnd;

PROCEDURE ScanTicks(s: STRING; VAR t: Ticks);

  VAR
    i, j: INTEGER;
    key: STRING;
    runs: Json.Node;

BEGIN
  t.starts := Json.NewObj();
  t.next := Vcol.NewMap();
  t.end := 0;
  i := Strings.Find(s, "`", 0);
  WHILE i >= 0 DO
    j := RunEnd(s, i);
    key := Strings.IntToStr(j - i);
    runs := Json.Get(t.starts, key);
    IF runs = NIL THEN
      runs := Json.NewArr();
      Json.Set(t.starts, key, runs)
    END;
    Json.Add(runs, Json.NewInt(i));
    i := Strings.Find(s, "`", j)
  END
END ScanTicks;

(* The end of the code span that opens at the backtick s[i], or
   -1: it is closed by the next run as long as the rest of the
   run at i. Calls must not go back in s. *)

PROCEDURE CodeSpan(s: STRING; i: INTEGER; VAR t: Ticks): INTEGER;

  VAR
    n, k, start, res: INTEGER;
    key: STRING;
    runs: Json.Node;
    ok, more: BOOLEAN;

BEGIN
  IF i >= t.end THEN
    t.end := RunEnd(s, i)
  END;
  n := t.end - i;
  key := Strings.IntToStr(n);
  runs := Json.Get(t.starts, key);
  IF ~Vcol.GetInt(t.next, key, k) THEN
    k := 0
  END;
  res := -1;
  more := TRUE;
  WHILE more & (k < Json.Len(runs)) DO
    start := Json.Int(Json.At(runs, k), ok);
    IF start < t.end THEN
      INC(k)
    ELSE
      res := start + n;
      more := FALSE
    END
  END;
  Vcol.PutInt(t.next, key, k);
  RETURN res
END CodeSpan;

(* ---- inline ---- *)

PROCEDURE Mark(sb: Strings.Builder; mark: STRING; n: INTEGER);
BEGIN
  Strings.Add(sb, mark);
  Strings.AddInt(sb, n);
  Strings.Add(sb, mark)
END Mark;

(* s with every mark n mark replaced by pre, list[n], post. *)

PROCEDURE Restore(s, mark: STRING; list: Json.Node; pre, post:
  STRING): STRING;

  VAR
    sb: Strings.Builder;
    i, p, q, n: INTEGER;
    ok: BOOLEAN;
    err: GO.Error;

BEGIN
  p := Strings.Find(s, mark, 0);
  IF p >= 0 THEN
    sb := Strings.NewBuilder();
    i := 0;
    WHILE p >= 0 DO
      q := Strings.Find(s, mark, p + 1);
      n := Strings.StrToInt(Strings.Slice(s, p + 1, q), err);
      Strings.Add(sb, Strings.Slice(s, i, p));
      Strings.Add(sb, pre);
      Strings.Add(sb, Json.Str(Json.At(list, n), ok));
      Strings.Add(sb, post);
      i := q + 1;
      p := Strings.Find(s, mark, i)
    END;
    Strings.Add(sb, Strings.Slice(s, i, LEN(s)));
    s := Strings.Text(sb)
  END;
  RETURN s
END Restore;

(* Keep the characters that a backslash escapes. *)

PROCEDURE StashEscapes(s: STRING; keep: Json.Node): STRING;

  VAR
    sb: Strings.Builder;
    i, done: INTEGER;
    ch: STRING;

BEGIN
  sb := Strings.NewBuilder();
  done := 0;
  i := Strings.Find(s, "\", 0);
  WHILE i >= 0 DO
    ch := Strings.Slice(s, i + 1, i + 2);
    IF (ch # "") & (Strings.Find(Punct, ch, 0) >= 0) THEN
      Strings.Add(sb, Strings.Slice(s, done, i));
      Mark(sb, nul, Json.Len(keep));
      Json.Add(keep, Json.NewStr(Spage.Escape(ch)));
      done := i + 2;
      i := Strings.Find(s, "\", i + 2)
    ELSE
      i := Strings.Find(s, "\", i + 1)
    END
  END;
  Strings.Add(sb, Strings.Slice(s, done, LEN(s)));
  RETURN Strings.Text(sb)
END StashEscapes;

(* The scheme of url, as a browser reads it, is missing or
   harmless. *)

PROCEDURE SafeUrl(url: STRING): BOOLEAN;

  VAR
    sb: Strings.Builder;
    i: INTEGER;
    ch: CHAR;
    scheme: STRING;
    more, ok: BOOLEAN;

BEGIN
  sb := Strings.NewBuilder();
  more := TRUE;
  ok := TRUE;
  i := 0;
  WHILE more & (i < LEN(url)) DO
    ch := url[i];
    IF (ORD(ch) <= 32) OR (ORD(ch) = 127) THEN
      (* a browser drops these in a scheme *)
    ELSIF (ch >= "a") & (ch <= "z") OR (ch >= "A") & (ch <= "Z")
      THEN
      Strings.AddChar(sb, ch)
    ELSIF ((ch >= "0") & (ch <= "9") OR (ch = "+") OR (ch = ".")
      OR (ch = "-")) & (Strings.Text(sb) # "") THEN
      Strings.AddChar(sb, ch)
    ELSE
      more := FALSE;
      scheme := Strings.Lower(Strings.Text(sb));
      ok := (ch # ":") OR (scheme = "") OR (scheme = "http") OR (
        scheme = "https") OR (scheme = "mailto")
    END;
    INC(i)
  END;
  RETURN ok
END SafeUrl;

(* The end of the URL that starts at i: at ")" or white
   space. *)

PROCEDURE UrlEnd(s: STRING; i: INTEGER): INTEGER;

  VAR
    rune, size: INTEGER;
    more: BOOLEAN;

BEGIN
  more := TRUE;
  WHILE more & (i < LEN(s)) DO
    Utf8.Decode(s, i, rune, size);
    more := (s[i] # ")") & ~Spage.IsSpace(rune);
    IF more THEN
      i := i + size
    END
  END;
  RETURN i
END UrlEnd;

(* "[label](url)". The URL is kept, so that the emphasis rules
   do not rewrite it. *)

PROCEDURE Links(s: STRING; keep: Json.Node): STRING;

  VAR
    sb: Strings.Builder;
    p, close, u, stop, done: INTEGER;

BEGIN
  sb := Strings.NewBuilder();
  done := 0;
  stop := -1;
  p := Strings.Find(s, "[", 0);
  WHILE p >= 0 DO
    close := Strings.Find(s, "]", p + 1);
    IF close < 0 THEN
      p := -1
    ELSIF (close > p + 1) & (Strings.Slice(s, close + 1, close +
      2) = "(") THEN
      u := close + 2;
      (* a URL that starts inside the last one ends with it *)
      IF u > stop THEN
        stop := UrlEnd(s, u)
      END;
      IF (stop > u) & (Strings.Slice(s, stop, stop + 1) = ")")
        THEN
        IF SafeUrl(Strings.Slice(s, u, stop)) THEN
          Strings.Add(sb, Strings.Slice(s, done, p));
          Strings.Add(sb, Spage.Q("<a href=`"));
          Mark(sb, nul, Json.Len(keep));
          Json.Add(keep, Json.NewStr(Restore(Strings.Slice(s, u,
            stop), nul, keep, "", "")));
          Strings.Add(sb, Spage.Q("`>"));
          Strings.Add(sb, Strings.Slice(s, p + 1, close));
          Strings.Add(sb, "</a>");
          done := stop + 1
        END;
        p := Strings.Find(s, "[", stop + 1)
      ELSE
        p := Strings.Find(s, "[", close + 1)
      END
    ELSE
      (* any "[" before close would end at it too *)
      p := Strings.Find(s, "[", close + 1)
    END
  END;
  Strings.Add(sb, Strings.Slice(s, done, LEN(s)));
  RETURN Strings.Text(sb)
END Links;

PROCEDURE Bold(s: STRING): STRING;

  VAR
    sb: Strings.Builder;
    p, q, done: INTEGER;

BEGIN
  sb := Strings.NewBuilder();
  done := 0;
  p := Strings.Find(s, "**", 0);
  WHILE p >= 0 DO
    q := Strings.Find(s, "**", p + 3);
    IF q < 0 THEN
      p := -1
    ELSE
      Strings.Add(sb, Strings.Slice(s, done, p));
      Strings.Add(sb, "<strong>");
      Strings.Add(sb, Strings.Slice(s, p + 2, q));
      Strings.Add(sb, "</strong>");
      done := q + 2;
      p := Strings.Find(s, "**", done)
    END
  END;
  Strings.Add(sb, Strings.Slice(s, done, LEN(s)));
  RETURN Strings.Text(sb)
END Bold;

(* "*" opens at p and closes at q: no word character or "*"
   outside, no white space inside. *)

PROCEDURE IsItalic(s: STRING; p, q: INTEGER): BOOLEAN;

  VAR
    i: INTEGER;
    ok: BOOLEAN;

BEGIN
  ok := (q > p + 1) & ~SpaceAt(s, p + 1) & ~SpaceAt(s, Spage.
    PrevChar(s, q));
  IF ok & (p > 0) THEN
    i := Spage.PrevChar(s, p);
    ok := (s[i] # "*") & ~IsWord(s, i)
  END;
  IF ok & (q + 1 < LEN(s)) THEN
    ok := (s[q + 1] # "*") & ~IsWord(s, q + 1)
  END;
  RETURN ok
END IsItalic;

PROCEDURE Italic(s: STRING): STRING;

  VAR
    sb: Strings.Builder;
    p, q, done: INTEGER;

BEGIN
  sb := Strings.NewBuilder();
  done := 0;
  p := Strings.Find(s, "*", 0);
  WHILE p >= 0 DO
    q := Strings.Find(s, "*", p + 1);
    IF q < 0 THEN
      p := -1
    ELSIF IsItalic(s, p, q) THEN
      Strings.Add(sb, Strings.Slice(s, done, p));
      Strings.Add(sb, "<em>");
      Strings.Add(sb, Strings.Slice(s, p + 1, q));
      Strings.Add(sb, "</em>");
      done := q + 1;
      p := Strings.Find(s, "*", done)
    ELSE
      p := q
    END
  END;
  Strings.Add(sb, Strings.Slice(s, done, LEN(s)));
  RETURN Strings.Text(sb)
END Italic;

(* Format a text that has no code spans. *)

PROCEDURE Fmt(s: STRING): STRING;

  VAR
    keep: Json.Node;

BEGIN
  keep := Json.NewArr();
  s := Spage.Escape(StashEscapes(s, keep));
  s := Italic(Bold(Links(s, keep)));
  RETURN Restore(s, nul, keep, "", "")
END Fmt;

(* Code spans become marks, the rest is formatted as a whole,
   then the code is put back. *)

PROCEDURE Inline(s: STRING): STRING;

  VAR
    t: Ticks;
    sb: Strings.Builder;
    codes: Json.Node;
    i, n, end, done: INTEGER;

BEGIN
  codes := Json.NewArr();
  IF Strings.Contains(s, "`") THEN
    ScanTicks(s, t);
    sb := Strings.NewBuilder();
    done := 0;
    i := 0;
    WHILE i < LEN(s) DO
      IF (s[i] = "\") & (i + 1 < LEN(s)) THEN
        i := i + 2
      ELSIF s[i] # "`" THEN
        INC(i)
      ELSE
        end := CodeSpan(s, i, t);
        IF end < 0 THEN
          i := t.end
        ELSE
          n := t.end - i;
          Strings.Add(sb, Strings.Slice(s, done, i));
          Mark(sb, soh, Json.Len(codes));
          Json.Add(codes, Json.NewStr(Spage.Escape(Spage.Strip(
            Strings.Slice(s, i + n, end - n)))));
          i := end;
          done := end
        END
      END
    END;
    Strings.Add(sb, Strings.Slice(s, done, LEN(s)));
    s := Strings.Text(sb)
  END;
  RETURN Restore(Fmt(s), soh, codes, "<code>", "</code>")
END Inline;

(* ---- tables ---- *)
(* The cells of a table row; "\|" and code spans keep "|". *)

PROCEDURE SplitRow(line: STRING): Vcol.StrList;

  VAR
    cells: Vcol.StrList;
    cur: Strings.Builder;
    t: Ticks;
    s: STRING;
    i, end, done: INTEGER;

BEGIN
  s := Spage.Strip(line);
  s := Strings.TrimPrefix(s, "|");
  IF Strings.HasSuffix(s, "|") & ~Strings.HasSuffix(s, "\|") THEN
    s := Strings.Slice(s, 0, LEN(s) - 1)
  END;
  cells := Vcol.NewList();
  cur := Strings.NewBuilder();
  ScanTicks(s, t);
  done := 0;
  i := 0;
  WHILE i < LEN(s) DO
    end := -1;
    IF s[i] = "`" THEN
      end := CodeSpan(s, i, t)
    END;
    IF (s[i] = "\") & (Strings.Slice(s, i + 1, i + 2) = "|") THEN
      Strings.Add(cur, Strings.Slice(s, done, i));
      done := i + 1;
      i := i + 2
    ELSIF end >= 0 THEN
      Strings.Add(cur, Strings.Slice(s, done, i));
      Strings.Add(cur, Strings.Replace(Strings.Slice(s, i, end),
        "\|", "|"));
      done := end;
      i := end
    ELSIF s[i] = "|" THEN
      Strings.Add(cur, Strings.Slice(s, done, i));
      Vcol.ListAdd(cells, Spage.Strip(Strings.Text(cur)));
      Strings.Reset(cur);
      INC(i);
      done := i
    ELSE
      INC(i)
    END
  END;
  Strings.Add(cur, Strings.Slice(s, done, LEN(s)));
  Vcol.ListAdd(cells, Spage.Strip(Strings.Text(cur)));
  RETURN cells
END SplitRow;

(* The alignments of a separator row of width cells, or NIL. *)

PROCEDURE Aligns(line: STRING; width: INTEGER): Vcol.StrList;

  VAR
    cells, res: Vcol.StrList;
    c, a: STRING;
    i, j, end: INTEGER;
    ok, left, right: BOOLEAN;

BEGIN
  res := NIL;
  IF Strings.Contains(line, "-") THEN
    cells := SplitRow(line);
    IF Vcol.ListLen(cells) = width THEN
      res := Vcol.NewList()
    END
  END;
  i := 0;
  WHILE (res # NIL) & (i < width) DO
    c := Vcol.ListGet(cells, i);
    left := Strings.HasPrefix(c, ":");
    right := Strings.HasSuffix(c, ":");
    j := 0;
    IF left THEN
      j := 1
    END;
    end := LEN(c);
    IF right THEN
      DEC(end)
    END;
    ok := j < end;
    WHILE ok & (j < end) DO
      ok := c[j] = "-";
      INC(j)
    END;
    a := "";
    IF left & right THEN
      a := "center"
    ELSIF right THEN
      a := "right"
    ELSIF left THEN
      a := "left"
    END;
    IF ok THEN
      Vcol.ListAdd(res, a)
    ELSE
      res := NIL
    END;
    INC(i)
  END;
  RETURN res
END Aligns;

PROCEDURE TableRow(VAR r: Renderer; sb: Strings.Builder; cells,
  aligns: Vcol.StrList; tag: STRING);

  VAR
    i, n: INTEGER;
    a, c: STRING;

BEGIN
  Strings.Add(sb, "<tr>");
  n := Vcol.ListLen(aligns) - Vcol.ListLen(cells);
  IF n < 0 THEN
    n := 0
  ELSIF n > r.pad THEN
    n := r.pad
  END;
  r.pad := r.pad - n;
  n := n + Vcol.ListLen(cells);
  IF n > Vcol.ListLen(aligns) THEN
    n := Vcol.ListLen(aligns)
  END;
  FOR i := 0 TO n - 1 DO
    a := Vcol.ListGet(aligns, i);
    c := "";
    IF i < Vcol.ListLen(cells) THEN
      c := Vcol.ListGet(cells, i)
    END;
    Strings.Add(sb, "<" + tag);
    IF a # "" THEN
      Strings.Add(sb, Spage.Q(" style=`text-align:") + a + Spage.
        Q("`"))
    END;
    Strings.Add(sb, ">");
    Strings.Add(sb, Inline(c));
    Strings.Add(sb, "</" + tag + ">")
  END;
  Strings.Add(sb, "</tr>")
END TableRow;

(* ---- blocks ---- *)

PROCEDURE Emit(VAR r: Renderer; s: STRING);
BEGIN
  IF r.nOut > 0 THEN
    Strings.AddChar(r.out, 0AX)
  END;
  Strings.Add(r.out, s);
  INC(r.nOut)
END Emit;

PROCEDURE AddPara(VAR r: Renderer; s: STRING);
BEGIN
  IF r.nPara > 0 THEN
    Strings.AddChar(r.para, " ")
  END;
  Strings.Add(r.para, s);
  INC(r.nPara)
END AddPara;

PROCEDURE Flush(VAR r: Renderer);

  VAR
    text: STRING;

BEGIN
  IF r.nPara > 0 THEN
    text := Inline(Strings.Text(r.para));
    IF r.top = NIL THEN
      text := "<p>" + text + "</p>"
    END;
    Emit(r, text);
    Strings.Reset(r.para);
    r.nPara := 0
  END
END Flush;

PROCEDURE PopList(VAR r: Renderer);
BEGIN
  Emit(r, "</li></" + r.top.tag + ">");
  r.top := r.top.up
END PopList;

PROCEDURE CloseLists(VAR r: Renderer; indent: INTEGER);
BEGIN
  Flush(r);
  WHILE (r.top # NIL) & (r.top.indent > indent) DO
    PopList(r)
  END
END CloseLists;

PROCEDURE Item(VAR r: Renderer; indent: INTEGER; tag, text, start
  : STRING);

  VAR
    l: List;
    attr: STRING;

BEGIN
  CloseLists(r, indent);
  IF (r.top # NIL) & (r.top.indent = indent) & (r.top.tag # tag)
    THEN
    PopList(r)
  END;
  IF (r.top # NIL) & (r.top.indent = indent) THEN
    Emit(r, "</li><li>")
  ELSE
    attr := "";
    IF (tag = "ol") & (start # "1") THEN
      attr := Spage.Q(" start=`") + start + Spage.Q("`")
    END;
    Emit(r, "<" + tag + attr + "><li>");
    NEW(l);
    l.indent := indent;
    l.tag := tag;
    l.up := r.top;
    r.top := l
  END;
  AddPara(r, text)
END Item;

(* The count of spaces that s starts with. *)

PROCEDURE Indent(s: STRING): INTEGER;

  VAR
    i: INTEGER;

BEGIN
  i := 0;
  WHILE (i < LEN(s)) & (s[i] = " ") DO
    INC(i)
  END;
  RETURN i
END Indent;

(* A fenced block that opened with mark at indent. *)

PROCEDURE Fence(VAR r: Renderer; indent: INTEGER; mark: STRING);

  VAR
    ln: STRING;
    n, pad: INTEGER;
    open: BOOLEAN;

BEGIN
  Flush(r);
  Emit(r, "<pre><code>");
  n := 0;
  open := TRUE;
  WHILE open & Spage.NextLine(r.src, r.pos, ln) DO
    IF Strings.HasPrefix(Spage.Strip(ln), mark) THEN
      open := FALSE
    ELSE
      pad := Indent(ln);
      IF pad > indent THEN
        pad := indent
      END;
      IF n > 0 THEN
        Strings.AddChar(r.out, 0AX)
      END;
      Strings.Add(r.out, Spage.Escape(Strings.Slice(ln, pad, LEN(
        ln))));
      INC(n)
    END
  END;
  Strings.Add(r.out, "</code></pre>")
END Fence;

(* A list item: "-", "*" or "+", or digits and "." or ")", then
   white space. *)

PROCEDURE ListItem(VAR r: Renderer; line: STRING): BOOLEAN;

  VAR
    i, j, indent, rune, size: INTEGER;
    tag, start: STRING;
    ok, digit: BOOLEAN;

BEGIN
  indent := Indent(line);
  i := indent;
  tag := "";
  start := "1";
  IF (i < LEN(line)) & ((line[i] = "-") OR (line[i] = "*") OR (
    line[i] = "+")) THEN
    tag := "ul";
    INC(i)
  ELSE
    digit := TRUE;
    WHILE digit & (i < LEN(line)) DO
      Utf8.Decode(line, i, rune, size);
      digit := Utf8.IsDigit(rune);
      IF digit THEN
        i := i + size
      END
    END;
    IF (i > indent) & (i < LEN(line)) & ((line[i] = ".") OR (line
      [i] = ")")) THEN
      tag := "ol";
      start := Strings.Slice(line, indent, i);
      INC(i)
    END
  END;
  ok := tag # "";
  IF ok THEN
    j := Spage.SkipSpace(line, i);
    ok := j > i;
    IF ok THEN
      Item(r, indent, tag, Strings.Slice(line, j, LEN(line)),
        start)
    END
  END;
  RETURN ok
END ListItem;

(* s is three or more of one of "-", "*", "_". *)

PROCEDURE IsRule(s: STRING): BOOLEAN;

  VAR
    i: INTEGER;
    ok: BOOLEAN;

BEGIN
  ok := (LEN(s) >= 3) & ((s[0] = "-") OR (s[0] = "*") OR (s[0] =
    "_"));
  i := 1;
  WHILE ok & (i < LEN(s)) DO
    ok := s[i] = s[0];
    INC(i)
  END;
  RETURN ok
END IsRule;

(* s, which is stripped, as an ATX heading. *)

PROCEDURE Heading(VAR r: Renderer; s: STRING): BOOLEAN;

  VAR
    n, i, j, e: INTEGER;
    ok: BOOLEAN;
    text, num: STRING;

BEGIN
  n := 0;
  WHILE (n < LEN(s)) & (s[n] = "#") DO
    INC(n)
  END;
  ok := (n >= 1) & (n <= 6) & (n < LEN(s));
  IF ok THEN
    i := Spage.SkipSpace(s, n);
    ok := i > n;
    IF ok THEN
      text := Strings.Slice(s, i, LEN(s));
      (* a closing run of "#" after white space goes *)
      j := LEN(text);
      WHILE (j > 0) & (text[j - 1] = "#") DO
        DEC(j)
      END;
      IF j < LEN(text) THEN
        e := Spage.TextEnd(Strings.Slice(text, 0, j));
        IF (e < j) & (e > 0) THEN
          text := Strings.Slice(text, 0, e)
        END
      END;
      CloseLists(r, -1);
      num := Strings.IntToStr(n);
      Emit(r, "<h" + num + ">" + Inline(text) + "</h" + num + ">"
        )
    END
  END;
  RETURN ok
END Heading;

(* s as the head of a table: a separator row must follow. *)

PROCEDURE Table(VAR r: Renderer; s: STRING): BOOLEAN;

  VAR
    head, aligns: Vcol.StrList;
    sb: Strings.Builder;
    ln: STRING;
    pos: INTEGER;
    ok, more: BOOLEAN;

BEGIN
  ok := FALSE;
  pos := r.pos;
  IF Strings.Contains(s, "|") & Spage.NextLine(r.src, pos, ln)
    THEN
    head := SplitRow(s);
    aligns := Aligns(ln, Vcol.ListLen(head));
    ok := aligns # NIL
  END;
  IF ok THEN
    CloseLists(r, -1);
    r.pos := pos;
    sb := Strings.NewBuilder();
    Strings.Add(sb, Spage.Q("<div class=`table-wrap`>"));
    Strings.Add(sb, Spage.Q("<table class=`md`><thead>"));
    TableRow(r, sb, head, aligns, "th");
    Strings.Add(sb, "</thead><tbody>");
    more := TRUE;
    WHILE more & Spage.NextLine(r.src, pos, ln) DO
      more := (Spage.Strip(ln) # "") & Strings.Contains(ln, "|");
      IF more THEN
        TableRow(r, sb, SplitRow(ln), aligns, "td");
        r.pos := pos
      END
    END;
    Strings.Add(sb, "</tbody></table></div>");
    Emit(r, Strings.Text(sb))
  END;
  RETURN ok
END Table;

PROCEDURE Block(VAR r: Renderer; line: STRING);

  VAR
    s, mark: STRING;
    indent: INTEGER;

BEGIN
  line := Strings.Slice(line, 0, Spage.TextEnd(line));
  s := Spage.Strip(line);
  indent := Indent(line);
  mark := Strings.Slice(line, indent, indent + 3);
  IF (mark = "```") OR (mark = "~~~") THEN
    IF indent = 0 THEN
      CloseLists(r, -1)
    END;
    Fence(r, indent, mark)
  ELSIF s = "" THEN
    Flush(r)
  ELSIF ListItem(r, line) THEN
  ELSIF (r.top # NIL) & (indent > 0) THEN
    AddPara(r, s)
  ELSIF IsRule(s) THEN
    CloseLists(r, -1);
    Emit(r, "<hr>")
  ELSIF Heading(r, s) THEN
  ELSIF Table(r, s) THEN
  ELSE
    IF r.top # NIL THEN
      CloseLists(r, -1)
    END;
    AddPara(r, s)
  END
END Block;

PROCEDURE ToHtml*(text: STRING): STRING;

  VAR
    r: Renderer;
    line: STRING;

BEGIN
  r.src := Strings.Replace(Strings.Replace(text, nul, ""), soh,
    "");
  r.pos := 0;
  r.out := Strings.NewBuilder();
  r.para := Strings.NewBuilder();
  r.nOut := 0;
  r.nPara := 0;
  r.pad := PadMax;
  r.top := NIL;
  WHILE Spage.NextLine(r.src, r.pos, line) DO
    Block(r, line)
  END;
  CloseLists(r, -1);
  RETURN Strings.Text(r.out)
END ToHtml;

PROCEDURE Init;

  VAR
    err: GO.Error;

BEGIN
  nul := Utf8.Encode(0);
  soh := Utf8.Encode(1);
  wordRx := Regexp.Compile("[\p{L}\p{N}_]", err);
  ASSERT(err = NIL)
END Init;

BEGIN
  Init
END Smd.
