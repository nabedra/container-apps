# VNET-003 on 1.2.12

**PASS**, 2026-12-29. All six criteria hold and no request failed. [Record](../../../../1.2.0/daemon/rubrics/networking.csv)

- **Program:** `nca 1.2.12`, built from `ffa9b08fa`, SHA-256
  `67cc0ab08277a47509c333392b6ae950f4ef4e74b84affb6e064fec1a3831f69`. The commit of the check, `4b25a754e`, adds only files
  under `docs/testing`.
- **Machine:** one laptop with 16 CPUs, 23 GB and Docker 29.1.3 in WSL (kernel 6.18). Three containers with systemd are the
  machines, two of them serve HTTP. One run at a time, load below 8 at the start
  ([environment](assets/VNET-003/environment.txt)).

| | Wanted | Seen | On 1.2.6 |
| --- | --- | --- | --- |
| 1. Each path on both ingress machines | 200 right answers | **200 of 200** | 200 |
| 1. The third machine | does not listen | 20 of 20 connections refused, no listener | the same |
| 2. Three rollouts, 50 requests a second on each ingress | 0 failed | **0 of 5,503** | 0 of 5,212 |
| 3. A pod that is not ready, from 20 s on, without a restart | 0 requests | **0 of 84** | 0 of 84 |
| 3. The same pod, its live check failing too | replaced | new process seen after 49.95 s | 50.15 s |
| 4. A version that never gets ready | `failed` by 630 s | **`failed` after 601.6 s** | 602.2 s |
| 4. Meanwhile | the old version serves, the bad one stays declared | 0 of 6,072 failed, the same 3 pods, revision 5 kept | 0 of 6,076 |
| 5. A trace of each request | one | 13,447 rows with the pod of each answer | 13,160 |
| 6. Control: all healthy pods taken away | requests fail | **40 of 40 failed** | 40 of 40 |

No request started more than 2.2 ms late.

**Raw:** [stages](assets/VNET-003/stages.jsonl), [every request](assets/VNET-003/requests.tsv.xz).

## What is different from the last run

It ran on AWS, also with three containers on one machine. The check and its judge are those of
[1.2.6](../../../../1.2.6/daemon/helpers/VNET-003/). Only names, and images that were here already, differ.

**Not observed:** Real machines and a real network: the three machines share one kernel, one disk and one clock.

**Attempts:** 1.

## Again

```bash
bash docs/testing/1.2.12/daemon/helpers/recheck/run.sh VNET-003 NCA "$(mktemp -d)/run"
```

`NCA` is the program. It needs Docker and 14 minutes.
