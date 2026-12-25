
#
# MIT License
#
# (c) 2026 Viacheslav Komenda
"""
Stopping the vcs tools: stop signals (Ctrl+C,
SIGTERM, Ctrl+Break, SIGHUP), waits that Ctrl+C can
break, and the Esc key of vcs-server.
"""
from __future__ import annotations

import atexit
import os
import signal
import sys
import threading
import time

ESC = "\x1b"
_NAMES = {"SIGINT": "Ctrl+C", "SIGBREAK": "Ctrl+Break"}


class Interrupted(KeyboardInterrupt):
    """A stop signal arrived; signum tells which."""

    def __init__(self, signum: int = signal.SIGINT):
        super().__init__(signum)
        self.signum = signum


def _ignored_at_start() -> set[int]:
    """SIGINT and SIGHUP ignored when the process began:
    a job started with '&' by a script, nohup. Read at
    import, before any handler is installed."""
    return {sig for sig in (getattr(signal, n, None)
                            for n in ("SIGINT", "SIGHUP"))
            if sig is not None and
            signal.getsignal(sig) == signal.SIG_IGN}


_IGNORED = _ignored_at_start()


def stop_signals() -> list[int]:
    """The stop signals of this platform, but not those
    ignored at start (the parent's choice is kept)."""
    out = []
    for name in ("SIGINT", "SIGTERM", "SIGBREAK", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is not None and sig not in _IGNORED:
            out.append(sig)
    return out


def on_stop(handler) -> None:
    """Install handler(signum, frame) for every stop
    signal."""
    for sig in stop_signals():
        signal.signal(sig, handler)


def _raise_once(signum, frame):
    """The first signal raises Interrupted; later ones
    are ignored, so cleanup is not broken."""
    on_stop(signal.SIG_IGN)
    raise Interrupted(signum)


def finished() -> None:
    """The work is over: stop signals are ignored while
    Python exits (one raised now would print a
    traceback from its thread shutdown)."""
    on_stop(signal.SIG_IGN)


def raise_on_stop() -> None:
    """Every stop signal acts as Ctrl+C (one time)."""
    on_stop(_raise_once)


def signame(signum: int) -> str:
    """Ctrl+C, Ctrl+Break or the signal name."""
    name = signal.Signals(signum).name
    return _NAMES.get(name, name)


def describe(e: BaseException) -> str:
    return signame(getattr(e, "signum", signal.SIGINT))


def exit_code(e: BaseException) -> int:
    """128 + signal number (130 for Ctrl+C)."""
    return 128 + int(getattr(e, "signum", signal.SIGINT))


def interruptible(fn, *args):
    """fn(*args) in a daemon thread; the main thread
    waits in short steps. On Windows Ctrl+C does not
    break a socket wait (it acts at the socket
    timeout, up to minutes). Other threads call fn
    directly. After an interrupt fn is left running
    until the process exits."""
    if threading.current_thread() is not threading.main_thread():
        return fn(*args)
    box: list = []
    done = threading.Event()

    def run():
        try:
            box.append((True, fn(*args)))
        except BaseException as e:
            box.append((False, e))
        finally:
            done.set()

    threading.Thread(target=run, daemon=True).start()
    while not done.wait(0.2):
        pass
    ok, value = box[0]
    if ok:
        return value
    raise value


def _win_reader():
    """None unless stdin is a console: NUL also passes
    isatty(), and msvcrt reads the console anyway."""
    import ctypes
    import msvcrt
    mode = ctypes.c_uint32()
    handle = msvcrt.get_osfhandle(sys.stdin.fileno())
    if not ctypes.windll.kernel32.GetConsoleMode(
            ctypes.c_void_p(handle), ctypes.byref(mode)):
        return None

    def read() -> str:
        while not msvcrt.kbhit():
            time.sleep(0.1)
        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):  # function key: 2 codes
            msvcrt.getwch()
            return ""
        return ch
    return read


def _posix_reader(fd: int):
    import select
    import termios
    import tty
    def foreground() -> bool:
        return os.tcgetpgrp(fd) == os.getpgrp()

    try:
        if not foreground():
            return None  # started in the background
        old = termios.tcgetattr(fd)
        tty.setcbreak(fd)  # keys at once, no echo; ISIG kept
    except (OSError, termios.error):
        return None

    def restore():
        try:
            if foreground():  # else tcsetattr stops us (SIGTTOU)
                termios.tcsetattr(fd, termios.TCSADRAIN, old)
        except (OSError, termios.error):
            pass  # terminal gone
    atexit.register(restore)

    def ready(wait: float) -> bool:
        return bool(select.select([fd], [], [], wait)[0])

    def read():
        """Esc, "" for other keys, None at the end. An
        arrow key is Esc + more bytes at once. A read in
        the background would stop the process (SIGTTIN):
        read only in the foreground."""
        while not (foreground() and ready(0.5)):
            if not foreground():
                time.sleep(0.5)
        data = os.read(fd, 64)
        if not data:
            return None
        if data == b"\x1b" and ready(0.05):
            os.read(fd, 64)
            return ""
        return ESC if data == b"\x1b" else ""
    return read


def console_reader():
    """A key reader for the console on stdin, or None
    when stdin is not an interactive console."""
    try:
        if not sys.stdin or not sys.stdin.isatty():
            return None
        if os.name == "nt":
            return _win_reader()
        return _posix_reader(sys.stdin.fileno())
    except (OSError, ValueError, ImportError):
        return None


def watch_esc(callback, read_key=None):
    """Call callback() once when Esc is pressed. Returns
    the watcher thread, or None without a console.
    read_key() gives a key, "" or None (end)."""
    read_key = read_key or console_reader()
    if read_key is None:
        return None

    def watch():
        try:
            while True:
                key = read_key()
                if key is None:
                    return
                if key == ESC:
                    callback()
                    return
        except (OSError, ValueError):
            return  # console gone

    t = threading.Thread(target=watch, daemon=True)
    t.start()
    return t
