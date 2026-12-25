# vcs

A lightweight, zero-dependency, Git-like version control system written in pure Python (3.9+, standard library only), designed for internal use by small teams (1–3 developers).

## Disclaimer

Designed for personal use, home labs, and small trusted teams with a focus on simplicity—not intended for enterprise or security-critical environments.

It consists of two standalone tools:
* **`vcs`**: CLI client for local snapshots, diffs, and HTTP sync.
* **`vcs-server`**: Multi-threaded HTTP server with a built-in GitHub-style Web UI that stores each repository as a single `.zip` archive.

## Key Features

* **Zero Dependencies:** Runs on pure Python 3.9+ standard library across Linux, macOS, and Windows.
* **No Staging Area:** Scans the workspace directly on `status`, `diff`, and `commit`—no `git add` required.
* **Linear History:** No branches; `vcs pull` automatically rebases local commits onto remote `HEAD` with 3-way merge conflict resolution.
* **Single-File ZIP Storage:** Server repositories are self-contained `<repo>.zip` files, making backups and migrations as simple as copying a file.
* **Push Notifications:** Optionally report every push to an
  [ntfy](https://ntfy.sh) server (`vcs-server --notify`), with a
  topic per repository and one for all of them.
* **Built-in Web UI:** Browse files, view commit diffs, inspect file history, and download snapshots out of the box.
* **Crash-Safe & Secure:** Atomic writes, hash verification (SHA-256 + zlib), token authentication, role-based access (`read`, `write`, `admin`), and optional TLS.

## Installation

Keep all `*.py` files of the project in one folder
(Python 3.9+). Wrappers: `vcs.sh` (macOS, Linux), `vcs.cmd`
(Windows). Steps and upgrade: MANUAL.md, section 2.

## Quick Start


### Start the Server

```bash
vcs-server --port 42000 --storage ./server_storage
```

(Optional) Enable token auth and HTTPS:

```bash
vcs-server --token secret --cert cert.pem --key key.pem
```

### Initialize & Push a Project

Repositories are created automatically on the first push:
```bash
mkdir my-app && cd my-app
vcs init
vcs remote http://localhost:42000/my-app
vcs commit -m "Initial commit"
vcs push
```

### Daily Workflow

```bash
vcs status              # Check new, modified, and deleted files
vcs diff                # View line-by-line changes
vcs commit -m "Update"  # Snapshot the working directory
vcs pull                # Fetch and rebase onto remote changes
vcs push                # Upload commits to the server
```

## Documentation

For full CLI options, user roles, .myvcsignore rules, and conflict resolution, see MANUAL.md (also served live at /manual on vcs-server).

## License

MIT

