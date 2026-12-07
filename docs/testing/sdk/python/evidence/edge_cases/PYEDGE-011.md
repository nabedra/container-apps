# PYEDGE-011

## Code and performance review

- Verdict: UNVERIFIED
- Source: `transport.py#_lines and MAX_LINE, handles.py#PodInstance.logs`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: NDJSON is iterated one line at a time; the patch identifies a truncated bounded stream. It still allocates up to MAX_LINE before rejecting a long unterminated line. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Live 512 MiB/100-byte ordered stream, scripted 16 KiB plus 64 MiB unbroken tests and all-at-once buffering mutation.
- Performance: Under 32 MiB live/40 MiB scripted and first line within 2 s unmeasured.
