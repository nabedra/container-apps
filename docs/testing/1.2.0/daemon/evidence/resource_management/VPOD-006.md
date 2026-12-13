# VPOD-006 — Signal-relative graceful termination

**PASS on 2026-12-12.** The live WSL Docker fixture ran candidate `3afa569c0006c47ec0207fe65a8f78d97b1081666d797e6fc015a4fc6c5cc3a3` built from base commit `9b8f5b27d9ca80310ed6fdea6bd239395b627466` plus 1.2.0 workspace changes. The workload image digest was `sha256:0f6686ddd2ccdb042d2b5b15f1cc6f015b2fdf5dc159fcccd9d4ad9d70904898`. The main cases used m1, m2 and m3 for workloads, m1 and m2 for ingress, and m1, m2 and m4 for Raft. Both drain cases evacuated a temporary m5 worker.

| Termination cause | 5-minute timeout, Docker exit after SIGTERM | 5-minute timeout, reservation released by | 10-second timeout, SIGKILL after SIGTERM |
|---|---:|---:|---:|
| Explicit stop | 46.081 s | 47.348 s | 10.061 s |
| Scale-down | 45.269 s | 45.899 s | 10.017 s |
| Rollout retirement | 45.822 s | 46.788 s | 10.016 s |
| Restart | 45.999 s | 47.232 s | 10.023 s |
| Removal | 46.382 s | 48.534 s | 10.203 s |
| Machine drain | 45.657 s | 46.569 s | 10.034 s |

Both ingress listeners served the selected pods before termination. The committed withdrawal preceded SIGTERM for all 13 matrix trials, which included 6,751 requests. No request initiated or first received after SIGTERM reached its terminated pod. All cooperative processes wrote the cleanup marker and exited with code 0. Docker recorded SIGKILL and exit code 137 for every non-cooperative process. A raw explicit-stop declaration with `stop_timeout` omitted gave SIGKILL at 30.054 s. In the 10-second scale-down trial Docker sent SIGKILL at 10.017 s and recorded process exit at 13.072 s. [Matrix trace](assets/VPOD-006/matrix.jsonl.gz) · [Scale-down repeat](assets/VPOD-006/scale.jsonl.gz) · [Machine drain trace](assets/VPOD-006/drain.jsonl.gz)

- A suspended m3 daemon delayed the actual signal by 6.620 s after withdrawal. The pod still received the full grace and Docker sent SIGKILL at 10.021 s after SIGTERM. A second pod underwent the same hold and the deliberate withdrawal-clock control killed it 3.462 s after SIGTERM. [Delay and control trace](assets/VPOD-006/delay.jsonl.gz)
- The drain completed with zero remaining time. The observer dispatched 66 diagnostic reads on a one-second schedule, with at most 8.354 ms of dispatch drift. Across 45 comparable samples, the longest grace reported by the machine differed from its signal-relative deadline by at most 152.10 ms. [Machine drain trace](assets/VPOD-006/drain.jsonl.gz)
- The exclusive-volume case suspended m3 just before the old writer exited. Docker recorded exit at 45.414 s after SIGTERM. Ten samples after Docker exit still showed the original allocation and exclusive owner while confirmation was held. The machine retained exactly 0.08 CPU, 32 MiB memory, and 32 MiB disk throughout the hold. After the daemon resumed, it confirmed exit and the replacement acquired the lock on the same volume and mount path. Docker lifetimes did not overlap and no writer reported lock contention. [Exclusive-volume trace](assets/VPOD-006/ownership.jsonl.gz)

[Replay results](assets/VPOD-006/checks.json) recompute timing from Docker events, workload markers, and the monotonic send and receive timestamps. The first matrix run used an incomplete allocation key for scale-down and missed release of the retired replica. The repeat matched `instance`, `generation`, and `allocated_at`. An early exclusive-volume run queried the external-volume table. The recorded repeat uses the committed `local_disk` inventory and checks a nonblocking file lock inside each writer.

Run from the repository root in WSL using the [shared local fixture](../../helpers/shared/README.md) with the candidate under test.

```bash
export LIVE_PREFIX=nca-v3check LIVE_SUBNET_PREFIX=172.31.238
export PYTHONPATH=sdk/python/src:docs/testing/1.2.0/daemon/helpers/coordination
export PYTHONDONTWRITEBYTECODE=1
base=docs/testing/1.2.0/daemon
helper="$base/helpers/resource_management/VPOD-006"
assets="$base/evidence/resource_management/assets/VPOD-006"
work=/tmp/nca-v3check
for machine in m1 m2 m3; do
  docker exec "$LIVE_PREFIX-$machine" docker pull "$LIVE_SUBNET_PREFIX.29:5000/live/python:3.11"
done
bash "$helper/worker.sh" prepare
python3 "$helper/live.py" "$work/vpod006-matrix.jsonl.gz" --phase matrix &
matrix_pid=$!
python3 "$helper/live.py" "$work/vpod006-drain.jsonl.gz" --phase drain
bash "$helper/worker.sh" clean
wait "$matrix_pid"
for phase in scale delay ownership; do
  python3 "$helper/live.py" "$work/vpod006-$phase.jsonl.gz" --phase "$phase"
done
python3 "$helper/replay.py" "$assets" --collect "$work" >"$assets/checks.json"
```
