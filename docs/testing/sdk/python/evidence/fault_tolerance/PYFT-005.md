# PYFT-005

## Code and performance review

- Verdict: PASS
- Source: `transport.py#Transport._exchange/_drop`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Idle socket preflight uses zero-wait select and discards a socket when the peer has signaled closure. Retains reuse on a currently healthy connection. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540). The installed three-endpoint session passed 20 restarts of the daemon used by the session and matched cluster IDs on the immediate next call. A single-endpoint diagnostic conducted before the full campaign observed ConnectionRefused immediately after one supervisor restart. [WSL trials](../laptop-2026-12-07/focused-expanded-observations.jsonl).
- Verification (2026-12-07): Installed HTTPS fixture completed 100 alternating reads and writes with 6 s pauses across clean closure, idle timeout and TCP reset. It raised zero exceptions and carried 50 distinct write keys. The rebuilt stale-connection control failed on the first write following the closed connection. [Scripted run and counts](../laptop-2026-12-07/idle-scripted-observations.jsonl), [matched control](../laptop-2026-12-07/control-idle-observations.jsonl).
- Outstanding: none
- Performance: Scripted run completed in 596.37 s. The next status call in all 20 real daemon-restart trials succeeded in 5.3–12.8 ms, within the 35 s bound.
