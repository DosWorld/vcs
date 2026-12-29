# Oberon-07 sources of vcs

## Layout

| Path     | Contents                                    |
|----------|---------------------------------------------|
| src/     | Oberon-07; mains VCS.MOD, VSERVER.MOD,      |
|          | VEXPORT.MOD                                 |
| src/lib/ | unused: libraries belong to rt.ogo (owner) |
| tools/   | BUILD.PY; CFG.PY names paths and targets    |
| build/   | work files: go/, VLIB.ogo, Go caches        |
| bin/     | built programs, one folder per target       |

## Build

```
python tools/BUILD.PY               all, three programs
python tools/BUILD.PY --only win64  repeatable
python tools/BUILD.PY --prog vcs-server      repeatable
python -m unittest tests.test_ob7
```

## Tools

| Tool       | Default path (override: env variable)     |
|------------|-------------------------------------------|
| Python 3   | build and tests only, stdlib              |
| ogo        | C:\dev\ogo\bin\ogo.exe (OGO); rt.ogo      |
|            | lies beside it                            |
| Go         | the one of GOROOT, see below              |
| OSTYLE     | C:\dev\tp2c\bin\OSTYLE.EXE (OSTYLE),      |
|            | tests only                                |

The translator is Ogo Oberon-07:
https://github.com/DosWorld/ogo

`GOROOT` must be set in the environment to the folder of the
installed Go compiler (it holds bin/go; `go env GOROOT` prints
it), e.g. `C:\Program Files\Go` or `/usr/local/go`. A `GOROOT`
without bin/go stops the build. Without `GOROOT` ogo takes the
variable `GO`, which CFG.PY sets to a path of the developer's
machine: do not rely on it. The tests of driver programs run
only if the file `GO` names exists.

Go runs offline; its caches are under build/.
OSTYLE cannot parse foreign modules (MODULE ["..."]), so
the format test skips them.

## Targets

| Folder  | GOOS    | GOARCH | Files                     |
|---------|---------|--------|---------------------------|
| win64   | windows | amd64  | vcs.exe, vcs-server.exe,  |
|         |         |        | vcs-export.exe            |
| linux64 | linux   | amd64  | vcs, vcs-server,          |
|         |         |        | vcs-export                |
| macos64 | darwin  | amd64  | vcs, vcs-server,          |
|         |         |        | vcs-export                |

## Flow

```mermaid
flowchart LR
  LIB[src/lib] -->|zipfile, if *.MOD| V[build/VLIB.ogo]
  SRC["VCS, VSERVER, VEXPORT"] --> O["ogo build -GOOS -GOARCH"]
  V --> O
  RT[rt.ogo] --> O
  O --> B["bin/TARGET/vcs, -server, -export"]
```

## Tests

`python -m unittest discover -s tests`: the tests start the
binaries of the current platform (bin/win64, linux64 or
macos64) or build a driver program from src/.

