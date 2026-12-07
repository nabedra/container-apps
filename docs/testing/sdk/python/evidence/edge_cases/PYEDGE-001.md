# PYEDGE-001

## Code and performance review

- Verdict: UNVERIFIED
- Source: `transport.py#Transport.close/request/stream and handles.py#Watch`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Transport now tracks active stream sockets, interrupts their blocked reads and forbids new connections after disconnect. Hosted wire passed two active streams, three post-disconnect calls, a repeated disconnect and no new server requests. [45d2a75 wire](https://github.com/nabedra/container-apps/actions/runs/47720770054/job/146307668260).
- Outstanding: Forty public calls and audit, active watch/log follow with two-second socket cleanup, reconnect mutation.
- Performance: The two blocked streams and post-disconnect calls completed before the scripted 2 s bound. The required live ss and 40-call precondition remain.
