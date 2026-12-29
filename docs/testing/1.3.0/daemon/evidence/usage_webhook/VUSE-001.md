# VUSE-001 of 1.2.3 on 1.3.0

**PARTIAL_PASS** on 2026-12-29. [One GitHub run](https://github.com/nabedra/container-apps/actions/runs/52622459421)
observed the [required Docker scenario](../../../../1.2.3/daemon/rubrics/usage_webhook.csv).
The [workflow failed](assets/VUSE-001/status.txt) during in-process cluster setup.
The control stopped there too. No test ran again.

## Three Docker machines

The [runner](assets/VUSE-001/runner.txt) used Ubuntu 24.04.5, 4 CPUs and 15,983 MiB.
One controller and two workers each had a 2 CPU, 3 GiB limit and shared a host clock.
[All three](assets/VUSE-001/live/environment.txt) ran `nca 1.3.0` from
`6874b8db85051bc8dfa53e30c527b93401ffa08b`, release SHA-256
`e644d3a5a2843a56895f81e8cd07e8131aeaf546efcad6982de49207f01a40c6`.

The webhook interval was 10 s. The receiver answered HTTP 200. It verified all
20 distinct batches with the SDK. Changing one byte raised `AuthenticationError`
for all 20. None remained undelivered. [The 40 records](assets/VUSE-001/live/results.json)
formed five continuous series with no zero usage quantities.

Three pods reserved 0.5 core and 256 MiB each. Their event intervals were
64,194, 64,194 and 64,201 ms. All seven app records carried `account=a`,
`env=prod` and the workers' `live=a`. The last record before the stop held
3 pods, 1.5 reserved cores and 805,306,368 bytes.

| App total | Webhook | Event log | Allowed difference |
| --- | ---: | ---: | ---: |
| Pod ms | 192,589 | 192,589 | 75 |
| Reserved core ms | 96,294 | 96,294.5 | 37.5 |
| Reserved MiB ms | 49,302,784 | 49,302,784 | 19,200 |

The unschedulable pod was pending at 30,002 and 91,141 ms and added no records.
The 1-core job ran for 20,134 ms. Its three job records matched all eight
`JobRun.usage` totals. The [analysis](assets/VUSE-001/live/analysis.txt) found
all 30 machine CPU totals within 1 core ms of allocatable cores times duration.
That check alone cannot establish exact equality.

An extra comparison flagged three of ten app and job records against the
entire window length. Two windows included time after a stop. The first job
window was 31 ms short even when measured from attempt creation. The rubric
compares job totals to `JobRun.usage` and app totals to the event log.

## In-process setup and control

[Both tests](assets/VUSE-001/tests/run.log) reached the [size check](../../../../../../daemon/tests/v3_usage_records.rs#L178)
after joining three controllers and three workers. The check waits for capacity
and allocatable resources to match the injected values. The test without a
webhook timed out after 60 s on controller 2. The records test timed out after
60 s on controller 0. Neither log shows the returned values or a cause.

The [readiness patch](../../../../1.2.3/daemon/helpers/VUSE-001/meter-at-readiness.patch)
applied and [was reverted](assets/VUSE-001/control/patch.txt). The
[control](assets/VUSE-001/control/run.log) exited 101 after the same 60 s wait
on controller 2. It never reached the 15 s readiness delay or the expected
undercount. The [original](assets/VUSE-001/tests/binary.txt) and
[patched](assets/VUSE-001/control/binary.txt) binary hashes differ.

All in-process observations remain open, including relabeling without restarts,
the stopped app's 10 GiB volume over 60 s, exact machine capacity and empty
`usage_days` on all controllers after 60 s without a webhook. The next check
would compare the controller resource responses with the injected sizes
before attempting those scenarios and the control.

## Dispatch used

The [wrapper](../../helpers/VUSE-001/run.sh) used the
[1.2.5 helper](../../../../1.2.5/daemon/helpers/VUSE-001/final/runner.sh),
omitted obsolete proxy images and the old release comparison, and disabled
test debug symbols. The workflow came from `7ab6aec8a601c20e392878900278a414b8cfb5d9`.

```powershell
$command = (Get-Content -Raw docs/testing/1.3.0/daemon/helpers/VUSE-001/run.sh).Replace("`r","")
gh workflow run record.yml --repo nabedra/container-apps --ref check/130-perf001-ubuntu24 -f record=VUSE-001 -f ref=6874b8db85051bc8dfa53e30c527b93401ffa08b -f "command=$command"
```
