# `vcs` & `vcs-server` User Manual

## 1. Overview & Architecture

`vcs` is a lightweight, zero-dependency, cross-platform version
control system written in Oberon-07 and delivered as native
binaries: nothing else has to be installed. It consists of two
standalone executables:
* **`vcs` (Client):** Manages local project snapshots, computes
  line-by-line diffs, tracks file changes without a staging area,
  and synchronizes with a remote host over HTTP in single-batch
  transfers.
* **`vcs-server` (Server):** A multi-threaded HTTP server that
  hosts multiple isolated repositories as single self-contained
  `.zip` archives and includes a built-in Web UI.

### Core Concepts

* **Content-Addressable Storage (CAS):** Every file, directory
  snapshot, and commit is hashed using **SHA-256** and compressed
  with **zlib**. Identical files across different commits are
  stored only once.
* **Three Object Types:**
  * **Blob:** The compressed raw contents of a single file.
  * **Tree:** A JSON mapping of relative POSIX file paths
    (`src/main.py`) to their corresponding Blob hashes.
  * **Commit:** A JSON record containing a `tree` hash, a
    `parent` commit hash, an `author`, a `timestamp` (with
    timezone offset), and a `message`.
* **No Staging Area:** Unlike Git (which requires `git add`
  before committing), `vcs` scans the entire working directory
  directly during `status`, `diff`, and `commit`, automatically
  detecting new, modified, and deleted files. Because there is no
  index, `vcs reset --soft` and `vcs reset --mixed` only move
  `HEAD`; use `vcs reset --hard` to also rewrite workspace files.
  A file that is not in `HEAD` is *untracked*: `commit` takes it
  (every file that is not ignored), while `checkout`, `undo`,
  `pull` and `reset --hard` leave it in place, as Git does.
  Only one in the way of a file of the target commit stops
  `checkout`, `undo` and `pull` (they list it and change
  nothing); `-f` and `reset --hard` overwrite it.
* **No Branches:** History is linear. Each commit points to a
  single `parent`. Use tags to mark important commits. When
  several users commit in parallel, `vcs pull` rebases local
  commits on top of the remote `HEAD` (see *Team Workflow*).
* **Single-File ZIP Repositories:** On the server, each
  repository `<name>` is stored as `<storage_dir>/<name>.zip`.
  Backups or migrations require only copying `.zip` files. `HEAD`
  is kept in the ZIP comment; a push appends new objects in place
  (an interrupted write is rolled back from `<name>.zip.journal`
  on the next start), only `gc` rewrites the archive. Archives
  from older servers (with a `HEAD` entry) are read as-is.
* **Objects in a repository ZIP:** `objects/<sha256>` is a
  normal deflated entry of the plain data, so `unzip`, 7-Zip
  or Python `zipfile` extract files whose SHA-256 is their
  name. Between client and server objects travel as zlib
  streams; the server makes one from the entry without
  compressing again: `78 9C`, the deflate data, Adler-32.
  Adler-32 and the CRC-32 of that stream are kept in a private
  ZIP extra field (id `0x7A76`, 8 bytes, little-endian, in the
  central directory). Archives of older servers hold stored
  zlib streams; they are read as they are, also mixed with
  new entries, and `vcs-server --convert` rewrites them.
* **Crash safety (client):** Objects and `HEAD` are written to
  temp files and renamed into place. New objects are flushed to
  disk together, before `HEAD` (or any other record) refers to
  them; if a run dies before that (power loss), the next command
  removes the objects it may have left damaged, and the next
  commit or pull stores them again. Objects are checked against
  their hash on checkout. Commands that rewrite
  the working copy (`checkout`, `reset --hard`, `undo`, `pull`,
  `gc`) first record their target in `.myvcs/TARGET`; if one is
  interrupted (crash, Ctrl+C, a file locked by another program),
  the next command finishes it before doing anything else. It
  does not overwrite files you changed or added after the
  interruption: it lists them and stops; copy them away and run
  the command again, or run `vcs reset --soft` to keep all files
  as they are. `.myvcs/INDEX` caches file sizes
  and times so that unchanged files are not re-read; it is safe
  to delete. Files just written by `clone`, `pull` or
  `checkout` are read once more by the next command, so damage
  from a power loss right after the write shows up as a change.
  Only one vcs command runs in a working copy at a time
  (`.myvcs/LOCK`); a second one stops with a message.
  Objects are stored as `.myvcs/objects/<first 2 hex
  digits>/<hash>`; working copies of older versions (one flat
  directory) are converted automatically by the next command.
* **File attributes:** a file rewritten by `pull`, `checkout`,
  `reset`, `undo` or a merge keeps its attributes: read-only,
  hidden and system, creation time, permissions (ACL) and
  alternate data streams on Windows; owner and permission bits
  (also "executable") on Linux and macOS. A read-only file is
  overwritten and stays read-only; a deleted one is removed.
  The modification time is new. Hard links are not kept: the
  file gets its own copy.

