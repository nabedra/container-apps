# PYEDGE-012

## Code and performance review

- Verdict: PASS
- Source: `handles.py#Watch.__next__/__anext__ and status.py#Event.from_dict`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The 0118c99 HTTPS test passed exact ordered bytes for all 100 events on sync watch, async watch and events.list. It includes 20 unknown types from five classes and blank keepalives. Both watchers cut and resumed with request cursor 50 and ended with delivered cursor 100. The EventType.ALL filtering mutation failed before delivering the 100 expected events. [Positive and negative controls](https://github.com/nabedra/container-apps/actions/runs/47721439398/job/146309769816), [repeat](https://github.com/nabedra/container-apps/actions/runs/47722653977/job/146313647332).
- Outstanding: none
- Performance: No separate performance obligation.
