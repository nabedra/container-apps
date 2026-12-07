# EDGE-003 Init or join on enrolled machine refused

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: FAIL
- Source: [`init` in mod.rs](../../../../../daemon/src/cluster/mod.rs#L259), [`join` in mod.rs](../../../../../daemon/src/cluster/mod.rs#L493), [`load_identity` in mod.rs](../../../../../daemon/src/cluster/mod.rs#L86).
- Verification: Init and join inspect existing enrollment before building a new identity. The same guard is used before the fresh local configuration is committed. T1 exercises repeated membership operations. [t1_cluster_lifecycle.rs](../../../../../daemon/tests/t1_cluster_lifecycle.rs). [Hosted daemon core run](https://github.com/nabedra/container-apps/actions/runs/47717957435).
- Performance: N/A. This is preservation of existing enrollment.
- Verification (2026-12-07 final core follow-up): Reinitializing the voter and joining the enrolled member again each exited 1 with conflict. Cluster information, config/TLS hashes and available join-token uses stayed unchanged. Neither diagnostic included its actual cluster name, followup-small. Measured scope 0.410 s. Other-cluster enrollment, restored state, in-flight workloads and negative control. [Saved local witness](../laptop-followup/core-salvaged-EDGE-003-attempt-1.ndjson)
- Outstanding: Run both clusters and all requested flags/token cases, compare file hashes, token use, machine id, running workloads and existing log.

## Beta blocker run (2026-12-07)

- Verdict: PARTIAL_PASS
- Tested commit: `bb/admission` 4978cd6 (tester branch `bbt/admission`).
- Driver: [s003.sh](../../helpers/edge_cases/ADMISSION/s003.sh), live fixture. Cluster A (machines m1, m2 after m3 was forced out and re-initialised as a separate 1-machine cluster B). [Output](assets/EDGE-003/mem3.out), [before](assets/EDGE-003/before3.txt), [after](assets/EDGE-003/after3.txt).
- `nca init` on m1 (voter), m2 (member) and on B's machine, `nca join` on m2 with a fresh A token and with a B token, on m1 with a B token and `--ingress`, and on B's machine with an A token: all exit 1 with a `conflict` whose message names the cluster (name and id). SHA-256 of `/etc/nca/config.json` and `/var/lib/nca/tls/*` on every machine, both clusters' ids, revisions, voters, machine ids, every token's `uses_left`, and running container ids are identical before and after.
- An earlier pass on the 3-machine cluster gave the same refusals with the cluster named ([mem.out](assets/EDGE-003/mem.out)).
- Missing criteria: restored-state machine, in-flight workload during the attempt on all machines, negative control (build without the initialised check), and the 3-VM plus 1-VM topology at once (A had 2 machines during the final pass).

## Final gap round (2026-12-07)

- Verdict: PASS
- Tested: `beta/launch-blockers` bbb164b (clone `bbt/gap-live`), debug build `cargo build --locked`. Live fixture `bbt-gap` (172.31.248.0/24): 5 Docker "VM" machines (1.5 CPU, 2 GB each), cluster A = m1 m2 m3 (3 voters) joined by m4 m5 for FT-036; driver scripts under [bbt_gap_fixture](../../helpers/shared/bbt_gap_fixture/). Host `uptime` at start: `19:25:31 up 1 day, 9:30, load average: 13.34, 14.51, 10.59`.
- Driver: [e003_live.sh](../../helpers/edge_cases/EDGE-003/e003_live.sh), run once. Topology at once: cluster A (m1 m2 m3, 3 voters, 3 running containers of app `w003` spread one per machine), cluster B (m5, 1 machine, running `solo` pod), and m4 holding RESTORED state (`nca init --restore` of a backup of A: cluster A's id and CA, fresh 1-voter group, restored blueprint running one container).
- 16 attempts, all exit 1 with `conflict` and a message naming the cluster (name and id): `nca init` on an A voter (also with `--pod-cidr`), on an A member, on B's machine, on the restored machine (also with `--restore FILE`); `nca join` with a fresh token of the machine's own cluster (A voter, A member, B, restored) and with a token of the other cluster (B token on m1 with `--ingress`, on m2, m3 and m4; A token on m5 and m4).
- Before and after, on all 5 machines: SHA-256 of `/etc/nca/config.json` and `/var/lib/nca/tls/*`, cluster id, cluster name, revision, voters, machine ids, every join token's `uses_left`, event count and the running container ids are identical (`STATE IDENTICAL before/after (all 5 machines)`). [Live output](assets/EDGE-003/final-gap-live.out).
- Negative control (separate worktree, discarded, never committed): a build without the already-initialised check (the daemon starts the enrolment API even though `local.db` holds an identity, and `cluster::init` has no enrolled test), installed on m5 (cluster B) with `nca init --name other`. It exits 0 and creates a new cluster `8f92c35c-...` while B was `d8ae4933-...`; the CA file hash changed (`9decd989` to `f9f895b1`). The cluster id comparison fails on the altered build. [Control output](assets/EDGE-003/final-gap-negative-control.out).
- Remaining: none. Note for the record: `cluster::join` returns the existing machine id when `MACHINE_ID` is present (cluster/mod.rs), the refusal for a join on an enrolled machine comes from `local_join` in api/admin.rs.
