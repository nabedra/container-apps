# PYEDGE-001

## Code and performance review

- Verdict: UNVERIFIED
- Source: `transport.py#Transport.close/request/stream and handles.py#Watch`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: 45d2a75 interrupted two blocked streams on Ubuntu, but Windows Python 3.11–3.14 later failed on the exact two-second Future deadline. f69d662 uses nonblocking TLS reads and explicit cancellation checkpoints. The strengthened witness passed in Windows and macOS installed jobs and also required both TLS peers to report closure before two seconds; ordinary and new stream calls after disconnect sent no requests. [Before](https://github.com/nabedra/container-apps/actions/runs/47721439398/job/146309903007), [Windows target](https://github.com/nabedra/container-apps/actions/runs/47722653977/job/146313733690).
- Outstanding: Live 40 methods with a paginated list, zero socket audit events and ss state within 2 s, and the reconnect-after-close negative control.
- Performance: The two blocked streams and post-disconnect calls completed before the scripted 2 s bound. The required live ss and 40-call precondition remain.
