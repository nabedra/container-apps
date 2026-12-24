# VAWS-002 — FAIL (attempt 1 of 2)

The unreachable-worker case reported the refusal after **1122.868 s**, exceeding the
720 s limit by 402.868 s. The first polling phase expired at +811 s with no
`capacity.failed`, no machine-scale problem and only the generic scheduling reason
on the pod. The Events API timestamps give the elapsed time from the first
`capacity.needed` to `capacity.failed` for the same shortage. The late reason
appeared in subsequent machine-scale and pod samples. The 25-minute count was one
event and one webhook delivery across three requests for that shortage.

## Run

Real AWS in us-east-1, one controller per part, `MachineScale(min=0, max=4)`,
a recording webhook and a separate shortage for each fault. EC2 was polled every
10 s by the harness. Product and check source
`87d7e5d0980edb9172c83dd851d94ef05d75eea3` (nca 1.2.6), runner harness
`7dd29dcde63b7559a3c5d25233e5c39db934b919`. The archived release path identifies the
product commit. A binary SHA-256 was not recorded in the collected files.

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

## Reproduce

See [EXPECTED.md](../../helpers/VAWS-002/EXPECTED.md) for the fixture and
sampling rules. Run from the repository root with the refs above.

```sh
scripts/aws/check run VAWSA-002 VAWSB-002 VAWSC-002 VAWSD-002 VAWSE-002 VAWSF-002 --ref 87d7e5d0980edb9172c83dd851d94ef05d75eea3
```

The raw run bundle is retained privately. The remaining diagnostic attempt is
`VAWSD-002` only. Check the first-request-to-refusal timing and the repaired
pod's reason against the refusal text even if that text arrives late.
