# PYFT-010 Watch raises on a trimmed cursor

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/fault_tolerance.csv)

## Code and performance review

- Verdict: PASS
- Source: `handles.py#Watch.__next__ and EventCollection.list; errors.py#error_from_response`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Twenty scripted iterations passed immediate sync/async/list failures from below floor and sync reconnect failure after the floor moved while a watch was open. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Verification (2026-12-07): Twenty installed-wheel runs checked exact `NotFoundError` cursor text for initial sync and async watches and `events.list`. Both watch forms yielded cursor 11, then raised on reconnect after the reply was cut and the retention floor advanced. The rebuilt reset-to-newest control continued from the later event and failed all 20 checks. [Per-run route and timing traces](../laptop-2026-12-07/final-wire-observations.jsonl), [matched control](../laptop-2026-12-07/control-watch-skips-trim.txt).
- Outstanding: none
- Performance: All initial below-floor watches failed inside 2 s. The full five-case installed HTTPS race and platform subset took 21.71 s under a 90 s cap.
