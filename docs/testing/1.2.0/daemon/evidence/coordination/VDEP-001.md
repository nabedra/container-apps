# VDEP-001 bootstrap, invites, versions and failover

Build under test: `nca 1.2.0` Linux x86-64 release binary, SHA-256 `1170c46df4c6724979154f4522f9a6384de7c53dc5f516784ac677060cb84153` (`release/1.2.0` at `2e95890a`). The 1.1 peer is the 1.1.0 release build, SHA-256 `93473f948270800860438c69840cbc844707b45c33c290805c5b3d830b59721f`. Every clause below was observed on the candidate in one fixture, cluster `257eb3d1-d85e-4bb4-a95b-c8f306ee7655`, prefix `nca-p001`, subnet `172.31.201.0/24`. An earlier note on this record described a run of an older build (`9b8f5b2`); it is replaced by this one.

## Topology and how it was run

Debian systemd containers with an inner Docker, from the shared fixture [live.sh](../../helpers/shared/live.sh): m1, m2, m4 are controllers, m3 is a worker. Three more machines were added for the invite work and removed afterwards: m5 runs the 1.1.0 binary, m6 and m7 run the candidate and stay uninitialised until the controls.

```bash
export NCA_BIN=$HOME/nca120p/bin/nca-1.2.0 LIVE_PREFIX=nca-p001 LIVE_SUBNET_PREFIX=172.31.201
bash docs/testing/1.2.0/daemon/helpers/coordination/VDEP-001/run.sh \
     prepare enroll declare failover killfailover versions invites final recheck
bash docs/testing/1.2.0/daemon/helpers/coordination/VDEP-001/run.sh cleanup
```

Stages: `enroll` (own enrollment with traces), `declare` (two apps), `failover` (the existing [failover.sh](../../helpers/coordination/VDEP-001/failover.sh) and [versions.py](../../helpers/coordination/VDEP-001/versions.py), unchanged, with a 0.5 s membership sampler around them), `killfailover` (a second leader loss with SIGKILL), `versions` (socket, TLS and peer listener), `invites` (expired, replayed, wrong role, join versions, 1.1 peer, controls). There are no seeds. Join tokens and API keys live outside the repository and every committed file passed through [redact.py](../../helpers/coordination/VDEP-001/redact.py); a search of the assets for token bearers and keys found none.

For every rejection, [common.sh](../../helpers/coordination/VDEP-001/common.sh) `snap` captured, on each of m1, m2 and m4: `nca cluster status`, `nca machines`, `nca token list`, `nca apps`, `nca app get` of every app, and the invite rows of the replicated state (`sqlite3 -readonly` on `state.db`: id, role, expiry, uses_left). It also read the same four resources through each controller's TLS listener ([snapshot.py](../../helpers/coordination/VDEP-001/snapshot.py)) and the worker's local status. A snapshot is taken before the first rejection of a group and after each rejection; [snapshot_join.py](../../helpers/coordination/VDEP-001/snapshot_join.py) compares neighbours (cluster ID, voters, leader, machine rows, invite ids, scopes, expiry and remaining uses, app declarations; `last_seen` and resource figures are dropped). Raw results: [assets/VDEP-001/run/](assets/VDEP-001/run/) (`results.txt` is the pass/fail log, `run.log` the timeline).

Two earlier complete passes of the same flow found mistakes in my own comparison code, not in the product (the member comparison included the Raft role that changes at an election; the expired invites had dropped out of the token inventory; see below). This is the third pass. In it one comparison, `expired-before` to `expired-pre`, was reported as changed because the worker's cached leader hint (`nca status` on m3) had not yet caught up with an election; I removed the leader hint from the worker comparison and re-evaluated every stored comparison offline from the stored snapshots (`recheck.txt`: 25 comparisons, all unchanged). `results.txt` keeps the original FAIL line and the recheck PASS line.

## Observed per clause

**One init creates one voter.** `nca init` on m1: one voter (`0000000000000001`), leader m1, machine count 1 ([membership-trace.txt](assets/VDEP-001/run/membership-trace.txt), `init.json`).

**Joins through leader and follower, exactly three voters and one worker, one cluster ID.** m2 joined as controller and m3 as worker through the leader m1, m4 as controller through m2. The leader keeps one voter until the fourth machine registers, so m2 was a learner (it relays a join to the leader) when m4 joined through it; with m4 the voters became `1,2,4`. After enrollment m1, m2 and m4 report the same ID, voters `0000000000000001,0000000000000002,0000000000000004`, four machines, one worker (m3, local status: member, not voter, same cluster ID). Later joins went through the voting follower m2 (worker control, replays, expired controller invite) and the leader m1 (controller control). The join of a worker through a voting follower and of a controller through the leader is in the controls below.

