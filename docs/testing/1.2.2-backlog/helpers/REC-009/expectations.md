# REC-009 expectations (written before the first counted run)

Record: "A drain interrupted by a restart of the drained machine's daemon, of the leader's daemon, or by a leader change, resumes
without being issued again: the machine stays `draining`, the pods not yet moved are moved (a pod with an external persistent disk
is stopped and its disk's detach confirmed before its replacement starts, in the disk's zone), pods already moved are not moved
again, and the drain completes, with no allocation left on the machine, within the uninterrupted drain time plus the leader wait
plus 60 s and before the drain's `timeout`." Pass text: 30 seeds per interruption on a simulated cluster, or, as the task allows,
the same on a live cluster of 3 controllers and 2 workers.

## Reading (no table row applies; these are my definitions, fixed now)

- Machine API: `GET /v3/machines/{id}`, `/pods`, `/drain`; `POST /v3/machines/{id}:drain` with `{"timeout": ms}`. "Member" is a
  worker. "Drain issued again" would be a second `:drain` call: the harness sends exactly one per seed and counts its calls.
- "Fake volume handler (answers `volumes.detached` and `volumes.ready`)" is, on 1.2.2, a script with an infrastructure key that
  answers each open request of `GET /v3/volumes` with `POST /v3/volumes/{request_id}:done` (as in COR-089 and COR-315): a loop device
  on the machine for `creating` and `attaching` rows, `losetup -d` for `detaching`, removal of the backing file for `deleting`. The data of a disk
  is not carried to the next machine (a new blank backing file there), so no data is judged. Disks are persistent volumes of 64 Mi,
  `retain=False`.
- "Zone": machines get a zone from a fake instance metadata service (`imds.py`, `metadata_url` in the daemon's configuration): m1 and
  m3 in `rec009-a`, m2, m4 and m5 in `rec009-b`. The drained machine is always a worker that joined with the label `rec009=holder`
  (m3) in zone `rec009-a`; its disks are created there, so a replacement must start on a machine of `rec009-a` other than the drained one (m1 is the
  only one).
- 6 pods on the drained machine: all apps carry `requires={"rec009": "holder"}`, only the drained machine has the label while they are
  placed; when all six are `ready` there, the label is added to the other machines (a running pod stays), so they may move anywhere that
  fits. 4 pods without a volume: one to four apps (the seed picks the split of 4 as [4], [2, 2], [3, 1] or [1, 1, 1, 1]); 2 pods with
  an external persistent disk each: one app of 2 slots or two apps of 1 (the seed picks). Pods are busybox `sleep`, `stop_timeout` 1 s,
  `reserved_cpu` 0.05, `reserved_memory` 16Mi.
- "Interrupted after 2 moves": a pod has moved when its original is gone from the drained machine's pod list (poll of
  `/v3/machines/{id}/pods`) and its replacement is `ready` on another machine. The interruption is sent `delta` seconds after
  the second move is seen, `delta` from the seed in [0, 6] s. The seed also picks the split above. A seed whose drain had already
  ended (or had no pod left on the machine) when the interruption was due is void: it is reported, not counted, and run again once
  with the same seed if the harness caused it.
- Interruptions: (1) `drained`: `systemctl restart nca` in the drained machine's container; (2) `leader`: the same on the
  machine of the leader read just before; (3) `change`: `SIGSTOP` of the leader's daemon for 12 s, then `SIGCONT`: the other two voters elect a
  new leader, no daemon is restarted. For (3) the leader read after the freeze must differ from the one before and its term be higher.
- Leader wait W = max(propose_timeout 10 s, 2 x election_timeout_max 2 s) = 10 s (`daemon/src/raft/mod.rs` `leader_wait`, defaults in
  `daemon/src/lib.rs`).
- Uninterrupted drain time U: from the `:drain` call to the first poll that reads the drain `completed`; measured 3 times, in this
  setup, one drain each (same layout family, load noted), before any interrupted seed. The bound is fixed from them as
  `B = max(U1, U2, U3) + W + 60 s`, written to the log before the first interrupted seed. The drain `timeout` is 10 minutes.

## What every seed must show (a seed passes only when all hold)

1. Drain completes at the poll with `GET /v3/machines/{id}/drain` state `completed`, at most `B` after the call, and before its 10 minute timeout.
2. At that moment `GET /v3/machines/{id}/pods` is empty, the machine's state is `draining`, a `machine.drained` event for it exists, and
   no external volume of the seed's apps is `attached` to it (the volume rows have another `machine_id` or none).
3. `draining` never reverts: every reading of the machine's `state` by the poll (every 0.25 s, on a controller that is not
   interrupted in that seed) from the call to 10 s after completion is `draining`; no `machine.ready` event of it, and the drain's `deadline` read from `/drain` is the same in
   every reading that has one. Readings that failed (a controller without a leader) are counted and listed.
