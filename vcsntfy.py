#
# MIT License
#
# (c) 2026 Viacheslav Komenda
"""
Push notifications of vcs-server to an ntfy server.

Settings file (JSON), reloaded when it changes:
  {"enabled": true, "url": "http://127.0.0.1:2586",
   "token": "tk_...", "prefix": "developers",
   "web_url": "https://host:42000"}
token and web_url are optional. A missing file means
notifications are off; a bad one too, with one error
line per change. A push is published to the topics
<prefix>_vcs_alert_<repo> and <prefix>_vcs_alerts in a
background thread. The token is never printed.
"""
from __future__ import annotations

import json
import re
import sys
import threading
import urllib.error
import urllib.request
from itertools import islice, takewhile
from pathlib import Path

from vcshist import history

MAX_COMMITS = 20
MAX_WALK = 1000  # commits read under the repo lock
SUBJECT_MAX = 72  # keeps a message under ntfy's 4 KB
TIMEOUT = 10
_TOPIC_BAD = re.compile(r"[^-_A-Za-z0-9]")
_PREFIX = re.compile(r"[-_A-Za-z0-9]{1,32}")


def _error(text: str) -> None:
    print(f"notify: {text}", file=sys.stderr, flush=True)


def topic_name(name: str) -> str:
    """A valid ntfy topic: [-_A-Za-z0-9], 64 at most."""
    return _TOPIC_BAD.sub("_", name)[:64]


def parse_settings(data) -> dict | None:
    """Checked settings, or None if not enabled; raises
    ValueError (never quoting the token)."""
    if not isinstance(data, dict):
        raise ValueError("object expected")
    enabled = data.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("'enabled' must be true or false")
    if not enabled:
        return None
    cfg = {}
    for key in ("url", "prefix", "token", "web_url"):
        value = data.get(key, "")
        if not isinstance(value, str):
            raise ValueError(f"'{key}' must be a string")
        cfg[key] = value
    if not cfg["url"].startswith(("http://", "https://")):
        raise ValueError("'url' must be an http(s) URL")
    if not _PREFIX.fullmatch(cfg["prefix"]):
        raise ValueError("'prefix' must be 1-32 characters "
                         "of A-Z a-z 0-9 - _")
    # http.client would quote a bad header in its error
    if not all("!" <= c <= "~" for c in cfg["token"]):
        raise ValueError("'token' has invalid characters")
    cfg["url"] = cfg["url"].rstrip("/") + "/"
    cfg["web_url"] = cfg["web_url"].rstrip("/")
    return cfg


def new_commits(get, new_head: str, old_head: str
                ) -> tuple[list, int | None, bool]:
    """(newest MAX_COMMITS new commits as (sha, commit),
    number of all new ones or None if over MAX_WALK,
    old_head reached). If it is not (rewritten history),
    the walk ends at the first commit of old_head's."""
    walked, reached = [], False
    for sha, c in islice(history(get, new_head),
                         MAX_WALK + 1):
        if sha == old_head:
            reached = True
            break
        walked.append((sha, c))
    if old_head and not reached:
        old = {h for h, _ in islice(history(get, old_head),
                                    MAX_WALK)}
        walked = list(takewhile(lambda x: x[0] not in old,
                                walked))
    total = len(walked) if len(walked) <= MAX_WALK else None
    return walked[:MAX_COMMITS], total, reached


def build_messages(cfg: dict, repo: str, user: str,
                   head: str, commits: list,
                   total: int | None,
                   forced: bool) -> list[dict]:
    """ntfy JSON bodies, one per topic. commits: newest
    first; user "" (open server): the head's author."""
    if not user and commits:
        user = commits[0][1].get("author", "")
    lines = []
    for sha, c in commits[:MAX_COMMITS]:
        subject = c.get("message", "").strip().splitlines()
        line = f"[{sha[:8]}] " + \
            (subject[0][:SUBJECT_MAX] if subject else "")
        author = c.get("author", "")
        if author and author != user:
            line += f" ({author[:SUBJECT_MAX // 2]})"
        lines.append(line)
    if total is None:
        lines.append("... and more")
    elif total > len(lines):
        lines.append(f"... and {total - len(lines)} more")
    empty = f"HEAD reset to [{head[:8]}]" if head \
        else "HEAD removed"
    body = {
        "title": f"{user or '?'} \u2192 {repo}"
                 + (" (force)" if forced else ""),
        "message": "\n".join(lines) or empty,
        "tags": ["package"]}
    if cfg["web_url"] and head:
        body["click"] = f"{cfg['web_url']}/commit/{repo}/{head}"
    topics = (f"{cfg['prefix']}_vcs_alert_{repo}",
              f"{cfg['prefix']}_vcs_alerts")
    return [dict(body, topic=topic_name(t)) for t in topics]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirected POST would lose its body and could
    carry the token to another host."""

    def redirect_request(self, *args):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def send(cfg: dict, messages: list[dict]) -> None:
    """POST each message; errors go to stderr."""
    headers = {"Content-Type": "application/json"}
    if cfg["token"]:
        headers["Authorization"] = f"Bearer {cfg['token']}"
    for body in messages:
        try:
            req = urllib.request.Request(
                cfg["url"], json.dumps(body).encode("ascii"),
                headers, method="POST")
            with _OPENER.open(req, timeout=TIMEOUT):
                pass
        except Exception as e:
            if isinstance(e, urllib.error.HTTPError):
                e.close()
            text = str(e)
            if cfg["token"]:
                text = text.replace(cfg["token"], "***")
            _error(f"{body['topic']}: {text}")


class Notifier:
    """Settings of a file (None: always off)."""

    def __init__(self, path: Path | None = None):
        self.path = path
        self._lock = threading.Lock()
        self._stamp = None
        self._cfg: dict | None = None
        self._bad = False  # the file could not be used

    def status(self) -> str:
        """State for the start banner."""
        if self.settings() is not None:
            return f"on ({self.path})"
        why = "invalid" if self._bad else \
            "disabled" if self._stamp else "missing"
        return f"off ({self.path}: {why})"

    def settings(self) -> dict | None:
        """Current settings, or None when off."""
        if self.path is None:
            return None
        with self._lock:
            try:
                st = self.path.stat()
            except FileNotFoundError:
                self._stamp = self._cfg = None
                self._bad = False
                return None
            except OSError as e:
                if self._stamp != str(e):  # report once
                    _error(f"{self.path}: {e}")
                self._stamp, self._cfg = str(e), None
                self._bad = True
                return None
            stamp = (st.st_mtime_ns, st.st_size)
            if stamp != self._stamp:
                self._stamp, self._cfg = stamp, None
                self._bad = False
                try:
                    self._cfg = parse_settings(json.loads(
                        self.path.read_text(
                            encoding="utf-8-sig")))
                except (OSError, ValueError,
                        RecursionError) as e:
                    _error(f"{self.path}: {e}")
                    self._bad = True
            return self._cfg

    def prepare(self, get, repo: str, user: str,
                new_head: str, old_head: str, force: bool):
        """Collect a push of new_head over old_head for
        send(); None when off. Never raises."""
        try:
            cfg = self.settings()
            if cfg is None:
                return None
            commits, total, reached = new_commits(
                get, new_head, old_head)
            forced = bool(force and old_head and not reached)
            return cfg, build_messages(
                cfg, repo, user, new_head, commits, total,
                forced)
        except Exception as e:
            _error(f"{repo}: {e}")
            return None

    def send(self, job) -> None:
        """Send a prepare() result without waiting."""
        if job is not None:
            threading.Thread(target=send, args=job,
                             daemon=True).start()
