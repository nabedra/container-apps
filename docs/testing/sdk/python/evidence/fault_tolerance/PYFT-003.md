# PYFT-003 Resends of a write keep its key

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/fault_tolerance.csv)

## Code and performance review

- Verdict: PASS
- Source: `transport.py#Transport.request`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Generates a UUID outside retry loop. On the wire fixture, each tested apply resend across endpoint failures used the same key. At most one extra unknown-outcome resend is allowed for one logical call. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540). Thirty-six runs replayed 12 write methods under all rotations of request-read close, unknown outcome and unavailable. Each set of resends retained the same key and identical method, path and body. Different calls all had different keys. The rebuilt per-attempt key wheel produced four distinct keys on one call and failed. [Scripted key counts](../laptop-2026-12-07/retry-observations.jsonl), [matched control](../laptop-2026-12-07/control-retry-new-key.txt).
- Verification (2026-12-07): Installed SDK issued 50 live jobs with unique fixture names and input env markers. The live harness issued `SIGKILL` to the active leader during two create attempts and reconfirmed quorum each time. It retained 50 unique run IDs, one per fixture job name. The same voter became leader again after each restart. [Live run and returned IDs](../laptop-2026-12-07/fault-live-observations.jsonl).
- Verification (2026-12-07): In the directed live rerun, the proxy held each of two successful leader responses, recorded the run ID, and broke the connection after the active leader was killed and a different voter elected. The SDK calls were pending when the signals were acknowledged and returned the original IDs after retry. All 50 jobs succeeded, and their actual run logs contained each marker 0–49 exactly once across 50 unique IDs. [Held-answer and marker witness](../laptop-2026-12-07/jobs-held-response-observations.jsonl).
- Outstanding: none
- Performance: All 36 logical scripted writes reused their own keys over retries and the altered build used four keys for one logical write. The full directed live run completed in 20.81 s under a 210 s cap.
