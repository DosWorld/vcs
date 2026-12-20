# vcs-server Administrator Guide

How to run the server, manage users and manage
repositories. Command-line flags and the user-side
workflow are described in MANUAL.md.

---

## 1. Files on the Server

| Path | Purpose |
| :--- | :--- |
| `vcs-server.py` | Server entry point |
| `vcsstore.py` | Repository archive storage |
| `vcsauth.py` | Users file and roles |
| `vcsvalid.py` | Push integrity checks |
| `vcsops.py` | Locks, archive cache, push checks |
| `vcspack.py` | Objects to send (negotiation) |
| `vcsweb.py` | Web UI pages |
| `vcshist.py` | History and diffs (web UI) |
| `vcs_export.py` | Export a commit (offline) |
| `vcssig.py` | Ctrl+C, signals, Esc key |
| `vcsmd.py` | Markdown renderer (web UI) |
| `MANUAL.md` | Shown at `/manual` |
| `users.json` | Users file (any name, `-u`) |
| `<storage>/<repo>.zip` | One repository |
| `<storage>/<repo>.zip.journal` | Undo data of an |
| | interrupted push |

All `*.py` files must be copied together when the
server is installed or upgraded.
Python 3.9 or newer is needed (standard library
only); the tests run on 3.9.6 and 3.14.

---

## 2. Starting the Server

```
python3 -u vcs-server.py -p 42000 \
    -s /srv/vcs/storage -u /srv/vcs/users.json \
    --cert cert.pem --key key.pem
```

* `-u` turns on per-user tokens and roles.
* `--cert`/`--key` turn on HTTPS. Without TLS the
  tokens travel in plain text: use plain HTTP only
  on a trusted LAN.
