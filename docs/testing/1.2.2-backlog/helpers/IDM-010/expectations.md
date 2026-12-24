# IDM-010 expectations (fixed before the counted runs)

Record: "Repeated status report changes nothing" (invariant). Pass criteria, in short: 50 seeds with acknowledgements
dropped, each report arriving 2 to 4 times via a follower and the leader, and per pod each transition once in the event
log and in `apps.pods`; with the resync at 5 s a steady pod commits 0 events in 5 minutes after its first ready
transition; a daemon that records every report as a transition fails.

## Readings (the tables of the ledger do not cover these)

- "Simulated cluster, 5 machines": the cluster of `up.sh`: m1, m2, m3 voters (m1 leader at the start), m4 and m5
  standbys (not voters), all machines run the daemon of `acee3f27`. `INPROCESS.md` decides the live cluster. The pods
  of part A run on m4 and m5 only (see "What the loss of an answer can reach" below); part B puts 5 pods anywhere.
- "50 seeds": seeds 1 to 50. Seed N is the app `idm10-sNN` with one pod, on m4 for odd N and on m5 for even N, two
  seeds at a time. `random.Random(N)` gives, for each of the three phases (ready, failed, stopped), the number k in
  {2, 3, 4} of arrivals the harness aims for. k is an aim, not a guarantee: whether the next call of the machine meets
  a connection whose answers are lost depends on its pool; the arrivals are counted from the log, not assumed.
- "each report": the three transition reports of the pod: the ready report (`record_status` Ready), the failed report
  (`record_status` Failed, after `docker kill` of the pod's container), the report of its removal (`release` with
  `confirmed`). An "arrival" is a command of that report in the raft log of the voters, one per call the machine made
  that a voter proposed. A voter commits the proposal of a repeated report as a log entry and `apply` ignores it, so the
  arrivals can be counted in the log of any voter. The machine sends the latest status of an allocation, so a report
  that is replaced by a newer one before it is sent again (failed, then ready again) arrives fewer times.
- "via follower and leader": the voter named by the machine's own post (a bpftrace probe on its status sender and
  on `peer_client`): the leader at the start of the seed and a follower.
- "acknowledgements dropped": inside the machine's own container, an nft table `inet idm010` drops the answers of the
  voters (source port 7400) on the connections the machine holds. The voter has committed the proposal when its answer
  does not arrive; the machine gives the call up at its timeout and sends it again to the next voter. Nothing on the
  host, nothing built, signed or changed in a message. The rule is lifted `TIMEOUT_TOTAL + 0.4 s` after the (k-1)th
  arrival, so the next arrival is answered.
- "the 60 s resync" is `resync_interval` (`daemon/src/lib.rs:349`, `machine/status.rs:621`), 5 s through
  `/etc/nca/config.json` and a restart of each daemon, for part B only. Part A keeps 60 s.
- Settings of part A on m4 and m5 only: `propose_timeout` 2 s (a call to a voter is given up after 2 + 5 s instead of
  10 + 5 s, `machine/status.rs:843`) so that a seed does not need 15 s per lost answer, and `start_backoff_min` 20 s so
  that a killed pod stays failed long enough to be reported more than once. Both keys are read back.
- What the loss of an answer can reach: a voter machine (m1, m2, m3) answers the Raft calls of the leader and forwards
  proposals to the leader on connections whose answers the same rule would lose. Their reports are not made lossy
  (see the note: not observed on voter machines).

## Judgements, part A (per seed; `analyse.py` A1 to A7)

- A1 the logs of the three voters hold the same status commands about the app.
- A2 the ready, failed and removal reports each arrived 2 to 4 times in the window of their phase.
- A3 the posts that carried those arrivals went to the leader and to a follower.
- A4 the events `pod.ready`, `pod.failed`, `pod.stopped` of the app, in order, are exactly
  `pod.ready, pod.failed, pod.ready, pod.stopped`, equal on the three voters; at the end of the ready phase exactly
  `pod.ready`; at the end of the failed phase `pod.ready, pod.failed, pod.ready`.
- A5 `apps.pods(app)`, sampled every 0.25 s: from 0.5 s after the pod is ready until the kill, and from 0.5 s after it
  is ready again until the removal, every sample is one pod, state `ready`, ready true, the generation of the first.
- A6 the allocation row (status, `changed_at`) on each voter at the end of the ready and of the failed phase equals
  the model: the committed status after the commands in the log (ready for Ready/Running, failed for Failed, scheduled
  for Pending..Starting, other statuses ignored) and `changed_at` the log index of the last command that changed it.
- A7 after the removal `apps.pods` is empty, no allocation row is left, `pod.stopped` appeared once.

## Judgements, part B (`analyse.py` B1 to B4)

- B1 `resync_interval` reads back 5 s on all five machines, no other key changed.
- B2 0 events of any type with a sequence number above the one taken after the five first ready transitions, on each
  of the three voters (state database), over 300 s in which nothing is deployed, changed or asked.
- B3 each sample of `apps.pods` (every 5 s) equals the first; the allocation rows at the end equal those at the start.
- B4 at least 40 ready reports per pod were committed as log entries in the 300 s (the resync replays each report every
  5 s, 4.5 to 5.5 s, so about 55 to 65 are expected); this shows that the repeats happened and were applied as nothing.

## Negative control

`record-every-report.patch`: `record_status` no longer ignores a report that repeats the committed status
(`daemon/src/state/alloc.rs`, one line, built with `~/nca123/bin/mutant`). The same `run.sh` against it must fail A4
(a second `pod.ready` event for a repeated ready report), A6 (`changed_at` moves with a repeat) and B2 (events
every 5 s in the window). The control is a debug build of `acee3f27` plus the patch; the product is the release build.

## Time

Part A: about 35 minutes of cluster time for 50 seeds, part B about 8 minutes, the control the same again. The note
says so; nothing is cut from a count.
