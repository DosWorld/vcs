MODULE Vprog;

(* Phase progress bar on stderr with timer and upload hooks. *)

IMPORT GO, Os, Strings, Term, Time, Utf8;

CONST
  DelayNs* = 500000000;
  IntervalNs* = 100000000;
  DelayMs = 500;
  BarMin = 10;
  BarMax = 30;
  SpeedAfterNs = 500000000;
  EtaAfterNs = 2000000000;
  SizeW = 9;
  SpeedW = 11;
  EtaW = 11;
  Gb = 1073741824;
  Mb = 1048576;
  Kb = 1024;
  Slots* = 16;

TYPE
  Bar = POINTER TO BarDesc;
  BarDesc = RECORD
    label, unit, note: STRING;
    total, done, bytes: INTEGER;
    startNs, firstNs: INTEGER;
    done0, bytes0: INTEGER;
    hasFirst: BOOLEAN;
    outer: Bar
  END;
  (* one upload: its object bytes and those sent so far *)
  Upload = RECORD
    payload, sent: INTEGER
  END;
  TimerArg = POINTER TO TimerArgDesc;
  TimerArgDesc = RECORD
    gen, delayMs: INTEGER
  END;

VAR
  mu: GO.Mutex;
  active: Bar;
  enabled: BOOLEAN;
  gen, drawnWidth, drawnAtNs: INTEGER;
  (* finished uploads, the running ones, their note *)
  upBase: INTEGER;
  ups: ARRAY Slots OF Upload;
  upNote: STRING;

PROCEDURE Enabled(): BOOLEAN;

  VAR
    env: STRING;
    ok: BOOLEAN;

BEGIN
  env := Os.Getenv("VCS_PROGRESS");
  IF env = "0" THEN
    ok := FALSE
  ELSIF env = "1" THEN
    ok := TRUE
  ELSE
    ok := Term.IsTerminal(2)
  END;
  RETURN ok
END Enabled;

PROCEDURE Shown*(): BOOLEAN;
BEGIN
  RETURN Enabled()
END Shown;

PROCEDURE TermWidth(): INTEGER;

  VAR
    w: INTEGER;
    s: STRING;
    err: GO.Error;

BEGIN
  IF Term.IsTerminal(2) THEN
    w := Term.Width(2)
  ELSE
    w := 0;
    s := Os.Getenv("COLUMNS");
    IF s # "" THEN
      w := Strings.StrToInt(s, err);
      IF err # NIL THEN
        w := 0
      END
    END
  END;
  IF w <= 0 THEN
    w := 80
  END;
  RETURN w
END TermWidth;

PROCEDURE PickUnit(n: INTEGER; VAR name: STRING; VAR div: INTEGER
  );
BEGIN
  IF n >= Gb THEN
    name := "GB";
    div := Gb
  ELSIF n >= Mb THEN
    name := "MB";
    div := Mb
  ELSE
    name := "KB";
    div := Kb
  END
END PickUnit;

PROCEDURE SizeText*(n: INTEGER): STRING;

  VAR
    name: STRING;
    div: INTEGER;

BEGIN
  IF n < 0 THEN
    n := 0
  END;
  PickUnit(n, name, div);
  RETURN Strings.RealToStr(FLT(n) / FLT(div), 1) + " " + name
END SizeText;

PROCEDURE TwoDig(n: INTEGER): STRING;

  VAR
    s: STRING;

BEGIN
  s := Strings.IntToStr(n);
  IF n < 10 THEN
    s := "0" + s
  END;
  RETURN s
END TwoDig;

PROCEDURE ClockText*(sec: REAL): STRING;

  VAR
    t, s, m, h: INTEGER;
    res: STRING;

BEGIN
  t := FLOOR(sec + 0.5);
  IF t < 0 THEN
    t := 0
  END;
  s := t MOD 60;
  m := (t DIV 60) MOD 60;
  h := t DIV 3600;
  IF h > 0 THEN
    res := Strings.IntToStr(h) + ":" + TwoDig(m) + ":" + TwoDig(s
      )
  ELSE
    res := Strings.IntToStr(m) + ":" + TwoDig(s)
  END;
  RETURN res
END ClockText;

PROCEDURE Counts(done, total: INTEGER; unit: STRING): STRING;

  VAR
    name, of, res: STRING;
    div: INTEGER;

BEGIN
  IF unit # "B" THEN
    IF total # 0 THEN
      of := "/" + Strings.IntToStr(total)
    ELSE
      of := ""
    END;
    res := Strings.IntToStr(done) + of + " " + unit
  ELSIF total = 0 THEN
    res := SizeText(done)
  ELSE
    PickUnit(total, name, div);
    res := Strings.RealToStr(FLT(done) / FLT(div), 1) + "/" +
      Strings.RealToStr(FLT(total) / FLT(div), 1) + " " + name
  END;
  RETURN res
