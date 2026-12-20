#!/usr/bin/env python3

#
# MIT License
#
# (c) 2026 Viacheslav Komenda
from __future__ import annotations

import argparse
import html
import json
import shutil
import socket
import ssl
import sys
import tempfile
import threading
import traceback
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import vcssig
import vcsstore
import vcsweb
from vcsauth import Users, gen_token, role_ok
from vcsvalid import SharedZip, is_safe_repo_name, is_sha
import vcsops
from vcsops import (SPOOL_BYTES, archive, check_push,
                    collect_garbage, drop, entry_ok,
                    negotiate, open_repo, repo_lock)

MAX_BODY_BYTES = 4 << 30  # --max-body; spooled to disk
JSON_MAX = 64 << 20  # negotiation, fetch and gc requests

DEFAULT_PORT = 42000
STORAGE_DIR = Path("server_storage")
MANUAL_PATH = Path("MANUAL.md")
USERS = Users()
AUTHOR_CHECK = True
PUBLIC_UI = False
SCHEME = "http"

SHUTDOWN_EVENT = threading.Event()
_LOCAL_IP_CACHE: str | None = None


def cleanup_stale_temps(storage_dir: Path):
    if not storage_dir.exists():
        return
    for tmp in storage_dir.glob("*.tmp"):
        try:
            tmp.unlink()
        except OSError:
            pass


def get_local_ip() -> str:
    global _LOCAL_IP_CACHE
    if _LOCAL_IP_CACHE is not None:
        return _LOCAL_IP_CACHE
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(0.5)
            s.connect(("8.8.8.8", 80))
            _LOCAL_IP_CACHE = s.getsockname()[0]
    except Exception:
        _LOCAL_IP_CACHE = "127.0.0.1"
    return _LOCAL_IP_CACHE


class GracefulThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, KeyboardInterrupt)):
            return
        print(f"Error handling request from {client_address}:", file=sys.stderr)
        traceback.print_exc()


POST_ROLES = {"push": "write", "objects": "write",
              "missing": "write", "fetch": "read",
              "since": "read", "gc": "admin"}


