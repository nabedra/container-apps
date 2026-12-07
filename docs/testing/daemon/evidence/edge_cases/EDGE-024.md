# EDGE-024 Unsatisfiable volume resize refused

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: FAIL
- Source: [`child_action` in admin.rs](../../../../../daemon/src/api/admin.rs#L1788), [`resources_quantity` in alloc.rs](../../../../../daemon/src/state/alloc.rs#L13), [`host_path` in volumes.rs](../../../../../daemon/src/machine/volumes.rs#L40).
- Verification: Resize updates the spec and relies on local mounts and reservations for data. There is no live disk/contents comparison in the current core fixtures.
- Performance: The current disk capacity and occupied data thresholds have not been measured.
- Verification (2026-12-07 final core follow-up): With the fixture volume mounted by a Ready pod, the API admitted a 900 TiB resize and returned a new revision, beyond the laptop fixture disk. Measured scope 24.258 s. Measured free-space boundary, smaller-than-data refusal, marker and container identity after refusal, both scopes and a valid resize. [Saved local witness](../laptop-followup/core-salvaged-EDGE-024-attempt-1.ndjson)
- Outstanding: Try both invalid target sizes and the valid one at both scopes while running and scaled to zero. Verify persisted size, SHA and container identity.

## Beta blocker run (2026-12-07)

- Verdict: FAIL
- Tested commit: `bb/admission` 4978cd6 (tester branch `bbt/admission`).
- Driver: [stage_024.sh](../../helpers/edge_cases/ADMISSION/stage_024.sh), live fixture; volume 100Mi with 60 MiB random data (SHA-256 recorded), pod-scoped and app-scoped, running and scaled to 0; resize through `POST ...:resize` and through the conditional `PUT` that the SDK `volume.resize()` uses. [Logs](assets/EDGE-024/).
- FAIL, every refusal arm: resize to 50Mi (below the data held) is accepted by both routes in every scope, and a resize to free disk + 1 Gi (462189404160 bytes, free was 461115662336) is accepted by the `PUT` route in every scope and by `:resize` (the implementation compares against the machine's total disk minus reserve, not free space, so the target fits). The volume size changes and the revision advances. Data SHA-256 and container id are unchanged only because nothing shrinks it on disk.
- The `PUT` route used by the SDK has no fit check at all (only `:resize` calls the new check). Even a resize to 462 GB succeeded there.
- Valid resizes to 200Mi (`:resize`) and 300Mi (`PUT`) succeed.

### Retest on beta/launch-blockers 71bfb9f (2026-12-07)

- Verdict: PASS
- Live, pod-scoped and app-scoped volume (100Mi, 60 MiB random data) running, and pod-scoped scaled to 0: `:resize` and the conditional `PUT` to 50Mi (below data held) and to free disk + 1 Gi each answer 409 `conflict` naming the machine and the bytes; size stays 100Mi (300Mi in the scaled-to-0 pass), data SHA-256 and container id unchanged; resizes to 200Mi (`:resize`) and 300Mi (`PUT`) succeed. `nca blueprint plan` and `apply` with a 50Mi size also refuse `conflict`; the size is unchanged. [stage.out](assets/EDGE-024/retest/stage.out), [blueprint path](assets/EDGE-024/retest/blueprint-path.txt), [uptime](assets/EDGE-024/retest/uptime-live.txt).
- Negative control: the previous build (4978cd6) accepted the below-data size on every route; the first-run evidence above is that control.
- Not run: app `PUT` route separately (apply and volume PUT cover it).
