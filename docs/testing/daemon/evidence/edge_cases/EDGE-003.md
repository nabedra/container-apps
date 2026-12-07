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
