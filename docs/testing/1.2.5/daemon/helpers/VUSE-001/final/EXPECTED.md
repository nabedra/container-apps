# VUSE-001 on the commit that ships: what is expected

Written before the first run. Nothing here is changed after a result.

The record is `docs/testing/1.2.3/daemon/rubrics/usage_webhook.csv`, unchanged. The product is F, `release/1.2.5` at `982a4fc9`. The branch `final/VUSE-001` adds files under `docs/` only. The shipping binary's SHA-256 is `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`.

## What runs, once, on one GitHub-hosted runner

1. **The record's repeat of the first scenario on 3 Docker machines** (`run.sh up`, `run.sh vuse`, `run.sh down`), with the release binary that `record.yml` builds of this branch.
2. **The record's in-process cluster**, the repository's test binary `v3_usage_records`, both tests, with the command of `.github/workflows/ci.yml`, job `review-1-2-3`, from `daemon/`:
   `cargo test --locked --features integration-faults --test v3_usage_records -- --nocapture --test-threads=1`
   - `records_carry_exact_usage_and_every_label`
   - `no_usage_rows_without_a_webhook`
3. **The control**: `docs/testing/1.2.3/daemon/helpers/VUSE-001/meter-at-readiness.patch` as committed (`git apply --check` passes on F), then
   `cargo test --locked --features integration-faults --test v3_usage_records -- --nocapture records_carry_exact_usage_and_every_label`, then the patch is reverted.

No part is run again whatever it shows. The test `records_carry_exact_usage_and_every_label` failed once on an earlier 1.2.5 commit (a volume's usage metered one entry late); if it does so here, that is the result.

## The expectations, sentence by sentence of `pass_criteria`

The bounds are the record's, as the committed test and the committed analysis hold them.

| # | Sentence | Expected | Seen by |
|---|---|---|---|
| 1 | 3 workers, real clock, `every` 10 s, receiver answers `200` | as set up | test, machines |
| 2 | a repeat of the first scenario on 3 Docker machines | the driver ends with no failed step | machines |
| 3 | 3 pods of 0.5 core and 256Mi, `account=a`, `env=prod`, placed and stopped at times known from the event log | 3 intervals, `pod.scheduled` to `pod.stopped` | both |
| 4 | an unschedulable pod pending for 30 s | `pending_pods` 1, runs nowhere, at 30 s | both |
| 5 | a job run of 20 s with `reserved_cpu` 1 | the run succeeds | both |
| 6 | sums of `cpu_reserved_core_ms`, `memory_reserved_mib_ms`, `pod_ms` equal the event-log sums | within 25 ms per pod interval (times 0.5 for core-ms, times 256 for MiB-ms) | both |
| 7 | the pending pod adds nothing | 0 records | both |
| 8 | the job run is in records of kind `job` and equals `JobRun.usage` | every quantity equal | both |
| 9 | every record of the app carries both labels and its machine labels | none without | both |
| 10 | the `start` of a record equals the `end` of the one before | no gap or overlap in order of time | both |
| 11 | no `usage` holds a zero | none | both |
| 12 | `held` of the app's last record before the stop: 3 pods, 1.5 cores, 805306368 bytes | exactly that | both |
| 13 | relabel: ids, generation, start count unchanged; earlier records `account=a`, later `account=b`; the two sum to the whole within 25 ms per pod interval | as worded | test |
| 14 | a 10Gi local volume, app stopped 60 s: `disk_mib_ms` is 10240 x ms | within 25 ms (the test: each record inside the stopped time and their sum, 10240 x 25) | test |
| 15 | a machine's record: `cpu_capacity_core_ms` is allocatable cores x (`end` - `start`) | equal | test |
| 16 | each batch verifies with `webhook.verify_usage`; one changed byte raises `AuthenticationError` | all, all | both |
| 17 | without a `UsageWebhook`, after 60 s of running pods `usage_days` is empty on every controller | 0, 0, 0 | test |
| 18 | control: a build that starts the meter at readiness undercounts a pod with a readiness delay of 15 s and fails the sum | the three sums of `usage-a` are OUTSIDE | control |

The live analysis also prints comparisons that are not sentences of `pass_criteria` (each app and job record's `pod_ms` against pods x its window, `held` of records that end during the stop, delivery once each). They are reported as the earlier runs reported them and do not change a row above. In the earlier run of 2026-12-21 the window comparison was outside for 3 of 12 records, two of them records during which pods stopped.

## Changes to the committed check, and why

| Change | Why |
|---|---|
| `run.sh`: `nca install` on each machine and `nca init` are replaced by `nca setup --name live --advertise` on m1; `nca join` installs the daemon on m2 and m3 | F has no `install` and no `init` |
| `run.sh`: the guard "Windows disk above 42 GB" is removed | a runner has no `/mnt/c`; the guard protects the laptop |
| `run.sh`, `common.py`, `vuse001_analyze.py`: one more `..` in the path to the repository root | the copy is one directory deeper |
| `runner.sh` tags the runner's `nca-live-machine:1` (built from `scripts/live/Dockerfile.machine` by `scripts/run/images.sh`) as `nca-rel-vnet-machine:1` | the laptop's machine image does not exist on a runner |
| `runner.sh` passes `LIVE_WORK` and `LIVE_ASSETS` | the admin key stays outside the upload; results go to the run's artifact |
| the test command has no `legacy-v1` feature, unlike the first evidence note | the feature no longer exists; the command is the one in `ci.yml` |

`vuse001.py` and `receiver.py` are byte for byte the committed ones. The test and its support files are the repository's at F.

## Readings

- The record says "3 workers": the test's cluster has those three and three controllers of size 0 that hold no pods, as in every earlier run.
- "3 Docker machines": three machine containers with systemd on one runner, so one kernel and one clock. The runner is a cloud's virtual machine and its firmware is left visible; no sentence of this record depends on cloud fields, and they add no machine label.
