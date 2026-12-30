# VROLL-004 on 1.2.12

**PASS**, 2026-12-30, on the first attempt. The program meets all seven sentences, and the control fails (1) and (6) because of its
wait of 10 s. [Record](../../rubrics/rollouts.csv), [how it is read](../../helpers/VROLL-004/EXPECTED.md). It replaces VROLL-001.

- **Program:** `nca 1.2.12`, built from `ffa9b08fa`, SHA-256
  `67cc0ab08277a47509c333392b6ae950f4ef4e74b84affb6e064fec1a3831f69`. The tag `v1.2.12` has the same product sources.
- **Control:** `v1.2.12` with [control.patch](../../helpers/VROLL-004/control.patch), a release build, SHA-256
  `68b3c3de5fd6d9ef19d720d0ef1ad1d23ed6105299d184ffa810ecb77220d994`.
- **Check:** frozen in `2c20a8161` before the run. It deploys with the Python SDK of that commit, which is the one of 1.3.0 in work.
- **Machine:** one laptop with 16 CPUs and Docker in WSL (kernel 6.18). Three containers with systemd are the machines, two of them
  serve HTTP. The load was 0.4 at the start and below 1 after each build ([environment](assets/VROLL-004/environment.txt)).

| | Wanted | 1.2.12 | The control |
| --- | --- | --- | --- |
| 1. The first answer of a new version after its first pod is ready | 1 s, median 0.5 s | **0.038 s**, median 0.030 s | **Fails:** 10.037 s, median 10.031 s |
| 2. Its share in the second second | 3 to 25% | **10.0%** in each deploy | Fails: 0% |
| 2. Old answers from 4 s after its last pod is ready | 0 | **0 of 15,743** | Fails: 5,942 of 21,411 |
| 3. Its share with one of three pods ready | 45% at most | **34.3%** | Not observed: it gave no answer in that time |
| 4. An old container runs on after its replacement is ready | 9.5 s | **11.38 s** or more, 24 containers | 21.67 s or more |
| 5. Failed requests | 0 | **0 of 20,800** | 0 of 26,494 |
| 6. An app with a local volume answers again | 1 s | **0.015, 0.019, 0.018 s** | **Fails:** 10.022, 10.017, 10.017 s |
| 7. Deploys that succeed | all | **13 of 13**, the longest in 18.1 s | 13 of 13, the longest in 28.2 s |

(1) is measured with requests every 10 ms, of which one in ten goes to the new version, so it says little below 0.1 s.
The app of (6) was away for 1.66 to 1.79 s in each deploy, because its old pod has to stop first. The record allows it. On the control
it was away for 11.49 to 11.78 s.

**Raw:** the judge's output for [the program](assets/VROLL-004/result.txt) and [the control](assets/VROLL-004/control-result.txt),
and [every request to the program](assets/VROLL-004/requests.tsv.xz).

## Why the control fails

The patch makes a machine wait 10 s after a pod passed its ready check before it tells the cluster. The pod writes down itself when the
check passed, so the wait shows in full: in all 8 deploys of the 3-pod app the first answer came 10.023 to 10.037 s after it, and in
all 3 of the volume app 10.017 to 10.022 s. Without the patch, on the same machine five minutes before, it was 0.015 to 0.038 s.
VROLL-001 used 1.2.5 instead, which waits only in apps with two pods or more and so met (6).

## Seen in a trial before the freeze

A short trial of 2 + 1 deploys on each build. On the control, one first answer came after 11.235 s, at the same moment on both ingress
machines, and the two others after 10.043 and 10.064 s. The leader of that cluster had missed heartbeats for 1.4 s a minute earlier, so
a pause of the computer is likely, but the cause is not proven. The rule for the control allowed 10 to 11 s in each deploy until then.
Since then it asks for 10 s or more in each and at most 11 s in the median. The run that counts meets the first rule too.

**Not observed:** real machines and a real network, because the three machines share one kernel, one disk and one clock. HTTPS. An app
that needs long to start: these pods are ready 0.4 to 1.8 s after the change. A persistent volume, which the specification names and
the criteria do not.

**Attempts:** 1.

## Again

```bash
bash docs/testing/1.2.12-rollouts/daemon/helpers/VROLL-004/run.sh NCA OUT CONTROL
```

`NCA` is the program, `OUT` a new directory, `CONTROL` a build with the patch ([how to build it](../../helpers/VROLL-004/EXPECTED.md#the-control),
16 minutes). It needs Docker and 11 minutes for both.
