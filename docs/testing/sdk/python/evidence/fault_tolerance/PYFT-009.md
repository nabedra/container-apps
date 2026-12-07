# PYFT-009 Watch reconnects with no gap or repeat

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/fault_tolerance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: `handles.py#Watch.__next__/_backoff`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Reconnect sends last cursor after EOF or transport error, but client has no duplicate guard if a server replays a cursor. Backoff counts consecutive failures and stops after more than 30 failures. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: 300 live event sequence plus six reconnections, 60 scripted cut cases, all-refused attempt count and original-cursor mutation.
- Performance: Five-minute live observation, retry counts and exact stream reconnection bounds unmeasured.
