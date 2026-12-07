# PYEDGE-012

## Code and performance review

- Verdict: UNVERIFIED
- Source: `handles.py#Watch.__next__/__anext__ and status.py#Event.from_dict`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Unknown event strings pass through unchanged because parser does not whitelist EventType. Scripted trim case used both sync and async entry points. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: 100-event/20 unknown including Unicode and long type corpus for sync/async/list, resume after 50 and whitelist mutation.
- Performance: No separate performance obligation.
