# EDGE-016 Deleting a referenced resource refused

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: FAIL
- Source: [`delete_resource` in blueprint.rs](../../../../../daemon/src/state/blueprint.rs#L926), [`delete_secret` in blueprint.rs](../../../../../daemon/src/state/blueprint.rs#L1029), [`apps_referencing` in blueprint.rs](../../../../../daemon/src/state/blueprint.rs#L996).
- Verification: Delete paths consider references against committed specifications. Replica count changes do not inherently remove the referring pod declaration. T7 covers protected secret and pod paths. [t7_auth_and_secrets.rs](../../../../../daemon/tests/t7_auth_and_secrets.rs). [Hosted daemon core run](https://github.com/nabedra/container-apps/actions/runs/47717957435).
- Performance: N/A. The requirement concerns retained references and workload state.
- Verification (2026-12-07 final core follow-up): A committed zero-replica pod still mounted the fixture volume. Direct DELETE on that volume returned 200 with a new revision where conflict was required. Measured scope 0.084 s. Other resource references, SDK and CLI paths, running workloads and negative control. [Saved local witness](../laptop-followup/core-salvaged-EDGE-016-attempt-1.ndjson)
- Outstanding: Exercise every dependency in both active and zero-replica states and after removing the referrer, including live secret rotation and restart control.

## Beta blocker run (2026-12-07)

- Verdict: PARTIAL_PASS
- Tested commit: `bb/admission` 4978cd6 (tester branch `bbt/admission`).
- Harness: test `edge016_delete_referenced`. [Run log](assets/EDGE-016/sim-run.log).
- Simulated 3 voters, app with a secret, volume, private registry (image host), cell (pod scaled to 0), `depends_on`, route and connection: 7 DELETEs each answer `conflict` naming the referrer, both with instances running and with the pods scaled to 0; state and running container ids are unchanged. Deleting the referrers first (route, connection, pods, volume, cell, registry, secret, app, secret) then succeeds for every step. The zero-replica volume case from the earlier counterexample now answers `conflict`.
- Live CLI: `nca secret delete livesec` on a secret in use exits 1; after `nca pod restart` the new container still reads the value. [Log](assets/EDGE-016/live-cli.log).
- Negative control: a build without the reference check deletes the secret in use. [Log](assets/EDGE-016/negative-control-all.log).
- Missing criteria: SDK `delete` methods and the CLI delete commands for resources other than secrets.

## Final gap round (2026-12-07)

- Verdict: PASS
- Tested: `beta/launch-blockers` bbb164b (clone `bbt/gap-live`), debug build `cargo build --locked`. Host `uptime` at start: `19:13:00 up 1 day, 9:18, load average: 38.58, 15.62, 7.85`.
- Driver: [edge016_live.py](../../helpers/edge_cases/EDGE-016/edge016_live.py), run once on live cluster A. App `web` (secret `apitoken` as env, pods `fe` and `be` running, `regpod` using registry `reg`, `cellpod` placed in cell `edge`, volume `data` mounted by `be`, route `r1`, `depends_on` fe to be) plus app `api` with connection `c-api-fe`; registry `reg` uses secret `regpw`.
- Refusals, 2 rounds (pods running, then `fe` and `be` scaled to 0): every delete answers `conflict` naming the referrer, through the CLI (exit 1) and through the SDK (`ConflictError`): secret `apitoken` (names app and pods), secret `regpw` ("used by registry reg"), volume `web/data` (pod be), registry `reg` (pod regpod), cell `edge` (pod cellpod); pod `be` (depends_on of fe) and pod `fe` (route r1, connection c-api-fe) through the SDK (`app.pods.delete`; the CLI has no pod delete command). State (blueprint, events, secrets) and every machine's container ids are unchanged after each round.
- Referrers first, then the referenced resources, alternating CLI and SDK: route (CLI), connection (SDK), pods fe, be (SDK), volume (CLI), pods regpod, cellpod (SDK), cell (SDK), registry (CLI), secret `regpw` (SDK), app `web` (CLI), secret `apitoken` (SDK): all 12 succeed. [Rows](assets/EDGE-016/final-gap-live.jsonl).
- The simulated run, the live secret/restart check and the negative control are those of the earlier section (4978cd6).
