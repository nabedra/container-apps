# CON-019: readings and expectations, written before the first run

## The record

> CON-019 [invariant] Concurrent rotations: the last commit wins.
> SPEC: Rotations of the same secret (`secrets.rotate()`) sent at the same time through different machines each commit a version exactly one above the previous committed version: no two share a version and none is missing from the sequence. The stored value is the one with the highest version, and once the rotations stop every pod of a referencing app ends on the highest version within the 30 s stop grace plus 30 s per pod.
> PASS: In-process cluster: 3 voters and 2 other machines, 50 seeds (the final campaign runs all 50 with `NCA_FULL=1`, the pod half included), 4 clients rotating one secret 100 times each through different nodes, a referencing app without a persistent volume. Expected in every seed: versions contiguous, one per success, and every pod on the highest version within the bound. Live cluster: 3 machines, 2 clients times 20 rotations, same checks on value hashes. Evidence: commit, seeds, run log.

## What "version" is on 1.2 and where the check reads it

The product exposes a version number: `SecretInfo.version`, the answer of `PUT /v3/secrets/{name}` (SDK `cluster.secrets.set`), and the same field of `GET /v3/secrets/{name}`. For a `set` the daemon answers the version that its own log entry committed (`daemon/src/api/v2/secrets.rs:156-174`, `daemon/src/state/blueprint.rs`, `put_secret`), not one read afterwards, and a replay of the same `Idempotency-Key` answers the retained one. A pod reports no secret version. A pod's version is read as the SHA-256 of the variable inside its running container, matched to the `set` that sent that value and to the version that `set` answered.

## Readings

| # | The record | How it is run | Why |
| --- | --- | --- | --- |
| 1 | `secrets.rotate()` | `cluster.secrets.set(name, <new random value>)` | 1.2 removed `rotate` (release notes of 1.2.2; rows COR-215, SEC-022 and CON-018 of "Readings settled later") |
| 2 | "In-process cluster: 3 voters and 2 other machines" | a live cluster of 5 Docker machines: 3 controllers (the voters) and 2 workers | the in-process harness does not run on 1.2 |
| 3 | "through different nodes" (SPEC: "through different machines") | clients 1 to 3 each send to a controller of their own (the leader and both followers), client 4 to one of the three, drawn by the seed | `docs/api/v3.md`: "Any controller serves every call" and "a worker's TLS port, which answers every `/v3` route without reading a key" with `403`. So 3 machines, not 4, can take a rotation. The run sends one `set` to each worker with the SDK and one request without a key and without TLS verification, to observe what a worker answers |
| 4 | "a referencing app without a persistent volume" | one app per seed, `env={"C019_SECRET": Secret(name)}`, no volume, `scale=3`, `stop_timeout="30s"` (the record's stop grace), `busybox:stable` that exits at once on SIGTERM | the record names no number of replicas |
| 5 | "within the 30 s stop grace plus 30 s per pod" | 30 + 30 x 3 = 120 s, from the answer of the last `set` of the burst to the end of the first reading in which the condition below holds | "once the rotations stop" |
| 6 | "every pod ends on the highest version" | the API lists 3 pods, all ready and of the app's last generation, the app is `ready`, and the running containers of the app on all machines are exactly 3, each with that generation's label and the hash of the highest version's value; still so 10 s later, and `docker inspect` of those containers holds the same value | "ends on" |
| 7 | "The stored value is the one with the highest version" | after the pods are read: `get` through each controller answers the highest version, and a `set` of the highest version's value through each controller answers that same version and starts no generation (equal values are a no-op); the pods' value (6) is the one the store handed out | a secret value cannot be read through the API |
| 8 | "the final campaign runs all 50 with `NCA_FULL=1`, the pod half included" | all 50 seeds with the pod half, in one run | `NCA_FULL` belongs to the old in-process harness; nothing reads it |
| 9 | "Live cluster: 3 machines, 2 clients times 20 rotations, same checks" | a fresh cluster of 3 controllers, one seed (1001), the two clients on two different controllers drawn by the seed, every check of the seeds | |

## Choices a seed makes

Seeds 1 to 50 (`random.Random(19000 + seed)`): the controller of each client and, per client (`random.Random("<seed>-<client>")`), a start offset of 0 to 50 ms and a pause of 0 to 20 ms before each `set`. All clients are released by one barrier. Each seed has its own secret and app. Five seeds run at a time: the five deploy, wait until all are ready, and start their bursts together, so that a seed's pods converge while no later batch writes. One at a time the 50 seeds would take about two hours (a shake-out seed took 144 s), more than the 90 minutes the timing lock may be held. Live part: seed 1001. Shake-outs, uncounted: seeds 9001 and 9101 one at a time, then 9002 and 9003 together.

## Expected, in every seed

| # | Expected | Sentence |
| --- | --- | --- |
| E1 | 400 of 400 rotations succeed (live: 40 of 40) | "100 times each" |
| E2 | the successful versions are distinct and are exactly v0+1 to v0+400 (v0: the version before the burst) | "no two share a version and none is missing"; "versions contiguous, one per success" |
| E3 | a `set` sent after another had answered has a higher version | "each commit a version exactly one above the previous committed version" |
| E4 | the clients overlap: at some instant every client has a `set` in flight | "sent at the same time" |
| E5 | `get` through each controller answers the highest version; a `set` of that version's value through each answers it again and leaves the generation | "The stored value is the one with the highest version" |
| E6 | the condition of reading 6 holds within 120 s | "every pod on the highest version within the bound" |
| E7 | it still holds 10 s later, and `docker inspect` agrees | "ends on" |
| E8 | no secret value in any output file | evidence rule |

Measured and reported, not judged: the time to converge, the generations, the leader, the retries (a `503` or a broken connection is retried for up to 30 s and counted; the SDK's own attempts are counted), the load.

The judge is `analyze.py`. The counted parts have a bound in time: each runs under `~/nca123/locks/timed.lock` and starts when the 1 minute load is below 8, or after 30 minutes of waiting. The record names no negative control, and none is made.
