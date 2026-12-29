MODULE Sntfy;

(* Push notifications of the server to an ntfy server.

   Settings file (JSON), reloaded when it changes:
     {"enabled": true, "url": "http://127.0.0.1:2586",
      "token": "tk_...", "prefix": "developers",
      "web_url": "https://host:42000"}
   token and web_url are optional. A missing file means that
   notifications are off; a bad one too, with one error line
   per change. A push is published to the topics
   <prefix>_vcs_alert_<repo> and <prefix>_vcs_alerts in a
   goroutine of its own. The token is never printed. *)

IMPORT Files, GO, Http, Json, Os, Regexp, Shist, Strings, Utf8,
  Vvalid;

CONST
  MaxCommits* = 20;
  MaxWalk* = 1000;
  SubjectMax = 72;
  TimeoutMs = 10000;

TYPE
  Config* = POINTER TO ConfigDesc;
  ConfigDesc = RECORD
    url*, prefix*, token*, webUrl*: STRING
  END;
  (* a prepared push: an array of ntfy JSON bodies *)
  Job* = POINTER TO JobDesc;
  JobDesc = RECORD
    cfg*: Config;
    bodies*: Json.Node
  END;
  Notifier* = POINTER TO NotifierDesc;
  NotifierDesc = RECORD
    path, stamp: STRING;
    cfg: Config;
    bad: BOOLEAN;
    mu: GO.Mutex
  END;

VAR
  topicBad, prefixRx: Regexp.Regexp;

PROCEDURE Error(text: STRING);

  VAR
    line: STRING;

BEGIN
  line := "notify: " + text + 0AX;
  Os.WriteStderr(line)
END Error;

(* A valid ntfy topic: [-_A-Za-z0-9], 64 at most. *)

PROCEDURE TopicName*(name: STRING): STRING;
  RETURN Strings.Slice(Regexp.ReplaceAllLiteral(topicBad, name,
    "_"), 0, 64)
END TopicName;

PROCEDURE Field(data: Json.Node; key: STRING; VAR msg: STRING):
  STRING;

  VAR
    s: STRING;
    ok: BOOLEAN;

BEGIN
  s := "";
  IF Json.Has(data, key) THEN
    s := Json.Str(Json.Get(data, key), ok);
    IF ~ok & (msg = "") THEN
      msg := "'" + key + "' must be a string"
    END
  END;
  RETURN s
END Field;

(* No blanks, controls or non-ASCII: the text of an HTTP
   error could quote a bad header. *)

PROCEDURE Printable(s: STRING): BOOLEAN;

  VAR
    i: INTEGER;

BEGIN
  i := 0;
  WHILE (i < LEN(s)) & (s[i] >= "!") & (s[i] <= "~") DO
    INC(i)
  END;
  RETURN i = LEN(s)
END Printable;

PROCEDURE CheckFields(data: Json.Node; VAR msg: STRING): Config;

  VAR
    c: Config;

BEGIN
  NEW(c);
  c.url := Field(data, "url", msg);
  c.prefix := Field(data, "prefix", msg);
  c.token := Field(data, "token", msg);
  c.webUrl := Field(data, "web_url", msg);
  IF msg = "" THEN
    IF ~(Strings.HasPrefix(c.url, "http://") OR Strings.HasPrefix
      (c.url, "https://")) THEN
      msg := "'url' must be an http(s) URL"
    ELSIF ~Regexp.FullMatch(prefixRx, c.prefix) THEN
      msg := "'prefix' must be 1-32 characters of ";
      msg := msg + "A-Z a-z 0-9 - _"
    ELSIF ~Printable(c.token) THEN
      msg := "'token' has invalid characters"
    END
  END;
  IF msg = "" THEN
    c.url := Strings.TrimRight(c.url, "/") + "/";
    c.webUrl := Strings.TrimRight(c.webUrl, "/")
  ELSE
    c := NIL
  END;
  RETURN c
END CheckFields;

(* The checked settings; NIL if not enabled, or with msg if
   data is wrong (msg never quotes the token). *)

PROCEDURE ParseSettings*(data: Json.Node; VAR msg: STRING):
  Config;

  VAR
    c: Config;
    enabled, ok: BOOLEAN;

