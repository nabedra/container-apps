# COR-213: readings and expectations, written before the counted run

The record's text is not changed. Product: `nca-dffcb3e0` (the daemon of `backlog/1.2.2` is that of `dffcb3e0`), SDK of
this tree.

## Names

| The record says | Here |
|---|---|
| three Docker machines | m1 (init, ingress), m2 (controller, ingress), m3 (controller). The fixture's fourth machine is removed. |
| `apps.stop`, `apps.remove`, `apps.restart` | the SDK's `cluster.apps.stop`, `.remove`, `.restart` |
| a scale-down | `cluster.deploy` of the app with `scale=1` instead of 3; in (11), 1 instead of 2 |
| a retirement in a rollout | `cluster.deploy` of the app with a changed `env`; the three old pods are retired |
| the pod list | `apps.pods`. After `apps.remove` that list answers `404`, so there `machines.pods` of the 3 machines (no reading table covers this) |
| a local persistent volume | `Volume(type="local")` |

## Readings

1. **The stop command.** For `apps.stop`, the scale-down and `apps.remove` it is the client's call; times count from the
   moment the call is sent. For a rollout retirement and `apps.restart` the record has two texts that cannot both be
   read from the call: the pass criteria, "the pod's container has exited within 5 s of the stop command", and the
   product's rollout rule (the old pod is retired only after its replacement has been ready for 10 s,
   `daemon/src/reconciler/rollout.rs`), with the specification's "removes the pod from route and DNS answers first".
   Read: the stop of a retired pod starts when the cluster takes it out of traffic (the commit of `pod.draining`); the
   5 s count from there. The figure from the client's call is reported beside it in every case.
2. **0 requests start after SIGTERM.** A request starts when the pod has read it (the pod's `REQ` line). One read
   before the pod's `SIGTERM` line and answered after it was accepted before the signal. One read after it started
   after it, whatever the client's send time. Judged against the pod's own `SIGTERM` line; counted against Docker's
   `kill 15` event too. Health probes are not requests routed to the pod.
3. **SIGKILL 30.0 to 32 s after SIGTERM.** Judged on the machine's Docker events: `kill` signal 9 minus `kill` signal
   15 (`timeNano`, dockerd's clock, which is the host's and the pods'). Beside it, from the pod's log: its last
   heartbeat (every 50 ms) and Docker's `die`, each minus the time the pod logged the signal.
4. **Exited within 5 s:** Docker's `die` minus the stop (reading 1).
5. **Reads `stopped` / `draining`, then leaves the pod list:** the lists are read about every 20 ms (`apps.pods`) and
   50 ms (`machines.pods`); the state must have been read, the other state never, and the last read must not list it.
6. **Requests to the surviving pods: 0 failures.** Scale-down, rollout, restart: every request of the run (from 3 s
   before the command to 4 s after the last removal) is answered `200`. `apps.stop` and `apps.remove` leave no
   surviving pod, so the sentence has nothing to apply to there; the answers are counted and reported.
7. **50 requests per second:** each of the 10 runs has its own 3-pod app and route (`https=False`), all deployed in one
   batch; the app under test gets 50 requests per second, alternating between the two ingress machines.
8. **Total under 12 minutes:** the sentence stands before "Negative control" and (11), so it is read as the 10 runs:
   from their first deploy to the end of the tenth. The time of (11) and the sum are reported too.
9. **(11), "5 of 5 times":** it stands in the clause about the app that ignores `SIGTERM`, which therefore runs 5
   times; the trapping app runs once. (The other reading, 5 runs of both, raises a count the sentence does not name.)
10. **(11), measurements:** "reports `draining` before its SIGTERM" = a pod list read that said `draining` was answered
    before the pod's `SIGTERM` line. "Its container is gone" = Docker's `destroy` (`die` reported too). The file is
    read by scaling back to 2: the new slot 1 pod mounts the retained volume and logs the file at its start. "No
    request after that line's time was answered by that pod" = no request sent after that time was answered by it, and
    none arrived at it after that time.
11. **Controls.** `kill-at-20.patch` (the grace given to Docker is at most 20 s): the five runs of the second image
    must fail the lower bound. `sigkill-at-once.patch` (`t=0&signal=SIGKILL`): the trapping case of (11) must leave
    no `sigterm` line.

## Judged lines

For each of the 10 runs and each stopped pod: S1 (`SIGTERM` after the last request, at least one request before, none
after), S2 (first image: exited within 5 s; ends by itself with status 0), S3 (state read, then gone), S4 (second
image: 30.0 to 32 s), S6 (no failed request, scale, rollout, restart). Also judged, from the specification: S5 (every
request a stopped pod read before `SIGTERM` was answered `200`), S7 (container destroyed and pod gone from the list
within 40 s of leaving traffic). S8: the total. P11: the five sentences of point (11).

Observed and reported but not judged: the pod's own lookup of `<app>.internal` at `SIGTERM` (whether it still lists
its own address), requests under `apps.stop` and `apps.remove`.

Not covered: a machine drain (not one of the five causes), "there are no lifecycle hooks".

## Load and lock

The counted run is timed: it holds `~/nca123/locks/timed.lock` and starts at a 1-minute load below 8 (`run.sh`).

## Round of 2026-12-23: what changes before the counted run

Product: `backlog/1.2.2` at `b1995a73` (with PR #673), built by `record.yml` on a GitHub-hosted runner. The readings,
the judged lines S1 to S8 and P11 and every bound stay. Changes to the check, each with its reason:

1. Where it runs: a runner (the laptop is taken by other timed work and short of disk). Cluster prefix `nca-pp-t3`,
   subnet `172.31.112.0/24`. The runner's AppArmor profile for `wg` is removed first, so that the overlay comes up.
2. `enroll.sh` no longer mounts a tmpfs on the machines' `/var/lib/nca`: the runner's own disk is the setting. It
   now also stops with exit 97 when the daemon's log says `wg could not configure`.
3. `check.py`: line S9 (reported, not judged) counts for every run and every run of (11) the requests any pod of the
   app read, stopped, surviving or new, whose answer never reached the client, and those answered by another pod.
   `tables.py` adds them up per stop cause.
4. `run.sh`: a sample of the host's dirty pages and I/O pressure every 0.5 s while the check runs (`io.txt`, reported
   only), and the machines' `docker` and `containerd` journals after it (they were fetched by hand before).
5. `enroll.sh` waits for 3 voters too, not only for 3 active machines (the shake-out printed 1 voter, read before the
   two promotions, which its daemon log shows 3 to 5 s before the check started).

The ten runs and point (11) are separate dispatches, each on its own runner and fresh cluster, and each control is
one too. "Total under 12 minutes" is judged on the ten runs, as before (reading 8).
