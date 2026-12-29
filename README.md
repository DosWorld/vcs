# vcs

A lightweight, zero-dependency, Git-like version control system
written in Oberon-07, made for small teams (1-3 developers).
It comes as native binaries: nothing else has to be installed.

## Disclaimer

Designed for personal use, home labs, and small trusted teams,
with a focus on simplicity; not intended for enterprise or
security-critical environments.

It consists of two tools:
* **`vcs`**: CLI client for local snapshots, diffs, tags and
  HTTP sync.
* **`vcs-server`**: multi-threaded HTTP server with a built-in
  web UI; each repository is a single `.zip` archive.

## Key Features

* **Zero dependencies:** one binary per program for Linux,
  macOS and Windows (x86-64; macOS not yet tried).
* **No staging area:** `status`, `diff` and `commit` scan the
  workspace directly; no `git add`. Untracked files (not in
  `HEAD`) are kept by `checkout`, `pull` and `reset --hard`, as
  in Git; `vcs clean -f` removes them.
* **Linear history:** no branches; `vcs pull` rebases local
  commits onto the remote `HEAD` with a three-way merge and
  `--continue` / `--abort` for conflicts.
* **Tags:** `vcs tag v1.0`; a commit is named by a tag or a hash
  prefix of 4+ characters.
* **Single-file ZIP storage:** a server repository is one
  `<repo>.zip`; a backup is a file copy. Pushes append in place,
  an interrupted write is rolled back on the next start.
* **Crash-safe client:** atomic writes, objects checked against
  their SHA-256 hash; an interrupted checkout, pull or reset is
  finished by the next command. Ctrl+C cancels at once, without
  a traceback.
* **Reliable sync:** large pushes go in packs of 1 to 8 MB,
  6 at a time (`VCS_STREAMS`), pulls in batches through a
  temp file; network errors and busy
  servers (502/503/504) are retried, interrupted transfers
  resume.
* **Server limits:** `--max-body`, `--max-unpacked` and
  `--max-conn` guard memory and disk.
* **Access control:** token authentication, per-user roles
  (`read`, `write`, `admin`), optional TLS.
* **Built-in web UI:** browse files, commit diffs, file history,
  download snapshots, Markdown preview.
* **Push notifications:** optional [ntfy](https://ntfy.sh)
  messages per push (`vcs-server --notify`), a topic per
  repository and one for all of them.

## Installation

Copy the binary for your system from `bin/linux64/`,
`bin/macos64/` or `bin/win64/`: `vcs` (client), `vcs-server`
(with `MANUAL.md` beside it) and `vcs-export`. Upgrade: replace
the binary, restart the server. Steps and a Linux systemd unit:
MANUAL.md, section 2. The programs are built from `src/`
(docs/PORT.MD).

## Quick Start

### Start the Server

```bash
vcs-server --port 42000 --storage ./server_storage
```

(Optional) token auth and HTTPS:

```bash
vcs-server --token secret --cert cert.pem --key key.pem
```

### Initialize and Push a Project

Repositories are created on the first push:
```bash
mkdir my-app && cd my-app
vcs init
vcs remote http://localhost:42000/my-app
vcs commit -m "Initial commit"
vcs push
```

### Daily Workflow

```bash
vcs status              # new, modified, deleted files
vcs diff                # line-by-line changes
vcs commit -m "Update"  # snapshot the working directory
vcs pull                # fetch, rebase onto remote changes
vcs push                # upload commits to the server
vcs tag v1.0            # name the current commit
vcs checkout v1.0       # restore the files of a commit
```

## Documentation

* MANUAL.md: all client and server options, users and roles,
  `.myvcsignore` rules, conflict resolution (also served at
  `/manual` on vcs-server).
* docs/ADMIN.md: server files, startup, users, repositories,
  upgrade and security checklist.

## License

MIT
