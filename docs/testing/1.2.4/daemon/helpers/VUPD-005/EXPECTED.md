# VUPD-005: what is expected, fixed before the first run

Product: `release/1.2.4` at `12af2d56` with the test key. "A" is version 1.2.4, "B" 1.2.5. The served release B is the shared `~/nca127/rel/upd/release-B`; its binary's SHA-256 is "B" everywhere below.

## Readings given by the orchestrator

- (b) and (c) run on a cluster whose binary is A with `integration-faults` (`A-faults`), because the pause points exist only there; (a), (d), (e), (f) run on the plain A. "A" in the sentences of a scenario is the SHA-256 of the binary that cluster was installed with.
- (d), "within the first second of the new version's start": the new daemon's process is killed once, at most 1 s after the unit's new main PID appears. One kill only.
- "Exactly one `update.started` and one `update.finished`", "each machine has exactly one `update.machine_updated`": counted over the whole event log of the cluster.
- The request client runs on a host that is not killed and goes through an ingress machine that is not killed. A request every 100 ms (`--rate 10`).
- Control: a build that removes the installed file and creates it anew at the same path and writes the download there, without a file beside it and without the rename; run in scenario (a).
- A request answered 200 within 2 s counts as answered; `late_ms` is reported, not judged. The cluster comes up with `--manual`.

## Fixture

- Each scenario and the control: a fresh cluster of `m1`, `m2`, `m3` (controllers) and `m4` (worker) on `172.31.205.0/24`. Ingress machines: `m1` (init) and `m4`. Updates by hand only.
- App `web`, 2 pods, one route `web.test`, plain HTTP. Pods are placed by the scheduler; where they land is recorded, no placement is forced.
- Request client: a container on the cluster network, not on any machine, `GET http://172.31.205.14/` (ingress of `m4`, never killed) with `Host: web.test`, 10 a second, timeout 2 s, from 10 s before the start until 15 s after the update ended.
- Status polled every second by a client that fails over between the three controllers; all events read again from the start of the log after the update ended (that second read is the one counted).
- Source: the shared HTTPS source, every answer body limited to 2,000,000 bytes per second.
- The machine that moves first is the follower controller with the smallest machine id. The start is `cluster.updates.start()` at `m1`. After the kill the harness makes only read calls (status, machines, events, pods, `nca cluster status`, `nca version`), plus what the scenario itself needs: removing the pause files (b, c) and `docker start` (e).
- Load: before each start the 1-minute load average is below 8, or 30 minutes were waited.

## How each kill point is reached (`in_machine.sh`, `run.sh`)

| Scenario | How the kill lands | The kill counts as on its point only if |
|---|---|---|
| (a) | On the moving machine, `kill -9` of the unit's main PID once `.nca.new` has 8,000,000 bytes | The file has fewer bytes than B after the kill, and installed is still A |
| (b) | `pause-before-swap` made before the start; once `paused-before-swap` exists, record, `kill -9`, remove the pause files in the same command | At the kill: installed is A, `.nca.new` has B's SHA-256, `pending.json` names 1.2.5 |
| (c) | The same with `pause-before-restart` | At the kill: installed is B, the running daemon's executable is A |
| (d) | The moving machine polls the unit's main PID; when a new one appears and has executed the installed file, waits 0.2 s, `kill -9`. Once | The process was at most 1.0 s old, and its executable was the installed file, which is B |
| (e) | When `.nca.new` on the moving machine has 8,000,000 bytes: `docker kill` of the machine container; files copied out while it is stopped; `docker start` 30 s after the kill | The container was stopped, `.nca.new` has fewer bytes than B |
| (f) | When `.nca.new` on the moving controller has 8,000,000 bytes: the leader is read there, `kill -9` of the leader's daemon | The killed machine led at the kill and is not the moving one; the moving one's download ends after the kill (source log) |

A kill that missed its point by these conditions (it came too early or too late) is a fault of the harness: that scenario runs once more, and both runs are kept. A product that comes back wrong is not a harness fault, and neither is a condition that fails because the product's own files were not as they should be at that point.

`docker kill` in (e) ends the machine's processes; the host's kernel and its page cache go on, so this is not a power cut.

## Expected, sentence by sentence, in every scenario

1. **One complete binary.** The SHA-256 of `/usr/local/bin/nca` on the killed machine is A or B, exactly: right after the kill (while the machine is stopped, in (e)), when the new daemon process is up, and at the end on all 4 machines. Additionally, every content a 0.2 s sampler saw at the installed path of each machine is A or B.
2. **`nca version` runs:** exit status 0 and a version of 1.2.4 or 1.2.5, when the daemon is back.
3. **Active again within 2 minutes.** Counted from the kill (in (e) too, so the 30 s stop is inside; the time from `docker start` is reported beside it) to the later of: the first journal line that the daemon writes only after a controller answered it and its log caught up (`downloading the update`, `restarting on the new version` or `this machine runs the new version`; for the killed leader of (f), and for (d) if the new version had already confirmed before the kill and so writes none of those, `daemon started`), and the first status poll after the new process started that shows the machine `active`. At most 120 s.
4. **All 4 machines report B within 10 minutes of the start**, with no call after the kill: the first status poll in which all 4 rows are 1.2.5 is at most 600 s after the start call.
5. **The status ends `idle` with no target.**
6. **Events:** exactly 1 `update.started`, exactly 1 `update.finished`, and exactly 1 `update.machine_updated` for each of the 4 machines.
7. **The app kept answering:** 0 failed requests (not 200, error, or over 2 s).
8. (f) also: "Losing the leader during an update does not lose or repeat it": another controller leads after the kill, sentence 6 holds, and no machine downloads the binary again after it downloaded it whole (source log).

Reported beside these, not judged: `update.machine_failed` and `update.stopped` events, downloads per machine, daemon restarts per machine, poll errors, where the pods were.

## The control

Scenario (a) on `A-inplace` (release A plus `inplace.patch`). The check is the same code. Expected: after the kill the installed path holds a file whose SHA-256 is neither the plain A, nor `A-inplace`, nor B, and the check reports sentence 1 as false. The machine is watched for 150 s after the kill and the state at the end is recorded. If the installed file is A or B after the kill, the control failed: the check could not tell an in-place write from a swap.

## Added at the take-over, before the counted run

The first tester of this record was cut off. Its clone held outputs of (a), (d), (e) and (f); (b), (c) and the control had not run. None of those outputs is evidence: the check starts again from (a). The additions below were written after those outputs existed. They only add conditions; nothing above is changed.

9. **Runs one complete binary and rejoins** (specification: "comes back running one complete binary, the old or the new one, never a partial file, and rejoins the cluster"), in every scenario: the executable of the killed machine's daemon process (`/proc/<pid>/exe`), read when it is back, has the SHA-256 of A or B; at the end the daemon on each of the 4 machines runs B; and the last status poll lists the killed machine `active`, with raft role `leader` or `follower` if it is a controller.

A sentence is **not observed**, not true, when a record it rests on is missing: the installed-path SHA-256 at each point of the scenario, at least one sampler line for each of the 4 machines, and the end record of each of the 4 machines.

Reported, not judged: seconds each download took (source log), the largest gap between two requests sent, the moving machine's state at the kill in (f). A daemon start is counted by its `nca daemon started` line (each start also logs `daemon started machine=...`).

Second check: product `573ac3c5`; results under `run2`.
