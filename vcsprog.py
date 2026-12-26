#
# MIT License
#
# (c) 2026 Viacheslav Komenda
"""
Progress of long operations: one line on stderr,
redrawn with '\r'. Each phase opens a Progress of its
own, erased when the phase ends. Lower layers report
to the open one through received(), counted(),
expect() and clear(), which do nothing without it.
Shown only if stderr is a terminal
(VCS_PROGRESS=0: never, 1: always).
"""
from __future__ import annotations

import os
import shutil
import sys
import threading
import time

DELAY = 0.5     # nothing is drawn for shorter operations
INTERVAL = 0.1  # between redraws
BAR_MIN, BAR_MAX = 10, 30
SPEED_AFTER, ETA_AFTER = 0.5, 2.0  # of transfer
REARM = 0.05    # least wait to redraw after clear()
# widest fields: the bar keeps its width for a phase
_SIZE_W, _SPEED_W = len("1023.9 MB"), len("1023.9 MB/s")
_ETA_W = len("ETA 9:59:59")
_UNITS = (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10))

_active: "Progress | None" = None


def _enabled(stream) -> bool:
    env = os.environ.get("VCS_PROGRESS", "")
    if stream is None or env == "0":
        return False
    return env == "1" or stream.isatty()


def _unit(n: int) -> tuple[str, int]:
    return next((u for u in _UNITS if n >= u[1]), _UNITS[-1])


def shown() -> bool:
    """Whether a bar on stderr is drawn."""
    return _enabled(sys.stderr)


def _columns(stream) -> int:
    """Width of the terminal the bar is drawn on."""
    try:
        width = os.get_terminal_size(stream.fileno()).columns
    except (OSError, ValueError, AttributeError):
        width = 0
    return width or shutil.get_terminal_size().columns


def _size(n: int) -> str:
    name, div = _unit(n)
    return f"{n / div:.1f} {name}"


