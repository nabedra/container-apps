# VAWS-002 — PARTIAL_PASS

## Attempt 2 — PARTIAL_PASS

The second attempt observed the case 5 refusal in all three places after **605 s**,
within the 720 s limit, and observed the repair. Criterion (7) remains incomplete
for the updated startup path because there was no further launch while the
controller was available to switch off. The case 5 controller-off behavior passed
in attempt 1, but the startup path changed in this diagnostic round. All other
observations from attempt 1 are retained. The owner authorized one extra focused
verification of this missing observation only.

On 24 December 2026, `VAWSD-002` ran on real AWS in us-east-1, run
`1224-115109-520456`, product and check commit
`4a4a8a307578ddd91b8ccd4cd76e69cc1581ecd4`, harness
`7dd29dcde63b7559a3c5d25233e5c39db934b919`. Its single controller was
an EC2 host with 4 CPUs and 15 GB RAM. Controller binary SHA-256 in `machine.log`
was `991c11c3f9c7af5b35ac34ef2a9123bd83f2cd2c46ab431ecd0ddc8b07e43618`.
The diagnostic used `MachineScale(min=0, max=4)`, a recording webhook and the
same unreachable security group and S3 worker start script as attempt 1.
The check ran 2539 s; the runner reported an exit of 1 after 2621 s due to the
missing observation. Cleanup reported that nothing of this run was left.

| Criterion | Observation |
| --- | --- |
| 1–4, 6 | Retained PASS from attempt 1. |
| 5 | The first `capacity.needed` had event 4, timestamp 1798113212829 ms; `capacity.failed` event 9 for the same shortage had timestamp 1798113815063 ms, a difference of 602.234 s. The polling check found the identical reason on the pod, in the machine scale and in the event at +605 s. The message told the owner to check the security groups and subnet so the worker could reach the controllers. The machine scale and waiting pod retained the text. Across 25 minutes and three `capacity.needed` events, there was one `capacity.failed` and one webhook delivery. EC2 showed one refused `m7i.large`, which never joined. |
| 7 | The case 4 observations from attempt 1 passed. Case 5 had one launch and no worker join. EC2 observed that worker terminated at +511 s from launch, with `Client.InstanceInitiatedShutdown`, against the 600 s limit. After the 25-minute refusal window the harness waited a further 660 s for another instance from the same shortage in order to switch off the controller. No such instance launched, so it recorded NOT OBSERVED for the controller-off condition on the updated startup path. |
| 8 | Retained PASS from attempt 1. |
| 9 | Retained PASS for cases 1–4 and 6. Case 5's repaired worker joined and the pod ran within 280 s against the 1200 s limit. The problem was empty and the captured old refusal text was absent from the pod reasons. |
| 10 | Retained PASS from the five current-product parts of attempt 1. Case 5's diagnostic also passed the credential scan over consoles, controller journal and store, API answers and events, run logs and webhook bodies. |
| Negative control | Retained PASS from attempt 1 using the 1.2.5 handler. |

