# vcs-server Administrator Guide

How to run the server, manage users and manage
repositories. Command-line flags and the user-side
workflow are described in MANUAL.md.

---

## 1. Files on the Server

| Path | Purpose |
| :--- | :--- |
| `vcs-server[.exe]` | The server (one binary) |
| `vcs-export[.exe]` | Export a commit (offline) |
| `MANUAL.md` | Shown at `/manual` |
| `users.json` | Users file (any name, `-u`) |
| `notify.json` | Notification settings |
| | (any name, `--notify`) |
| `<storage>/<repo>.zip` | One repository |
| `<storage>/<repo>.zip.journal` | Undo data of an |
| | interrupted push |
| `<storage>/<repo>.zip.idx` | File history index |
| | (a cache: may be deleted) |
| `<storage>/pieces/` | Unfinished uploads of big |
| `<repo>/<stream>-<size>/` | objects, one file a piece |
| | (may be deleted while no |
| | server runs) |
| `<storage>/server.lock` | One server per storage |
| `<storage>/server.run` | Names its temporary folder |

The binaries are built in `bin/<target>/` (`linux64`,
`macos64`, `win64`; all x86-64) and need nothing else
installed. Installation: MANUAL.md, section 2. Put
`MANUAL.md` beside `vcs-server` or pass `--manual`.

---

## 2. Starting the Server

```
/opt/vcs/vcs-server -p 42000 \
    -s /srv/vcs/storage -u /srv/vcs/users.json \
    --cert cert.pem --key key.pem
```

* `-u` turns on per-user tokens and roles.
* `--notify FILE` reports pushes to ntfy (see *Push
  notifications* below).
* `--cert`/`--key` turn on HTTPS. Without TLS the
  tokens travel in plain text: use plain HTTP only
  on a trusted LAN. Failed TLS handshakes are
  written to the log.
* `--max-conn N` (default 64) caps connections
  served at once: more get 503 (over TLS they are
  closed). A request is limited to 6 hours.
* `--max-unpacked MB` (default 16384) caps the data
  the objects of one push unpack to (413 if more).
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
  `nohup`. On Windows `taskkill /F` ends the process
  at once, with no graceful stop; a push cut off
  this way is rolled back at the next start.

One server per storage: it holds
`<storage>/server.lock` while it runs, and a second
start on that folder ends with "storage ... is in use
by another vcs-server" before it touches anything.
The file stays; do not delete it while a server runs.

### Temporary files

Request bodies and other temporary files are kept in
a `vcs-srv-*` folder in the system temporary folder,
named in `<storage>/server.run`; it is removed at the
stop, or by the next start after a kill.

On Linux that folder is `$TMPDIR`, else `/tmp`, which
is often a `tmpfs` in memory: a large push then fails
with "No space left on device". Set
`Environment=TMPDIR=/var/tmp` in the unit. A push
needs about its size there (up to `--max-body`), for
each push running at once.

Uploads in pieces (MANUAL.md, *Resume of Big
Transfers*) use the disk of the storage instead: the
pieces, the joined copy and the archive, 3 times the
size together. `VCS_PIECES_MAX` (bytes, default 8 GB)
limits the declared sizes of unfinished uploads,
`VCS_PIECES_DAYS` (default 7) their age. A repository
name with a trailing dot or of a device has its folder
as `+<repo>+`.

### Example systemd unit

```
[Unit]
Description=vcs-server
After=network.target

[Service]
User=vcs
WorkingDirectory=/srv/vcs
Environment=TMPDIR=/var/tmp
ExecStart=/opt/vcs/vcs-server \
    -p 42000 -s /srv/vcs/storage -u /srv/vcs/users.json
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

### Push notifications (ntfy)

With `--notify FILE` the server reports every push to
an [ntfy](https://ntfy.sh) server, to be read on a
phone, in a browser or by a script:

```
/opt/vcs/vcs-server -p 42000 \
    -s /srv/vcs/storage -u /srv/vcs/users.json \
    --notify /srv/vcs/notify.json
