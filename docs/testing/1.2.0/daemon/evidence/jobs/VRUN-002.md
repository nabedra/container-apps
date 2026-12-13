# VRUN-002 scheduled occurrences

The WSL Docker fixture ran three voting controllers and one worker on executable SHA-256 `477451bd883872c998b0c7794bba20bf9d06ebec4f54340a5ca6451bf25cc679`. Only the NCA services used the controlled clock. Docker and the host kept their normal wall and monotonic clocks.

- A one-minute interval and a one-minute calendar schedule both recorded one decision per due instant. Under skip policy, a prior queued, active, stopping or awaiting-retry run produced one skip with the scheduled instant and overlap reason, no pod and a conflict for a concurrent manual request. Under allow policy, both schedule forms admitted an independent scheduled run alongside an active run. The two forms started 1.420 s and 1.576 s after eligibility and overlapped an existing manual run for more than a sampled second. The API rejected a 59-second interval and an interval with a timezone without changing the cluster revision or creating a declaration or run. [Live overlap and validation](assets/VRUN-002/overlap-backlog.jsonl)
- Allow policy also admitted the scheduled run with a prior run queued, stopping and awaiting retry. Once eligible, each pair ran concurrently for more than a sampled second. [Allow policy with unfinished runs](assets/VRUN-002/allow-waits.jsonl)
- A five-minute pause and a five-minute scheduler outage each resumed at second 30. Both windows produced zero decisions, followed by one decision for the next instant. The paused job also accepted and completed a manual invocation without consuming any scheduled instant. [Pause and outage trace](assets/VRUN-002/overlap-backlog.jsonl)
- In separate runs, an occurrence committed before any attempt was placed. The fixture suspended or killed the old leader and elected another voter before restoring placement eligibility. The new leader ran the original committed ID exactly once in both cases. The killed daemon restarted with a new PID. A five-minute schedule remained on the Unix epoch grid after a redeploy 150 s after the prior tick. [SIGKILL and recovery](assets/VRUN-002/leader-crash.jsonl), [Leader suspension and redeploy](assets/VRUN-002/failover-grid.jsonl)
- Seeds 614801–614850 also drove 50 live elections with both schedule forms in every election. The WSL integration fixture ran three voting daemon nodes with real loopback transport, Raft and SQLite. It evaluated the production cron pass on the old leader's committed snapshot, held the commands before submission and isolated that voter. The elected successor committed both commands on its first normal cron pass. Two copies of each held command then committed as ignored in the successor term. After healing the partition, all three voters held the same three proposal indices and exactly one decision and run ID for each of the 100 occurrences. The fixture held workload placement closed. [Live clock, proposals and history](assets/VRUN-002/live-failover.jsonl)
- All three live voters ignored two stale commands, one deploy-relative interval command 30 seconds off the epoch grid, and five backlog commands per form. No decision or run appeared for any of the injected instants. The earlier snapshot replay also passed for both schedule forms. [Live negative controls](assets/VRUN-002/live-failover.jsonl), [Snapshot replay](assets/VRUN-002/snapshots.jsonl)
- The calendar probe linked the library built with the fixture executable, SHA-256 `85fc8c21987e5d2c69cae3e06d5fd9b02e1b08224a07a58d88e620d68adbf277`. It checked 720, 48 and 12 chronologically ordered real-time occurrences in each 12-hour DST window for the every-minute, quarter-hour and hourly schedules. The fixed schedules fired at Madrid's first valid instant after the gap and at New York's first folded instant. UTC default, Kathmandu's fractional offset, February 29 and the 5-minute epoch grid matched the expected UTC instants. [Calendar trace](assets/VRUN-002/calendar.jsonl)

Run in WSL using the [four-machine fixture](../../helpers/shared/README.md). Point `build` at the candidate's Cargo build directory.

```bash
export LIVE_PREFIX=nca-v3batch LIVE_SUBNET_PREFIX=172.31.237
suite=docs/testing/1.2.0
helper=$suite/daemon/helpers/jobs
export PYTHONPATH=sdk/python/src:$suite/daemon/helpers/coordination:$suite/sdk/python/helpers:$helper/VRUN-001
build="$HOME/.cache/nca120-cargo/debug"
python3 "$helper/VRUN-002/live.py"
tmp="$(mktemp -d)"
rustc --edition 2024 -L "dependency=$build/deps" \
  --extern "nabedra_container_apps=$build/libnabedra_container_apps.rlib" \
  "$helper/VRUN-002/calendar.rs" -o "$tmp/calendar"
rustc --edition 2024 -L "dependency=$build/deps" \
  --extern "nabedra_container_apps=$build/libnabedra_container_apps.rlib" \
  "$helper/VRUN-002/replay.rs" -o "$tmp/replay"
python3 "$helper/VRUN-002/calendar.py" "$tmp/calendar"
python3 "$helper/VRUN-002/snapshots.py" "$tmp/replay"
```

Run the [three-voter integration test](../../../../../../daemon/tests/v3_run_failover.rs) separately in WSL. Its runner preloads the clock shim only into the integration test executable.

```bash
CARGO_TARGET_DIR="$HOME/.cache/nca120-cargo" CARGO_INCREMENTAL=0 \
  bash docs/testing/1.2.0/daemon/helpers/jobs/VRUN-002/run-clock.sh \
  scheduled_occurrence_proposals_survive_live_failover
```
