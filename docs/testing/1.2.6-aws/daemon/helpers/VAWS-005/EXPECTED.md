# VAWS-005: what counts

Real AWS. One controller (the test machine) and `t3.medium` workers. `idle_after` is 60 s on this cluster. The
check has two parts in one run: first a job of its own for `capacity.needed` and `machine.idle`
([handler.py](handler.py), `aws_role=True`) beside `aws.Volumes()`, then `aws.Machines("t3.medium")`. A plain
webhook for `machine.joined`, `machine.left` and `capacity.failed` is deployed before both and served over TLS
on the controller. EC2 is asked about every instance and disk.

A sentence is `PASS` when every part held, `FAIL` when one did not (a limit that passed counts), else
`NOT OBSERVED`, which is also the result of a step that could not start. `aws.sh` exits 0 only if the seven
sentences and the control are all `PASS`.

| # | Pass criteria | Observed by | Counts as true | Limit, and the product's interval |
|---|---|---|---|---|
| 1 | A plain webhook for `machine.joined`, `machine.left` and `capacity.failed` gets each one exactly once by event ID, signed, for a machine that comes, one that goes and one refusal | At the end of the run: the cluster's events of the three types since the webhook was deployed, and every delivery received, verified with `webhook.verify` | For each type at least one event, and the delivered event IDs equal the events' IDs, none twice; every delivery verifies with the secret | Read 60 s after the last event counted: a delivery that failed is tried again within that |
| 2 | A custom job for `capacity.needed` and `machine.idle` with `aws_role=True` works beside `aws.Volumes()`: it starts and ends a machine with the region and keys it finds in its environment, and a persistent volume works on that machine | An app that requires a label only this job's machines have, with a persistent volume. The job prints the names of the variables it found (never values) and uses `boto3` with nothing else configured | The six variables of `aws_role` are there; the machine that joins is the instance the job tagged; 16 MiB written by the pod read back with the same SHA-256, the disk attached to that instance in EC2; after the app is removed the instance is shutting down or terminated and the machine is gone | 15 min to join, 10 min to ready, 10 min to end. `capacity_grace` 30 s, `idle_after` 60 s |
| 3 | A second handler for the same event is refused by name | Deploy another job `on=["capacity.needed"]`, and a second `aws.Volumes` with another `id` | Both deploys raise an error that names the job that holds the event, and the list of jobs is unchanged | Answered by the deploy |
| 4 | A custom handler calls `cluster.machines.failed(...)`, and the reason shows in the three places | An app that requires a label for which the job calls `failed()` twice with one text. The pod's `message`, `machine_scale.get().problem`, the events | The text is in the pod's message and in `problem`, and exactly one `capacity.failed` event carries it 90 s later | 4 min to the pod, 60 s to the other two |
| 5 | A worker whose instance is ended in EC2 is removed from the cluster within 5 minutes, its pods run elsewhere, and at the maximum a new machine takes its place | `MachineScale(min=2, max=2)`, two replicas of 1.2 CPUs, so each worker holds one and a `t3.medium` holds no second. `terminate-instances` on one | Not listed within 5 minutes; a new worker becomes active with the maximum still 2; both replicas ready, one on the new worker | 5 min to removal (unreachable after 60 s), 10 min to the new machine, 7 min to ready |
| 6 | A worker that is only cut off from the network for 5 minutes is not removed | A unit on the worker drops all its traffic but loopback for 300 s, then restores it. The machines are listed every 10 s until 30 s after | The cluster lost it (`unreachable` seen and `machine.lost` for it), `aws.Machines` ran for that event, the worker was listed at every look, is active again, and its instance is running | 9 min. Unreachable after 60 s |
| 7 | A job without `aws_role` finds no AWS key, region or instance ID in its environment, and `aws_role` on a job that isn't infrastructure is refused | A plain job and an infrastructure job on `machine.lost`, both without `aws_role`, print the names of variables that begin with `AWS_`, are `NCA_INSTANCE_ID` or hold something shaped like a key ID, instance ID or region. The refused deploy goes to the API as it is, past the SDK | Both print an empty list; the deploy is refused with an error that names `aws_role`, and no such job exists | 5 min |
| Control | Negative control: with a helper that doesn't listen to `machine.lost`, (5) fails | `aws.Machines` deployed again with `machine.lost` taken out of `on`; one worker ended | The `machine.lost` event is there and the worker is still listed 6 minutes later | 6 min, longer than the 5 of (5) |

## Readings

- **(2) "starts and ends a machine".** The job starts a worker from the same Ubuntu AMI as the controller and installs Docker and the program under test
  through the check's start script, then runs the join script of `cluster.machines.invite`. The program is not
  published, so it can't come from the join script.
- **(3) "for the same event".** Tried for `capacity.needed` and for `volume.*`. `machine.lost` is not one of
  them: the control-free run already has two jobs on it (`aws.Machines` and the check's watching job).
- **(5) "at the maximum".** The two workers are both needed: each replica fills one. A replacement is
  therefore the only way for the ended worker's pod to run again.
- **(6) "cut off from the network".** The worker drops the traffic itself; nothing in AWS's network is changed,
  which the test role may not do. EC2 still shows it running, which is what the row is about.

## What could make it wrong

- FAIL without a defect: no `t3.medium` in the zone; a pull or `apt-get` fails on a new machine; AWS takes
  longer than usual to start one.
- PASS with a defect: (6) passes if the helper never asks EC2 and simply removes nothing. Sentence (5) is what
  catches that. (7) looks at variable names and shapes: a key under another name and shape would not be seen.

## Run

```sh
scripts/aws/check run VAWS-005
```

About 60 minutes, one controller, at most 3 `t3.medium` workers (usually 2), one disk of 1 GiB.