4. Each pod moved once: from the event log of the seed (`pod.scheduled`, `pod.started`, `pod.ready`, `pod.stopped`, by `pod_id`,
   `app_id`, `machine_id`, with the slots read from the polls): for each of the 6 original pods exactly one replacement pod was
   scheduled after the call, on a machine other than the drained one, and the original has exactly one `pod.stopped`; no pod
   other than these 6 replacements was scheduled after the call; no replacement was stopped or replaced; no pod was scheduled on the
   drained machine after the call. In the polls of `/v3/apps/{id}/pods` no slot shows more than 2 distinct pod ids over the run, and
   none moves twice.
5. For each of the 2 disk pods: `pod.stopped` of the original (event timestamp) <= the handler's confirmation of the detach request
   (host clock, taken when `:done` returned) <= `pod.started` of the replacement (event timestamp); the attach was confirmed
   before the replacement started; the replacement's machine has the zone of the disk (`zone` of the volume row = `zone` of the
   machine of the replacement).
6. The drain was issued once (1 call counted; the `/drain` deadline unchanged) and the interruption fell inside the drain: at least
   2 and at most 5 of the 6 pods had moved, and the drain still `running`, when it was sent (otherwise the seed is void).

## Negative control

`lose-drain-at-new-leader.patch` (built on `9aa443fe` as `mut-REC-009`): the leader's `DrainTask` keeps `born`, the time its term started
(`start_term`), and ignores every running drain episode that started before it, so a new leader never completes (or fails) a drain that the
previous leader's term began: the drain's intent is lost at a leader change. The same check, unchanged, runs on the mutant for the three
interruptions. Expected: seeds of (2) and (3) fail rule 1 (never completes within `B`); (1) cannot fail, because the drained machine's
daemon carries no drain state of its own (the state is committed and the leader is not restarted): it is run and reported as it is.

## Amendments made before the first counted run (after the three uninterrupted drains, none after any interrupted seed)

- The three uninterrupted drains took U = 56.4 s, 31.1 s and 16.3 s (layouts [4]+[2], [2, 2]+[1, 1], [1, 1, 1, 1]+[2]; seeds `u00`, `u01`, `u02`,
  `.run/out/measure`, load 3.5 to 6.7); B = 56.4 + 10 + 60 = 126.35 s, fixed in `bound.json` before any interrupted seed.
- Leader change: the admin API does not give the Raft term (`GET /v3/cluster/status` has `leader_id` only), so "its term higher" is not read; a leader
  change is accepted when `leader_id` after the freeze differs from the one before. A seed of `change` where it does not is void.
- Seeds per interruption: one seed takes 48 to 87 s uninterrupted, so 30 per interruption (90 seeds, about 2 hours) do not fit in the 60 minutes
  allowed; 15 per interruption (seed numbers 0 to 14) are run. `drained` seeds run on both workers at once (m3 in zone a, m5 in zone b, own label and own apps),
  `leader` and `change` seeds one at a time on m3 (one interruption of the leader at a time).
- The drained machine of a seed is a worker that joined with the label `l<N>=1` (N = 3 for m3, 5 for m5); the label is added to the other machines once the six pods are ready
  on it (a label set after the join does steer `requires`, although the SDK's docstring says labels never affect scheduling).
- The volume handler makes the loop device nodes of its machine container (`mknod /dev/loop0..127`) first: a machine container only has the nodes that existed when it started.

## Amendments made during the run (listed with their reasons; no rule 1 to 6 or the bound was changed)

- The first start of the 45 counted seeds ran `drained` seeds on both workers at once and was stopped after 3 seeds (`assets/REC-009/product-invalid-lanes/`, not counted):
  the replacements of one lane's pods landed on the other lane's machine, which that lane then drained, so pods moved twice
  (a fault of the harness: rule 4 correctly saw it). From the next start each lane's apps require their own label (`l3`, `l5`) and the other lane's drained
  machine never gets it. The 45 seeds were then run in full.
- Rule 4's reading of the polls counted the placeholder `<app>:<slot>:pending` (listed for a pod that has no machine yet, `machine_id` null) as a pod
  id. Three seeds (leader 2, 11 and 13) were reported as failing by the console for that reason alone. The reading was corrected (only listed pods with a
  machine count) and all raw files were judged again with `check.py analyze`; the event-log half of rule 4 never failed.
- After the 45 seeds, which all interrupted when the 2 disk pods had moved (the scheduler moves them first, in about 6 s, the other four wait for a 10 s healthy hold),
  a second family was added: "early" seeds, interrupted 0.3 to 4 s after the call with whatever had moved (0 to 5 pods), 6 per interruption (seed numbers 100 to 105,
  `drained_early`, `leader_early`, `change_early`). Rules 1 to 5 are the same, rule 6 accepts 0 moved. They are reported apart from the 45.
- Negative control size: 3 seeds per interruption (a failing seed waits 257 s, bound + 120 s).
