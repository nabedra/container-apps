# PYCOR-020

## Code and performance review

- Verdict: UNVERIFIED
- Source: `handles.py#Watch.__next__/__anext__ and EventCollection.list`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Watch runs blocking iteration in an executor for async callers and passes the cursor in the query. A hosted T8 watch is scheduled but no equal live sequence is established by its one-event assertion. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: 200-event live sync and async equivalence, subset filters, resume from item 100 and independent ticking.
- Performance: Async tick gaps ≤100 ms unverified.
