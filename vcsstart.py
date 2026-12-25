#
# MIT License
#
# (c) 2026 Viacheslav Komenda
"""
Ctrl+C while a vcs tool is still loading its modules
(a few tenths of a second): guard() before the other
imports makes it print "Cancelled." and exit 130
instead of a KeyboardInterrupt traceback; nothing is
written yet. loaded() puts back Python's own handler.
A SIGINT ignored at start (a job started with '&' by
a script) is left ignored.
"""
import os
import signal
import sys


def _cancel(signum, frame):
    try:
        sys.stderr.write("\nCancelled.\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass
    os._exit(130)


def guard() -> None:
    if signal.getsignal(signal.SIGINT) is not signal.SIG_IGN:
        signal.signal(signal.SIGINT, _cancel)


def loaded() -> None:
    if signal.getsignal(signal.SIGINT) is _cancel:
        signal.signal(signal.SIGINT, signal.default_int_handler)
