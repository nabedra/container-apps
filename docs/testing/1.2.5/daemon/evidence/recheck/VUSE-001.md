# VUSE-001 on the commit that ships

The record's check, run once with its control on F (`release/1.2.5` at `982a4fc9`). No verdict is set here. Earlier observations: [1.2.3 in-process](../../../../1.2.3/daemon/evidence/usage_webhook/VUSE-001.md), [first](../../../../1.2.3/daemon/evidence/usage_webhook/VUSE-001-live.md) and [second](../../../../1.2.3/daemon/evidence/usage_webhook/VUSE-001-live-2.md) repeat on Docker machines.

## What ran

- Run [51311468805](https://github.com/nabedra/container-apps/actions/runs/51311468805), 2026-12-23 11:06:26 to 11:29:43 UTC, one GitHub-hosted runner: Ubuntu 26.04.1, kernel `7.0.0-1024-azure`, 4 CPUs, 15983 MiB, Docker 29.4.2, Python 3.14.4, rustc 1.94.1. All three parts are in this one run.
- Check commit `066aa593`; no file outside `docs/` differs from F.
- Release binary built by the run: 38,835,608 bytes, `nca 1.2.5`, SHA-256 `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`, the same as the shipping binary and as the one on the three machines.
- In-process test binary `daemon/target/debug/deps/v3_usage_records-9ba2aecb79ec3235`, SHA-256 `a9bec0cbb6549aa653871323293bc271b5f93b108315c7c96cb4a60b346d5072`. Tests run: `records_carry_exact_usage_and_every_label` and `no_usage_rows_without_a_webhook`. Result: 2 passed, 0 failed, 197.98 s; 41 observations `OK`, none `FAIL`. The earlier failure of the first test (a volume metered one entry late) did not occur.
- Expectations: [EXPECTED.md](../../helpers/VUSE-001/final/EXPECTED.md), committed before the run, with every change to the committed scripts.

## Changes to the committed check

`nca install` and `nca init` became `nca setup` (F has neither); the laptop's free-disk guard was removed; the path to the repository root is one `..` longer in the copies; the machine image is tagged from the runner's own build of `Dockerfile.machine`. `vuse001.py`, `receiver.py`, the test and the control patch are unchanged.

## Tester's reading

"Test" is the in-process cluster, "machines" the three Docker machines. The machines are containers on one runner, so they share one kernel and one clock.

| Sentence of `pass_criteria` | Seen | Test | Machines |
|---|---|---|---|
| 3 workers, real clock, `every` 10 s, receiver answers `200` | true | 50 requests, all `200`, none twice (with 3 controllers of size 0) | 22 requests, none twice |
| repeat of the first scenario on 3 Docker machines | true | | no failed step |
| 3 pods of 0.5 core, 256Mi, `account=a`, `env=prod`, times from the event log | true | 3 intervals on 3 machines | 64115, 64110, 64112 ms on m2 and m3 |
| pod pending for 30 s | true | `pending_pods` 1 at 30.004 s, no container | `pending_pods` 1 at 30.002 s and at 91.172 s |
| job run of 20 s with `reserved_cpu` 1 | true | `pod_ms` 20112 | started to finished 20040 ms |
| `pod_ms` sum within 25 ms per pod interval (75 ms in all) | true | 188142, event log 188142 | 192337, event log 192337 |
| `cpu_reserved_core_ms` (37.5) | true | 94070, event log 94071 | 96168, event log 96168.5 |
| `memory_reserved_mib_ms` (19200) | true | 48164352, equal | 49238272, equal |
| the pending pod adds nothing | true | 0 records | 0 records |
| job in records of kind `job`, equal to `JobRun.usage` | true | 4 records, every quantity equal | 4 records, all 8 quantities equal |
| every record of the app has both labels and its machine labels | true | 8 records, `capacity_type=spot` | 8 records, one series `{live: a}` |
| `start` equals the `end` of the one before | true | no gap or overlap; none arrived out of order | 5 series, 42 records, no break |
| no `usage` holds a zero | true | none | none of 42 |
| `held` of the last record before the stop: 3 pods, 1.5 cores, 805306368 bytes | true | exactly that | exactly that, record ending 55.462 s, stop at 62.000 s |
| relabel: ids, generation, start count unchanged | true | same three ids, generation 1, 3 containers before and after | not run |
| `account=a` before, `account=b` after, the two sum to the whole | true | 5 records and 3; 98672 + 89470 = 188142 `pod_ms` | not run |
| 10Gi volume, app stopped 60 s: `disk_mib_ms` is 10240 x ms within 25 ms | true | stopped 72 s; 6 records over 59998 ms, sum off by 10240 (1 ms), no record by more than 2 ms | not run |
| machine record: allocatable cores x (`end` - `start`) | true | 3 workers, 13 records each, exact | also: 0 of 30 off by more than 1 |
| batches verify; one changed byte raises `AuthenticationError` | true | 50 of 50, 50 of 50 | 22 of 22, 22 of 22 |
| no webhook, 60 s of pods: `usage_days` empty on every controller | true | 0, 0, 0 after 62 s (with a webhook: 13, 13, 13) | not run |
| negative control fails the sum | true | see below | |

### Control

[meter-at-readiness.patch](../../../../1.2.3/daemon/helpers/VUSE-001/meter-at-readiness.patch) applied to F unchanged, the first test only, then reverted (no file under `daemon/` left changed). Test binary SHA-256 `d4cc4126ef26db7fc722e6a9c879caaead2f53c6a727addc9bd846c16662b4f8`. Result: `FAILED`, exit 101. The three false observations are the three sums of `usage-a`; the other 34 held.

| Quantity | Got | Event log | Difference | Allowed |
|---|---|---|---|---|
| `pod_ms` | 146036 | 192371 | -46335 | 75 |
| `cpu_reserved_core_ms` | 73016 | 96185.5 | -23169.5 | 37.5 |
| `memory_reserved_mib_ms` | 37385216 | 49246976 | -11861760 | 19200 |

### Beside the pass criteria

- The live analysis printed 20 of 21 comparisons in bounds. The one outside is each record's `pod_ms` against pods x its window: 10 of 12 within (earlier run: 9 of 12). The two outside are windows in which pods stopped part-way (the app's stop, and the job's end). Against the time the pods existed inside the window all 12 are within 25 ms per pod; those two are off by 4 ms and 1 ms.
- No record of the machines run ended while the pods were stopping (the stop took 2.1 s), so `held` during a stop was not seen.
- The one warning in the three journals, on m1 as the job's container ended: `pod interface guard incomplete; retried every pass ... container ... is not running`. The 1.2.3 run saw the same text on m2.
- The runner's firmware names Azure, so the daemons filled in an instance type from the metadata service. No machine label came of it. The instance ID is redacted in the assets.

## Not observed

- A volume's deletion, and its first record against its creation.
- The relabel, the volume, `usage_days` and the control on Docker machines; the record asks only the first scenario there.
- Machines with separate clocks, a leader change and a retried batch.
- `JobRun.usage` was not compared with an earlier version's output.

## To run it again

```bash
gh workflow run record.yml --ref final/VUSE-001 -f record=VUSE-001 -f ref=final/VUSE-001 \
  -f command='bash docs/testing/1.2.5/daemon/helpers/VUSE-001/final/runner.sh "$RECORD_OUT"'
```

Raw results: [assets/VUSE-001/final](assets/VUSE-001/final) (`runner.txt`, `status.txt`, `tests/`, `control/`, `live/`).
