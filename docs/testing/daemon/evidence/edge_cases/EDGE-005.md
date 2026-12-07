# EDGE-005 Leaving the only voter refused

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: FAIL
- Source: [`machine_action` in admin.rs](../../../../../daemon/src/api/admin.rs#L2341), [`decide_after` in mod.rs](../../../../../daemon/src/cluster/mod.rs#L822), [`remove` in mod.rs](../../../../../daemon/src/raft/mod.rs#L960).
- Verification: Machine leave checks remaining voter feasibility and membership removal has a one-voter guard. The forced-workload path must still preserve live Raft quorum. Existing membership lifecycle exercises leave in a richer topology. [t1_cluster_lifecycle.rs](../../../../../daemon/tests/t1_cluster_lifecycle.rs). [Hosted daemon core run](https://github.com/nabedra/container-apps/actions/runs/47717957435). On one initialized machine with one voter and running workloads, the stock daemon accepted non-forced leave from its own Unix socket. The CLI returned 0, contradicting the required conflict. The harness also issued the forced request before comparing its recorded replies. That left the fixture unsuitable for the subsequent two-machine case. [Laptop run](../laptop-2026-12-07/edge-stock.jsonl).
- Performance: N/A. This is a refusal and no-state-change check.
- Outstanding: Restore the final-voter guard and rerun Unix and HTTPS force/nonforce cases, state/runtime equality, subsequent write and the altered-build control.

## Beta blocker run (2026-12-07)

- Verdict: PARTIAL_PASS
- Tested commit: `bb/admission` 4978cd6 (tester branch `bbt/admission`).
- Simulated cluster of 1 machine, 20 independent clusters (test ids 100 to 119, one app running): `leave` and `leave --force` through the Unix socket and through HTTPS, plus `DELETE /v1/machines/ID` with and without `?force=true`, all answer `conflict` ("the cluster would lose its last voter"); machine state, voter list, running container ids and `machine.left` count are equal before and after; a write right after succeeds. [Log](assets/EDGE-005/sim-run.log).
- Live 1-VM cluster ([mem5b.out](assets/EDGE-005/mem5b.out)): leave and leave `--force` through the socket (CLI exit 1) and HTTPS (409), and both DELETE forms, all `conflict`; machine record, voters, event count equal; a write after succeeds.
- Negative control: a build without the guard accepts the leave. [Log](assets/EDGE-005/negative-control-all.log).
- Missing criterion: the live 1-VM cluster's instance was in `Failed` state (fixture image issue), so container-id equality was shown only in the simulated runs.
- Product observation outside this record: on the 3-VM fixture I forced one of two voters out (`nca machine leave ID --force`); the remaining voter then reported `no leader` (503) and the cluster accepted no writes. [mem5.out](assets/EDGE-005/mem5.out).

## Final gap round (2026-12-07)

- Verdict: PASS
- Tested: `beta/launch-blockers` bbb164b (clone `bbt/gap-live`), debug build `cargo build --locked`. Host `uptime` at start: `19:13:00 up 1 day, 9:18, load average: 38.58, 15.62, 7.85` (laptop shared with other agents).
- Driver: [e005_live.sh](../../helpers/edge_cases/EDGE-005/e005_live.sh), run once on a fresh 1-machine cluster (m5) with the `solo` pod `Ready` (1 running container, `2aff0ab7f076`).
- Eight refused requests: `nca machine leave ID` and `--force` through the Unix socket (CLI exit 1), `POST /v1/machines/ID:leave` with `force` false and true over HTTPS (409), `DELETE /v1/machines/ID` with and without `?force=true` over HTTPS (409) and through the socket (409). Every answer is `conflict`: "machine ... is the only voter: the cluster would lose its last voter".
- Machine record (`active`, `ready`, voter), voter list, the running container id (`2aff0ab7f076`) and the event count (9 total, 0 `machine.left`) are equal before and after (`STATE IDENTICAL`); `nca secret set after-refusal` succeeds right after. [Live output](assets/EDGE-005/final-gap-live.out).
- Closes the gap of the earlier run (the live instance was `Failed`, container-id equality shown only in simulation). The 20-seed simulated run and the negative control are those of the earlier section (4978cd6); the simulated run was not repeated at bbb164b.
