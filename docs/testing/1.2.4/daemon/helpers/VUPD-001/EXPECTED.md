# VUPD-001: expectations fixed before the first run

Written and committed before any cluster of this check existed. `analyze.py` computes exactly what
is written here; `run.sh` drives the cluster. Product under test: `release/1.2.4` at `12af2d56`.

## Setup

- Release A (1.2.4) and B (1.2.5): builds of `12af2d56` with the test key, `~/nca127/rel/upd/`. B
  differs from A only in the version. Before the run `rel/upd/REF` names `12af2d56` and
  `reports/build-upd-12af2d56.log` ends with `exit 0`.
- 3 controllers and 2 workers (`m1` to `m5`), prefix `nca-u1`, subnet `172.31.201`, ingress on `m1`
  and `m2`. Brought up with `--manual` (`Updates(source=..., automatic=False)`), so that no daily
  check falls inside the run.
- App `web`, 4 pods, route `web.test` (plain HTTP). "Spread over the machines" means on at least 3
  different machines.
- Source speed: 2,000,000 bytes per second (`source.sh rate 2000000`), in the main run and in the
  control. A download then takes about 22 s, so that every machine's move is visible to a status
  poll of 1 s and many deploys fall inside the update. This makes the update longer, not easier.
- Route client: 20 requests a second to `https` ingress address of `m1` over plain HTTP, host
  `web.test`, timeout 2 s.
- Pod client: 20 requests a second from the network of `m1` to the address of the first `web` pod
  (lowest slot) that is not on `m1`, timeout 2 s.
- Deploy client: rotates over 5 apps of one pod (`--apps 5`), one deploy every 5 s. Its endpoint is
  the controller that is a follower when the update starts and has the lowest machine ID (it moves
  first).
- Status poll every 1 s (`timeline`), endpoints `m1`, `m2`, `m3` with failover; events `update.*`
  from the start of the cluster.
- The clients start 45 s before `cluster.updates.start()` and stop 30 s after the update is seen
  finished.
- Timed bounds: before the counted part wait until the 1-minute load is below 8 (every 30 s, up to
  30 minutes, then run anyway and say so). `uptime` recorded at its start and end.

## Definitions

- Window: from 2 s before the `start` call to 30 s after the `update.finished` event (to
  `start` + 600 s without one). Requests and deploys begun inside it are judged; failures outside
  are reported too.
- Move of a machine: it starts at the first `downloading the update` line of its journal and it is
  active on B at its `this machine runs the new version` line.
- A daemon is away from `nca daemon stopping` to `daemon started` in its journal.
- A request "answered 200" within 2 s counts as answered. `late_ms` is reported, not judged.

## Expectations, sentence by sentence

| Key | Holds only if |
|---|---|
| requests | In the window, each of the two request clients: 0 requests that were not answered 200 within 2 s, and at least 90 % of 20 requests per second of window sent |
| deploys | In the window at least 10 deploys; every one has `deploy_ok`, returned within 10,000 ms, `ready`, and ready within 60,000 ms of the call; none unfinished |
| all_on_b | A status poll with all 5 machines at 1.2.5 within 600 s of the `start` call; afterwards `nca version` says 1.2.5 and the binary's SHA-256 is B's on all 5 |
| one_controller | Each controller's daemon was away exactly once, the 3 intervals do not overlap, and no status poll shows two controllers `updating` |
| leader_last | The machine that led just before the `start` call started its move after both other controllers, and is the last controller with `update.machine_updated` |
| one_after_another | Taking the 5 moves in the order they start, each starts after the one before is active on B (journals); in every status poll that shows a machine `updating`, every machine whose move started earlier is at 1.2.5; both workers start after all 3 controllers are active on B |
| pods_untouched | 4 `web` pods before and after, each with the same pod id, machine, container ID and container start time |
| events | Exactly one `update.started`, one `update.machine_updated` for each of the 5 machines and one `update.finished`, in that order in the event stream; no `update.machine_failed` and no `update.stopped` up to `update.finished` |
| status_during | In every answered status poll from `update.started` to `update.finished`: target 1.2.5, state `updating`, 5 machine rows with version and state; each of the 5 machines is seen `updating` in at least one poll. Failed polls are counted and reported |
| status_after | After the update: version 1.2.5, state `idle`, target null, 5 machines at 1.2.5 `updated` |
| old_refused | A new machine container with binary A runs `nca join` with a fresh worker token: exit status not 0, its output contains `daemon version 1.2.4`, and the cluster still lists 5 machines |
| second_start | A second `cluster.updates.start()` answers `last_check.result` `up_to_date` with a message containing `up to date`, state `idle`, target null; the same holds for a following `nca update`; no daemon restarts (same process start time on all 5), no version or binary changes, the 4 `web` containers are the same |
| cli_status | After the update, `nca --json update status` on `m1` equals the SDK's `cluster.updates.status()` in every field (version, target, state, reason, automatic, source, last_check at/result/version/message, next_check, every machine's id, role, version, state, reason); times compared to 1 ms. The text of `nca update status` shows version 1.2.5, state `idle`, target `-`, the source, the last check's message and 5 machine rows with role, 1.2.5 and `updated` |

A `update.stopped` event with `machine_id` null after a `start` that started nothing is what
`docs/api/v3.md` describes; it is reported, not judged.

## Added at take-over, before this tester's run

The first tester was cut off after one main run that was never analysed into evidence, committed or
judged. The second tester had read that run's `main.log` (client summaries, events, pod list) when
it wrote this section, and had not opened its analysis. Every line below adds a condition or says
what a word above means; none loosens one. The run that counts is a new one, from the start.

| Key | Also holds only if, or means |
|---|---|
| setup (new) | Before the `start` call: 3 controllers and 2 workers, all 5 running 1.2.4 with the SHA-256 of the binary the run was given; 4 `web` pods, all ready, on at least 3 machines; the `start` call answers target 1.2.5 and `last_check.result` `update` |
| requests | Each client's first request begins before the `start` call and its last after `update.finished` |
| deploys | At least 90 % of one deploy per 5 s of window (and at least 10), every one a change (`created` or `updated`, never `unchanged`) with its own deployment id |
| deploy_endpoint (new) | The deploy client's endpoint is a controller that does not lead at the `start` call and moves first or second of the controllers (the reading fixed for this record; "has the lowest machine ID" above is how `run.sh` picks it). In the control run it is reported, not judged |
| status_during | A poll is "from `update.started` to `update.finished`" when it was sent at or after the first and answered at or before the second. Polls across an edge are listed, not judged |

## Control

Release A with `control.patch`: every follower controller is told to move at once (the wait in
`UpdateTask::advance` removed, and the refusal of a second controller in `go`,
`daemon/src/state/update.rs`, removed). Same version as A, same test key; release B unchanged; same
cluster, clients and source speed. The control is good when `analyze.py` reports `one_controller`
false, because two controllers are `updating` in the same poll or their daemon gaps overlap. The
other results of the control run are reported, not judged.

## Runs

One full run, one control run. A part is run again only once and only for a fault of this harness,
and the evidence says so.
