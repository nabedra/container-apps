# VROLL-001 on 1.2.12

**FAIL**, 2026-12-29, for the same reason as on 1.2.6. **The program meets all seven sentences.** What fails is the record's
control: it asks that 1.2.5 fails sentences (1) and (6), and 1.2.5 meets (6). No later version can change that.
[Record](../../../../1.2.6-rollouts/daemon/rubrics/rollouts.csv)

- **Program:** `nca 1.2.12`, built from `ffa9b08fa`, SHA-256
  `67cc0ab08277a47509c333392b6ae950f4ef4e74b84affb6e064fec1a3831f69`. The commit of the check, `4b25a754e`, adds only files
  under `docs/testing`.
- **Machine:** one laptop with 16 CPUs, 23 GB and Docker 29.1.3 in WSL (kernel 6.18). Three containers with systemd are the
  machines, two of them serve HTTP. One run at a time, load below 8 at the start
  ([environment](assets/VROLL-001/environment.txt)).

| | Wanted | Seen | On 1.2.6 |
| --- | --- | --- | --- |
| 1. The first answer of a new version after its first pod is ready | 1 s, median 0.5 s | **0.078 s**, median 0.059 s | 0.038 s, 0.033 s |
| 2. Its share in the second second | 3 to 25% | **10.0%** in each deploy | 9.9 to 10.0% |
| 2. Old answers from 4 s after its last pod is ready | 0 | **0 of 15,332** | 0 |
| 3. Its share with one of three pods ready | 45% at most | **34.3%** | 34.3% |
| 4. An old container runs on after its replacement is ready | 9.5 s | **11.84 s** or more, 24 containers | 11.38 s |
| 5. Failed requests | 0 | **0 of 20,530** | 0 of 21,071 |
| 6. An app with a local volume answers again | 1 s | **0.036, 0.038, 0.019 s** | 0.020 to 0.021 s |
| 7. Deploys that succeed | all | **13 of 13**, the longest in 17.6 s | 13 of 13, 17.6 s |

(1) is measured with requests every 10 ms, of which one in ten goes to the new version, so it says little below 0.1 s.
The app of (6) was away for 1.79 to 2.15 s in each deploy, because its old pod has to stop first. The record allows it.

**Raw:** [the judge's output](assets/VROLL-001/result.txt), [every request](assets/VROLL-001/requests.tsv.xz).

## The control

It did not run again: the release build of 1.2.5 is not on this laptop. Its numbers are in the
[last run](../../../../1.2.6-rollouts/daemon/evidence/VROLL-001-final.md): (1) fails with a median of 10.148 s, and (6) holds
with 0.026 to 0.064 s, because 1.2.5 waits only when an app has two pods or more.

**Not observed:** the control on this machine. Real machines and a real network: the three machines share one kernel, one disk and one clock.

**Attempts:** 1.

## Again

```bash
bash docs/testing/1.2.12/daemon/helpers/recheck/run.sh VROLL-001 NCA "$(mktemp -d)/run"
```

`NCA` is the program. It needs Docker and 5 minutes.
