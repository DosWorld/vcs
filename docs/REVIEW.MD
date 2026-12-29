# Code review (task 155)

Goals: security; no hangs, no data damage; least memory and
highest speed; simpler code. State: most client modules, all
of the server and VEXPORT read.

## Fixed at once

- R1, data loss. VCMD3 Gc, VNET RemoteInfo. gc believed any
  answer of the server: `{}`, 204 or an empty list deleted all
  local objects. Test: test_safe, Gc.
- R2, security. VVALID IsSafePath. `.myvcs` was refused only
  as the first folder: a commit could bring
  `sub/.myvcs/config.json`, and vcs run in `sub/` obeyed it.
  Test: test_safe, NestedMeta.
- R3, data loss. VSTORE FsyncPath. Errors of fsync and of
  opening the object were dropped, HEAD moved anyway.
  Test: test_safe, Disk.
- R4, speed. VSTORE, VNET. Parallel renames in one folder
  (task 154): clone of 500 files 15.3 s, now 0.8 s.
  Test: test_many.
- R5, security, medium. VCFG Token, VNET MakeRequest.
  `vcs repos <url>` sent the token of the copy to any server
  named. It goes only to scheme, host and port of the remote;
  VCS_TOKEN goes to any. Test: test_term, TokenTarget.
- R6, security, low. VSTORE Plain. Control characters of a
  foreign commit message reached the terminal; now \xNN.
  Test: test_term, Escapes.
- R7, memory, low. VREBASE HasMarkersFile. A conflict file was
  read whole, whatever its size; now only up to 32 MB (four
  times the merge limit: no merged file is larger).
- R8, hang. VSIG Cancel. Ctrl+C waited for output nobody
  read (a paused terminal). The message waits at most 1 s,
  then the client exits. Test: test_term, Blocked.

- S2, security, medium. SAPI Post. A server without tokens
  obeyed any web page open in a browser that reaches it: a
  foreign page could run gc and push. A POST with Origin
  gets 403. Test: test_hard, foreign_page.
- S3, memory, medium. SAPI Payload. A JSON body of 4 MB with
  empty arrays took 202 MB, the limit was 64 MB (about 3 GB).
  Now 16 MB, and 400 for more values than names can give.
  Test: test_hard, dense_json, biggest_question.
- S4, security, low. SREQ Head. No nosniff, no policy for the
  pages; both sent now. Test: test_hard, headers.
- S5, security, low. SREQ Internal. The answer 500 named paths
  of the server; the text goes to the log only.
  Test: test_hard, no_paths_in_errors.

- M1, memory. VDIFF SaveTrace. The steps of the search were
  JSON nodes: diff of a rewritten file took 251 to 322 MB, in
  the client and for each such file of a commit page. Now
  blocks of integers: 27 to 52 MB, same output (400 random
  pairs compared). Test: test_dmem.

- R9, data loss, high. VSTORE AtomicWriteBytes, GetHead. On
  Windows HEAD was replaced by ReplaceFileW, which renames the
  old file away first: a client killed there (power loss,
  task manager) left no HEAD, and the next commit began a new
  history; the old commits stayed as objects without a way to
  them. An error while reading HEAD did the same. Now one
  rename; a HEAD left as HEAD~RF<hex>.TMP is brought back;
  no HEAD beside objects, or one that cannot be read, stops
  the command. Found by killing commands at random: 3 of 4
  copies went wrong in 70 s, then 290 kills without one.
  Test: test_left, test_kill (VCS_KILL_SECONDS for longer).
- R10, garbage, low. VWORK RemoveCopies. A killed checkout left
  its temporary copies in the working folder for ever; the
  next command removes them. Test: test_left.

- S6, data loss, medium. SSTORE ReadJournal, Append. A journal
  that could not be read (error of the disk) counted as a
  broken one and was deleted: the torn archive could not be
  repaired any more. Now the error stops the write and the
  journal stays. Test: test_obs, recover.