END Counts;

PROCEDURE PercentText(part: REAL): STRING;

  VAR
    s: STRING;

BEGIN
  s := Strings.IntToStr(FLOOR(part * 100.0));
  WHILE LEN(s) < 3 DO
    s := " " + s
  END;
  RETURN s + "%  "
END PercentText;

PROCEDURE JoinParts(a, b, c: STRING): STRING;

  VAR
    sb: Strings.Builder;

BEGIN
  sb := Strings.NewBuilder();
  Strings.Add(sb, a);
  IF b # "" THEN
    Strings.Add(sb, "  ");
    Strings.Add(sb, b)
  END;
  IF c # "" THEN
    Strings.Add(sb, "  ");
    Strings.Add(sb, c)
  END;
  RETURN Strings.Text(sb)
END JoinParts;

PROCEDURE TruncRunes(s: STRING; maxRunes: INTEGER; VAR dispLen:
  INTEGER): STRING;

  VAR
    pos, n, cnt, r, sz: INTEGER;
    res: STRING;

BEGIN
  IF maxRunes <= 0 THEN
    dispLen := 0;
    res := ""
  ELSE
    n := LEN(s);
    pos := 0;
    cnt := 0;
    WHILE (pos < n) & (cnt < maxRunes) DO
      Utf8.Decode(s, pos, r, sz);
      IF sz <= 0 THEN
        sz := 1
      END;
      pos := pos + sz;
      INC(cnt)
    END;
    dispLen := cnt;
    res := Strings.Slice(s, 0, pos)
  END;
  RETURN res
END TruncRunes;

PROCEDURE FormatLine*(label, unit, note: STRING; done, total,
  bytes, spanNs, done0, bytes0, width: INTEGER; ascii: BOOLEAN;
  VAR dispLen: INTEGER): STRING;

  VAR
    head, tail, counts, moved, eta, pct, chF, chE, res: STRING;
    sent, sent0, rate, free, extra, size, full: INTEGER;
    spanSec, part, leftSec: REAL;

BEGIN
  IF (note # "") OR (unit = "") THEN
    IF note # "" THEN
      res := note
    ELSE
      res := label
    END;
    res := TruncRunes(res, width, dispLen)
  ELSE
    spanSec := FLT(spanNs) / 1.0E9;
    IF bytes # 0 THEN
      moved := SizeText(bytes)
    ELSE
      moved := ""
    END;
    IF unit = "B" THEN
      sent := done;
      sent0 := done0
    ELSE
      sent := bytes;
      sent0 := bytes0
    END;
    IF (spanNs >= SpeedAfterNs) & (sent > sent0) & (spanSec > 0.0
      ) THEN
      rate := FLOOR(FLT(sent - sent0) / spanSec);
      IF moved # "" THEN
        moved := moved + "  " + SizeText(rate) + "/s"
      ELSE
        moved := SizeText(rate) + "/s"
      END
    END;
    eta := "";
    IF (spanNs >= EtaAfterNs) & (done0 < done) & (done < total)
      THEN
      leftSec := spanSec * FLT(total - done) / FLT(done - done0);
      eta := "ETA " + ClockText(leftSec)
    END;
    counts := Counts(done, total, unit);
    tail := JoinParts(counts, moved, eta);
    head := label;
    IF total # 0 THEN
      IF done <= 0 THEN
        part := 0.0
      ELSE
        part := FLT(done) / FLT(total);
        IF part > 1.0 THEN
          part := 1.0
        END
      END;
      pct := PercentText(part);
      free := width - Utf8.RuneCount(head) - LEN(pct) - 6 - Utf8.
        RuneCount(Counts(total, total, unit)) - 2 - EtaW;
      IF unit = "B" THEN
        free := free - 2 - SpeedW
      ELSE
        extra := 4 + SizeW + SpeedW;
        IF free - extra >= BarMin THEN
          free := free - extra
        ELSE
          tail := JoinParts(counts, "", eta)
        END
      END;
      size := free;
      IF size > BarMax THEN
        size := BarMax
      END;
      tail := pct + tail;
      IF size >= BarMin THEN
        full := FLOOR(part * FLT(size));
        IF ascii THEN
          chF := "#";
          chE := "-"
        ELSE
          chF := Utf8.Encode(2588H);
          chE := Utf8.Encode(2591H)
        END;
        head := head + "  [" + Strings.Repeat(chF, full) +
          Strings.Repeat(chE, size - full) + "]"
      END
    END;
    res := TruncRunes(head + "  " + tail, width, dispLen)
  END;
  RETURN res
END FormatLine;

PROCEDURE EraseLocked;

  VAR
    cr: STRING;

BEGIN
  IF drawnWidth > 0 THEN
    cr := "";
    cr := cr + 0DX;
    Os.WriteStderr(cr + Strings.Repeat(" ", drawnWidth) + cr);
    drawnWidth := 0
  END
END EraseLocked;

PROCEDURE DrawLocked(force: BOOLEAN);

  VAR
    now, spanNs, avail, newW: INTEGER;
    text, pad, cr: STRING;

BEGIN
  now := Time.Mono();
  IF enabled & (active # NIL) & (force OR ((now - active.startNs
    >= DelayNs) & (now - drawnAtNs >= IntervalNs))) THEN
    drawnAtNs := now;
    avail := TermWidth() - 1;
    IF avail < 1 THEN
      avail := 1
    END;
    IF active.hasFirst THEN
      spanNs := now - active.firstNs
    ELSE
      spanNs := 0
    END;
    text := FormatLine(active.label, active.unit, active.note,
      active.done, active.total, active.bytes, spanNs, active.
      done0, active.bytes0, avail, FALSE, newW);
    IF drawnWidth > newW THEN
      pad := Strings.Repeat(" ", drawnWidth - newW)
    ELSE
      pad := ""
    END;
    drawnWidth := newW;
    cr := "";
    cr := cr + 0DX;
    Os.WriteStderr(cr + text + pad)
  END
