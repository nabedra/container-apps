# REC-010: expectations, fixed before the first run

Record (frozen): a machine record committed by a join that never became joined is never eligible and never promoted;
`cluster.machines.remove(id, force=True)` removes it; the record disappears from `nca machines`; its address block becomes
free and is given to a later joiner; a joiner that returns with that `install_id` is not admitted under the removed identity;
without the forced removal the record and its block stay held, whatever the time.
PASS: simulated cluster, 3 voters, 30 seeds: a joiner killed after its record commits and before its first peer call, kept
down; `machines.remove(id, force=True)` on its id. Expected: the record gone, a new joiner given its former block, zero
placements on it before removal. Live cluster: the same once with machine 3. Evidence: commit hash, seeds, run log.

## Reading (README tables and `docs/testing/1.2.2-backlog/README.md`)

| The record says | Read here as | Covered by a table |
|---|---|---|
| `cluster.machines.remove(id, force=True)` | the same call in the 1.2.2 SDK (`_machines.py` `remove(machine_id, *, force=False)`), `DELETE /v3/machines/{id}?force=true` | yes, unchanged |
| `nca machines` | `nca machines` (`GET /v3/machines`) | yes, unchanged |
| simulated cluster, 3 voters, 30 seeds, a fake runtime | the live cluster of `INPROCESS.md`: 3 controllers (voters), the seeds drive the choices; "placements" are read from the committed `allocation` table of all three controllers, and from the API | the in-process rule, not a README table |
| a joiner "killed after its record commits, before its first peer call, kept down" | seeds: a registration (`POST /v3/join`, controller token, valid certificate request, fresh install id) that was answered 200 and whose client never makes a peer call and has no daemon at its address; live: machine 3's real `nca join` whose answer is cut after the commit, its daemon killed with SIGKILL and its unit stopped | no table covers it |
| "its address block" | the pod-network block (`100.64.n.0/24`) the join answer names and `machine.block` of `state.db` stores; the admin API does not show it | no table covers it; read from the join answer and from `state.db` |
| "eligible" / "promoted" | `MachineRecord::eligible()` and the voter task's `Promote`/`AddLearner`; observed as: no allocation on the record, the voters unchanged, no learner | no table covers it |
| machine "3" | the fleet's container `m3`; its machine id in the cluster is whatever the cluster assigns | no table covers it |
| usage, prices, costs | not part of this record | n/a |

## Fixed before the run

Topology: fleet of 4 idle machines (`up.sh`), `m1` init, `m2` and `m4` join as controllers, `m3` idle. Wait until 3 machines are
`active`, 3 voters and a quorum. Binary `nca-d5f7f1a8` (sha256 starts `db38ee04`), by path. Seeds 1..30, `random.Random(seed)`.

Per seed (S-number = the sentence it observes; every line below is one recorded check, true or false):

- S1 (record committed, never joined). Each registration of the seed (the joiner J and 0 to 4 fillers) is answered HTTP 200
  with a machine id and a block. Within 10 s the `machine` table of each of the 3 controllers holds the row with `joined = 0`,
  the answered block and the install id, and `GET /v3/machines` of each controller lists it with state `joining`.
- S2 (never eligible, never promoted, zero placements before removal). After one or two scale changes of the app `rec010` made
  while J exists (scales drawn from 2..10, each reached as exactly that many committed allocations within 30 s) and the seed's
  hold time (1.0 to 4.0 s): the `allocation` table of each controller holds 0 rows for J and for every filler; J's API
  record is `joining` with allocated cpu 0; the voters are the 3 of the start and no machine has `raft_role` learner; J's row is
  still `joined = 0` with its block.
- S3 (forced removal). `machines.remove(J, force=True)` of the SDK, through a controller drawn by the seed, returns `None`
  without an error. Within 10 s `GET /v3/machines` of each of the 3 controllers lacks J; `GET /v3/machines/{id}` is 404 on each;
  `nca machines` on that controller lacks J; the `machine` row is gone and `removed_machine` holds (id, install id) on each
  controller; the fillers are untouched. After the seed's cleanup (forced removal of the later joiner and the fillers) the set of
  blocks held equals the set held at the start of the seed.
- S4 (block freed and given to a later joiner). A new joiner registered after the removal (through a drawn controller) is
  answered the block J had, and a machine id that is new (not J's, not any id of the cluster before the seed). All blocks held
  are distinct at every look.
- S5 (no admission under the removed identity). `POST /v3/join` with J's install id and a valid token (same certificate
  request; and with a new key) is not answered 200 (the daemon source says `410 gone`), creates no row (same number of machines,
  no row with that install id); J's own certificate on `GET /peer/v1/ping` is not answered 200 and J's id does not reappear
  in `machine`.
- S6 (without removal, held). The record H, registered once before the seeds and never removed, is at every seed's end and at
  the end of the whole run (about the duration of the run) in `machine` with `joined = 0`, with the block it was given,
  listed `joining`, with no allocation; no joiner of any seed was given H's block.
- Global: the voters are the same 3 at every look; the run's `machine.joined` events (read from `nca events`) name only m1, m2, m4
  and, in the live phase, the new record of machine 3 (never J, a filler, a later joiner or H); there is one `machine.left`
  event for each forced removal the run made (seeds, machine 3's record, H) and no other.
- S6, idle part: after the seeds and the live phase the run waits 600 s with nothing removed and looks at H once a minute
  (record in `machine` with `joined = 0` and its block, listed `joining`, no allocation, the same 3 voters). Every look must hold.
  H's age at the last look is reported; "whatever the time" is observed for that long and no longer. H is then removed by force
  (its block is free again) and the cluster is cleaned.

Live phase, machine 3 (S8), once, after the seeds, same sentences:

- m3 `nca join`s through a relaying proxy (as in SEC-005): the controller answers 200 and commits, the answer is not delivered;
  m3's daemon is then killed (SIGKILL) and its unit stopped. Exactly one new record exists, `joined = 0`, on all 3 controllers; m3
  has no `nca` process and no `nca` container.
- A scale change of `rec010` while it exists and a hold of 75 s after the cut: 0 allocations on its record on each controller;
  record `joining`, allocated cpu 0; voters unchanged; no learner.
  At the end of the hold m3 is still down (unit inactive, no `nca` process, no `nca` container).
- `machines.remove(id, force=True)` through `m4` returns `None`; the record is gone from the lists, `nca machines` and `machine`.
- m3 returns: its daemon is started and `nca join` with a fresh controller token and the install id it persisted is refused
  (exit non-zero) and no record is created.
- m3 is purged and installed again (a new install id) and joins with a fresh token: the new record has a new id and the block of the removed record,
  is `joined = 1` and `active`.

Negative control (`never-joined-is-kept-and-eligible.patch`, built on `d5f7f1a8`): a forced removal ignores a record that is not
joined; a record that is not joined counts as eligible; the leader's liveness view no longer gates placement. The same
`check.py` runs once unchanged. Expected failures: S3 (record not gone), S4 (block not given again), S5 (the install id is not
in `removed_machine`, so the rejoin is answered 200 or a conflict about the retry, and a record exists), S2 (placements on
never-joined records, promotion attempts). The harness does not stop at a failing check.

Out of scope, said once: `usage.query`, `usage.costs`, prices and price sheets (release 1.2.3 replaces them; the record does not
name them). "Whatever the time" is observed for the length of the run only (S6 states the seconds).

Bounds fixed: 10 s for a follower to show a commit; 30 s for an app to reach its scale in committed allocations; 75 s hold in the
live phase.