```

The start banner then says
`Notifications: ntfy on (<file>)`, or `off (<file>:
disabled)`, `missing` or `invalid`. Under
systemd add the option to `ExecStart`, then run
`systemctl daemon-reload` and restart the service.

#### 1. ntfy user and token

On the ntfy host, with access control turned on in
`/etc/ntfy/server.yml` (`auth-file`, and
`auth-default-access: "deny-all"`):

```
ntfy user add vcs
ntfy access vcs 'developers_vcs_*' wo
ntfy token add vcs
```

The first command asks for a password, the last one
prints the token (`tk_...`). The user `vcs` can only
publish (`wo`). Replace `developers` with your
`prefix`. Readers get their own user:

```
ntfy user add alice
ntfy access alice 'developers_vcs_*' ro
```

#### 2. notify.json

```json
{
  "enabled": true,
  "url": "http://127.0.0.1:2586",
  "token": "tk_...",
  "prefix": "developers",
  "web_url": "https://developers.com.ua:42000"
}
```

| Field | Meaning |
| :--- | :--- |
| `enabled` | `true` or `false` |
| `url` | ntfy base URL (`http` or `https`), |
| | as seen from the vcs server; required |
| `token` | Access token; optional |
| `prefix` | Start of the topic names; required, |
| | 1-32 of letters, digits, `-`, `_` |
| `web_url` | Base URL of the web UI; optional. |
| | A tap on the notification opens the |
| | commit page of the new HEAD |

* The file holds a secret: make it readable only by
  the server account (`chmod 600`).
* It is re-read at the next push after it changes: no
  restart is needed, also to turn notifications off.
* A missing file, or `"enabled": false`, means off.
* An invalid file also means off; the server prints
  one `notify:` line per change of the file.

#### 3. Topics and messages

Each push goes to two topics with the same message:

| Topic | Content |
| :--- | :--- |
| `<prefix>_vcs_alert_<repo>` | One repository |
| `<prefix>_vcs_alerts` | All repositories |

Characters other than letters, digits, `-` and `_`
become `_`, and a topic is cut to 64 characters: the
repository `my.proj` has the topic
`developers_vcs_alert_my_proj`.

* Title: `<user> → <repo>`, with ` (force)` when a
  forced push rewrote the history. In the open mode
  the user is the author of the new HEAD.
* Text: one line per new commit, newest first:
  `[<hash>] <first line of the message>`, with the
  author in parentheses if it is not the user.
* At most 20 commits are listed, then "... and N
  more" ("... and more" if over 1000 are new). A line
  is cut to 72 characters of the commit message.
* After a forced push only commits that were not in
  the old history are listed. A reset to an older
  commit says "HEAD reset to [<hash>]".
* Sent only when a push moves HEAD: `vcs gc` and a
  push with nothing new send nothing.
* Sending is done in the background (timeout 10 s):
  it never delays or fails a push. There is no retry
  and no queue; a message is lost if ntfy is down or
  the server stops while sending it.
* Redirects are not followed: give the final URL.

#### 4. Subscribe on a phone

1. Install the ntfy app (Android or iOS).
2. In the app settings add the user (server URL, user
   name, password).
3. Add a subscription: topic
   `developers_vcs_alerts` (everything) or
   `developers_vcs_alert_<repo>`; choose "Use another
   server" and give the public URL of your ntfy.

The phone needs a URL it can reach, which may differ
from `url` in notify.json. For instant delivery on
iOS a self-hosted ntfy also needs
`upstream-base-url: "https://ntfy.sh"` in its
`server.yml`.

#### 5. Troubleshooting

Test ntfy and the token from the vcs server host:

```
curl -H "Authorization: Bearer tk_..." \
    -d test http://127.0.0.1:2586/developers_vcs_alerts
```

Errors go to the server stderr as lines starting with
`notify:` (the token is never printed). Under
systemd:

```
journalctl -u vcs | grep notify:
```

(use the name of your unit).

| Line contains | Cause |
| :--- | :--- |
| `HTTP Error 401` | Wrong or expired token |
| `HTTP Error 403` | No write access to the topic |
| `HTTP Error 30x` | `url` redirects (often http |
| | to https) |
| `urlopen error` | ntfy is down, or bad `url` |
| the file path | notify.json is invalid |

No line and no message: check that the banner shows
`Notifications: ntfy on`, that the
push moved HEAD, and the topic name in the app.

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
`--public-ui` is given.

Browser login: a protected page makes the browser ask
for a name and a password. Enter the user name and,
as the password, that user's token (for the `-t`
secret the name is `admin`). The role must be `read`
or higher. A name containing `:` cannot log in this
way.

* There is no logout: close the browser.
* Over plain HTTP the token travels in clear text
  (Base64 is not encryption): use HTTPS.
* The API (client commands) accepts only the Bearer
  token, never the browser login.

---

## 4. Managing Users

### Roles

| Role | Can do |
| :--- | :--- |
| `read` | clone, pull, `vcs repos`, web UI |
| `write` | `read` + push and create new |
| | repositories |
| `admin` | `write` + `gc`, `push --force` that |
| | overwrites history; no author check |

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
  modification time or size changes: no restart is
  needed.
* A bad record (unknown role, hash not 64 hex
  digits, record not an object) is skipped with
  "users file: bad record '<name>' skipped"; the
  other users keep working. If the whole file is
  invalid (bad JSON, not an object), the server keeps
  the previous users and prints "users file not
  reloaded: <reason>" once. At start an invalid
  file stops the server with an error.
* If the file is deleted, every token is refused
  (401) until it is back; the server prints "users
  file missing" once.
* Keep the file readable only by the server account
  (`chmod 600`).

### Add a user

1. Generate a token:
   ```
   /opt/vcs/vcs-server --gen-token
   token:        <token>
   token_sha256: <hex>
   ```
2. Add `"name": {"token_sha256": "<hex>", "role":
   "write"}` to the users file.
3. Give `<token>` to the user over a private
   channel. The user clones with it; the clone
   saves it in `.myvcs/config.json`:
   ```
   vcs clone --token <token> <url>
   ```
   The command line stays in the shell history. To
   avoid that, set the `VCS_TOKEN` environment
   variable (Windows: `set VCS_TOKEN=<token>`), run
   `vcs clone <url>`, then `vcs token <token>` in
   the clone (`VCS_TOKEN` itself is not saved).
   Then, inside the clone:
   ```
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
it; delete `<name>.zip.idx` (rebuilt when needed).
Users then run `vcs remote <new url>`.