The controller-off observation now requires a fresh shortage in the unreachable
security group. Waiting for a repeat launch of an already refused need can
contradict the guarantee in the frozen record that no unhelpful machine is started
twice for the same need. Observe the first launch, stop the controller promptly,
and verify the isolated worker terminates by itself within 600 s of its EC2 launch.
The extra check is `VAWSG-002`; it covers only criterion (7), with the same setup
and cleanup. See [EXPECTED.md](../../helpers/VAWS-002/EXPECTED.md#focused-controller-off-verification).

The [redacted retained check log](assets/VAWS-002/attempt-2-check.log) includes the
assertions and the NOT OBSERVED result. The original source SHA-256 values are
listed below. The full diagnostic bundle remains private.

| Source | SHA-256 |
| --- | --- |
| `files/check.log` | `196ed7cd2fe7d6f75fdf4ac0c3d4279e0bc7c5a877a63ec7f9b2a8ddee59f22c` |
| `machine.log` | `c629fd818932a0dedb7eaa474d92deede7284c94591aa4d2db926bfc4f7d3eab` |
| `files/out/result.txt` | `d89ea0c59ee6457f9771fb1a11afd21430edc19e29db2319065b544f78373e3a` |
| `files/out/events.json` | `b9c032e6638f1a13224f796e735f33763d8283c56e289c026e5fef4ea17190cf` |
| `files/out/ec2.log` | `f6fd89830486127cf21fc1354c910272e0dcc2ce687dd88a0438a4280b28b29b` |
| `done.json` | `cfe5d935170cbbe68daa8abe5fd729d29c2c035d72a21e094c48a0059ee11c6f` |

Diagnostic command used for attempt 2 (historical, no rerun):

```sh
AWS_PROFILE=nca-test scripts/aws/check run VAWSD-002 --ref 4a4a8a307578ddd91b8ccd4cd76e69cc1581ecd4
```

## Attempt 1 — FAIL

The unreachable-worker case reported the refusal after **1122.868 s**, exceeding the
720 s limit by 402.868 s. The first polling phase expired at +811 s with no
`capacity.failed`, no machine-scale problem and only the generic scheduling reason
on the pod. The Events API timestamps give the elapsed time from the first
`capacity.needed` to `capacity.failed` for the same shortage. The late reason
appeared in subsequent machine-scale and pod samples. The 25-minute count was one
event and one webhook delivery across three requests for that shortage.

### Run

Real AWS in us-east-1, one controller per part, `MachineScale(min=0, max=4)`,
a recording webhook and a separate shortage for each fault. EC2 was polled every
10 s by the harness. Product and check source
`87d7e5d0980edb9172c83dd851d94ef05d75eea3` (nca 1.2.6), runner harness
`7dd29dcde63b7559a3c5d25233e5c39db934b919`. The archived release path identifies the
product commit. All six recovered machine logs record the controller binary SHA-256
`991c11c3f9c7af5b35ac34ef2a9123bd83f2cd2c46ab431ecd0ddc8b07e43618`.

| Case | What the observed reason tells the owner to change | Time to reason / limit | EC2 launches during the refusal | Pod running after repair |
|---|---|---:|---:|---:|
| 1 — role denies `ec2:RunInstances` | Give the controller role the AWS helpers' `machines.json` policy | 6 / 60 s | 0 | 340 s |
| 2 — no listed type has 12 GiB | Add a larger type to `aws.Machines`; `m7i.large` is too small | 4 / 60 s | 0 | 345 s |
| 3 — unavailable instance type | Correct the `aws.Machines` type list; AWS has no `m7i.giant` in the region | 3 / 60 s | 0 | 345 s |
| 4 — start script exits 1 | Correct `start_script`; the message names the script and exit code | 604 / 720 s | 1 | 605 s |
| 5 — security group blocks the controller | Check that the security groups and subnet let the worker reach the controllers | 1122.868 / 720 s to event | 1 | 130 s |
| 6 — nonexistent launch template | Correct `launch_template`; the message names the missing test template | 3 / 60 s | 0 | 350 s |

Read each message by eye. For cases 1, 2, 3, 4 and 6, the machine-scale
problem, pod refusal text and event message matched within the deadline. The
subsequent samples retained that text, with one event and one delivery over
25 minutes across three requests per shortage. In case 5 the late message
matched the sampled reasons in the scale and pod once they appeared, but the
samples did not have it throughout. This was an actual unreachable worker
that launched and shut itself down, so a zone refusing the instance type
does not explain the missed deadline.

- **7 — self-termination.** In case 4 the single worker ended at +43 s from
  launch. In the separate controller-off observation, the controller stopped at
  +11 s and the worker ended at +39 s. Case 5 measured +512 s, and +510 s with
  the controller stopped at +12 s. All four ended with
  `Client.InstanceInitiatedShutdown` within 600 s. No worker joined in either
  refusal, and no second worker launched during either 25-minute refusal window.
- **8 — worker too small after joining.** The one `m7i.large` joined with 1.6 GiB
  available for pods. The 5 GiB pod never ran. There was one launch across five
  capacity requests over 35 minutes.
- **9 — repair.** All six pods ran within 1200 s, and the machine-scale problem
  was empty on recovery. Checks for the old pod refusal text passed in the five
  cases with a message captured during initial polling. Case 5's check returned
  PASS with an empty message captured at timeout, so that assertion did not
  independently verify removal of the late refusal text from the repaired pod.
- **10 — credentials.** All five current-product parts passed the configured
  scan of worker consoles, controller journal and store, API answers and events,
  run logs and webhook bodies for join tokens, API keys and AWS credentials.
- **Negative control.** The 1.2.5 handler (`30f96d2e9977` with the documented
  fixture patch and two metadata hops) started two workers for the 80 GiB pod.
  The second started after the first joined, within a 179 s check run. The pod
  stayed waiting. The pod requested 0.25 CPU on a controller with 0.2 available.

### Reproduce

See [EXPECTED.md](../../helpers/VAWS-002/EXPECTED.md) for the fixture and
sampling rules. Run from the repository root with the refs above.

```sh
scripts/aws/check run VAWSA-002 VAWSB-002 VAWSC-002 VAWSD-002 VAWSE-002 VAWSF-002 --ref 87d7e5d0980edb9172c83dd851d94ef05d75eea3
```

The raw run bundle is retained privately. The remaining diagnostic attempt at
this point was `VAWSD-002` only, to check the first-request-to-refusal timing and
the repaired pod's reason against the refusal text.
