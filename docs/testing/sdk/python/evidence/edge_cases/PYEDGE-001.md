# PYEDGE-001

## Code and performance review

- Verdict: FAIL
- Source: `transport.py#Transport.close/request/stream and handles.py#Watch`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The ordinary request path checks _closed. stream does not check it and active stream sockets are separate from _conn, so disconnect can leave streams live or permit stream creation. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Forty public calls and audit, active watch/log follow with two-second socket cleanup, reconnect mutation.
- Performance: Required stream termination and zero TCP within 2 s are unmeasured.