BEGIN
  c := NIL;
  msg := "";
  enabled := FALSE;
  ok := TRUE;
  IF Json.Kind(data) # 5 THEN
    msg := "object expected"
  ELSE
    IF Json.Has(data, "enabled") THEN
      enabled := Json.Bool(Json.Get(data, "enabled"), ok)
    END;
    IF ~ok THEN
      msg := "'enabled' must be true or false"
    ELSIF enabled THEN
      c := CheckFields(data, msg)
    END
  END;
  RETURN c
END ParseSettings;

(* The newest MaxCommits new commits; total: the number of
   all new ones, -1 if over MaxWalk; reached: oldHead was
   found. If not (rewritten history), the walk ends at the
   first commit of the history of oldHead. *)

PROCEDURE NewCommits*(ctx: Shist.GetterCtx; get: Shist.Getter;
  newHead, oldHead: STRING; VAR total: INTEGER; VAR reached:
  BOOLEAN): Shist.CommitList;

  VAR
    list, nd: Shist.CommitList;
    n: INTEGER;

BEGIN
  list := Shist.WalkTo(ctx, get, newHead, oldHead, MaxWalk + 1,
    reached);
  IF (oldHead # "") & ~reached THEN
    list := Shist.CutAt(list, ctx, get, oldHead, MaxWalk)
  END;
  n := 0;
  nd := list;
  WHILE nd # NIL DO
    INC(n);
    IF (n = MaxCommits) & (nd.next # NIL) THEN
      WHILE nd.next # NIL DO
        INC(n);
        nd.next := nd.next.next
      END
    END;
    nd := nd.next
  END;
  total := n;
  IF n > MaxWalk THEN
    total := -1
  END;
  RETURN list
END NewCommits;

(* White space of Python str.strip. *)

PROCEDURE IsBlank(r: INTEGER): BOOLEAN;
  RETURN (r >= 9) & (r <= 13) OR (r >= 28) & (r <= 32) OR (r =
    133) OR (r = 160) OR (r = 5760) OR (r >= 8192) & (r <= 8202)
    OR (r = 8232) OR (r = 8233) OR (r = 8239) OR (r = 8287) OR (
    r = 12288)
END IsBlank;

(* Line ends of Python str.splitlines. *)

PROCEDURE IsBreak(r: INTEGER): BOOLEAN;
  RETURN (r >= 10) & (r <= 13) OR (r >= 28) & (r <= 30) OR (r =
    133) OR (r = 8232) OR (r = 8233)
END IsBreak;

(* The first line of the stripped message, cut short. *)

PROCEDURE Subject(msg: STRING): STRING;

  VAR
    i, r, size, from, to, brk: INTEGER;
    done: BOOLEAN;

BEGIN
  from := -1;
  to := -1;
  brk := -1;
  done := FALSE;
  i := 0;
  WHILE ~done & (i < LEN(msg)) DO
    Utf8.Decode(msg, i, r, size);
    IF ~IsBlank(r) THEN
      IF brk >= 0 THEN
        (* text behind the line: its blanks stay *)
        to := brk;
        done := TRUE
      ELSE
        IF from < 0 THEN
          from := i
        END;
        to := i + size
      END
    ELSIF (from >= 0) & (brk < 0) & IsBreak(r) THEN
      brk := i
    END;
    i := i + size
  END;
  RETURN Vvalid.CutRunes(Strings.Slice(msg, from, to), SubjectMax
    )
END Subject;

PROCEDURE CommitLines(commits: Shist.CommitList; user: STRING;
  total: INTEGER): STRING;

  VAR
    sb: Strings.Builder;
    line, sep, res: STRING;
    n: INTEGER;

BEGIN
  sb := Strings.NewBuilder();
  sep := "";
  n := 0;
  WHILE (commits # NIL) & (n < MaxCommits) DO
    line := "[" + Strings.Slice(commits.c.hash, 0, 8) + "] " +
      Subject(commits.c.message);
    IF (commits.c.author # "") & (commits.c.author # user) THEN
      line := line + " (" + Vvalid.CutRunes(commits.c.author,
        SubjectMax DIV 2) + ")"
    END;
    Strings.Add(sb, sep);
    Strings.Add(sb, line);
    sep := "";
    sep := sep + 0AX;
    commits := commits.next;
    INC(n)
  END;
  IF total < 0 THEN
    Strings.Add(sb, sep);
    Strings.Add(sb, "... and more")
  ELSIF total > n THEN
    Strings.Add(sb, sep);
    Strings.Add(sb, "... and " + Strings.IntToStr(total - n) +
      " more")
  END;
  res := Strings.Text(sb);
  RETURN res
END CommitLines;

PROCEDURE Body(title, message, click, topic: STRING): Json.Node;

  VAR
    body, tags: Json.Node;

BEGIN
  body := Json.NewObj();
  Json.SetStr(body, "title", title);
  Json.SetStr(body, "message", message);
  tags := Json.NewArr();
  Json.Add(tags, Json.NewStr("package"));
  Json.Set(body, "tags", tags);
  IF click # "" THEN
    Json.SetStr(body, "click", click)
  END;
  Json.SetStr(body, "topic", TopicName(topic));
  RETURN body
END Body;

(* An array of ntfy bodies, one per topic. commits: newest
   first; user "" (open server): the author of the head. *)

PROCEDURE BuildMessages*(cfg: Config; repo, user, head: STRING;
  commits: Shist.CommitList; total: INTEGER; forced: BOOLEAN):
  Json.Node;

  VAR
    res: Json.Node;
    title, message, click, topic: STRING;

BEGIN
  IF (user = "") & (commits # NIL) THEN
    user := commits.c.author
  END;
  message := CommitLines(commits, user, total);
  IF message = "" THEN
    message := "HEAD removed";
    IF head # "" THEN
      message := "HEAD reset to [" + Strings.Slice(head, 0, 8) +
        "]"
    END
  END;
  title := user;
  IF title = "" THEN
    title := "?"
  END;
  title := title + " " + Utf8.Encode(2192H) + " " + repo;
  IF forced THEN
    title := title + " (force)"
  END;
  click := "";
  IF (cfg.webUrl # "") & (head # "") THEN
    click := cfg.webUrl + "/commit/" + repo + "/" + head
  END;
  topic := cfg.prefix + "_vcs_alert";
  res := Json.NewArr();
  Json.Add(res, Body(title, message, click, topic + "_" + repo));
  Json.Add(res, Body(title, message, click, topic + "s"));
  RETURN res
END BuildMessages;

(* The text of body as Python json.dumps writes it. *)

PROCEDURE BodyText*(body: Json.Node): STRING;

  VAR
    del: STRING;

BEGIN
  del := "";
  del := del + 7FX;
  RETURN Strings.Replace(Json.Text(body, {}), del, "\u007f")
END BodyText;

(* "" if the server took the message, else why not. *)

PROCEDURE PostOne(cfg: Config; data: STRING): STRING;

  VAR
    r: Http.Request;
    resp: Http.Response;
    res: STRING;
    status: INTEGER;
    err, cerr: GO.Error;

BEGIN
  res := "";
  r := Http.NewRequest("POST", cfg.url, err);
  IF err = NIL THEN
    Http.SetHeader(r, "Content-Type", "application/json");
    IF cfg.token # "" THEN
      Http.SetHeader(r, "Authorization", "Bearer " + cfg.token)
    END;
    (* a redirected POST would lose its body and could carry
       the token to another host *)
    Http.SetMaxRedirects(r, -1);
    Http.BodyString(r, data);
    resp := Http.Do(r, TimeoutMs, err)
  END;
  IF err # NIL THEN
    res := GO.Text(err)
  ELSE
    status := Http.Status(resp);
    IF (status < 200) OR (status > 299) THEN
      res := "HTTP Error " + Strings.IntToStr(status)
    END;
    cerr := Http.Close(resp)
  END;
  RETURN res
END PostOne;

(* POST each body of job now; errors go to stderr. *)

PROCEDURE Post*(job: Job);

  VAR
    i: INTEGER;
    body: Json.Node;
    topic, why: STRING;
    ok: BOOLEAN;

BEGIN
  FOR i := 0 TO Json.Len(job.bodies) - 1 DO
    body := Json.At(job.bodies, i);
    why := PostOne(job.cfg, BodyText(body));
    IF why # "" THEN
      IF job.cfg.token # "" THEN
        why := Strings.Replace(why, job.cfg.token, "***")
      END;
      topic := Json.Str(Json.Get(body, "topic"), ok);
      Error(topic + ": " + why)
    END
  END
END Post;

(* Send a Prepare result without waiting; NIL is nothing. *)

PROCEDURE Send*(job: Job);
BEGIN
  IF job # NIL THEN
    GO.Spawn1(Post, job)
  END
END Send;

(* path "": notifications are always off. *)

PROCEDURE NewNotifier*(path: STRING): Notifier;

  VAR
    n: Notifier;

BEGIN
  NEW(n);
  n.path := path;
  RETURN n
END NewNotifier;

PROCEDURE Load(n: Notifier);

  VAR
    data, msg: STRING;
    doc: Json.Node;
    bom: STRING;
    err: GO.Error;

BEGIN
  msg := "";
  data := Files.ReadText(n.path, err);
  IF err = NIL THEN
    bom := Utf8.Encode(0FEFFH);
    data := Strings.TrimPrefix(data, bom);
    IF ~Strings.ValidUtf8(data) THEN
      msg := "not UTF-8"
    ELSE
      doc := Json.Parse(data, err)
    END
  END;
  IF err # NIL THEN
    msg := GO.Text(err)
  ELSIF msg = "" THEN
    n.cfg := ParseSettings(doc, msg)
  END;
  IF msg # "" THEN
    Error(n.path + ": " + msg);
    n.bad := TRUE
  END
END Load;

(* Read the file if it changed; n.mu is held. *)

PROCEDURE Refresh(n: Notifier);

  VAR
    info: Files.Info;
    stamp: STRING;
    err: GO.Error;

BEGIN
  err := Files.Stat(n.path, info);
  IF err = NIL THEN
    stamp := Strings.IntToStr(info.MtimeNs) + ":" + Strings.
      IntToStr(info.Size);
    IF stamp # n.stamp THEN
      n.stamp := stamp;
      n.cfg := NIL;
      n.bad := FALSE;
      Load(n)
    END
  ELSIF Vvalid.NotExist(err) THEN
    n.stamp := "";
    n.cfg := NIL;
    n.bad := FALSE
  ELSE
    stamp := GO.Text(err);
    IF n.stamp # stamp THEN
      Error(n.path + ": " + stamp)
    END;
    n.stamp := stamp;
    n.cfg := NIL;
    n.bad := TRUE
  END
END Refresh;

(* The current settings, or NIL when off. *)

PROCEDURE Settings*(n: Notifier): Config;

  VAR
    c: Config;

BEGIN
  c := NIL;
  IF n.path # "" THEN
    GO.Lock(n.mu);
    Refresh(n);
    c := n.cfg;
    GO.Unlock(n.mu)
  END;
  RETURN c
END Settings;

(* The state for the start banner. *)

PROCEDURE Status*(n: Notifier): STRING;

  VAR
    res, why: STRING;

BEGIN
  IF Settings(n) # NIL THEN
    res := "on (" + n.path + ")"
  ELSE
    GO.Lock(n.mu);
    why := "missing";
    IF n.bad THEN
      why := "invalid"
    ELSIF n.stamp # "" THEN
      why := "disabled"
    END;
    GO.Unlock(n.mu);
    res := "off (" + n.path + ": " + why + ")"
  END;
  RETURN res
END Status;

(* Collect the push of newHead over oldHead for Send; NIL
   when off. Call while get can still read both. *)

PROCEDURE Prepare*(n: Notifier; ctx: Shist.GetterCtx; get: Shist.
  Getter; repo, user, newHead, oldHead: STRING; force: BOOLEAN):
  Job;

  VAR
    job: Job;
    cfg: Config;
    commits: Shist.CommitList;
    total: INTEGER;
    reached: BOOLEAN;

BEGIN
  job := NIL;
  cfg := Settings(n);
  IF cfg # NIL THEN
    commits := NewCommits(ctx, get, newHead, oldHead, total,
      reached);
    NEW(job);
    job.cfg := cfg;
    job.bodies := BuildMessages(cfg, repo, user, newHead, commits
      , total, force & (oldHead # "") & ~reached)
  END;
  RETURN job
END Prepare;

PROCEDURE InitRx;

  VAR
    err: GO.Error;

BEGIN
  topicBad := Regexp.Compile("[^-_A-Za-z0-9]", err);
  ASSERT(err = NIL);
  prefixRx := Regexp.Compile("[-_A-Za-z0-9]{1,32}", err);
  ASSERT(err = NIL)
END InitRx;

BEGIN
  InitRx
END Sntfy.
