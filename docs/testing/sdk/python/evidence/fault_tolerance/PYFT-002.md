# PYFT-002

## Code and performance review

- Verdict: UNVERIFIED
- Source: `transport.py#Transport._new_conn/_exchange`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: At 0118c99, eight real drip cases passed on one and three HTTPS endpoints for four SDK calls. The new follow-up adds one absolute deadline through nonnumeric resolution (bounded daemon-workers), per-address connect, TLS, writes and body. Verified math and retry provenance still require the complete fault grid. [First deadline wire data](https://github.com/nabedra/container-apps/actions/runs/47721439398/job/146309769816).
- Outstanding: All six faults across the 48 full-timeout cases, including blackhole, watchdog limits and deliberate per-read-only mutation.
- Performance: The mandatory one- and three-endpoint limits are still unverified across all 48 cases. The short drip cases use a 0.25 s budget and bytes every 0.06 s.
