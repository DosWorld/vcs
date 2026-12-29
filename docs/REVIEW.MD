# Code review (task 155)

Goals: security; no hangs, no data damage; least memory and
highest speed; simpler code. State: most client modules and
the network half of the server (SAUTH, SREQ, SAPI, VSERVER,
SWEB, SPAGE, SMD, SNTFY) read; storage modules wait for
task 156.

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

## Open

- S1, hang, high. SREQ, Http of rt.ogo. A POST without a token
  that announces 200000 bytes and sends 3 gets its 401, but
  net/http then waits for the rest: the connection counts
  until the limit of 6 h. 64 of them (--max-conn) stop the
  server for all. Measured with --max-conn 8: 503 for 40 s,
  until the test ended. A limit of 6 h is needed for slow
  uploads; what is missing is a limit of silence. It takes a
  procedure of Http in rt.ogo:
  SetBodyIdleTimeout(server, ms): a read of the body waits at
  most ms; a body left unread by the handler closes the
  connection at once.

## Checked, no finding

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
