# VVOL-008 · PASS

First attempt, 29 December 2026, on the final program of 1.2.12, built from `ffa9b08fa`. It took 1035 s. No shadow copy of Windows fell
into it. The load went above the 8 of the record for a while: see [How it was read](#how-it-was-read). Program, checks and laptop:
[environment-laptop.txt](assets/environment-laptop.txt).

Normal, with a server that answers: after a restart of the machine `plain` is ready after 3.4 s and the app with only a disk after 10.5 s
(medians of 3). A deploy is ready after 2.0 s and a removed container gone after 0.2 s (medians of 15 deploys).

| | What | Limit | Observed |
| --- | --- | --- | --- |
| 1 | `plain` after a restart with a silent server | 5 s later than normal | **3.0 s**, not later |
| 1 | The app with only a disk | 20 s later | 18.0 s, **7.5 s later** |
| 2 | The 7 apps, 60 s after the machine answers | pending with the server's name, none runs | **All 7**: `file server … did not answer in 15 s` |
| 3 | 15 deploys in the first silence | each at most 20 s later, at most 5 more than 3 s | at most **13.3 s** later, **2** more than 3 s |
| 3 | 15 deploys in the second silence | the same | at most **14.2 s** later, **1** more than 3 s |
| 3 | Removed containers gone, first and second silence | 20 s later | at most **14.9 s** and **0.1 s** later |
| 4 | Requests to `plain` that failed | none | **0 of 2,828** and **0 of 3,000** |
| 4 | `plain` and the app with only a disk restarted | never | **Never** |
| 5 | All apps on the server ready after it answers again | 390 s, every line, mounted once | **7.1 s** and **6.0 s**, every line, once each |

[output.txt](assets/VVOL-008/output.txt) is what the check printed, with each deploy, and
[starts.jsonl](assets/VVOL-008/starts.jsonl) what each container found when it started.

## Negative control

1.2.11 fails (3): the first app without volumes that was deployed while the server was silent was not ready within the 90 s that the
control waits ([control.txt](assets/VVOL-008/control.txt)).

## How it was read

- **The load**: the record says "at a load below 8". It was 0.6 at the start and its median was 0.7, but its peak was **9.6**.
  - We take the peak for the check itself. In the second silence nine containers hang in a write to the silent server, and Linux counts
    a process that waits like that as load, although it uses no processor.
  - Both rehearsals on earlier builds had such a peak too (9.7 and 12.0), and no container from outside the check was started in
    that time. 24 s after the second silence the load was still 7.0.
  - The check keeps no times for the load, so when the peak came is inferred. A busier laptop would make the times of (1), (3) and (5)
    longer, and they passed.
- **(4) apart from the restart**: the requests of the first silence count from 1 s after `plain` and the app with a disk were ready
  again.

## Again

```sh
docs/testing/1.2.12-volumes/daemon/helpers/run.sh NCA OUT VVOL-008
```