---

## 2. Installation

Each program is one file that needs nothing else: `vcs` (the
client), `vcs-server` and `vcs-export` (writes the files of a
commit from a server archive, see docs/ADMIN.md). Built copies
are in `bin/linux64/`, `bin/macos64/` and `bin/win64/` (there
with `.exe`). All are x86-64 (`amd64`); the `bin/macos64/` ones
have not been tried on a Mac yet. To install is to copy the
binary. The server also reads `MANUAL.md` (the `/manual` page)
from the folder of its binary.

To build the programs from source you need the translator
[Ogo Oberon-07](https://github.com/DosWorld/ogo) and the Go
compiler, with the environment variable `GOROOT` set to the
folder where Go is installed: README.md, *Building from Source*.

### macOS & Linux
1. Copy the client into a folder of your `PATH` (on macOS take
   the files of `bin/macos64/`):
   ```bash
   mkdir -p ~/bin
   cp bin/linux64/vcs ~/bin/
   chmod +x ~/bin/vcs
   ```
2. Copy the server with the manual:
   ```bash
   sudo mkdir -p /opt/vcs
   sudo cp bin/linux64/vcs-server MANUAL.md /opt/vcs/
   sudo chmod +x /opt/vcs/vcs-server
   ```

### Windows
1. Copy the programs to a folder outside the working copy of
   the `vcs` project (a running `.exe` cannot be replaced, so a
   `pull` there would fail) and add it to the **Path**
   environment variable:
   ```bat
   mkdir C:\bin
   copy bin\win64\vcs.exe C:\bin\
   copy bin\win64\vcs-export.exe C:\bin\
   ```
2. Copy `bin\win64\vcs-server.exe` and `MANUAL.md` to a folder
   of their own:
   ```bat
   mkdir C:\vcs-server
   copy bin\win64\vcs-server.exe C:\vcs-server\
   copy MANUAL.md C:\vcs-server\
   ```

### Linux service (systemd)
`/etc/systemd/system/vcs.service`:

```
[Unit]
Description=vcs-server
After=network.target

[Service]
User=vcs
WorkingDirectory=/srv/vcs
Environment=TMPDIR=/var/tmp
ExecStart=/opt/vcs/vcs-server -p 42000 \
    -s /srv/vcs/storage -u /srv/vcs/users.json
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

Keep the `Environment=TMPDIR=/var/tmp` line: request bodies are
spooled to the temporary folder, and `/tmp` is often a `tmpfs`
in memory, where a large push fails with "No space left on
device". A push needs about its size there, up to `--max-body`,
for each push running at once.

### Upgrade
Replace the binary (the server: also `MANUAL.md`) and restart
the server. Then check the client with `vcs version`.

---

## 3. Server Reference (`vcs-server`)

`vcs-server` requires no manual repository creation. Repositories
are created automatically on the first `vcs push`.

### Command-Line Options

* `-p`, `--port` (default `42000`): TCP port the HTTP server
  listens on.
* `-s`, `--storage` (default `./server_storage`): Directory where
  `<repo>.zip` files are stored.
* `-m`, `--manual` (default: `MANUAL.md` beside the program,
  else in the current folder): Path of the manual rendered on
  the `/manual` web page.
* `-b`, `--bind` (default `0.0.0.0`): Network interface to bind
  to (`0.0.0.0` allows LAN access).
* `-t`, `--token` (default: disabled): Optional Bearer
  token required for API and Web UI operations.
* `-u`, `--users`: Users file (JSON) with per-user tokens and
  roles (see *Users & Roles*).
* `--gen-token`: Print a new random token and its `token_sha256`,
  then exit.
* `--no-author-check` (default off): Accept pushed commits whose
  `author` differs from the token owner.
* `--public-ui` (default off): Allow unauthenticated access to
  the Web UI (`/repo`, `/blob`, `/history`, `/commit`,
  `/snapshot`) even when `--token` is set.
* `--notify` (default: disabled): Settings file (JSON) of
  push notifications to an ntfy server.
* `--max-body` (default `4096`): Largest request body in MB.
  Bodies are spooled to a temp file, not kept in memory; a single
  file larger than this cannot be pushed.
* `--max-unpacked` (default `16384`): Most data in MB the
  objects of one request may unpack to; more gets `413`.
  Pack entries must be stored (not deflated) and no larger
  than the request body.
* `--max-conn` (default `64`): Connections served at once.
  More get `503` at once (over TLS they are closed); clients
  retry. One `vcs push` opens up to `VCS_STREAMS` (8)
  connections; with fewer free it uses fewer.
  A client silent for 60 s inside a request body loses its
  connection (`VCS_BODY_SILENCE`, environment variable: 1 to
  3600 seconds).
* `--cert` (default: none): TLS certificate file (PEM). Enables
  HTTPS when used together with `--key`.
* `--key` (default: none): TLS private key file (PEM).
* `--convert [NAME ...]`: Rewrite the repositories of
  `--storage` (all, or those named without `.zip`) so that
  every object is a deflated entry, then exit; see
  docs/ADMIN.md. No server may run on the storage. Each new
  archive is written beside the old one, read back and
  compared, then put in its place in one step. One line per
  repository and a total; exit code 1 if any failed (that
  one is left as it was). A run that was killed can simply
  be repeated.
* `-h`, `--help`: Display built-in CLI help and exit.

### Authentication & TLS

* **Token:** When `-t/--token` or `-u/--users` is set, the server
  requires `Authorization: Bearer <token>` for all API endpoints
  (`/<repo>/info`, `/<repo>/objects/...`, `/<repo>/push`,
  `/<repo>/objects` (POST), `/<repo>/missing`, `/<repo>/since`,
  `/<repo>/fetch`, `/<repo>/gc`, `/<repo>/pieces`,
  `/<repo>/piece`, `/<repo>/join`, `/repos`) and, by default, for
  the Web UI endpoints (`/repo/<name>`, `/blob/<name>`,
  `/history/<name>`, `/commit/<name>/<hash>`,
  `/snapshot/<name>`). The `/` dashboard and `/manual` page
  remain public.
* **Browser login:** On a protected Web UI page the browser
  asks for a name and a password: enter the user name and, as
  the password, the user's token (name `admin` for the `-t`
  secret). There is no logout: close the browser. API calls
  accept the Bearer token only.
* **`--public-ui`:** Reverts the Web UI to public access while
  keeping the API protected. Useful when colleagues should browse
  repositories without logging in.
* **TLS:** Pass `--cert cert.pem --key key.pem` to serve HTTPS.
  Without TLS, tokens (also from the browser login) are sent in
  plain text over the network: use only on trusted LANs.
* **Client side:** Configure the token with `vcs token <secret>`
  or the `VCS_TOKEN` environment variable. The client warns when
  a token is sent over plain HTTP.

### Users & Roles

The users file maps a user name to the SHA-256 of the user's
token and a role. Tokens themselves are never stored on the
server. The file is re-read automatically when it changes, so
users can be added without a restart.

```json
{
  "alice": {"token_sha256": "<hex>", "role": "write"},
  "bob":   {"token_sha256": "<hex>", "role": "write"},
  "carol": {"token_sha256": "<hex>", "role": "read"},
  "root":  {"token_sha256": "<hex>", "role": "admin"}
}
```

* `read`: Web UI, `/repos`, `info`, `objects`, `fetch` (clone and
  pull).
* `write`: Everything of `read` plus `push`.
* `admin`: Everything of `write` plus `gc` and a `push --force`
  that overwrites remote history (`write` gets 403); exempt
  from the author check.

* Create a token with `vcs-server --gen-token`, give the `token`
  to the user and put the `token_sha256` into the users file.
* A legacy `-t/--token` secret keeps working and acts as user
  `admin` with the `admin` role.
* **Author check:** on `push` by a non-admin, every new commit
  must have `author` equal to the token owner's name; otherwise
  the push is rejected with `403`. Users set their name with `vcs
  user <name>`. Disable with `--no-author-check` (e.g. to import
  old history without authors, or push it as an admin).
* **Integrity check:** the server rejects a push (`400`) when an
  object name is not a SHA-256 hash, an object does not match its
  hash, or a new commit's tree has a path that is unsafe or
  cannot exist on Windows: absolute, drive letter, `..`,
  backslash, inside `.myvcs` (also as `.myvcs.` or `MYVCS~1`), a
  name ending with a dot or space, a device name (`CON`, `NUL`,
  `COM1`...), one of `<>:"|?*` or a control character. A path
  that is both a file and a directory, or two paths that differ
  only in letter case (`Makefile`, `makefile`), are rejected too.
  The client applies the same checks to fetched objects and
  before writing files to the working copy (letter case only on
  Windows and macOS, where such files would collide).

### Resume of Big Transfers

The server can give an object from any byte and take a big one
in pieces; `vcs` uses both (see `vcs push` and `vcs pull`).

**Download.** `GET /<repo>/objects/<sha>` answers with
`Accept-Ranges: bytes` and takes `Range: bytes=N-` (only this
form; any other `Range` is ignored). The answer is `206` with
`Content-Range: bytes N-<size-1>/<size>`, or `416` with
`Content-Range: bytes */<size>` if `N` is past the end. The
bytes of an object are the same in every answer.

**Upload.** The zlib stream of an object is named by its
SHA-256 (`stream`) and its `size` in bytes; `sha` is the name of
the object. It is cut into pieces of 8388608 bytes, the last one
shorter. All three requests are `POST` and need the role
`write`:

```
POST /<repo>/pieces   JSON {"sha", "stream", "size"}
  -> {"stored": true}
  -> {"stored": false, "piece": 8388608, "have": [0, ...]}

POST /<repo>/piece?sha=&stream=&size=&n=
  body: the bytes of piece n, n from 0
  -> {"ok": true}        the same piece again is fine

POST /<repo>/join     JSON as for pieces
  -> {"stored": true}
  -> 409 {"missing": [1, ...]}
```

`join` checks the stream and the object like a push does and
stores it; `HEAD` does not move. Errors: `400` bad value, wrong
length or wrong hash (the pieces are then removed), `411` no
`Content-Length`, `413` object unpacks to more than
`--max-unpacked`, `503` shutting down, `507` a limit or no
space:

* `size` at most `--max-body`;
* the sizes of all unfinished streams together at most 8 GB
  (`VCS_PIECES_MAX`, bytes);
* at most 100 unfinished streams per repository;
* free space at least 3 times `size` when a stream begins.

A stream that got no piece for 7 days (`VCS_PIECES_DAYS`) is
removed, at the start of the server and at most once an hour
when pieces arrive.

### Built-in Web Interface
* **`/` (Repositories Dashboard):** Displays cards for all hosted
  projects, latest commit metadata, archive size, and `vcs clone`
  commands with a **Copy** button (copies the command to the
  clipboard; on plain `http://` a fallback copy method is used,
  since browsers allow the Clipboard API only over https or on
  localhost).
* **`/manual` (Documentation):** Renders `MANUAL.md` as a clean
  web page. The renderer supports headings, paragraphs, nested
  lists, fenced code, links, **bold**, *italic* and GFM tables
  (alignment, `\|` escapes, wide tables scroll horizontally).
* **`/repo/<name>` (Repository Browser):** GitHub-style folder
  navigation. Folders and files are listed for the current level;
  each file shows its size and the date, short hash and author of
  the last commit that changed it (computed once per `HEAD` and
  cached in memory). Click a folder to descend, use the
  breadcrumbs to go back up. If the current folder contains
  `README.md` or `README.txt` (case-insensitive), it is rendered
  below the file list. Also shows commit history, the `vcs clone`
  command with a **Copy** button and a **Download Snapshot
  (.zip)** button.
* **`/blob/<name>?path=<path>` (File Viewer):** Shows a file with
  line numbers and its history: the last 16 commits that changed
  the file (date, hash, author, message). When there are more, an
  **All history** link opens the full list.
* **`/history/<name>?path=<path>&page=<n>` (File History):** All
  commits that changed a file, newest first, 50 per page. The
  history of all files is computed in one pass after each push
  and cached in memory.
* **`/commit/<name>/<hash>` (Commit View):** Commit metadata
  (hash, parent link, author, date, message), the changed files
  with `A`/`M`/`D` status and `+`/`-` line counts, and a colored
  unified diff per file. Binary files and files over 1 MB are
  listed without a diff; the page shows at most 10000 diff lines.
  Files after that limit are only listed, their counts are `?`.
  Commit hashes in all tables link to this page.
* **`/snapshot/<name>` (Snapshot Download):** Downloads the
  `HEAD` tree as a `.zip` archive.

---

## 4. Client Reference (`vcs`)

### Which Working Copy

`vcs` looks for `.myvcs/` in the current folder, then in each
parent folder up to the root of the volume; the nearest one
wins, and its folder is the root of the working copy. A damaged
one is reported; the search does not go past it. All commands
work on the whole copy and show paths from its root, except:

* `commit` and `clean` take only the current folder and the
  folders below it (at the root: everything);
* `init` and `clone` act in the current folder, also inside a
  working copy (a relative `clone` directory starts there).

The environment variable `VCS_CEILING` names a folder where the
search stops: neither it nor its parents are looked at (the
current folder always is).

`repos` uses the token of the copy it is run in. Inside
`.myvcs/` the commands are refused. `commit` and `clean` are
also refused in an ignored folder (see section 5; even if it
holds tracked files) and in a folder reached through a link or
junction. Parents are taken from the path as given: a link that
leads into a copy from outside does not find that copy.

### Setup & Remote Management

* `vcs init`: Creates a hidden `.myvcs/` directory in the current
  working folder. A `.myvcs/` without `objects/` and without
  commits is repaired (the config is kept).
* `vcs remote [<url>]`: With `<url>`: links the local folder to a
  server URL (e.g.
  `vcs remote http://192.168.1.50:42000/my-app`).
  Without arguments: prints the current remote. Validates that
  the URL uses `http` or `https`.
* `vcs token [<secret>|--clear]`: Without arguments: shows
  whether a token is configured. With `<secret>`: saves it into
  `.myvcs/config.json` (file mode `600`). With `--clear`: removes
  it. Can also be set via the `VCS_TOKEN` environment variable.
* `vcs user [<name>]`: Without arguments: prints the commit
  author name. With `<name>`: saves it into `.myvcs/config.json`.
  Fallbacks: the `VCS_USER` environment variable, then the OS
  login name. Must match your user name on a server with a users
  file.
* `vcs repos <server_url>`: Lists all `.zip` repositories
  available on the server. The token saved in
  `.myvcs/config.json` is sent only to the server of the remote
  (same scheme, host and port); for another one set `VCS_TOKEN`.
* `vcs clone [--token <t>] <url> [dir]`: Clones a repository
  from the server into a new folder and checks out `HEAD`. Once
  the server has answered with its `HEAD`, a network failure or
  a stop signal keeps the folder: `vcs pull` in it, or the same
  `vcs clone` again, goes on and asks only for what is missing,
  from the last byte received
  (also after a killed clone). `.myvcs/CLONE` marks a clone that
  is not finished; a clone into such a folder with another
  remote is refused. Any other failure (wrong URL or token,
  damaged data, unsafe names) removes what the clone made; a
  clone that goes on never removes the folder. On a
  server with tokens pass `--token <t>` (or `--token=<t>`): it is
  saved in the clone's `.myvcs/config.json`. A token on the
  command line stays in the shell history; the `VCS_TOKEN`
  environment variable avoids that, but is not saved (see *Team
  Workflow*).

### Daily Workflow

A `<commit>` is a tag name or a hash prefix of at least 4
characters (unique among the commits; a tag wins).

* `vcs status [-s]`: Lists `[new]`, `[modified]`, and `[deleted]`
  files compared to `HEAD`, with per-category counts.
  `-s`/`--short` prints `A`/`M`/`D` prefixes for scripting.
* `vcs diff [<commit>]`: Displays colored unified line-by-line
  differences between the workspace and `HEAD`, or against a
  specific commit. Files over 1 MB are reported as `Large file
  <path> differs`.
* `vcs commit [-m] "<message>"`: Saves the current workspace
  snapshot as a new commit. Defaults to `"Update"`; empty
  messages also become `"Update"`. Started in a subfolder, it
  takes the new, changed and deleted files of that folder only;
  everything outside stays as in `HEAD` (in the first commit:
  is left out) and is not stored. A file of `HEAD` that became a
  folder on the way to the current one is removed.
* `vcs log [--oneline] [--stat] [--reverse]`: Prints commit
  history from oldest to newest, so the latest commit is right
  above the prompt (`hash`, date, author, message); `--reverse`
  prints newest first. `--oneline` prints `<hash> <message>`;
  `--stat` adds the file count per commit.
* `vcs show <commit>`: Prints commit metadata (`hash`, `parent`,
  `author`, `date`, `message`) and the list of files in its tree.

### History & Rollback

* `vcs reset [--soft|--mixed|--hard] [<commit>]`: Moves `HEAD` to
  `<commit>`. Without `<commit>`: `--hard` resets to the server
  `HEAD` (fetched first; the local `HEAD` when no remote is set),
  `--soft`/`--mixed` keep the current `HEAD`.
  `--soft`/`--mixed` only move `HEAD` (no staging area exists);
  `--hard` also overwrites workspace files to match the target
  commit's tree, deleting tracked files not present there
  (untracked files are kept, see *No Staging Area*). Empty
  directories are removed, but directories present in the target
  tree are preserved. Started in a subfolder, `reset --hard`
  (like `checkout`, `undo` and `pull`) still rewrites the
  **whole** working copy.
* `vcs checkout [-f] <commit>`: Restores workspace files to a
  specific commit and removes empty
  folders. Refuses to run over uncommitted changes (changed or
  deleted tracked files) or an untracked file in the way unless
  `-f`/`--force`.
* `vcs undo [-f]`: Reverts the last commit (`HEAD`) and restores
  files to its parent commit. Refuses to run over uncommitted
  changes or an untracked file in the way unless `-f`/`--force`.
* `vcs tag [-f] [<name> [<commit>]]`: Without arguments: lists
  all tags. With `<name>`: creates a tag at `<commit>` (or at
  `HEAD` if omitted); an existing tag is moved only with `-f`.
  Names: letters, digits, `.`, `_`, `-` (not first). Tags are
  stored as plain files under `.myvcs/tags/`.

Every command rejects options it does not know and extra
arguments (a mistyped `--dry-run` must not run the real thing),
and exits with code 1 on an error. Ctrl+C, Ctrl+Break, SIGTERM
and SIGHUP cancel a command at once, also while it waits for the
server: temp files are removed and the local state is kept. The
exit code is 128 + the signal number (130 after Ctrl+C, 143
after SIGTERM, 149 after Ctrl+Break).

### Sync & Maintenance

#### Network failures

A broken connection, a time-out and the answers 502, 503 and
504 are tried again, after pauses of 1, 2, 4, 8, 16 and then
30 s; the line `Network error (reason); next try in 8 s` says
why and when. A request gives up when its pauses since the last
progress that is kept (a stored object, an accepted pack or
piece, 64 KB more of a part, any good answer) would add up to more than the patience: 300 s,
`VCS_PATIENCE` (environment variable: seconds, 0 to 3600). Data
that is lost with a broken request does not count, so a link
that always breaks ends too. Patience is for a command that
already had a good answer from the server; before that a
request is tried 3 times, so a wrong address or a stopped
server is told at once. Ctrl+C ends a pause at once. Other
errors are not tried again.

* `vcs push [--force] [--dry-run]`: Uploads the missing objects
  reachable from `HEAD` in packs, several at a time.
  - `VCS_STREAMS` (environment variable): uploads at once, 1 to
    16, default 8; another value counts as 8. `1` sends the
    packs one after another. More streams help where one
    connection is slow.
  - An object whose stored (compressed) file is over 8 MB goes
    in pieces (see *Resume of Big Transfers*), if the server
    takes them; the pieces are sent by the same streams and the
    last one is followed by the join. After a break, a stop, a
    kill or a restart only the pieces the server lacks are
    sent. If the server cannot take pieces (an old one, no
    room, also when it says so in the middle of the push), the
    object goes in a pack. A join that lacks pieces
    sends them again, at most 3 rounds. `HEAD` then goes alone
    to `/push`, after all packs and joins.
  - A pack holds whole objects; its size is the total divided
    by the streams, from 1 to 8 MB. `VCS_PACK_MB` sets the size
    instead. Under 1 MB a push is one request.
  - Packs go to `/<repo>/objects`, which stores objects without
    moving the server `HEAD`. With several streams a last small
    request carries `HEAD` alone, after all packs are stored;
    with one stream the last pack carries it.
  - Packs are built in temp files (at most one per stream), so
    memory does not grow with their size.
  - Network errors are tried again (see *Network failures*). A
    pack that fails 3 times in a row while other streams run
    goes back to them, with one stream fewer. When the last
    stream gives up, or the server refuses a pack, all streams
    stop. A rerun sends only the objects the server lacks.

  The push fails if remote `HEAD` is ahead unless `--force`
  (`-f`) is passed (overwriting remote history needs the `admin`
  role). `--dry-run` reports how many objects would be sent
  without uploading. Validates the local commit chain before
  sending.
* `vcs pull [--dry-run]`: Downloads the missing objects in
  batches of 250, up to 4 at once, each through a temp file
  (memory does not grow with file size); every object is checked
  against its hash before it is stored, so an interrupted pull
  resumes. `VCS_STREAMS` below 4 lowers the number of requests
  at once, `1` sends them one by one; more than 4 are never
  used. Network errors are tried again (see *Network
  failures*); a batch that fails 3 times in a row while other
  streams run goes back to them, with one stream fewer. Of an
  answer that was cut, the objects that arrived whole are kept
  and only the rest is asked again. Of the object that was cut,
  1 MB or more of data is kept in `.myvcs/part/`, and the
  object is asked by itself from the next byte (`Range`; a
  server without it sends the whole). This also works in a
  later run: after a stop or a kill the cut answer stays as
  `.myvcs/fetch-*.tmp` and the next `pull` uses it first. A
  `pull` that ends well leaves neither. If local `HEAD` is
  behind, fast-forwards to remote `HEAD`; if both sides have new
  commits, rebases the local commits on top of remote `HEAD` with
  a three-way file merge. Refuses to run over uncommitted
  changes or an untracked file in the way of a pulled file
  (commit or move it); other untracked files stay. This holds
  for the whole copy, also after a `commit` made in a
  subfolder: commit or discard the changes outside it too.
  `--dry-run`
  reports how many objects would be downloaded. Does not update
  `HEAD` if any objects are missing or the archive is invalid.
* `vcs pull --continue`: After fixing conflict markers, records
  the resolved commit and replays the remaining local commits.
* `vcs pull --abort`: Cancels a conflicted pull and restores
  `HEAD` and the workspace to the state before the pull.
* `vcs gc [N] [-f] [--dry-run]`: Prunes unreachable objects on
  both server and client. If `N` is specified (e.g. `vcs gc 1`),
  truncates history to keep only the last `N` commits and deletes
  all older versions. Refuses to run when local `HEAD` is not on
  the server (unpushed commits, or remote is ahead), because they
  would be deleted; `-f` overrides this. Tags pointing to removed
  commits are deleted. Updates `HEAD` and checks out the new tree
  afterwards. Requires the `admin` role on a server with users;
  refuses to run over uncommitted changes unless `-f`.
  `--dry-run` currently prints a notice without changing
  anything.
* `vcs fsck`: Verifies local repository integrity: checks that
  every commit, tree, and blob reachable from `HEAD` or a tag
  exists, decompresses cleanly and matches its hash (each blob
  is read once, by blocks), and that tree paths are safe. A
  missing commit ends only its own history walk; the others
  are still checked. Exits non-zero if problems are found.
* `vcs clean [-f]`: Lists untracked files of the current folder
  and below. With `-f`, deletes them and removes the empty
  directories below the current one (preserving directories
  present in `HEAD`); the current folder itself stays.

### Progress Bar

Long operations show one line on stderr, redrawn in
place, for example:

```
download  [########------]  58%  37.9/65.6 MB  1.2 MB/s  ETA 0:23
copying files  [#########---]  66%  2650/3980 files  ETA 0:04
```

The work runs in phases. Each phase has a label saying what is
done and its own bar, which is erased when the phase ends.
Network transfer is counted in bytes, local work in files or
objects; a step without a count shows the label only.

* `commit`: listing files, scanning files.
* `push`: asking the server, collecting commits, checking
  objects, asking the server again; then per pack: packing and
  upload (both count bytes; after the upload a note says what
  the server does).
* `pull`, `clone`: asking the server; with one batch (up to
  250 objects) download (bytes) and checking objects, with more
  one bar `fetch` that counts the stored objects and shows the
  MB received; then the checkout.
* `gc`: server removes old objects, reading the server object
  list, the download as in `pull`, the checkout, removing
  objects.
* The checkout (`pull`, `clone`, `checkout`, `reset`, `gc`):
  checking working copy, removing files, copying files.

Reading the working copy (also `status`, `diff`, and before
`pull` or `checkout`) shows `listing files`, then `scanning
working copy` for files that have to be read. `saving objects
to disk` appears while new objects are flushed. `fsck` and
`vcs-export` have a bar of their own.

Scanning, checking objects and copying files also show the MB
processed and the speed if the line is wide enough for them
besides the bar. Speed and ETA are measured from the first
data of a phase; ETA appears after 2 s. The bar keeps its
width during a phase. Several packs are numbered
(`upload 2/3`). Nothing is drawn for a phase shorter than
0.5 s, and the line is also erased when a command fails or is
cancelled.

It is shown only when stderr is a terminal. The
`VCS_PROGRESS` environment variable overrides this:
`0` never shows it, `1` always does. With the bar
shown, the `pack i/N uploaded` and `batch i/N fetched`
lines are not printed; without it they are, the batches in
the order they were stored.

### General

| Command | Description |
| :--- | :--- |
| `vcs help` | Displays the built-in command summary. |
| `vcs version` / `vcs --version` | Prints the client version. |

---

## 5. Ignoring Files (`.myvcsignore`)

Create a `.myvcsignore` file in the root of your project to
exclude temporary files or dependencies. Both exact names and
glob patterns (`*`, `?`, `[]`) are supported:
```text
# Environments & dependencies
venv
node_modules
.venv

# Build outputs & secrets
dist
build
.env
*.log
*.tmp
```

Built-in defaults also ignore `.myvcs`, `.git`, `__pycache__`,
`.DS_Store`, `Thumbs.db`, `dist`, `build`, `node_modules`,
`.venv`, `venv`, `.idea`, `.vscode`, `*.pyc`, `*.pyo`, `*.log`
and `*.tmp`.

A pattern without `/` (`build`, `*.log`) matches a file or
directory name at any depth. A pattern with `/` matches the
path from the project root (a leading `/` is optional):
`docs/out` is only that directory, `src/*.gen` matches files
under `src/` (`*` also crosses `/`).

Ignore rules apply to untracked files only: a file that is
already in the repository stays tracked even if it matches a
rule, so its changes are committed and nobody's commit deletes
it by accident. To stop tracking a file, delete it, commit, and
create it again (now it is ignored).

---

## 6. Common Use Cases

### Start a New Project & Push
```bash
mkdir my-app && cd my-app
vcs init
vcs remote http://192.168.1.50:42000/my-app
vcs commit -m "Initial commit"
vcs push
```

### Keep Only the Latest Version (Erase Old History)
```bash
vcs gc 1
```

### Revert a Bad Commit Locally & on Server
```bash
vcs undo
vcs push --force
```
`push --force` that overwrites server history needs the
`admin` role.

### Discard Local Work (Reset to the Server HEAD)
```bash
vcs reset --hard
```
Fetches the server `HEAD` and makes `HEAD` and every tracked
file equal to it; tracked files not in it are removed,
untracked files are kept (unless the server commit has a file
of that name). Unpushed commits and uncommitted changes are
dropped (like `git reset --hard origin`). This is the way out
when local and server histories have no common commit (e.g.
after a server import without history) or another user's force
push replaced the server history. Offline, or to reset to the
local `HEAD`, pass the commit: `vcs reset --hard <commit>`. Add
`vcs clean -f` to also delete the untracked files.

### Move HEAD to an Earlier Commit
```bash
vcs reset --hard <commit>
```
Moves `HEAD` to `<commit>` and rewrites the workspace to match
it. Use `--soft` (or `--mixed`) to move `HEAD` only and keep your
working files untouched.

> **Note:** `vcs reset` has no staging area to reset — `--soft`
and `--mixed` behave identically. Use `--hard` to actually change
files on disk. To revert the last commit while keeping history
intact, use `vcs undo` instead.

### Inspect a Commit Without Changing the Workspace
```bash
vcs show <commit>
vcs diff <commit>
vcs log --oneline --stat
```

### Tag a Release
```bash
vcs tag v1.0
vcs tag v1.0 <commit>
vcs tag
```

### Remove Untracked Files
```bash
vcs clean          # list only
vcs clean -f       # actually delete
```
Untracked files are those not in `HEAD` and not ignored.
`reset --hard` keeps them; run `clean -f` after it for a working
copy equal to the commit.

### Verify a Repository Before Pushing
```bash
vcs fsck
vcs push --dry-run
```

### Team Workflow (Several Users)
```bash
# server admin
vcs-server --gen-token          # once per user
vcs-server -u users.json --cert cert.pem --key key.pem

# each user (Linux/macOS)
VCS_TOKEN=<my-token> vcs clone https://server:42000/my-app
cd my-app
vcs token <my-token>            # not saved by the clone above
vcs user alice
# ... edit ...
vcs commit -m "Fix parser"
vcs pull                        # rebase onto teammates' work
vcs push
```
A new clone has no config: `vcs clone` takes the token from
`--token <my-token>`, which saves it, or from the `VCS_TOKEN`
environment variable. On Windows run
`set VCS_TOKEN=<my-token>` (PowerShell:
`$env:VCS_TOKEN="<my-token>"`), then `vcs clone <url>`.
If `vcs push` reports that remote `HEAD` has new commits, run
`vcs pull` and push again. When the same lines were changed by
both sides, `vcs pull` stops and marks the conflicting regions in
the files:
```text
<<<<<<< remote
teammate's version
=======
your version
>>>>>>> local
```
Edit the files to the wanted result (removing the markers), then
run `vcs pull --continue`; or run `vcs pull --abort` to return to
the state before the pull. While a pull is in conflict, `commit`,
`push`, `undo`, `gc`, `reset`, `checkout` and `clean -f` are
refused (the files your commit added look untracked then).
`pull --continue` records only the files of the conflict
checkout: a new file you create meanwhile is left untracked.
Changes touching adjacent lines are treated as conflicts. A file
changed on one side and deleted on the other, and binary files
changed on both sides, are reported as conflicts too (the changed
or local version is kept in the workspace). When one side added a
file `a` and the other a directory `a/`, the file is moved to
`a~conflict` and reported; move or merge it, then continue. If
the merged files cannot exist together (on Windows: two names
that differ only in letter case), the pull is aborted: rename
the file locally, commit and pull again.

### Serve with Authentication and TLS
```bash
vcs-server -t secret --cert cert.pem --key key.pem
vcs token secret
vcs remote https://192.168.1.50:42000/my-app
```

### Public Web UI, Protected API
```bash
vcs-server -t secret --public-ui
```
The dashboard, `/manual`, `/repo/<name>`, `/blob/...`, and
`/snapshot/...` remain public; all API calls require the token.

---

## 7. Limitations & Notes

* **No branches or merge commits.** History is linear; concurrent
  work is integrated by `vcs pull` (rebase). A push that is not
  based on the current remote `HEAD` is rejected unless `--force`
  is used.
* **`gc N` rewrites history.** Commit hashes change. Other users'
  `vcs pull` recognizes the rewritten commits by content (tree,
  author, time, message): it switches to them and replays only
  local commits made after the last common one.
* **No staging area.** `vcs status`, `vcs diff`, and `vcs commit`
  always operate on the full working tree.
* **Roles are server-wide.** A users file grants the same role on
  every repository; there are no per-repository permissions.
* **Plain HTTP exposes the token.** Use `--cert`/`--key` on the
  server and `https://` remotes when the network is not trusted.
* **`gc --dry-run` is a no-op notice.** Server-side garbage
  collection is not simulated in dry-run mode.
* **Large repositories.** Push sends packs of 1 to 8 MB, pull
  fetches batches of 250 objects, both show progress bars
  or print a line per pack/batch; a single file must fit in
  the server `--max-body` limit (4 GB by default).
