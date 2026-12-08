# Final gap round harness (2026-12-07)

`daemon/tests/review_gap_sim.rs` drives the in-process cluster (real Raft nodes, fake Docker) for CON-009, CON-014,
CON-019, COR-019, COR-101, FT-029, IDM-013 and RES-008. The harness has no seed input: a "seed" is a fresh cluster with
real timing and a per-seed `Rng` for the injected delays. Run one test at a time:

    cargo test --locked --test review_gap_sim -- --ignored --exact <name> --nocapture --test-threads 1

Names: `con009_delete_race`, `con014_start_failure_stale`, `con019_dup_and_leader_change`, `cor019_leave_seeds`,
`cor101_seeds`, `ft029_seeds`, `idm013_seeds`, `idm013_expired`, `res008_stale_and_committed`.
Env: `SEEDS`, `PAR` (clusters in parallel), `SEED_FROM`.

The December 8 revisions run COR-101 with 20 concurrent clusters. CON-009 uses
seeds 0–49 for the no-hook rollout race, forces a leader change in seed 45, and
adds seed 50 for the drain hook. `SEEDS` is the exclusive upper seed number.
The [CON-009 evidence](../../../evidence/concurrency/CON-009.md) and
[COR-101 evidence](../../../evidence/correctness/COR-101.md) give the tested
revisions, exact commands and control results.

`negative-controls.patch` holds the five product mutations used for the negative controls. They were applied together in a
separate, discarded worktree (never committed): COR-019 (no drain stop), IDM-013 (a second fail overwrites), RES-008
(`apply(Allocate)` no longer checks the quota), CON-009 (`apply(Allocate)` accepts a stale generation), FT-029 (an attempt
on an unreachable machine is recorded `failed`).