**Only the intended role and use count (invites).** All against the candidate, joiner m6 unless noted, leader m1 and voting follower m2 (names in the asset files):

| Case | Observed | Refusal | Before/after |
|---|---|---|---|
| expired worker invite via leader (`--expires-in 40s`, tried after the expiry) | `join token expired`, exit 1 | `attempt-expired-worker-via-leader.txt` | unchanged |
| expired controller invite via follower | `join token expired` | `attempt-expired-controller-via-follower.txt` | unchanged |
| replay of the used-up m2 controller invite via leader | `join token has no uses left` | `attempt-replay-m2-controller-via-leader.txt` | unchanged |
| replay of the m3 worker invite via follower | same | `attempt-replay-m3-worker-via-follower.txt` | unchanged |
| replay of the m4 controller invite via follower | same | `attempt-replay-m4-controller-via-follower.txt` | unchanged |
| worker invite presented as controller (`expected_role`), via leader and via follower | 403 `join token does not allow the requested machine role` | `probes-join.jsonl` | unchanged |
| controller invite presented as worker, via follower and via leader | 403 same text | `probes-join.jsonl` | unchanged |
| admin, read and infrastructure API keys as join credential | 403 `only a join token may enrol a machine` | `probes-join.jsonl` | unchanged |
| malformed credential | 401 `malformed token` | `probes-join.jsonl` | unchanged |
| control: worker invite asking for role worker | passes the role check, stops at the empty CSR (400) | `probes-join.jsonl` | unchanged |

The wrong-role probes post the same body a joiner sends to `POST /v3/join` over TLS (the `nca join` CLI cannot ask for a role: the role comes from the invite), with an empty CSR, so a role that is accepted stops at the CSR and registers nothing. Every "unchanged" is a `compare-A-to-B.txt` file: cluster ID, voters, leader, machine rows, invite ids, scopes, remaining uses and every app declaration identical on m1, m2 and m4, read by CLI and by API.

Expiry: GET `/v3/tokens` (and `nca token list`) stops listing an invite once it has expired, so the CLI and API cannot show an expired invite's remaining uses. Its row stays in the replicated state: before the expiry the worker invite `ec092a117de1` and the controller invite `24f568c7bdb5` were listed with `uses_left` 1; after the expiry and after each refused join, the `state.db` rows read on m1, m2 and m4 still hold `uses_left` 1 (`snap-expired-before.json`, `snap-expired-pre.json`, `snap-after-expired-worker.json`, `snap-after-expired-controller.json`). That is a read of the database, not a product interface.

**1.1 peer.** m5 runs the 1.1.0 daemon, uninitialised. `nca join` on m5 with a correct unused controller invite via the follower, a correct unused worker invite via the leader and the same worker invite via the follower failed each time, exit 1, `incompatible_api: admin API v2 is retired; use v3` (a 1.1 joiner speaks `/v2`). Membership, remaining uses (worker invite 2, controller invite 1) and declarations were unchanged after each, and m5 stayed uninitialised (`peer-1.1-status.json`: version 1.1.0, `initialised: false`). The 1.1 daemon was not tested on the Raft side, because it cannot enter the cluster; incompatible daemon versions are rejected on the peer listener below.

**Control: the same unused invites succeed.** After the 1.1 and wrong-role attempts: m6 (1.2.0) joined as worker with worker invite `697b03d40d8a` (2 uses) through follower m2: exactly one worker added (`0000000000000005`), the invite went 2 to 1, declarations unchanged, voters unchanged (`compare-worker-control.txt`). m7 joined as controller with controller invite `60640dcaef4a` (1 use) through leader m1: exactly one controller added (learner `0000000000000006`), invite 1 to 0, voters still `1,2,4` (`compare-controller-control.txt`). Enrollment itself used three unused invites for the same two roles. The final state has six machines, three voters, two workers.

