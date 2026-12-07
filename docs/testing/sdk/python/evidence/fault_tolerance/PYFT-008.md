# PYFT-008

## Code and performance review

- Verdict: PASS
- Source: `handles.py#PodInstance.logs and transport.py#_lines`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: One clean fixture follow yielded its single record and ended. One Content-Length cut yielded the first complete line then raised TransportError after the repair. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Verification (2026-12-07): A new baseline test found that a cut without a terminating chunk could appear to end normally. With the repaired wheel, each installed CPython 3.11–3.14 yielded every line in 20 clean follows, including valid trailers, and raised `TransportError` in 20 cut follows. In a live three-voter run, a log producer using 100 ms pacing and 10 s stop grace yielded last sequence 27 in both the SDK and Docker, and the stream ended normally. WSL `ss` confirmed its established TCP stream disappeared after a separate break at line 10. Explicit close also released the scripted peer. [Baseline](../laptop-2026-12-07/follow-before.txt), [fixed wheel identity](../laptop-2026-12-07/chunk-fixed-artifacts.txt), [fixed HTTPS cases](../laptop-2026-12-07/stream-3.14-observations.jsonl), [live stop and socket](../laptop-2026-12-07/live-break-observations.jsonl).
- Outstanding: none
- Performance: Live stop completed in 1.422 s within the grace-plus-10 s bound. The stream socket closed within 47 ms of breaking the loop, within the 2 s bound.