END DrawLocked;

PROCEDURE TimerRun(arg: TimerArg);
BEGIN
  Time.Sleep(arg.delayMs);
  GO.Lock(mu);
  IF (active # NIL) & (arg.gen = gen) THEN
    DrawLocked(TRUE)
  END;
  GO.Unlock(mu)
END TimerRun;

PROCEDURE ArmLocked(delayMs: INTEGER);

  VAR
    arg: TimerArg;

BEGIN
  IF enabled & (active # NIL) THEN
    NEW(arg);
    arg.gen := gen;
    arg.delayMs := delayMs;
    GO.Spawn1(TimerRun, arg)
  END
END ArmLocked;

PROCEDURE UpdateLocked(done, count: INTEGER);

  VAR
    back: BOOLEAN;

BEGIN
  IF active # NIL THEN
    back := done < active.done;
    active.done := done;
    active.bytes := count;
    IF back THEN
      active.hasFirst := FALSE
    ELSIF ~active.hasFirst & ((done # 0) OR (count # 0)) THEN
      active.hasFirst := TRUE;
      active.firstNs := Time.Mono();
      active.done0 := done;
      active.bytes0 := count
    END;
    DrawLocked(FALSE)
  END
END UpdateLocked;

PROCEDURE ClearUploads;

  VAR
    i: INTEGER;

BEGIN
  upBase := 0;
  FOR i := 0 TO Slots - 1 DO
    ups[i].payload := 0;
    ups[i].sent := 0
  END;
  upNote := ""
END ClearUploads;

PROCEDURE Open*(label: STRING; total: INTEGER; unit: STRING);

  VAR
    b: Bar;

BEGIN
  GO.Lock(mu);
  INC(gen);
  EraseLocked;
  enabled := Enabled();
  NEW(b);
  b.label := label;
  b.total := total;
  b.unit := unit;
  b.note := "";
  b.startNs := Time.Mono();
  b.outer := active;
  active := b;
  drawnAtNs := 0;
  ClearUploads;
  ArmLocked(DelayMs);
  GO.Unlock(mu)
END Open;

PROCEDURE Close*;
BEGIN
  GO.Lock(mu);
  INC(gen);
  EraseLocked;
  IF active # NIL THEN
    active := active.outer
  END;
  IF active # NIL THEN
    ArmLocked(DelayMs)
  END;
  GO.Unlock(mu)
END Close;

PROCEDURE Abort*;
BEGIN
  GO.Lock(mu);
  INC(gen);
  active := NIL;
  EraseLocked;
  GO.Unlock(mu)
END Abort;

PROCEDURE AddN*(n: INTEGER);
BEGIN
  GO.Lock(mu);
  IF active # NIL THEN
    UpdateLocked(active.done + n, active.bytes)
  END;
  GO.Unlock(mu)
END AddN;

PROCEDURE Add*;
BEGIN
  AddN(1)
END Add;

PROCEDURE Set*(done: INTEGER);
BEGIN
  GO.Lock(mu);
  IF active # NIL THEN
    UpdateLocked(done, active.bytes)
  END;
  GO.Unlock(mu)
END Set;

PROCEDURE Received*(n: INTEGER);
BEGIN
  GO.Lock(mu);
  IF active # NIL THEN
    IF active.unit = "B" THEN
      UpdateLocked(active.done + n, active.bytes)
    ELSE
      UpdateLocked(active.done, active.bytes + n)
    END
  END;
  GO.Unlock(mu)
END Received;

PROCEDURE Expect*(total: INTEGER);
BEGIN
  GO.Lock(mu);
  IF (active # NIL) & (active.unit = "B") THEN
    active.total := total
  END;
  GO.Unlock(mu)
END Expect;

PROCEDURE SetNote*(note: STRING);
BEGIN
  GO.Lock(mu);
  IF (active # NIL) & (active.note # note) THEN
    active.note := note;
    IF Time.Mono() - active.startNs >= DelayNs THEN
      DrawLocked(TRUE)
    END
  END;
  GO.Unlock(mu)
END SetNote;

PROCEDURE Clear*;
BEGIN
  GO.Lock(mu);
  INC(gen);
  EraseLocked;
  IF active # NIL THEN
    ArmLocked(DelayMs)
  END;
  GO.Unlock(mu)
END Clear;

(* Parallel uploads share one bar: each takes a slot, and
   the bar shows the finished bytes plus those of the slots. *)

PROCEDURE UploadedLocked(): INTEGER;

  VAR
    i, n: INTEGER;

BEGIN
  n := upBase;
  FOR i := 0 TO Slots - 1 DO
    n := n + ups[i].sent
  END;
  RETURN n
END UploadedLocked;

PROCEDURE BeginSlot*(slot, payload: INTEGER; note: STRING);
BEGIN
  GO.Lock(mu);
  IF active # NIL THEN
    ups[slot].payload := payload;
    ups[slot].sent := 0;
    upNote := note;
    active.note := ""
  END;
  GO.Unlock(mu)
END BeginSlot;

(* The upload of the slot is done: all its bytes count. *)

PROCEDURE EndSlot*(slot: INTEGER);
BEGIN
  GO.Lock(mu);
  IF active # NIL THEN
    upBase := upBase + ups[slot].payload;
    ups[slot].payload := 0;
    ups[slot].sent := 0;
    UpdateLocked(UploadedLocked(), active.bytes)
  END;
  GO.Unlock(mu)
END EndSlot;

(* The upload of the slot starts over. *)

PROCEDURE ResetSlot*(slot: INTEGER);
BEGIN
  GO.Lock(mu);
  IF active # NIL THEN
    active.note := "";
    ups[slot].sent := 0;
    UpdateLocked(UploadedLocked(), active.bytes)
  END;
  GO.Unlock(mu)
END ResetSlot;

(* sent of total request bytes of the slot have gone out. *)

PROCEDURE SlotSent*(slot, sent, total: INTEGER);

  VAR
    frac: REAL;

BEGIN
  GO.Lock(mu);
  IF active # NIL THEN
    IF total > 0 THEN
      frac := FLT(sent) / FLT(total);
      IF frac > 1.0 THEN
        frac := 1.0
      END;
      ups[slot].sent := FLOOR(FLT(ups[slot].payload) * frac)
    ELSE
      ups[slot].sent := ups[slot].payload
    END;
    IF (total > 0) & (sent < total) THEN
      active.note := ""
    END;
    UpdateLocked(UploadedLocked(), active.bytes);
    IF (total > 0) & (sent >= total) & (upNote # "") & (active.
      note # upNote) THEN
      active.note := upNote;
      IF Time.Mono() - active.startNs >= DelayNs THEN
        DrawLocked(TRUE)
      END
    END
  END;
  GO.Unlock(mu)
END SlotSent;

(* The same for the only upload of a bar. *)

PROCEDURE BeginUpload*(payload: INTEGER; note: STRING);
BEGIN
  BeginSlot(0, payload, note)
END BeginUpload;

PROCEDURE ResetUpload*;
BEGIN
  ResetSlot(0)
END ResetUpload;

PROCEDURE OnUpload*(sent, total: INTEGER);
BEGIN
  SlotSent(0, sent, total)
END OnUpload;

PROCEDURE Gen*(): INTEGER;

  VAR
    g: INTEGER;

BEGIN
  GO.Lock(mu);
  g := gen;
  GO.Unlock(mu);
  RETURN g
END Gen;

PROCEDURE State*(VAR done, total, bytes: INTEGER; VAR note:
  STRING);
BEGIN
  GO.Lock(mu);
  IF active # NIL THEN
    done := active.done;
    total := active.total;
    bytes := active.bytes;
    note := active.note
  ELSE
    done := 0;
    total := 0;
    bytes := 0;
    note := ""
  END;
  GO.Unlock(mu)
END State;

END Vprog.