| Item           | Meaning                              |
|----------------|--------------------------------------|
| VCS_BIN        | another client binary, relative to   |
|                | the root                             |
| VCS_SRV_BIN    | another server binary                |
| VCS_EXP_BIN    | another exporter binary              |
| tests/         | client(), exporter(): argv prefix    |
| clicmd.py      |                                      |
| tests/         | server(), start_server(), a proxy    |
| srvutil.py     |                                      |
| tests/         | builds repositories and archives for |
| fixlib.py      | the tests (not a copy of a program)  |
| tests/*.dat    | expected answers (see below)         |
| tools/PTEST.PY | runs the suite against a client      |
| tools/STEST.PY | runs the suite against a server      |

The programs replaced Python ones, removed after commit
`e48abc74`. The files `tests/*.dat` (zlib-compressed JSON)
keep the answers those gave: web pages, server operations and
answers, object stores, exports. They were recorded once on
Windows and cannot be recorded again from these sources. A
change of an intended answer is made by hand in the file.

```
python tools/BUILD.PY --only win64
python tools/PTEST.PY [--bin PATH] [--list-failed] [mod]...
python tools/STEST.PY [--bin PATH] [--list-failed] [mod]...
```

PTEST.PY prints total, passed, failed, errors, skipped and the
ids of the passing tests; a test not run since its class setup
failed is an error. Exit code 0 unless the run itself crashed.

```mermaid
flowchart LR
  P[PTEST.PY] -->|VCS_BIN| C[child: unittest]
  Q[STEST.PY] -->|VCS_SRV_BIN| C
  C -->|client| B[binary]
  C --> S["server()"]
  B --> S
  C -->|id, outcome| P
```

## Parallel push (task 145)

```mermaid
sequenceDiagram
  participant C as VCMD3
  participant P as VPUSH
  participant W as streams (1..16)
  participant S as vcs-server
  C->>S: GET info, POST missing
  C->>P: Upload(missing, sizes, HEAD)
  P->>W: Spawn, a queue of packs under a mutex
  par each stream, one temp file at a time
    W->>S: POST /objects (pack)
    S-->>W: 200
  end
  P->>P: all streams ended, no failure
  P->>S: POST /push (HEAD only)
  S-->>C: head, or 409
```

```mermaid
flowchart TD
  R{answer of a pack} -->|2xx| N[next pack]
  R -->|network, 502-504, tries over| O{other streams?}
  O -->|yes| Q[pack back in the queue, stream ends]
  O -->|no| F[failure: quit]
  R -->|other| F
  F --> T[truncate the pack files of the running uploads]
  SIG[stop signal] --> T
  T --> W["wait 1.5 s at most, remove temps"]
```

| Item        | Behaviour                                  |
|-------------|--------------------------------------------|
| 1 stream or | packs in turn, the last one with HEAD to   |
| 1 pack      | /push; output as before task 145           |
| cancel      | rt.ogo Http has no cancel: a body cut short|
|             | of Content-Length ends the request; a wait |
|             | for the answer cannot be ended             |
| progress    | Http callbacks name no request: one        |
|             | procedure per slot (Sent0..Sent15)         |
| temp files  | push-*.tmp left by a killed run are        |
|             | removed by the next push                   |

## Parallel fetch (task 150)

```mermaid
sequenceDiagram
  participant M as main (VFETCH)
  participant W as streams (1..4)
  participant S as vcs-server
  M->>W: queue of batches of 250 under a mutex
  par each stream
    W->>S: POST /fetch
    S-->>W: archive into fetch-*.tmp
    W->>M: reply over a channel (capacity: streams)
  end
  M->>M: check and store (8 workers), remove temp
  W->>M: NIL, the last reply of a stream
  M->>M: all NIL: report, Vstore.Fail if needed
```

| Event          | Behaviour                                |
|----------------|------------------------------------------|
| network,       | batch back in the queue, stream ends;    |
| 502-504        | the last stream reports it when its      |
|                | patience is over                         |
| cut answer     | Salvage: whole entries are stored, the   |
|                | rest of the batch is asked again         |
| other failure  | main: quit, Http.CancelNow, wait for NIL |
| stop signal    | a watcher goroutine does the same        |

## Patient tries, kept clone, salvage (task 160)

```mermaid
flowchart TD
  T[try] --> R{transient failure?}
  R -->|no| E[result]
  R -->|yes| O{"others run, 3 in a row?"}
  O -->|yes| G[stream gives way]
  O -->|no| C{had a good answer?}
  C -->|no, 3 tries| E
  C -->|"pauses <= VCS_PATIENCE"| P["pause 1,2,4..30 s"]
  C -->|over| E
  P --> T
```

Vnet.Again is the only retry policy; a `Tries` record holds
the state of one command or stream. Vnet counts kept progress
(good answers, salvage); a change of the count starts the
pauses and their sum anew.

| Salvage (Vfetch) | A local header must have               |
|------------------|----------------------------------------|
| signature        | PK 3 4                                 |
| flags, method    | 0, 0                                   |
| name             | `objects/<sha>`, asked for, not stored |
| sizes            | equal; or 0FFFFFFFFH with ZIP64 extra  |
| data             | whole, CRC-32 and SHA-256 right        |

The walk starts at byte 0 and ends at the first entry that
differs (in a file left by an earlier run, an entry that is not
wanted or damaged is passed over). Since task 162 the module
is Vpart.

## Big objects go on (task 162)

```mermaid
flowchart TD
  F[FetchObjects] --> L["Leftovers: fetch-*.tmp of earlier runs"]
  L --> PS["Parts: .myvcs/part, unwanted removed"]
  PS --> Q["queue: part jobs, batches of the rest"]
  Q --> S{job}
  S -->|batch| B["POST /fetch"]
  B -->|cut| W["Salvage: whole stored"]
  W -->|"cut entry >= 1 MB"| PJ["part/sha, new part job"]
  PJ --> Q
  S -->|part| G["GET objects/sha, Range: bytes=N-"]
  G -->|206 from N| A[append]
  G -->|200| Z[from byte 0]
  G -->|"416 with size N"| K
  G -->|"416, wrong Content-Range"| R[remove part, ask whole]
  A --> K["Keep: SHA-256, rename"]
  Z --> K
  K -->|damaged, first time| R
  K -->|damaged again| E[error]
```

| File left                | When                | Next fetch   |
|--------------------------|---------------------|--------------|
| .myvcs/fetch-*.tmp       | cut answer not read:| Salvage,     |
|                          | stop, kill, failure | removed      |
| .myvcs/part/<sha>        | cut object; failure,| Range, or    |
|                          | stop, kill          | removed      |

A signal handler copies nothing. Vstore.CleanupTempObjects
leaves fetch-*.tmp. A fetch that ends well removes both. A
fetch with one batch has a bar of bytes; when a part makes a
second job, it becomes the bar of objects.

```mermaid
sequenceDiagram
  participant V as Vpush
  participant S as server
  V->>V: stored file over 8 MB: SHA-256, size
  V->>S: POST pieces
  S-->>V: stored / piece, have / other (pack)
  par up to VCS_STREAMS jobs
    V->>S: POST objects (packs)
    V->>S: POST piece n (push-*.tmp)
  end
  V->>S: POST join (stream of the last piece)
  S-->>V: stored / 409 missing (again, 3 rounds)
  V->>S: POST push (HEAD only)
```

A 404 of `pieces` is asked once. Without an object over 8 MB
the requests are those of task 145.

```mermaid
flowchart TD
  S[clone] --> M[".myvcs/CLONE, Init, remote"]
  M --> P[pull]
  P -->|done| X[remove CLONE]
  P -->|"failure or signal"| K{"HEAD seen, link lost?"}
  K -->|yes| KEEP[folder kept]
  K -->|no| D[remove what clone made]
  KEEP -->|vcs pull| P
  KEEP -->|vcs clone, same remote| Q[lock, repair, checkout]
  Q --> P
```

A clone that goes on never removes the folder. Clone locks the
folder it fills, not the copy it is started in.

## Working copy root and scope (task 149)

```mermaid
flowchart TD
  C["command (not init, clone, version)"] --> E[Vroot.Enter]
  E -->|walk textual parents of Getwd| F{.myvcs found?}
  F -->|no| M[not a vcs repository]
  F -->|yes, above| D["Chdir(root); scope = names on disk"]
  F -->|yes, here| P
  D --> I{inside .myvcs?}
  I -->|yes| X[exit 1]
  I -->|no| P{Vstore.RepoProblem}
  P -->|damaged| X
  P -->|ok, commit or clean| S{"CheckScope: link or ignored?"}
  S -->|yes| X
  S -->|no| SC["Vscan.ScanFolder(scope)"]
  SC -->|commit| MG["Vroot.Merge(HEAD tree, scan)"]
  SC -->|clean| CL["untracked of scope; empty dirs below it"]
```

`Vroot.scope` is "" at the root. Paths are compared by whole
components, case folded on Windows and macOS. `Merge` keeps the
spelling of HEAD for the folders above the scope. The INDEX
entries outside a scanned folder are carried over.

## Modules (src/)

The names in the second column, and those in the difference
tables below, are of the removed Python version (e48abc74).

| File        | Replaced Python module / role                |
|-------------|----------------------------------------------|
| VCOL.MOD    | 64 KB IoBuf, StrList and Json.Node-backed Map|
| VPROG.MOD   | vcsprog: stderr progress bar by phases       |
| VSIG.MOD    | vcssig: stop signals via rt.ogo Signal/Sync  |
| VVALID.MOD  | vcsvalid: Regexp checks, trees, zlib streams |
| VPACK.MOD   | vcspack: objects_since negotiation walk      |
| VSTORE.MOD  | vcsrepo/vcsfile: store, locks, UNSYNCED, refs|
| VCFG.MOD    | vcsrepo: config.json, remote, user, token    |
| VSCAN.MOD   | vcsrepo: .myvcsignore, Regexp.Match, INDEX   |
| VWORK.MOD   | vcsrepo: TARGET journal, materialize, resume |
| VNET.MOD    | vcsrepo: HTTP retries, missing/since, packs  |
| VFETCH.MOD  | vcsrepo: fetch of pull and clone             |
| VPART.MOD   | new: salvage, parts, Range (task 162)        |
| VDIFF.MOD   | difflib: Myers O((N+M)D) unified diff        |
| VMERGE.MOD  | vcsmerge: 3-way merge, conflict markers      |
| VREBASE.MOD | vcsrebase: pull rebase, --continue, --abort  |
| VROOT.MOD   | new: root search, scope of commit and clean  |
| VCMD1.MOD   | vcs-cli: init, remote, token, user, repos    |
| VCMD2.MOD   | vcs-cli: status, diff, commit, log, tag, fsck|
| VCMD3.MOD   | vcs-cli: push, pull, reset, gc, clone        |
| VPUSH.MOD   | new: upload of a push, parallel streams      |
| VPIECE.MOD  | new: an object in pieces (task 162)          |
| VCS.MOD     | vcs-cli: argument parser and CLI dispatch    |
| SIDX.MOD    | vcsidx: server ZIP/ZIP64 reader and index    |
| SBLOB.MOD   | zlib form of entries: copy, peek, unpack,    |
|             | check of a stream (task 156)                 |
| SSTORE.MOD  | vcsstore: append, journal, recover, rewrite  |
| SHIST.MOD   | vcshist: history walk, build_index, diff     |
| SHIDX.MOD   | vcshidx: <repo>.zip.idx cache and LRU        |
| SOPS.MOD    | vcsops: locks, archive cache, push           |
| SGC.MOD     | vcsops: garbage collection                   |
| SCONV.MOD   | new: vcs-server --convert                    |
| SAUTH.MOD   | vcsauth: users file, tokens, roles           |
| SNTFY.MOD   | vcsntfy: ntfy push notifications             |
| SMD.MOD     | vcsmd: Markdown to HTML, linear time         |
| SPAGE.MOD   | vcsweb: escaping, page shell, shared HTML    |
| SREPO.MOD   | vcsweb: repository summaries, sizes, ZIP     |
| SWEB.MOD    | vcsweb: the pages and the snapshot           |
| SREQ.MOD    | vcs-server: query, auth, body, answers, temps|
| SPIECE.MOD  | new: uploads in pieces (task 161)            |
| SAPI.MOD    | vcs-server: routes and handlers              |
| SOPT.MOD    | vcs-server: command line (as argparse)       |
| VSERVER.MOD | vcs-server: start, banner, graceful stop     |
| VEXPORT.MOD | vcs_export: offline export of one commit     |

```mermaid
flowchart TD
  VCS[VCS] --> VCMD1[VCMD1] & VCMD2[VCMD2] & VCMD3[VCMD3]
  VCMD3 --> VCMD1 & VCMD2 & VREBASE[VREBASE] & VNET[VNET]
  VCMD3 --> VPUSH[VPUSH]
  VPUSH --> VNET & VSTORE & VPROG & VSIG & VCOL
  VCMD2 --> VDIFF[VDIFF] & VWORK[VWORK] & VSCAN[VSCAN]
  VCMD1 --> VNET & VCFG[VCFG]
  VREBASE --> VMERGE[VMERGE] & VWORK & VSTORE[VSTORE]
  VMERGE --> VDIFF & VSCAN & VSTORE
  VNET --> VCFG & VSTORE & VPACK[VPACK] & VVALID[VVALID]
  VWORK --> VSCAN & VSTORE & VVALID
  VSCAN --> VSTORE & VVALID
  VSTORE --> VVALID & VPROG[VPROG] & VSIG[VSIG] & VCOL[VCOL]
  VDIFF & VPACK & VVALID --> VCOL
  SOPS[SOPS] --> SHIDX[SHIDX] & SHIST[SHIST] & SSTORE[SSTORE]
  SOPS --> SIDX[SIDX] & VPACK & VVALID & SBLOB
  SOPS --> SGC[SGC]
  SGC --> SSTORE & SHIST & SIDX
  SCONV[SCONV] --> SBLOB & SSTORE & SIDX & SREPO & VVALID
  VSERVER --> SCONV
  SHIDX --> SHIST & SIDX
  SSTORE --> SIDX & SBLOB & VVALID
  SHIST --> SIDX & VDIFF & VVALID
  SIDX --> VVALID & VCOL
  SAUTH[SAUTH] --> VVALID & VCOL
  SNTFY[SNTFY] --> SHIST & VVALID
  SWEB[SWEB] --> SREPO[SREPO] & SMD[SMD] & SPAGE[SPAGE]
  SWEB & SREPO --> SOPS & SHIDX & SHIST & SIDX
  SWEB & SREPO --> VVALID & VCOL
  SMD --> SPAGE & VCOL
  SPAGE --> VVALID
  SBLOB[SBLOB] --> SIDX & VVALID
  SHIST & SWEB --> SBLOB
  SAPI & SREPO --> SBLOB
  VEXPORT[VEXPORT] --> SBLOB & SSTORE & SHIST & SIDX
  VEXPORT --> VVALID & VCOL & VPROG & VSIG
  VSERVER[VSERVER] --> SOPT[SOPT] & SAPI[SAPI] & SREQ[SREQ]
  VSERVER --> SAUTH & SNTFY & SOPS & SSTORE & VSIG
  SAPI --> SREQ & SWEB & SREPO & SOPS & SSTORE & SNTFY
  SREQ --> SAUTH & SNTFY & SIDX & SPAGE & VCOL
  SAPI & VSERVER --> SPIECE[SPIECE]
  SPIECE --> SREQ & SOPS & SSTORE & SBLOB & SIDX
  SPIECE --> VVALID & VCOL
```

## Server modules: differences from Python

| Item        | Oberon behaviour                             |
|-------------|----------------------------------------------|
| pack        | stored and deflated entries only             |
| pack CRC    | "not a ZIP" even if the object is bad too    |
| JSON        | no NaN, Infinity, lone surrogates, BOM;      |
|             | nesting 512 at most                          |
| gc          | a number beyond float range stays as written |
| gc          | a stored parent or tree that cannot be read  |
|             | is an error (Python drops what is behind it) |
| gc          | applies a leftover .journal first            |
| ntfy errors | text of Go; "HTTP Error N" without reason    |
| commit page | diff lines end at LF and CR LF only; Python  |
|             | also splits at CR, FF, U+2028 and others     |
| file order  | names are lowered as Go does (differs for    |
|             | U+0130 and the Greek final sigma)            |
| Markdown    | Unicode tables of Go decide what a letter is |

## Python bugs not to port

Not fixed in Python (owner, 2026-12-28).

| Python code            | Bug                     | Oberon    |
|------------------------|-------------------------|-----------|
| vcsops.collect_garbage | drops the history       | Sops:     |
|                        | behind a stored commit  | error,    |
|                        | or tree that cannot be  | nothing   |
|                        | parsed, and its blobs   | removed   |
| vcsops.collect_garbage | ignores a .journal left | Sops:     |
|                        | by a failed recover();  | Recover   |
|                        | a later recover() cuts  | runs      |
|                        | the new archive         | first     |
| vcs-server start       | a second start on a     | server.lock|
|                        | storage in use rolls    | and port  |
|                        | back the running push,  | probe     |
|                        | then finds the port busy| first     |
| vcs-server stop        | temporary files of      | private   |
|                        | requests stay           | folder    |
| vcs version            | takes the lock of the   | no lock   |
|                        | working copy: exit 1    |           |
|                        | while a command runs    |           |
| vcs_export             | a damaged or non-object | error     |
|                        | tree: "Exported 0       | "tree of  |
|                        | files", exit 0          | X is      |
|                        |                         | corrupted"|
| vcs_export             | a signal after the      | no effect |
|                        | rename: "nothing was    | after the |
|                        | written", though it was | rename    |
| vcs_export             | a HEAD entry that is    | error     |
|                        | not UTF-8: traceback    |           |
| vcsweb.index_page      | one damaged or deleted  | Sweb: a   |
|                        | repository turns the    | card says |
|                        | dashboard into an error | so; a     |
|                        |                         | deleted   |
|                        |                         | one is    |
|                        |                         | left out  |
| vcsweb pages           | a repository deleted    | not found |
|                        | while read: error 500   |           |
| vcsweb blob sizes,     | a missing or bad object | "?", the  |
| blob_page              | shows as empty, its     | page says |
|                        | size 0 B is cached      | why; not  |
|                        |                         | cached    |
| vcs-server --cert or   | serves plain HTTP       | exit 2    |
| --key alone            |                         |           |
| vcs-server push to a   | "Push body is not a     | 500,      |
| damaged archive        | ZIP" if it still looks  | damaged   |
|                        | like a ZIP              |           |
| vcs-server /repos      | a folder named x.zip:   | "damaged" |
|                        | the whole list is 500   |           |
| vcsidx.peek            | a truncated zlib stream | corrupted |
|                        | passes as a short file  |           |
| vcsweb cut at 1 MB     | a cut UTF-8 character   | whole     |
|                        | makes the file binary   | characters|
|                        | and hides a README      |           |
| vcsweb Markdown        | a BOM hides the first   | BOM       |
|                        | heading                 | dropped   |
| vcsweb.snapshot        | unreadable HEAD commit  | error     |
|                        | or tree: an empty ZIP   |           |
| vcsmd                  | emphasis marks inside a | URL kept  |
|                        | link URL become tags    |           |
| vcsmd code spans       | quadratic time on many  | linear    |
|                        | backticks               |           |
| vcsmd tables           | a wide head over many   | 100000    |
|                        | short rows takes GBs    | added     |
|                        |                         | cells at  |
|                        |                         | most      |

### vcs-server itself

| Item           | Oberon behaviour                          |
|----------------|-------------------------------------------|
| connections    | HTTP/2 off (GODEBUG), each answer has     |
|                | "Connection: close"                       |
| time limits    | 30 s for headers and TLS handshake, 6 h   |
|                | for one read or write (Python: 300 s idle)|
| HTTP version   | HTTP/1.1 answers to 1.1 clients; no Host  |
|                | in 1.1: 400                               |
| answered by Go | bad or negative Content-Length, bad "%",  |
|                | bad version: Go's text; OPTIONS *: 200    |
| chunked body   | 411 (Python takes it as empty)            |
| short body     | 400, nothing stored                       |
| path           | decoded before the split: %2F separates;  |
|                | ";x" and "#x" are not cut off             |
| headers        | no "Server"; other order; 413 is "Request |
|                | Entity Too Large"                         |
| bind 0.0.0.0   | Go opens a wildcard socket, which may     |
|                | take IPv6 too (not tried)                 |
| stderr         | Go prints failed TLS handshakes           |
| --manual       | beside the program, else current folder   |
| numbers        | out of range: exit 2                      |
| bad cert, bind | "Error: ..." and exit 1, no banner        |
| temporary files| in a private vcs-srv-* folder (see above) |
| second start   | refused: server.lock (see above)          |

## Exporter

vcs-export <repo.zip> <dir> [commit]: checks, texts, streams
and exit codes of vcs_export.py.

```mermaid
sequenceDiagram
  participant E as VEXPORT
  participant S as Sstore
  participant B as Sblob
  E->>E: Vsig.Watch, check dir and zip
  E->>S: OpenReadOnly (journal: temp copy)
  E->>E: commit, tree, mkdir .dir.*.tmp
  loop files, sorted
    E->>B: Unpack(blob, temp, new file, Tick)
    B-->>E: Tick(bytes): progress, FALSE on stop
  end
  alt no stop, no error
    E->>E: remove empty dir, rename
  else
    E->>E: remove temp folder and files
  end
```

| Item        | Difference from vcs_export.py             |
|-------------|-------------------------------------------|
| stop        | a flag polled per 64 KB block, per file   |
|             | and before the rename; not while the copy |
|             | of a journalled archive is made           |
| OS errors   | text of Go                                |
| ZIP errors  | of Sidx; "not a zip file" and a blob      |
|             | CRC as Python words them                  |
| JSON        | as the server: no NaN, BOM, UTF-16        |
| ".." in dir | removed before links are followed (POSIX) |
| temp files  | vcs-obj-*, vcs-raw-* (deflated entry),    |
|             | vcs-ro-* (journal) in the system folder   |

Peak memory 8 MB for a 768 MB file, stored or deflated
(win64, 2026-12-29). The linux64 binaries were tested on
Ubuntu 26.04, the macos64 ones never ran (NOTES.TXT).

## Archive entry (task 156)

`objects/<sha>` of a repository ZIP; packs (`/push`,
`/objects`, `/fetch`) keep stored zlib streams.

| Field     | New entry                | Old entry        |
|-----------|--------------------------|------------------|
| method    | 8 (deflate)              | 0 (stored)       |
| data      | deflate body of the      | zlib stream      |
|           | zlib stream, unchanged   |                  |
| CRC-32    | of the plain data        | of the stream    |
| file size | of the plain data        | of the stream    |
| extra     | 0x7A76, 8: Adler-32,     | none             |
|           | CRC-32 of the stream     |                  |
|           | 78 9C body Adler         |                  |

The extra field is in the central directory only.

| Entity       | Fields                  | Use             |
|--------------|-------------------------|-----------------|
| Sblob.Meta   | size, fsize, crc, adler | of a checked    |
|              |                         | stream          |
| Sidx         | ... adler, zcrc, hasZ   | in memory only; |
| .EntryInfo   |                         | .idx unchanged  |
| Sops.Pack    | metas: sha -> Meta      | push: no third  |
|              |                         | inflate         |
| Sstore       | pack                    | TRUE: /fetch    |
| .SourceList  |                         | output          |

```mermaid
flowchart TD
  P[pushed stream] --> V["VerifyFile: SHA-256, Adler"]
  V --> M["inflate again without the last byte:
  must end early; CRC-32, size; no FDICT"]
  M -->|fail| R[400, as a damaged object]
  M --> W["method 8: stream less 2 and 4 bytes"]
```

A second inflate is the price of the check that no bytes
follow the Adler-32: neither Go nor rt.ogo tells where a
deflate stream ended in a file.

```mermaid
flowchart TD
  G[zlib form wanted] --> S{method}
  S -->|0| C0[copy, check CRC-32]
  S -->|8 with field| E["78 9C + body + Adler,
  check CRC of the field"]
  E -->|fits| OK[done]
  E -->|does not| I
  S -->|8 without| I["inflate, check size and CRC-32"]
  I -->|fails| X[bad zip: damaged]
  I -->|field, or SHA of data = name| A["78 9C + body +
  Adler computed (combine)"]
  I -->|else| Z[the data is the stream,
  deflated once more by a tool]
```

Entries of method 8 without the field (another tool wrote
them) are read by the server too, both kinds.

| Flipped byte in a body | Result                      |
|------------------------|-----------------------------|
| /objects/<sha>, /fetch | 500, "bad CRC-32" or flate  |
| push that needs the    | 500 "archive is damaged"    |
| commit                 |                             |
| blob page              | "Object is corrupted"       |
| repository page sizes  | the size of the directory   |
|                        | (not read; before: "?")     |
| snapshot, export       | error, nothing written      |
| gc                     | error, archive stays        |
| --convert              | converted repositories are  |
|                        | skipped; an old one: FAILED,|
|                        | left as it was              |

A flipped byte in the Adler-32 or CRC of the field heals:
both are computed again from the data.

| --convert, per repository                             |
|-------------------------------------------------------|
| lock storage, recover journals, then: skip if every   |
| object has the field; is size + 40 an object + 64 KB  |
| free on the disk; copy, checking each object (zlib    |
| form, SHA-256, no trailing bytes) and each other      |
| entry; sync; read back and compare comment, names,    |
| SHA-256 of each object, the other entries; replace    |

## Server flow

```mermaid
sequenceDiagram
  participant H as Sapi
  participant Q as Sreq
  participant O as Sops
  participant N as Sntfy
  H->>Q: NewRequest, Auth, ReadBody (temp file)
  alt push, objects
    H->>O: OpenPack, PackProblem, CheckObjects, PackHead
    H->>O: LockWrite (FALSE: 503)
    H->>O: Acquire, NewPackCtx, CheckPush
    H->>N: Prepare
    H->>O: Fresh, Release, DropArchive
    H->>O: Sstore.Append, UnlockWrite
    H->>N: Send
  else fetch, objects/sha, snapshot
    H->>O: LockRead, fill a temp file, UnlockRead
    H->>Q: SendFile without the lock
  end
  H->>Q: DropTemp
```

### Uploads in pieces and Range (task 161)

Protocol: MANUAL.md, "Resume of Big Transfers".

```mermaid
sequenceDiagram
  participant C as client
  participant P as Spiece
  participant O as Sops
  C->>P: POST pieces
  P-->>C: stored, or have[]
  C->>P: POST piece n
  P->>P: body into pieces/*.tmp, sync
  P->>O: stream lock, rename to stream-size/n
  C->>P: POST join
  P->>O: stream lock
  P->>P: join to pieces/*.tmp, SHA-256, Sblob.Check
  P->>O: LockWrite repo, Sstore.Append (AddFile)
  P->>P: remove the stream
```

| Entity  | Fields                              |
|---------|-------------------------------------|
| stream  | folder pieces/<repo>/<stream>-<size>|
| piece   | file <n>, renamed in when synced    |
| lock    | a Sops lock, key = stream folder    |
| mu      | making and removing of folders      |

| Case                  | Result                        |
|-----------------------|-------------------------------|
| two joins             | the second finds it stored    |
| piece during a join   | waits; stored: nothing kept   |
| sweep during a join   | waits, then looks again       |
| stop during a join    | waited for; append gets 503   |
| stop during a piece   | CloseTemps removes the file   |
| kill                  | *.tmp removed at the start,   |
|                       | pieces and archive stay whole |

Lock order: stream, then repository or mu. The stream lock is
a Sops write lock, so DrainWrites waits for it.

A Range is served from the temporary copy of the object, made
again for each request (Sreq.SendFile, ranged).

### Start: one server per storage

```mermaid
flowchart TD
  A[options; -h, --gen-token and usage errors end here]
  A --> L{"AcquireLock storage/server.lock"}
  L -->|held| U["storage ... is in use, exit 1"]
  L -->|other error| E["its text, exit 1"]
  L --> P{"Net.Listen the address, close"}
  P -->|busy| E
  P --> O["remove the folder named in server.run"]
  O --> N["TempDir vcs-srv-*, set TMP TEMP TMPDIR"]
  N --> R["write server.run (tmp, rename)"]
  R --> C["remove *.tmp, recover journals"]
  C --> S["Spiece.Start: pieces/*.tmp, old streams"]
```

The lock is held until the process ends; the file stays.
The probe is for a server that takes no lock (the removed
Python one); it does not see one on another address.

### Temporary files

All TempFile("") calls of the server, in every module, go
to its private folder. server.run holds two lines: the
folder and the storage. It is removed at the stop and on an
error exit, together with server.run; a folder that cannot
be removed stays named there for the next start. The next
start removes only an absolute path to a real folder (no
link, no junction) whose name starts with "vcs-srv-", and
only if the second line is this storage: the server.run of
a copied storage names the folder of the original server.
The folder of a killed server whose storage was moved or
renamed stays.

systemd-tmpfiles removes what lies unchanged in /tmp for
days (10 on Ubuntu 26.04): each hour the server makes and
removes a file there, so an idle one keeps its folder.

Windows cannot remove an open file. Sreq keeps the list of
the temporaries that requests hold open (a body being
received, an answer being sent) and the stop closes them
(CloseTemps). Other files open in a request cut off by the
stop can keep the folder until the next start.

Windows gives a process of the SYSTEM account its own
temporary folder and ignores TMP (GetTempPath2, not
tried): the server then warns "temporary files stay in
..." and a stop can leave files there.

### Stop

```mermaid
flowchart TD
  SIG[Vsig.Watch] --> ST[Stop]
  ESC[Term.WatchEsc] --> ST
  SRV["ServeOnSignal fails"] --> EX["Error, exit 1"]
  ST -->|first| M[main]
  ST -->|later| W["print writes running"]
  M --> D[Sops.DrainWrites]
  D --> SH["Http.Shutdown 2 s"]
  SH --> T["CloseTemps, remove the private folder"]
  T --> C["remove server.run and *.tmp"]
  C --> OK["Server stopped cleanly."]
```

A certificate is loaded with Net.ListenTLS before the start.
ServeOnSignal is not run when SIGINT is ignored at start: it
would take the signal back.

## ogo state (2026-12-27)

C:\dev\ogo\bin has all rt.ogo modules needed by the client
and the server, plus direct cross-target `ogo build`.

| In rt.ogo                             | Wait for ogo       |
|---------------------------------------|--------------------|
| Oberon-07, STRING, GO (14: Spawn,     | none               |
| Chan, Mutex, Error), Files (30),      |                    |
| Strings (31), Hash (32), Arc (33),    |                    |
| Http client and server (16, 34, 35),  |                    |
| Json (36), Flate (37), Time (38),     |                    |
| Os (39), Term (40), Regexp (41),      |                    |
| Net, Io, Csv, Ini, Math, Sync, Exec,  |                    |
| Url, Utf8, Tar, Sqlite, Signal        |                    |

Notes for ogo:

| Date       | Note                                      |
|------------|-------------------------------------------|
| 2026-12-26 | Files.ReplaceFile on Ubuntu 26.04 x86-64  |
|            | (ext4) works: as user, mode 0640 kept; as |
|            | root, 0604 nobody:adm kept; the new name  |
|            | is gone. Not tried: chown refused, other  |
|            | file systems.                             |
| 2026-12-26 | Client rt.ogo verified (win64, linux64,   |
|            | macos64). Minor diffs vs Python:          |
|            | Json.Text without RawUtf8 writes 7FX raw  |
|            | (json.dumps writes \u007f); Regexp.Match  |
|            | negates [^...] as well as [!...]          |
|            | (fnmatch negates [!...] only).            |
| 2026-12-27 | Signal (with Break for Windows            |
|            | CTRL_BREAK_EVENT), Sync, Url and Utf8     |
|            | verified; client passes 94/94 PTEST.      |
| 2026-12-29 | Signal.Ignore(sig) inside the OnSignal    |
|            | callback of the same sig waits for that   |
|            | callback: deadlock (all systems). Use one |
|            | Watcher and Wait (VSIG.MOD).              |
| 2026-12-29 | Server limits of Http are absolute only:  |
|            | no idle timeout of one read or write.     |
| 2026-12-29 | Http.Start hides an error of ServeTLS;    |
|            | ServeOnSignal returns it, but takes a     |
|            | SIGINT that was ignored.                  |
| 2026-12-29 | Http has no raw request path.             |
| 2026-12-29 | Http hides a trap of a handler: 500, no   |
|            | text; a lock held then stays locked.      |