* `python3 -u` makes log lines (for example "users
  file not reloaded") appear at once when the output
  goes to a service log.
* At start the server removes stale `*.tmp` files and
  rolls back pushes interrupted by a crash (it prints
  "Recovered interrupted write: <repo>.zip").
* Stop it with Ctrl+C, Esc, Ctrl+Break, SIGTERM or
  SIGHUP: running pushes and gc are finished first;
  new ones get 503. Downloads still running are cut
  off (clients just retry). A second Ctrl+C only
  prints how many writes are still running.
* Esc works only when the server runs in the
  foreground of a console (the start banner then
  says "Press Ctrl+C or Esc"); not under systemd,
  with input redirected, or in the background.
* SIGHUP is ignored when the server runs under
  `nohup`. On Windows `taskkill /F` (and SIGTERM
  sent by Python os.kill) ends the process at once,
  with no graceful stop; a push cut off this way is
  rolled back at the next start.

### Example systemd unit

```
[Unit]
Description=vcs-server
After=network.target

[Service]
User=vcs
WorkingDirectory=/srv/vcs
ExecStart=/usr/bin/python3 -u /srv/vcs/vcs-server.py \
    -p 42000 -s /srv/vcs/storage -u /srv/vcs/users.json
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

---

## 3. Access Modes

| Started with | Who has access |
| :--- | :--- |
| no `-t`, no `-u` | Everyone, as `admin` |
| `-t <secret>` | Holder of the secret, as |
| | user `admin`, role `admin` |
| `-u users.json` | Users from the file |
| `-u` and `-t` | Both of the above |

The open mode (no `-t`, no `-u`) lets anyone on the
network push, force-push and run gc. Use it only for
a single-user setup on a trusted machine.

The `/` dashboard and `/manual` are always public.
The web UI pages `/repo`, `/blob`, `/history`,
`/commit` and `/snapshot` need a token unless
`--public-ui` is given. A web browser cannot send a
Bearer token by itself, so in practice the web UI is
used with `--public-ui`; the API stays protected.

---

## 4. Managing Users

### Roles

| Role | Can do |
| :--- | :--- |
| `read` | clone, pull, `vcs repos`, web UI |
| `write` | `read` + push (also `push --force`) |
| | and create new repositories |
| `admin` | `write` + `gc`; no author check |

Roles are global: a role applies to every
repository on the server.

### Users file

```json
{
  "alice": {"token_sha256": "<hex>", "role": "write"},
  "carol": {"token_sha256": "<hex>", "role": "read"},
  "root":  {"token_sha256": "<hex>", "role": "admin"}
}
```

* The key is the user name. With the author check
  (default) it must equal the `author` of the user's
  commits, i.e. the name set by `vcs user <name>`.
* Only the SHA-256 of a token is stored; the token
  itself is known only to its owner.
* The file is re-read on the next request after its
  modification time changes: no restart is needed.
* A bad record (unknown role, hash not 64 hex
  digits, record not an object) is skipped with
  "users file: bad record '<name>' skipped"; the
  other users keep working. If the whole file is
  invalid (bad JSON, not an object), the server keeps
  the previous users and prints "users file not
  reloaded: <reason>". At start an invalid file stops
  the server with an error.
* Keep the file readable only by the server account
  (`chmod 600`).

### Add a user

1. Generate a token:
   ```
   python3 vcs-server.py --gen-token
   token:        <token>
   token_sha256: <hex>
   ```
2. Add `"name": {"token_sha256": "<hex>", "role":
   "write"}` to the users file.
3. Give `<token>` to the user over a private
   channel. The user runs:
   ```
   vcs token <token>
   vcs user name
   ```

### Change a role

Edit `role` in the users file. It applies to the
next request of that user.

### Revoke access

Remove the user's record from the file. The next
request with the old token gets `401`. Commits of
the user stay in the history.

### Replace a lost or leaked token

Generate a new token (`--gen-token`), put the new
`token_sha256` into the user's record and give the
new token to the user. The old token stops working
at once.

### Rename a user

Change the key in the users file. With the author
check, old commits keep the old name (they are never
re-checked), but new commits must use the new name:
the user runs `vcs user <new name>`.

### Author check

A push by a non-admin is rejected (`403`) if one of
the new commits has an `author` other than the
user's name. To import history written by other
people, push it with an admin token, or start the
server once with `--no-author-check`.

---

## 5. Managing Repositories

Repository names: letters, digits, `.`, `_`, `-`,
starting with a letter or a digit; not `repo`,
`blob`, `history`, `snapshot` or `commit` (web pages
use these). On Windows `Proj` and `proj` are the same
repository. The repository
`proj` is the file `<storage>/proj.zip`; its remote
URL is `http(s)://<host>:<port>/proj`.

### Create

There is no create command: the first `vcs push` to
a new URL creates the archive. Any `write` user can
do this, so watch the dashboard for unwanted names.

### List

`vcs repos http(s)://<host>:<port>` (any role), or
the dashboard `/`.

### Rename

Rename `<name>.zip` (and `<name>.zip.journal` if it
exists) in the storage dir while no one pushes to
it. Users then run `vcs remote <new url>`.

### Delete

Move `<name>.zip` out of the storage dir (keep it
as a backup). Pushes running at that moment may
fail; the next `vcs push` to the old URL creates a
new, empty repository.

### Back up

The archives are plain ZIP files. A push changes
the archive in place, so copy it while the server
is stopped, or check the copy afterwards:

```
python3 -m zipfile -t backup/proj.zip
```

Copy `<name>.zip.journal` too if it exists: it is
needed to roll back an interrupted push.

### Restore

Stop the server, put `<name>.zip` back and start
the server. A client whose history contains the
backup HEAD brings the newer commits back with
`vcs push`; if the histories differ, with
`vcs push --force`.

### Export a commit

`vcs_export.py` writes the files of one commit as
plain files (no `.myvcs`). It reads the archive
directly, so the server does not have to run:

```
python3 vcs_export.py <storage>/proj.zip out
python3 vcs_export.py <storage>/proj.zip out 3f96f0b4
```

* The third argument is a full commit hash or a
  unique prefix; without it HEAD is exported.
* `out` must not exist or be empty. Files are
  written to a temp dir and renamed at the end, so a
  failed export leaves nothing behind; so does
  Ctrl+C or a stop signal (exit code 128 + signal
  number, 130 after Ctrl+C).
* Every path and every file hash is checked; a
  damaged archive gives an error (exit code 1).
* The archive is never changed. If a crash left
  `proj.zip.journal`, the state before the
  interrupted push is exported.
* While the server is pushing to the same archive,
  reading can fail: run it again, or export from a
  backup copy.

### Force push

`vcs push --force` by any `write` user replaces the
server history with the user's history. Commits
that exist only on the server stay in the archive
(unreachable) until the next `gc`; until then they
can be recovered from a backup or from another
user's working copy.

### Garbage collection

Run by an `admin` from a clean, up-to-date working
copy of the repository:

| Command | Effect |
| :--- | :--- |
| `vcs gc` | Removes objects not reachable from |
| | HEAD. History is not changed. |
| `vcs gc N` | Keeps only the last N commits. |
| | History is rewritten. |

`vcs gc N` gives the kept commits new hashes. All
other users must re-clone (or run `vcs pull` and
then `vcs reset --hard <commit>`). Announce it
first and take a backup.

The client refuses to run `gc` when the local HEAD
is not on the server (unpushed commits, or the
server is ahead), because the local commits would
be deleted; `-f` overrides this.

### Damaged archive

* An interrupted push is rolled back automatically
  at the next start (see section 2).
* If an archive is not a valid ZIP, the dashboard
  shows "Corrupted archive" and `info` returns
  `500`. Restore it from a backup, or move it away
  and let a user with a full history run
  `vcs push --force`.
* Users can check their local copy with
  `vcs fsck`.

---

## 6. Upgrading the Server

1. Stop the server.
2. Back up the storage dir.
3. Copy all `*.py` files and `MANUAL.md`.
4. Start the server and open `/` to check it.

Archive format changes are backward compatible:
archives of older versions are read as they are.

---

## 7. Security Checklist

* Use `-u` (users file); never run the open mode on
  a shared network.
* Use HTTPS (`--cert`, `--key`) when the network is
  not trusted.
* Give `write` only to people who may rewrite
  history (`push --force`), `admin` only to people
  who may run `gc`.
* Revoke tokens of people who leave (section 4).
* Back up the storage dir regularly (section 5).
