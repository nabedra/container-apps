# VUPD-004: what is expected, fixed before the first run

Product: `release/1.2.4` at `12af2d56`. Binaries: the shared `~/nca127/rel/upd/A` (1.2.4) and `B` (1.2.5),
both built with the check's test key. Control: A plus `noguard.patch` (this directory), which leaves out
the start of the guard at the end of `prepare` in `daemon/src/update/machine.rs`.

## Set-up, the same in every scenario

- A fresh cluster per scenario: 3 controllers (m1 to m3) and 2 workers (m4, m5) from the shared fixture,
  `cluster.sh up --manual` (automatic updates off, so only `start` moves the cluster). Ingress: m1 and m2.
- App `web`: 4 pods, plain HTTP route `web.test`.
- Clients, started 45 s before `start` and running until the end of the scenario:
  - route client: 20 requests a second to the ingress on **m1**, which is not the failing machine in any scenario;
  - pod-address client: 20 requests a second from m1's network to one `web` pod that is not on the failing
    machine (lowest slot on a machine other than m1, else on m1);
  - deploy client: `--apps 5`, one deploy every 5 s, to the endpoint of the controller that **leads when the
    update starts** (which is not the failing one);
  - timeline: status every second and `update.*` events; a second one records `machine.*` events.
- Failing machine: (1), (2) the first controller to move (the follower with the lowest ID); (3) the second
  controller to move (the other follower); (4) the worker with the lowest ID, the first worker to move, so
  that "no further machine moves" can be seen on the other worker.
- A 1 s sampler in every machine records the inode, size and mtime of `/usr/local/bin/nca`, the unit's main
  PID and state and the files in `/var/lib/nca/update`; in the failing machine also its containers every 5 s.
- Before each `start`: wait until the 1-minute load average is below 8 (every 30 s, at most 30 minutes).

## Definitions

- "from the start": from the `update.started` event of that scenario.
- "back on A and active within 4 minutes": the installed file's SHA-256 is A's, `nca version` is 1.2.4, the
  unit is active, `nca machines` shows the machine `active` and reachable, and the time of
  `update.machine_failed` (which the old daemon reports only once it is an active member again) minus the
  time of `update.started` is at most 240 s.
- "never changed binary": inode, mtime, size and SHA-256 of `/usr/local/bin/nca` are the same before the
  start and at the end, and no 1 s sample shows another. Observed at least 240 s after `start`.
- "active" (scenario 3, both controllers): `nca machines` shows `active` and reachable.
- "a request is answered": status 200 within 2 s. Zero failed requests: the route and the pod-address client
  have no failed request over their whole run, the warm-up included. `late_ms` is reported, not judged.
- "every deploy succeeds within 10 s": every deploy **call** returns success within 10 000 ms and none is
  unfinished. Whether the pods became Ready (60 s) is reported beside it with every one that did not; a
  rollout holds a new pod healthy for 10 s, so readiness cannot be what "within 10 s" bounds.
- "how long the daemon was away": from the journal, `nca daemon stopping` to the next `daemon started`.
- What happens to the pods of the failing machine is reported, not judged (in (2) the scheduler replaces them
  as for any machine away that long). Replaced pods are not counted as failed requests.

## Scenario (1): release B1, a `/bin/sh` script that exits with status 1, signed as 1.2.5

| What | Expected |
|---|---|
| First machine to move | the file at the installed path changes to the script and back to A; back on A and active within 240 s |
| Other 4 machines | never changed binary |
| Status | `state` = `stopped`; `reason` contains the failing machine's ID and `did not start`; its row is `failed` with a reason containing `did not start` |
| Events | `update.machine_failed` with the failing machine's ID, `update.stopped` with the failing machine's ID, both after `update.started` |

## Scenario (2): release B2, a script that runs `exec sleep infinity`, signed as 1.2.5

The same observations. For "the new version did not start" the reason must contain `did not start` **or**
`was not an active member of the cluster within 2 minutes`.

Reading: the pass criteria ask for "that the new version did not start" for both (1) and (2), while (2) is a
daemon that "starts but hangs before joining". The record's specification defines the failure as "does not
come back as an active member within 2 minutes (it exits at start, hangs, or can't reach the cluster)", so a
reason that says the new version was not an active member within 2 minutes says it did not start.

## Scenario (3): release B (good), the second follower cut off from the source

`cluster.sh block-source` (nftables drop of packets to the source) on that machine before `start`.

| What | Expected |
|---|---|
| First follower | on B (SHA-256 of B), active |
| Second follower | on A, active, its binary never changed |
| Leader and workers | on A |
| Status | `state` = `stopped`; `reason` contains the second follower's ID and `the download of nca-linux-amd64 failed`; its row is `failed` |
| Events | `update.machine_failed` and `update.stopped` naming that machine |
| Both versions | present for at least 300 s after `update.stopped`; every deploy in that time succeeds within 10 s |
| After the rule is removed | `cluster.updates.start()`: all 5 report 1.2.5 with SHA-256 of B, `state` `idle`, no target, `update.finished`, within 10 minutes |

## Scenario (4): release B, `/usr/local/bin` read-only on the first worker

How: `mount --bind /usr/local/bin /usr/local/bin && mount -o remount,bind,ro /usr/local/bin` in that machine
before `start` (a read-only mount, as on a machine with a read-only `/usr`). Checked before `start`: creating
a file there fails and the daemon's `/proc/<pid>/mounts` shows the mount `ro`.

| What | Expected |
|---|---|
| Status | `state` = `stopped`; `reason` contains the worker's ID and matches `/usr/local/bin/(nca\|\.nca\.new\|\.nca\.previous)`; its row is `failed` |
| Events | `update.machine_failed` and `update.stopped` naming that machine |
| The worker | keeps running A: same SHA-256, same main PID, no daemon stop |
| The other worker | never changed binary |
| Controllers | the three had moved to B before (they move before the workers) |

## Control

Cluster running A plus `noguard.patch`, scenario (1) only, same clients. Expected: at least 240 s after
`start` the failing machine is still not active: the installed file is still the script, the daemon is not
running, `nca machines` does not show it reachable, and no `update.machine_failed` came from it. If the
machine is back on A without the guard, the control shows nothing.

## Runs

One run of the four scenarios and one of the control. No rerun except once for a fault in this harness.