**Every listener rejects incompatible versions before applying changes.**
- Controller socket (m1, m2, m4): POST `/v2/deploy` and `/v3/deploy` with `X-NCA-API-Version` 2, 4 and `abc`: 18 answers `410 incompatible_api`; GET `/v3/cluster/status` with version 4: 410 on each; version 3 (control): 200 on each ([probes-socket.txt](assets/VDEP-001/run/probes-socket.txt)). `failover.sh` repeats the v2 probes and requires identical cluster status before and after.
- TLS listener (m1, m2, m4): `versions.py` (v2 and v3 deploy with version 2: six 410) and [versions_extra.py](../../helpers/coordination/VDEP-001/versions_extra.py) (GET `/v3/cluster/status`, GET `/v3/apps`, POST `/v3/deploy`, POST `/v3/machines:invite` with versions 1, 2, 4, `abc`: 48 refusals, three controls with version 3 served; status unchanged around the probes).
- Peer listener (7400 `/peer/v1`, with m1's machine certificate, against m2 and m4): ping with no daemon version header, 1.1.0, 1.3.0 and 2.0.0: 410 `incompatible_api` ("same major.minor required"); propose and raft with 1.1.0: 410; relayed `/peer/v1/admin/v2/deploy` and `/v3/deploy` with API version 2: 410. Controls with 1.2.0 reach their handlers: ping 200, propose 400 (`missing field command`), raft 503. 22 probes, 16 refused, 6 controls ([probes-peer.jsonl](assets/VDEP-001/run/probes-peer.jsonl)). The certificate is read from m1's database for the probe and deleted afterwards.
- Join endpoint: daemon version header 1.1.0 (via leader and via follower with a controller invite), no header, `daemon_version` 1.1.0 in the body, and API version 2: all 410 `incompatible_api` with a correct unused invite; remaining uses and membership unchanged after each (the `compare-*.txt` files from `after-role-control` to `after-join-version-5`); the invites were then used in the controls.
- Nothing changed: `compare-versions-before-to-versions-after.txt` (socket, TLS and peer probes together).

**Leader change preserves identity and voters; write through a surviving fixed endpoint; convergence within 60 s.**
- `failover.sh` (SIGTERM through `systemctl stop`): leader m1 stopped, a new leader (m4) visible through m2 about 3.3 s later, `nca deploy` of an app through m2 committed, restarted m1 read the app 3361 ms after the restart (limit 60 s). The sampler shows all three controllers answering with the same cluster ID, voters, leader and machine count 530 ms after the restart ([failover-convergence.json](assets/VDEP-001/run/failover-convergence.json), `failover-sampler.txt`, `failover.txt`).
- Added SIGKILL of the new leader m4 (the unit restarts on failure, so it was stopped right after the kill and held down): new leader m1 visible through m1 at 3333 ms, a deploy through m1 committed, restarted m4 read it 3203 ms after the restart command; all three agreed 1336 ms after m4 answered again ([kill-convergence.json](assets/VDEP-001/run/kill-convergence.json), `kill-failover.txt`). Cluster ID, voters and machines were identical before the kill and after the restart (`compare-pre-kill-to-post-kill.txt`: Raft roles are ignored there since they change at an election).
- The fixed endpoint was m2 in the first and m1 in the second; those survived.

## Observations that are not part of the criteria

- `nca init` writes one extra controller join token (id `tok_...`, 1 use, 10 minutes) for its own registration. It is not charged (`uses_left` stays 1) and not listed by `GET /v3/tokens`; its bearer is not returned to anyone, so no usable invite exists. It is visible in `state.db` (`tokens_db` in the snapshots).
- The worker's local `nca status` kept naming the killed leader m4 as `leader` for at least 30 s after leadership had moved to m1 (`snap-expired-before.json` against `snap-expired-pre.json`).

## Not met or not exercised

None of the clauses is unobserved. Limits of the evidence: expired invites' remaining uses are shown from `state.db`, not from a product listing; the 1.1 peer was tested through `nca join` only, and its Raft side was not exercised because it cannot enroll.

## Files

- Helpers: [run.sh](../../helpers/coordination/VDEP-001/run.sh), [common.sh](../../helpers/coordination/VDEP-001/common.sh), [snapshot.py](../../helpers/coordination/VDEP-001/snapshot.py), [snapshot_join.py](../../helpers/coordination/VDEP-001/snapshot_join.py), [peer_probe.py](../../helpers/coordination/VDEP-001/peer_probe.py), [versions_extra.py](../../helpers/coordination/VDEP-001/versions_extra.py), [convergence.py](../../helpers/coordination/VDEP-001/convergence.py), [redact.py](../../helpers/coordination/VDEP-001/redact.py); earlier [failover.sh](../../helpers/coordination/VDEP-001/failover.sh), [versions.py](../../helpers/coordination/VDEP-001/versions.py).
- Raw results: [assets/VDEP-001/run/](assets/VDEP-001/run/); `assets/VDEP-001/bootstrap.txt` is the output of the older build and is kept only as history.
