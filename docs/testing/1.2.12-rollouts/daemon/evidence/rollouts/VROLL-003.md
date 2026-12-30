# VROLL-003 on 1.2.12

**PASS**, 2026-12-30, on the first attempt. The program meets all five sentences in each of three updates. The control loses requests
in the one update in which it killed all three old containers. [Record](../../rubrics/rollouts.csv),
[how it is read](../../helpers/VROLL-003/README.md). It replaces COR-082.

- **Program:** `nca 1.2.12`, built from `ffa9b08fa`, SHA-256
  `67cc0ab08277a47509c333392b6ae950f4ef4e74b84affb6e064fec1a3831f69`. The tag `v1.2.12` has the same product sources.
- **Control:** `v1.2.12` with [control.patch](../../helpers/VROLL-003/control.patch), a release build with thin LTO and 16 codegen
  units, SHA-256 `9d9bb072a7a6361f682bfd7aa1a7dfff8d3a3b87d5a9809e20087c61d551af2a`.
- **Check:** frozen in `27b697d86` before the run. It deploys with the Python SDK of that commit, which is the one of 1.3.0 in work.
- **Machine:** one laptop with 16 CPUs and Docker in WSL (kernel 6.18). Three containers with systemd are the machines, two of them
  the ingress ([environment](assets/VROLL-003/environment.txt)).

| | Wanted | Update 1 | Update 2 | Update 3 |
| --- | --- | --- | --- | --- |
| 1. Failed requests | 0 of 6,000 or more | **0 of 6,744** | **0 of 6,544** | **0 of 7,104** |
| 2. Answers during the rollout, v1 and v2 | some of each | **621 and 1,128** | **566 and 976** | **1,080 and 1,020** |
| 3. Answers not from v2 in the last 25 s and from 5 s after the end | 0 | **0 of 2,528** | **0 of 2,528** | **0 of 2,528** |
| 4. First visitor's request of each new pod after its ready check | not before | **32, 48, 192 ms** | **28, 133, 162 ms** | **43, 232, 351 ms** |
| 5. Last visitor's request of each old pod before its SIGTERM | not after | **8.84 to 8.86 s** | **8.48 to 8.50 s** | **8.85 to 8.87 s** |
| Load of the computer at the start | below 8 | 5.36 | 2.32 | 2.16 |

The new pods took connections 3.0 to 3.2 s before their ready check passed, and no visitor's request reached them in that time.
The slowest answer took 109 ms.

**Raw:** the judge's output for [the program](assets/VROLL-003/result.txt) and [the control](assets/VROLL-003/control-result.txt).
[raw.tar.xz](assets/VROLL-003/raw.tar.xz) has every request to the program, every line of its pods and Docker's events. Unpacked,
`judge.py` gives the same verdict from it.

## The control

It has to fail (1) in a run in which it killed all three old containers under load. That was update 1.

| | Update 1 | Update 2 | Update 3 |
| --- | --- | --- | --- |
| Old containers with signal 9 and exit code 137 | **3 of 3** | 0 of 3 | 1 of 3 |
| Failed requests | **290 of 6,369** | 0 of 6,753 | 0 of 8,008 |

- **Update 1:** each old container got SIGKILL 21 to 23 ms after its replacement started and 10 to 13 ms after its last request
  ([Docker's events](assets/VROLL-003/control-events.tsv)). The requests sent from 0.33 to 3.22 s after the update failed, 288 with 503
  and 2 with 502 ([each of them](assets/VROLL-003/control-failed.tsv)), until the first new pod was ready.
- **Updates 2 and 3 say little about (1).** The patch kills only on the machine where a replacement starts. There the new pods came
  mostly to other machines, so those old containers stopped as in the real program. One killed container of three lost no request,
  because the ingress asks another pod again.
- Two short trials before the freeze, one update each, killed all three too: 276 of 6,370 requests failed, and 5 of 6,042 with an
  app that is ready at once. They are not counted.

The old patch of COR-082 [has had no effect since 1.2.6](../../helpers/VROLL-003/README.md#the-control).

## Other work on the computer

Three builds of other work ran without the lock of the timed runs, from 01:02:27, 01:03:01 and 01:03:19 UTC until after the end.

- They do not overlap the run of the program, which ended at 00:58:15.
- They overlap the last 22 s of the control's update 2 and all of its update 3, whose load was 3.85 at the start and 6.40 at the end.
  The cluster lost its leader there for some seconds, and the new containers started 10.9 s after the update. Update 1, which decides,
  was over at 01:01:00.

## Seen, not explained

In update 3 of the program the new containers started 5.7 s after the update, against 0.5 to 0.8 s in the others. The machines logged
no warning then, and no sentence of the record limits this time.

**Not observed:** real machines and a real network, because the three machines share one kernel, one disk and one clock. HTTPS,
connections that stay open, and requests other than `GET`, which the ingress may not send again. An ingress machine that is updated or
lost during the rollout.

**Attempts:** 1.

## Again

```bash
bash docs/testing/1.2.12-rollouts/daemon/helpers/VROLL-003/run.sh NCA OUT
bash docs/testing/1.2.12-rollouts/daemon/helpers/VROLL-003/run.sh CONTROL OUT2 --control
```

`NCA` is the program, `CONTROL` a build with the patch, `OUT` and `OUT2` new directories. Each takes about 6 minutes.