def _clock_text(seconds: float) -> str:
    m, s = divmod(int(seconds + 0.5), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


class Progress:
    """Context manager; thread safe. total: 0 if not
    known. unit: "B" if done counts bytes, "" for a
    label only, else the name of the items. A phase
    longer than DELAY is drawn even without updates.
    The line is erased on exit, also on an error or
    Ctrl+C; later updates are ignored."""

    def __init__(self, label: str, total: int = 0,
                 unit: str = "obj", stream=None,
                 clock=time.monotonic):
        self.label, self.total, self.unit = label, total, unit
        self.stream = sys.stderr if stream is None else stream
        self.clock = clock
        self.enabled = _enabled(self.stream)
        self.done = 0
        self.bytes = 0  # besides done, with a speed
        self.note = ""  # shown instead of the bar
        self._timer: "threading.Timer | None" = None
        self._gen = 0  # timers of older ones are stale
        self._first = None  # (time, done, bytes) then
        self.start = clock()
        self._drawn_at = 0.0  # time of the last redraw
        self._delay = DELAY
        self._width = 0  # of the line on screen
        self._closed = False
        self._lock = threading.Lock()
        try:
            enc = self.stream.encoding or "ascii"
            "\u2588\u2591".encode(enc)
            self.chars = "\u2588\u2591"
        except (AttributeError, LookupError, UnicodeError):
            self.chars = "#-"

    def __enter__(self) -> "Progress":
        global _active
        self._outer, _active = _active, self
        if self.enabled and self._delay <= 0:
            self._show(self._gen)
        elif self.enabled:
            self._arm(self._delay)
        return self

    def __exit__(self, *exc) -> None:
        global _active
        _active = self._outer
        self._closed = True
        try:
            with self._lock:  # let a redraw finish
                self._cancel()
        finally:  # also on Ctrl+C while waiting
            self._erase()

    def add(self, n: int = 1) -> None:
        with self._lock:
            self._update(self.done + n, self.bytes)

    def set(self, done: int) -> None:
        with self._lock:
            self._update(done, self.bytes)

    def add_bytes(self, n: int) -> None:
        with self._lock:
            self._update(self.done, self.bytes + n)

    def _update(self, done: int, count: int) -> None:
        """New values; speed and ETA are measured from
        the first of them, anew after a retry."""
        back = done < self.done
        self.done, self.bytes = done, count
        if back:
            self._first = None
        elif self._first is None and (done or count):
            self._first = (self.clock(), done, count)
        self._draw()

    def clear(self) -> None:
        """Erase the line before a message is printed; a
        phase without updates shows it again later."""
        with self._lock:
            self._cancel()
            self._gen += 1
            self._erase()
            if self.enabled and not self._closed:
                self._arm(max(self._delay, REARM))

    def wait(self, note: str) -> None:
        """The counted part is over: show note instead of
        the bar until the next seek of the reader."""
        with self._lock:
            if note != self.note:
                self.note = note
                if self.clock() - self.start >= self._delay:
                    self._draw(force=True)

    def reader(self, f, payload: int,
               note: str = "") -> "_Reader":
        """f, moving done by payload while it is read;
        note: what is waited for after its end."""
        return _Reader(f, self, payload, note)

    def line(self, width: int) -> str:
        """The text of the bar, at most width long."""
        if self.note or not self.unit:
            return (self.note or self.label)[:width]
        now = self.clock()
        first, done0, bytes0 = self._first or (now, 0, 0)
        span = now - first
        moved = [_size(self.bytes)] if self.bytes else []
        sent, sent0 = (self.done, done0) if self.unit == "B" \
            else (self.bytes, bytes0)
        if span >= SPEED_AFTER and sent > sent0:
            moved.append(f"{_size(int((sent - sent0) / span))}/s")
        eta = []
        if span >= ETA_AFTER and done0 < self.done < self.total:
            left = span * (self.total - self.done) \
                / (self.done - done0)
            eta = [f"ETA {_clock_text(left)}"]
        counts = self._counts(self.done)
        tail = "  ".join([counts, *moved, *eta])
        head = self.label
        if self.total:
            part = min(self.done / self.total, 1.0)
            percent = f"{int(part * 100):3}%  "
            # free for the bar beside the widest tail
            free = width - len(head) - len(percent) - 6 \
                - len(self._counts(self.total)) - 2 - _ETA_W
            if self.unit == "B":
                free -= 2 + _SPEED_W
            else:  # the bar matters more than the bytes
                extra = 4 + _SIZE_W + _SPEED_W
                if free - extra >= BAR_MIN:
                    free -= extra
                else:
                    tail = "  ".join([counts, *eta])
            size = min(free, BAR_MAX)
            tail = percent + tail
            if size >= BAR_MIN:
                full = int(part * size)
                head += (f"  [{self.chars[0] * full}"
                         f"{self.chars[1] * (size - full)}]")
        return f"{head}  {tail}"[:width]

    def _counts(self, done: int) -> str:
        if self.unit != "B":
            of = f"/{self.total}" if self.total else ""
            return f"{done}{of} {self.unit}"
        if not self.total:
            return _size(done)
        name, div = _unit(self.total)
        return (f"{done / div:.1f}/"
                f"{self.total / div:.1f} {name}")

    def _show(self, gen: int) -> None:
        with self._lock:
            if gen == self._gen:
                self._draw(force=True)

    def _arm(self, after: float) -> None:
        self._timer = threading.Timer(after, self._show,
                                      (self._gen,))
        self._timer.daemon = True
        self._timer.start()

    def _cancel(self) -> None:
        if self._timer:
            self._timer.cancel()

    def _draw(self, force: bool = False) -> None:
        now = self.clock()
        if not self.enabled or self._closed or not force and (
                now - self.start < self._delay or
                now - self._drawn_at < INTERVAL):
            return
        self._drawn_at = now
        # the last column is left free: no line wrap
        text = self.line(_columns(self.stream) - 1)
        pad = " " * max(self._width - len(text), 0)
        self._width = len(text)
        self._write(f"\r{text}{pad}")

    def _erase(self) -> None:
        if self._width:
            self._write(f"\r{' ' * self._width}\r")
            self._width = 0

    def _write(self, text: str) -> None:
        try:
            self.stream.write(text)
            self.stream.flush()
        except (OSError, ValueError):
            self.enabled = False  # terminal gone


class _Reader:
    """A seekable file whose read position is shown: a
    request body sent again starts over."""

    def __init__(self, f, bar: Progress, payload: int,
                 note: str):
        self.f, self.bar, self.payload = f, bar, payload
        self.note = note
        self.base = bar.done
        self.size = max(f.seek(0, 2), 1)
        f.seek(0)

    def seek(self, *args) -> int:
        self.bar.note = ""
        return self.f.seek(*args)

    def read(self, n: int = -1) -> bytes:
        data = self.f.read(n)
        if not data and self.note:
            self.bar.wait(self.note)
        self.bar.set(self.base + self.payload * self.f.tell()
                     // self.size)
        return data


def received(n: int) -> None:
    """Count n bytes in the open bar (its done if it
    counts bytes)."""
    bar = _active
    if bar:
        (bar.add if bar.unit == "B" else bar.add_bytes)(n)


def expect(total: int) -> None:
    """Total of the open byte bar (0: not known)."""
    bar = _active
    if bar and bar.unit == "B":
        bar.total = total


def counted(chunks):
    """Yield chunks, counting their bytes."""
    for chunk in chunks:
        received(len(chunk))
        yield chunk


def clear() -> None:
    bar = _active
    if bar:
        bar.clear()