class ZipRepoHandler(BaseHTTPRequestHandler):
    timeout = 300  # seconds of socket idle before drop

    def log_message(self, format, *args):
        pass

    def _auth(self, need: str) -> tuple[str, str] | None:
        """Return (user, role) or send 401/403 and None."""
        hdr = self.headers.get("Authorization", "")
        token = hdr[7:] if hdr.startswith("Bearer ") else ""
        user = USERS.lookup(token)
        if user is None:
            self.send_error(
                401, "Unauthorized: invalid or missing token")
            return None
        if not role_ok(user[1], need):
            self.send_error(
                403, f"Forbidden: '{need}' role required")
            return None
        return user

    def _validate_repo(self, repo_name: str) -> bool:
        return is_safe_repo_name(repo_name)

    def _get_zip_path(self, repo_name: str) -> Path:
        return STORAGE_DIR / f"{repo_name}.zip"

    def _read_body(self, length: int):
        """Copy the request body to a spooled temp file."""
        spool = tempfile.SpooledTemporaryFile(SPOOL_BYTES)
        while length > 0:
            chunk = self.rfile.read(min(length, 1 << 20))
            if not chunk:
                break
            spool.write(chunk)
            length -= len(chunk)
        spool.seek(0)
        self._spool = spool  # closed by do_POST
        return spool

    def _push(self, repo_name, zip_path, z_in, force, user,
              objects_only=False):
        """Validate an incoming pack (by blocks) and append
        it. objects_only: store objects, keep HEAD (big
        pushes come in several packs, HEAD in the last)."""
        incoming = vcsstore.object_names(z_in)
        bad = next((h for h in incoming
                    if not entry_ok(z_in, h)), None)
        if bad is not None:
            self.send_error(400, "Invalid object "
                            f"'{bad[:64]}': bad name or hash")
            return
        info = z_in.NameToInfo.get("HEAD")
        if info is not None and info.file_size > 256:
            self.send_error(400, "Invalid HEAD entry")
            return
        new_head = z_in.read(info).decode("utf-8", "replace") \
            .strip() if info else ""
        with repo_lock(repo_name).write(), \
                open_repo(zip_path) as z_old:
            existing = vcsstore.object_names(z_old) \
                if z_old else set()
            old_head = vcsstore.read_head(z_old) \
                if z_old else ""

            get_new = vcsstore.getter(z_in)
            get_old = vcsstore.getter(z_old) if z_old \
                else lambda sha: None

            def get(sha: str) -> bytes | None:
                return get_new(sha) if sha in incoming \
                    else get_old(sha)

            if objects_only:
                new_head = old_head
            else:
                err = check_push(
                    get, lambda h: h in incoming or h in existing,
                    new_head, old_head, force, user,
                    AUTHOR_CHECK)
                if err:
                    self.send_error(*err)
                    return
            fresh = sorted(incoming - existing)
            drop(zip_path)  # release before appending
            if fresh or new_head != old_head:
                vcsstore.append(
                    zip_path,
                    ((h, (z_in, vcsstore.PREFIX + h))
                     for h in fresh), new_head)
        self._send_json({"uploaded": len(fresh),
                         "head": new_head})

    def _send_file(self, spool, attachment: str = "",
                   ctype: str = "application/zip"):
        """Send a spooled file (filled under the repo lock,
        sent without it: a slow client blocks nobody) and
        close it."""
        with spool:
            size = spool.seek(0, 2)
            spool.seek(0)
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            if attachment:
                self.send_header(
                    "Content-Disposition",
                    f'attachment; filename="{attachment}"')
            self.send_header("Content-Length", str(size))
            self.end_headers()
            while chunk := spool.read(1 << 20):
                self.wfile.write(chunk)

    def _json_body(self, body: bytes) -> dict | None:
        """Parse a JSON object body or send 400."""
        try:
            payload = json.loads(body.decode("utf-8")) \
                if body else {}
        except (UnicodeDecodeError, ValueError):
            payload = None
        if not isinstance(payload, dict):
            self.send_error(400, "Body must be a JSON object")
            return None
        return payload

    def _str_list(self, payload, key: str) -> list | None:
        """payload[key] as a list of strings, or send 400
        (also for a missing payload) and return None."""
        if payload is None:
            return None
        val = payload.get(key, [])
        if not isinstance(val, list) or not all(
                isinstance(o, str) for o in val):
            self.send_error(400, f"'{key}' must be a list "
                            "of strings")
            return None
        return val

    def _send_json(self, payload: dict, status: int = 200):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self, html_str: str, status: int = 200):
        data = html_str.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    _spool = None

    def _safe(self, handler) -> None:
        """Run a handler; report errors as 500."""
        try:
            handler()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except vcsops.ShuttingDown:
            self.send_error(503, "Server is shutting down")
        except Exception as e:
            traceback.print_exc()
            try:
                self.send_error(500, f"Internal server error: {e}")
            except Exception:
                pass
        finally:
            if self._spool is not None:
                self._spool.close()

    def _damaged(self, repo_name: str) -> None:
        self.send_error(500, f"Repository archive "
                        f"'{repo_name}.zip' is damaged; the "
                        "administrator must restore it.")

    def do_GET(self):
        self._safe(self._handle_get)

    def do_POST(self):
        self._safe(self._handle_post)

    def _handle_get(self):
        parsed = urlparse(self.path)
        parts = [unquote(p) for p in parsed.path.strip("/").split("/") if p]
        query = parse_qs(parsed.query)
        host_header = self.headers.get("Host") or f"{get_local_ip()}:{self.server.server_address[1]}"

        public = (parts == []) or (parts == ["manual"]) or (
            PUBLIC_UI and parts and parts[0] in ("repo", "blob", "snapshot", "history", "commit")
        )
        if not public and self._auth("read") is None:
            return

        base = f"{SCHEME}://{host_header}"
        repo = parts[1] if len(parts) > 1 else ""
        pages = {
            ("",): lambda: vcsweb.index_page(STORAGE_DIR, base),
            ("manual",): lambda: vcsweb.manual_page(MANUAL_PATH),
            ("repo", 2): lambda: vcsweb.repo_page(
                STORAGE_DIR, repo, query, base),
            ("blob", 2): lambda: vcsweb.blob_page(
                STORAGE_DIR, repo, query),
            ("commit", 3): lambda: vcsweb.commit_page(
                STORAGE_DIR, repo, parts[2]),
            ("history", 2): lambda: vcsweb.history_page(
                STORAGE_DIR, repo, query),
        }
        key = (parts[0],) if len(parts) == 1 else \
            ("",) if not parts else (parts[0], len(parts))
        if key in pages or key == ("snapshot", 2):
            if repo and not is_safe_repo_name(repo):
                self.send_error(400, "Invalid repository name")
                return
            try:
                if key in pages:
                    self._send_html(pages[key]())
                else:
                    self._send_file(vcsweb.snapshot(
                        STORAGE_DIR, repo), f"{repo}-snapshot.zip")
            except vcsweb.NotFound as e:
                self.send_error(404, str(e))
            return

        if parts == ["repos"]:
            repos = []
            for zpath in sorted(STORAGE_DIR.glob("*.zip")):
                repo_name = zpath.stem
                if not self._validate_repo(repo_name):
                    continue
                with repo_lock(repo_name).read():
                    head = ""
                    if zipfile.is_zipfile(zpath):
                        with open_repo(zpath) as zf:
                            head = vcsstore.read_head(zf)
                repos.append({"name": repo_name, "head": head[:8] if head else "empty"})
            self._send_json({"repos": repos})
            return

        if len(parts) < 2 or not self._validate_repo(parts[0]):
            self.send_error(400, "Invalid repository name")
            return

        repo_name = parts[0]
        zip_path = self._get_zip_path(repo_name)

        if parts[1] == "info":
            with repo_lock(repo_name).read():
                if not zip_path.exists():
                    self._send_json({"head": "", "objects": []})
                    return
                if not zipfile.is_zipfile(zip_path):
                    self._damaged(repo_name)
                    return
                arc = archive(zip_path)
                info = {"head": arc.head}
                if query.get("objects") != ["0"]:  # old clients
                    info["objects"] = sorted(arc.names)
            self._send_json(info)

        elif parts[1] == "objects" and len(parts) == 3 and is_sha(parts[2]):
            arc_name = f"objects/{parts[2]}"
            spool = tempfile.SpooledTemporaryFile(SPOOL_BYTES)
            with repo_lock(repo_name).read():  # copy, then
                arc = archive(zip_path) \
                    if zipfile.is_zipfile(zip_path) else None
                found = arc is not None and \
                    arc_name in arc.zf.NameToInfo
                if found:
                    with arc.zf.open(arc_name) as f:
                        shutil.copyfileobj(f, spool, 1 << 20)
            if not found:  # send without the lock
                spool.close()
                self.send_error(404, "Object not found")
                return
            self._send_file(spool, ctype="application/octet-stream")
        else:
            self.send_error(404, "Not found")

    def _handle_post(self):
        parsed = urlparse(self.path)
        parts = [unquote(p) for p in parsed.path.strip("/").split("/") if p]
        query = parse_qs(parsed.query)

        if len(parts) < 2 or not self._validate_repo(parts[0]):
            self.send_error(400, "Invalid repository name")
            return

        need = POST_ROLES.get(parts[1])
        if need is None:
            self.send_error(404, "Not found")
            return
        user = self._auth(need)
        if user is None:
            return

        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError:
            self.send_error(400, "Invalid Content-Length")
            return
        if length < 0:
            self.send_error(400, "Invalid Content-Length")
            return
        limit = MAX_BODY_BYTES if parts[1] in ("push", "objects") \
            else JSON_MAX
        if length > limit:
            self.send_error(413, f"Payload too large (max {limit} bytes)")
            return
        body = self._read_body(length)

        repo_name = parts[0]
        zip_path = self._get_zip_path(repo_name)

        if parts[1] in ("push", "objects"):
            force = query.get("force", ["0"])[0].lower() \
                in ("1", "true", "yes", "on")
            try:
                with SharedZip(body) as z_in:
                    self._push(repo_name, zip_path, z_in,
                               force, user,
                               parts[1] == "objects")
            except zipfile.BadZipFile:
                with repo_lock(repo_name).read():
                    ok = not zip_path.exists() or \
                        zipfile.is_zipfile(zip_path)
                if ok:
                    self.send_error(400, "Push body is not a ZIP")
                else:
                    self._damaged(repo_name)

        elif parts[1] in ("missing", "since"):
            payload = self._json_body(body.read())
            key = "objects" if parts[1] == "missing" else "have"
            wanted = self._str_list(payload, key)
            if wanted is None:
                return
            with repo_lock(repo_name).read():
                answer = negotiate(archive(zip_path), parts[1],
                                   wanted, payload)
            self._send_json(answer)

        elif parts[1] == "fetch":
            payload = self._json_body(body.read())
            wanted = self._str_list(payload, "objects")
            if wanted is None:
                return
            spool = tempfile.SpooledTemporaryFile(SPOOL_BYTES)
            with repo_lock(repo_name).read(), \
                    zipfile.ZipFile(spool, "w") as z_out:
                arc = archive(zip_path)
                names = arc.names if arc else set()
                z_in = arc.zf if arc else None
                for obj in dict.fromkeys(wanted):  # no repeats
                    if obj in names:
                        vcsstore.put(z_out, obj, (
                            z_in, vcsstore.PREFIX + obj))
            self._send_file(spool)

        elif parts[1] == "gc":
            payload = self._json_body(body.read())
            if payload is None:
                return
            keep_last = payload.get("keep", 0)
            if type(keep_last) is not int or keep_last < 0:
                self.send_error(400, "'keep' must be an "
                                "integer >= 0")
                return
            with repo_lock(repo_name).write():
                removed, kept, new_head = collect_garbage(zip_path, keep_last=keep_last)
            self._send_json({"removed": removed, "kept": kept, "head": new_head})
        else:
            self.send_error(404, "Not found")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(prog="vcs-server", description="Multi-repository ZIP server for vcs")
    parser.add_argument("-p", "--port", type=int, default=DEFAULT_PORT, help=f"Port to listen on (default: {DEFAULT_PORT})")
    parser.add_argument("-s", "--storage", type=Path, default=Path.cwd() / "server_storage", help="Directory for .zip files")
    parser.add_argument("-m", "--manual", type=Path, default=Path(__file__).parent / "MANUAL.md", help="Path to MANUAL.md")
    parser.add_argument("-b", "--bind", type=str, default="0.0.0.0", help="Interface address to bind to")
    parser.add_argument("-t", "--token", type=str, default="", help="Optional Bearer token for API authentication")
    parser.add_argument(
        "-u", "--users", type=Path, default=None,
        help="Users file (JSON): name -> token_sha256, role")
    parser.add_argument(
        "--gen-token", action="store_true",
        help="Print a new token and its sha256, then exit")
    parser.add_argument(
        "--no-author-check", action="store_true",
        help="Accept pushed commits by any author")
    parser.add_argument("--public-ui", action="store_true",
                        help="Allow unauthenticated access to web UI (repo/blob/snapshot)")
    parser.add_argument(
        "--max-body", type=int, default=MAX_BODY_BYTES >> 20,
        help="Largest request body in MB (default: 4096); "
             "bodies are spooled to a temp file")
    parser.add_argument("--cert", type=str, default="", help="TLS certificate file (PEM)")
    parser.add_argument("--key", type=str, default="", help="TLS private key file (PEM)")
    args = parser.parse_args()

    if args.gen_token:
        tok, digest = gen_token()
        print(f"token:        {tok}")
        print(f"token_sha256: {digest}")
        sys.exit(0)

    STORAGE_DIR = args.storage.resolve()
    STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    cleanup_stale_temps(STORAGE_DIR)
    for fixed in vcsstore.recover_all(STORAGE_DIR):
        print(f"Recovered interrupted write: {fixed.name}")
    MANUAL_PATH = args.manual.resolve()
    try:
        USERS = Users(args.users.resolve()
                      if args.users else None, args.token)
    except (OSError, ValueError) as e:
        sys.exit(f"Error: cannot load users file: {e}")
    AUTHOR_CHECK = not args.no_author_check
    MAX_BODY_BYTES = args.max_body << 20
    PUBLIC_UI = args.public_ui

    local_ip = get_local_ip()
    server = GracefulThreadingHTTPServer((args.bind, args.port), ZipRepoHandler)

    scheme = "http"
    if args.cert and args.key:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=args.cert, keyfile=args.key)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        scheme = "https"
    SCHEME = scheme

    def _request_shutdown(signum=None, frame=None):
        """Signal handler and Esc callback; a second
        request only reports the writes still running."""
        if SHUTDOWN_EVENT.is_set():
            print(f"Still stopping: {vcsops.active_writes()} "
                  "push/gc write(s) in progress...")
            return
        SHUTDOWN_EVENT.set()
        why = "Esc" if signum is None else vcssig.signame(signum)
        print(f"\n{why}: shutting down server gracefully "
              "(waiting for active file writes)...")
        threading.Thread(target=server.shutdown, daemon=True).start()

    vcssig.on_stop(_request_shutdown)
    esc = vcssig.watch_esc(_request_shutdown)

    print("Multi-repo ZIP server is running:")
    print(f"  Web UI (Repos):  {scheme}://{local_ip}:{args.port}/")
    print(f"  Web UI (Manual): {scheme}://{local_ip}:{args.port}/manual")
    print(f"  Local URL:       {scheme}://127.0.0.1:{args.port}")
    print(f"Storage directory: {STORAGE_DIR}")
    if not USERS.open_mode:
        print("API Authentication: ENABLED (Bearer token required)")
        if args.users:
            print(f"Users file: {args.users}")
        print(f"Web UI: {'PUBLIC (--public-ui)' if PUBLIC_UI else 'PROTECTED (token required)'}")
    if scheme == "https":
        print(f"TLS: ENABLED ({args.cert})")
    print("Press Ctrl+C" + (" or Esc" if esc else "")
          + " to stop.")

    server.serve_forever(poll_interval=0.2)
    vcsops.drain_writes()  # pushes and gc in progress end
    server.server_close()
    cleanup_stale_temps(STORAGE_DIR)
    print("Server stopped cleanly.")