- S7, data loss at a power loss, medium, Unix. SSTORE SyncDir.
  The folder was not synced: the journal could be missing
  while the archive was half written, and one removed after a
  push could come back and undo it. Now synced before the
  archive is touched and after the removal. Found by reading.
- S8, as R9, for files the server replaces under Windows:
  one rename (SIDX MoveOver, task 156).

- S10, speed, medium. SHIST CommitDiff. The commit page read
  and compared every file, also after its 10000 lines were
  used up: 5.4 s for 4000 files of 60 KB, now 0.08 s. Such
  files are listed only, with `?` for their counts.
  Test: test_obs.

- S1, hang, high. VSERVER, Http of rt.ogo. A POST without a
  token that announced 200000 bytes and sent 3 got its 401,
  but net/http waited for the rest up to 6 h: 64 of them
  (--max-conn) stopped the server for all. Now a client may be
  silent for 60 s inside a body (VCS_BODY_SILENCE), a slow
  but steady upload goes on. Test: test_hard, Silent.
- S9, speed, low. SBLOB Check. Each pushed object was inflated
  twice; Flate.Consumed tells bytes behind the stream in one
  pass: push of 4000 small files 1.9 to 2.7 s, now 1.5 to
  1.6 s.

- R11, low. VNET. A full disk during a download was taken for
  a network error: two more tries, 6 s, "Network error". Now
  it ends at once with "Error: write ...". Test: test_down.
- R12, low. VSTORE MarkUnsynced ended the program from a
  worker thread and left temporary files (task 159). Now it
  gives its error back. Test: test_down.

## Simplified (step 6)

- Code only tests called is gone (source kind "file", upload
  calls without a slot, Vsig.ExitCode, Vcol.ListSet).
- One Vcol.PrintLn, one set of ZIP signatures (SIDX), an atomic
  flag in place of three locked ones (VSCAN, VWORK, VFETCH).
- Unused imports, constants and exports are gone.
- Tried and dropped: line numbers in VDIFF compared as INTEGER;
  Json.Int made diff twice as slow.

## Open

Nothing.

## Checked, no finding

- A full disk (Linux, 24 MB tmpfs): push, commit, pull, the
  checkout, --convert. HEAD, archive and store stay right, the
  next command after space is free completes. With no free
  byte the server does not start: server.run is not written.
- An archive of 4.7 GB (Windows): --convert, push, clone, read
  behind 4 GB, gc, fsck.
- VNET, Http: the 300 s limit silence, not a whole download.
- VWORK, VSCAN, VNET pools: workers drain the channel after an
  error or a signal; no sender stays blocked.
- VWORK Materialize: journal TARGET before the first change,
  HEAD last.
- SMD, SPAGE, SWEB: every text of a repository is escaped;
  links only http, https, mailto or relative; no way found
  around it with escapes, code spans or control characters.
- SAPI: names of repositories and objects are checked before
  they become paths; roles are checked before the body is
  read. JSON nesting is limited to 512.
- Archives with one flipped bit: 400 exported, 120 cloned from
  a server; each was refused or gave the right files.
- SOPS: locks, references of the archive cache, drain at the
  stop; SHIDX: a broken index is built again.

## Measured

Windows, 8 threads, machine 3/4 busy with other work; seconds
and peak MB of the client. Server: at most 24 MB.

| Command | 5000 files | one of 200 MB |
|---------|------------|---------------|
| commit  | 6.9 s, 42  | 1.1 s, 12     |
| status  | 1.3 s, 25  | 0.5 s, 8      |
| push    | 4.3 s, 23  | 2.2 s, 11     |
| clone   | 13.2 s, 22 | 2.3 s, 13     |
| fsck    | 2.0 s, 18  | 0.3 s, 8      |
| gc      | 0.8 s, 35  | 0.5 s, 11     |

A small commit takes 0.13 s; no stage was found that waits
while the CPU is idle.
