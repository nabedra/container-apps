# VRUN-003 ordinary event jobs

The local WSL Docker fixture ran three voting controllers and one worker on candidate executable SHA-256 `9a2cb985fd3fbb35aea1963c01608d19ffa37286b332a56d415fcbd8d9b2dfbb`. The retry and expiration cases changed only the NCA service wall clocks and restored the four services after each case.

- A job subscribed to `app.created` and an independent webhook received 20 matching creation events committed across a leader election. The 20 updates to those same declarations appeared in the watch without admitting runs. No runs came from pre-registration events. Overlapping, unknown and empty subscriptions and manual invocations with and without a synthetic payload returned HTTP 400 without creating runs. The worker's CPU reservation was full. All 20 ordinary runs remained pending without a pod while the signed HTTPS receiver acknowledged all 20 events, including its deliberate 503 followed by a successful retry for the same event. The webhook stored separate delivery IDs, states and attempt counts. [Live watch, capacity, and delivery trace](assets/VRUN-003/admission.jsonl)
- A second election occurred while those admissions were pending. The stored queue retained its IDs and order across the failover. Each event then had one successful worker attempt, in increasing event sequence, after release of the capacity holder. The watch envelope, verified signed body and container's `NCA_EVENT` and `Event.from_env()` agreed on the normalized JSON and ID. The live Raft log contained one dispatch entry per event-job run, all in the post-failover term. [Live dispatch and container trace](assets/VRUN-003/admission.jsonl), [Raft indices and pre-registration cursor](assets/VRUN-003/health.jsonl)
- The self-triggering job's terminal event did not start a second run. In the two-job cycle, B inherited A's ancestry and B's terminal event did not admit another A run. A separate acyclic A-to-B chain completed both runs. [Live ancestry trace](assets/VRUN-003/lineage.jsonl)
- One event produced ten failed attempts with exit code 42, ten distinct pod IDs and the same event envelope from each. The gaps from the previous failure commit to the next dispatch commit were 1,002, 2,731, 4,925, 8,899, 16,804, 32,892, 64,884, 128,896 and 256,892 ms. Each gap was within one 1 s dispatch pass plus 1 s of the requested delay. The terminal history remained at ten attempts after another 5 minutes of virtual time. [Retry and input trace](assets/VRUN-003/retry.jsonl)
- The live queue stayed at or below 256 unfinished runs during admission of 259 matching events. The last three produced podless `event queue overloaded (256 pending runs)` history entries. The oldest queued run crossed its 24-hour limit and produced a distinct podless `event expired after 24 hours` entry. [Queue depth and skip trace](assets/VRUN-003/saturation.jsonl)
- On disposable copies of all three voters, the candidate's production apply path accepted the first dispatch proposal and ignored two copies in the next term. Each copy held one run and one attempt. Replaying a parent completion with its ancestry cleared admitted a second visit to A. Replaying the same committed event against a copy that represented the earlier admission using an attempt-scoped ID and disabled the committed-event uniqueness index produced two logical runs. The unmodified copies had one run for the event and no cycle revisit. Both negative controls triggered their corresponding invariant checks on all three voters. [Production apply and negative-control trace](assets/VRUN-003/controls.jsonl)
- A WSL integration fixture with three live loopback voters and a fake workload runtime committed ten matching events on either side of a producer election. It held the first run active during a separate consumer election. While the old consumer remained isolated, two exact copies of its original dispatch entry committed as ignored in the successor term. After healing, all voters retained one run and one successful first attempt per event, and the 20 accepted dispatch indices followed increasing event sequence. The fake runtime recorded one container start per run and the container's `NCA_EVENT` matched the committed event envelope for each dispatch. [Live elections, cursor, proposals and attempt history](assets/VRUN-003/live-failover.jsonl)
- After the runs, all four machines were active and held the same candidate binary. The workload declarations, webhook, signing secret, temporary CA and clock files were removed. [Fixture cleanup trace](assets/VRUN-003/health.jsonl)

Run in WSL using the [four-machine fixture](../../helpers/shared/README.md). Provide a Linux candidate build with its Rust library for the replay and use the repository's Python SDK.

```bash
export LIVE_PREFIX=nca-v3batch LIVE_SUBNET_PREFIX=172.31.237
export PYTHONDONTWRITEBYTECODE=1
suite=docs/testing/1.2.0
helper=$suite/daemon/helpers
case_dir=$helper/jobs/VRUN-003
out=$suite/daemon/evidence/jobs/assets/VRUN-003
build="$HOME/.cache/nca120-cargo/debug"
export PYTHONPATH=sdk/python/src:$helper/coordination:$suite/sdk/python/helpers:$helper/jobs/VRUN-001
bash "$case_dir/prepare.sh"
for case in admission retry lineage saturation; do
  python3 "$case_dir/live.py" "$case" >"$out/$case.jsonl"
done
tmp="$(mktemp -d)"
rustc --edition 2024 -L "dependency=$build/deps" \
  --extern "nabedra_container_apps=$build/libnabedra_container_apps.rlib" \
  "$case_dir/replay.rs" -o "$tmp/replay"
python3 "$case_dir/controls.py" "$tmp/replay" >"$out/controls.jsonl"
python3 "$case_dir/live.py" health --admission-trace "$out/admission.jsonl" >"$out/health.jsonl"
```

Run the [three-voter integration test](../../../../../../daemon/tests/v3_run_failover.rs) separately in WSL. Its runner preloads the clock shim only into the integration test executable.

```bash
CARGO_TARGET_DIR="$HOME/.cache/nca120-cargo" CARGO_INCREMENTAL=0 \
  bash docs/testing/1.2.0/daemon/helpers/jobs/VRUN-002/run-clock.sh \
  ordinary_event_dispatch_replayed_across_live_failovers
```
