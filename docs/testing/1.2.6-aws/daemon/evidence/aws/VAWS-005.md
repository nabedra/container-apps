# VAWS-005 — FAIL

## Attempt 1 — 24 December 2026

Real AWS with one Ubuntu 24.04 controller and t3.medium workers. The custom
app requested one 1 GiB disk. Product and check commit
`87d7e5d0980edb9172c83dd851d94ef05d75eea3` ran under harness
`7dd29dcde63b7559a3c5d25233e5c39db934b919`. The check ran 1,989 s and
the host reported after 2,071 s, within the 90-minute budget. The retained
evidence does not establish a SHA-256 for the daemon binary.

| Criterion | Verdict | Observation |
| --- | --- | --- |
| 1 | PASS | After the 60 s retry window the webhook matched 4 join, 2 left and 1 refusal event by ID, each delivered once. All 7 deliveries verified with the webhook secret. |
| 2 | FAIL | The custom job found all six expected variable names and its tagged worker joined in 91 s against 900 s. The volume helper reported creation complete after issuing the attach. The disk-backed app missed its 600 s readiness limit, so the 16 MiB write, SHA-256 readback and attachment predicate were not reached. The worker's instance ended and the worker disappeared 65 s after app removal against 600 s. |
| 3 | PASS | Duplicate handlers were refused with conflicts naming `my-machines` for `capacity.needed` and `aws-volumes` for `volume.create`. The job list stayed the same. |
| 4 | PASS | The custom refusal appeared in the waiting pod after 40 s and in the machine scale problem. The handler called `failed()` twice and exactly one event still carried the same reason 90 s later. |
| 5 | PASS | The ended worker was removed in 72 s against 300 s. A replacement was active at 122 s with two workers at the configured maximum of two. Both replicas were ready at 132 s, one on the replacement. |
| 6 | PASS | The 300 s network cut produced one `machine.lost` event and an unreachable state. The helper succeeded for that event, every poll still listed the worker, and it returned to active on the same running EC2 instance. |
| 7 | PASS | The plain and infrastructure jobs without `aws_role` reported empty matching environment lists from 7 and 11 variables respectively. The API refused `aws_role` on a plain job and the job did not exist. |
| Negative control | PASS | With the helper unsubscribed from `machine.lost`, EC2 termination still produced the event, but the worker remained listed at 360 s, beyond the 300 s removal limit. |

The retained logs establish provider creation and the application timeout.
They do not establish a formatting failure on this worker. VAWS-003 observed
a matching symptom with a formatting failure, which is a lead for diagnosis.
The private run artifacts contain cloud identifiers and are kept off Git.

First-run reproduction from the pinned harness checkout with the established
AWS fixture:

```sh
scripts/aws/check run VAWS-005 --ref 87d7e5d0980edb9172c83dd851d94ef05d75eea3
```

One diagnostic attempt remains. It covers criterion 2 with the custom worker,
persistent-volume workload and idle shutdown, preserving the passing results
for the other criteria and negative control from this first run.

From the harness checkout, use the pushed topic for the isolated diagnostic:

```sh
scripts/aws/check run VAWS-005 --ref evidence/vaws-005-first --command 'bash docs/testing/1.2.6-aws/daemon/helpers/VAWS-005/aws.sh --only 2'
```

The check log marks criteria 1 and 3–7 and the negative control
`NOT SELECTED`. The result file and exit code cover criterion 2 only.
