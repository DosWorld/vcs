#
# MIT License
#
# (c) 2026 Viacheslav Komenda
"""
Progress bar of long operations: one line on stderr,
redrawn with '\r'. The code that owns a loop opens a
Progress; lower layers report to the open one through
received(), counted() and clear(), which do nothing
without it. Shown only if stderr is a terminal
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
_UNITS = (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10))

_active: "Progress | None" = None


def _enabled(stream) -> bool:
    env = os.environ.get("VCS_PROGRESS", "")
    if stream is None or env == "0":
        return False
    return env == "1" or stream.isatty()


def _unit(n: int) -> tuple[str, int]:
    return next((u for u in _UNITS if n >= u[1]), _UNITS[-1])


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
    known. unit: "B" if done counts bytes, else the name
    of the items. The line is erased on exit, also on an
    error or Ctrl+C; later updates are ignored."""

    def __init__(self, label: str, total: int = 0,
                 unit: str = "obj", stream=None,
                 clock=time.monotonic):
        self.label, self.total, self.unit = label, total, unit
        self.stream = sys.stderr if stream is None else stream
        self.clock = clock
        self.enabled = _enabled(self.stream)
        self.done = 0
        self.bytes = 0  # besides done, with a speed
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
        return self

    def __exit__(self, *exc) -> None:
        global _active
        _active = self._outer
        self._closed = True
        try:
            with self._lock:  # let a redraw finish
                pass
        finally:  # also on Ctrl+C while waiting
            self._erase()

    def add(self, n: int = 1) -> None:
        with self._lock:
            self.done += n
            self._draw()

    def set(self, done: int) -> None:
        with self._lock:
            self.done = done
            self._draw()

    def add_bytes(self, n: int) -> None:
        with self._lock:
            self.bytes += n
            self._draw()

    def clear(self) -> None:
        """Erase the line before a message is printed."""
        with self._lock:
            self._erase()

    def reader(self, f, payload: int) -> "_Reader":
        """f, moving done by payload while it is read."""
        return _Reader(f, self, payload)

    def line(self, width: int) -> str:
        """The text of the bar, at most width long."""
        elapsed = max(self.clock() - self.start, 1e-6)
        parts = [self._counts()]
        if self.bytes:
            parts.append(_size(self.bytes))
        sent = self.done if self.unit == "B" else self.bytes
        if sent:
            parts.append(f"{_size(int(sent / elapsed))}/s")
        if self.total and 0 < self.done < self.total:
            left = elapsed * (self.total - self.done) / self.done
            parts.append(f"ETA {_clock_text(left)}")
        head, tail = self.label, "  ".join(parts)
        if self.total:
            part = min(self.done / self.total, 1.0)
            tail = f"{int(part * 100):3}%  {tail}"
            room = width - len(head) - len(tail) - 6
            size = min(room, BAR_MAX)
            if size >= BAR_MIN:
                full = int(part * size)
                head += (f"  [{self.chars[0] * full}"
                         f"{self.chars[1] * (size - full)}]")
        return f"{head}  {tail}"[:width]

    def _counts(self) -> str:
        if self.unit != "B":
            of = f"/{self.total}" if self.total else ""
            return f"{self.done}{of} {self.unit}"
        if not self.total:
            return _size(self.done)
        name, div = _unit(self.total)
        return (f"{self.done / div:.1f}/"
                f"{self.total / div:.1f} {name}")

    def _draw(self) -> None:
        now = self.clock()
        if not self.enabled or self._closed or \
                now - self.start < self._delay or \
                now - self._drawn_at < INTERVAL:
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

    def __init__(self, f, bar: Progress, payload: int):
        self.f, self.bar, self.payload = f, bar, payload
        self.base = bar.done
        self.size = max(f.seek(0, 2), 1)
        f.seek(0)

    def seek(self, *args) -> int:
        return self.f.seek(*args)

    def read(self, n: int = -1) -> bytes:
        data = self.f.read(n)
        self.bar.set(self.base + self.payload * self.f.tell()
                     // self.size)
        return data


def received(n: int) -> None:
    """Count n bytes in the open bar."""
    bar = _active
    if bar:
        bar.add_bytes(n)


def counted(chunks):
    """Yield chunks, counting their bytes."""
    for chunk in chunks:
        received(len(chunk))
        yield chunk


def clear() -> None:
    bar = _active
    if bar:
        bar.clear()