### Delete

Move `<name>.zip` out of the storage dir (keep it
as a backup) and delete `<name>.zip.idx`. Pushes
running at that moment may fail; the next
`vcs push` to the old URL creates a new, empty
repository.

### Back up

The archives are plain ZIP files. A push changes
the archive in place, so copy it while the server
is stopped, or check the copy afterwards:

```
unzip -tq backup/proj.zip
```

Copy `<name>.zip.journal` too if it exists: it is
needed to roll back an interrupted push.
`<name>.zip.idx` need not be backed up: the server
rebuilds it from the archive (a large history takes
a while on the first web page of the repository).

The plain files of all objects can be taken out with any
ZIP tool; their names are their SHA-256.

### Convert archives of an older server

Archives made before task 156 keep objects as stored zlib
streams, which ZIP tools cannot read. The server still reads
them and `gc` rewrites the one it collects. To convert all:

1. Stop the server.
2. Copy the storage directory (the way back).
3. `vcs-server -s <storage> --convert` (or name the
   repositories: `--convert proj docs`), as the user the
   server runs as.
4. Start the server.

```
proj: converted, 214 objects, 1048576 -> 1049860 bytes
docs: already converted
Total: 1 converted, 1 already converted, 0 failed
```

* A repository that fails (damaged object, trailing bytes
  after a zlib stream, not a ZIP, no space) is reported and
  left as it was; the others are converted; exit code 1.
* Interrupted pushes are rolled back first, as at a start.
* Before each repository the free space of the disk is
  compared with the old size and a little more, so a full
  disk stops it early. `VCS_CONVERT_MAX` (bytes) refuses
  larger ones.
* A killed run can be repeated: finished repositories are
  skipped, a left temporary file is removed.
* It may be run again any time; it changes nothing in a
  converted repository. It does not look for damage there
  (`gc` or a clone does).

Way back: stop the server, put the copy of the storage back
and start the old server. An old server cannot serve
converted archives (clients get broken objects): without the
copy, keep the new one.

### Restore

Stop the server, put `<name>.zip` back and start
the server. A client whose history contains the
backup HEAD brings the newer commits back with
`vcs push`; if the histories differ, an admin
with `vcs push --force`.

### Export a commit

`vcs-export` writes the files of one commit as
plain files (no `.myvcs`). It reads the archive
directly, so the server does not have to run:

```
/opt/vcs/vcs-export <storage>/proj.zip out
/opt/vcs/vcs-export <storage>/proj.zip out 3f96f0b4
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
* On a terminal a progress bar (files and bytes
  written) is shown on stderr; `VCS_PROGRESS=0`
  turns it off, `VCS_PROGRESS=1` forces it on.
* The archive is never changed. If a crash left
  `proj.zip.journal`, the state before the
  interrupted push is exported.
* While the server is pushing to the same archive,
  reading can fail: run it again, or export from a
  backup copy.
### Force push

`vcs push --force` by an `admin` replaces the
server history with the user's history (a `write`
user gets 403; `--force` of a plain fast-forward
push is allowed to all). Commits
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
  shows "Corrupted archive", `/repos` shows head
  "damaged" and the API returns `500` "archive is
  damaged". Restore it from a backup, or move it away
  and let an admin with a full history run
  `vcs push --force`.
* Users can check their local copy with
  `vcs fsck`.

---

## 6. Upgrading the Server

1. Back up the storage dir (see *Back up*).
2. Replace the binary and `MANUAL.md`: rename or
   remove the old binary first (Linux will not write
   over a running one).
3. Restart the server and open `/` to check it.

The last version written in Python is commit
`e48abc74`. It reads the same storage and settings
files; never run two servers on one storage folder.

Archive format changes are backward compatible:
archives of older versions are read as they are.

---

## 7. Security Checklist

* Use `-u` (users file); never run the open mode on
  a shared network.
* Use HTTPS (`--cert`, `--key`) when the network is
  not trusted.
* Give `write` only to people who may push,
  `admin` only to people who may rewrite history
  (`push --force`, `gc`).
* Revoke tokens of people who leave (section 4).
* Back up the storage dir regularly (section 5).
