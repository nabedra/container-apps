# VAWS-001: what is observed and what counts

The row is in [aws.csv](../../rubrics/aws.csv). Run all four parts on the commit that ships:

```sh
scripts/aws/check run VAWSA-001 VAWSB-001 VAWSC-001 VAWSD-001
```

The parts have their own IDs because the tool finds a record's script as `helpers/<ID>/aws.sh`. The record passes
when all four end with 0. Each prints `PASS`, `FAIL` or `NOT OBSERVED` for each sentence.

| Part | Sentences | Workers at most | Machine minutes |
|---|---|---|---|
| VAWSA-001 | preconditions, 1 to 6, 9 | 5 `m7i.xlarge` (4 are allowed by the row; a fifth is seen, not cut off) | 90 |
| VAWSB-001 | 7 | 2 `m7i.large` | 77 |
| VAWSC-001 | 8, 9 | 3 `m7i.large` and 1 `t4g.medium` | 90 |
| VAWSD-001 | the negative control | 1 `t3.small` (none should start) | 37 |

For the VAWS-001 diagnostic after the first attempt, use the standard launchers:

```sh
scripts/aws/check run VAWSA-001 VAWSR-001 VAWSS-001
```

Part A runs in full. `VAWSR-001` runs the explicit Debian AMI and launch template cases from part B.
`VAWSS-001` runs the three Debian choices and two Amazon Linux choices from part C and checks cleanup
(sentence 9). Carry forward the first run's Ubuntu 26.04 overrides from part B, all Ubuntu choices and
ARM from part C, and the negative control from part D. Find each diagnostic's launcher log under its
launcher ID in the retained run directory (`<run>/VAWSR-001/files/check.log` or
`<run>/VAWSS-001/files/check.log`). Read its evidence files under the corresponding `files/out/`
directory. The Python check still reports these observations against `VAWS-001`.

The owner authorized one final diagnostic for sentence 1 after the second attempt. Its focused
launcher is:

```sh
scripts/aws/check run VAWSM-001
```

This runs part A's original preconditions and sentence 1, using the same controller settings,
instance types, limits, and 30 s observation window after the join. The shared fixture records
diagnostics and cleans up the tagged test resources. The rest of part A is omitted for this
invocation; preserve all results from the first two attempts, including the negative control.
The ordinary part A launcher still runs all of its original sentences.

The controller is the test machine (4 CPUs, Ubuntu 24.04). Part A leaves 0.4 CPU allocatable. Three machine responders hold 0.1 CPU each, leaving 0.1 CPU for apps. The remaining parts leave 0.5 CPU allocatable. App pods must run on workers. `idle_after` is 1 minute in all parts (the row asks for it in sentence 6). The helper runs the image
built from `aws-handler/` of the commit, given as `image=`, because no image of an unpublished commit exists.
The owner's `tags=` are the ones the test account demands.

"EC2" means `describe-instances` filtered by this run's tag, asked every 10 s (`ec2.log`). "The machine says"
means the reporter that the start script leaves on each worker: `/etc/os-release`, the metadata service,
`lsblk`, marker files.

| Sentence | How it is observed | True when |
|---|---|---|
| Preconditions (`pre`) | The controller's `os-release`; its `HttpPutResponseHopLimit` in EC2; the actions of `HelperMachineRole` in the stack's template against the actions of `aws-handler/policies/machines.json` and `volumes.json` | Ubuntu 24.04; 1; the two sets are equal, leaving out `s3:GetObject` and `s3:PutObject` of the check's bucket |
| 1 | After deploying `MachineScale(min=1, max=4)` and `aws.Machines(["m7i.large", "m7i.xlarge"])`: NCA's workers, EC2, the machine | A worker is `active` within 300 s of the deploy; exactly 1 instance started 30 s later; `m7i.large`; `ubuntu:24.04`; the controller's subnet; the same security groups as the controller; every disk `Encrypted` |
| 2 | An app of 3 pods with 1 CPU each (one fits a 2-vCPU worker) | 3 ready pods on 3 different workers within 360 s |
| 3 | A pod with 3 CPUs, which only an `m7i.xlarge` holds | It runs within 600 s on a worker of type `m7i.xlarge` |
| 4 | A pod with an 80 GiB ephemeral volume (neither the controller nor a 50 GiB worker holds it) | It runs within 600 s; exactly 1 instance started from its deploy to 3 min after it runs; the pod is on it |
| 5 | An app of 12 pods of 1 CPU; 4 workers, then 10 minutes | The most EC2 showed pending or running is 4, in that time and in the whole run; some pods stay, and each says `at its maximum of 4 machines` |
| 6 | The apps removed | Within 900 s NCA has 1 worker and EC2 1 instance, which is that worker; every other instance is `terminated` |
| 7 | Three times, a new machine for one pod: with `os="ubuntu:26.04"`, with `ami=` (newest Debian 13), with `launch_template=`; each with `disk="60Gi"`, another subnet, two security groups, `role=`, `spot=True`, `start_script` and `tags` | Every setting is found in EC2 and on the machine (names in the output). `ami`: EC2's `ImageId` and `debian:13`. Template: its start script's file is there, the type is `m7i.large` although the template says `t3.small`, its 150 MB/s disk and its tags-in-metadata stand |
| 8 | For each value of the SDK's `os` list, and for ARM (`t4g.medium`), a worker made by raising `min`, then a pod on each | Each worker is `active`, runs a pod, and says the system of its value (a name alone: the newest of the list) and its processor. The `nca` on these workers is built as `release.yml` builds it (Ubuntu 22.04, stripped), for both processors |
| 9 | `MachineScale(min=0, max=4)`, then EC2 by this run's tag and by `nca-cluster` | Within 900 s no worker; no instance that is not terminated and no disk with either tag; every instance seen carried `nca-cluster` |
| Negative control | Part D: `MachineScale(min=1, max=4)` and 3 pods, no `aws.Machines()`, 600 s | The pods are not ready; EC2 showed no instance in any look; NCA has no worker |
