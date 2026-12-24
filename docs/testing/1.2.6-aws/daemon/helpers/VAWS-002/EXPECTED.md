# VAWS-002: what counts as true

A refusal is told and costs nothing. The row is frozen in `../../rubrics/aws.csv`; the numbers below are
its sentences. `aws.sh` of each part ends with 0 only when every sentence it covers was observed and held.
Each prints one line per sentence: `PASS`, `FAIL` or `RESULT NOT OBSERVED`, with the case and the
measured value.

Run: `scripts/aws/check run VAWSA-002 VAWSB-002 VAWSC-002 VAWSD-002 VAWSE-002 VAWSF-002 --ref <branch>`

A real controller runs on the test machine, with the built-in settings. The helper is `aws.Machines` with
`image=` built from the commit (the published image does not exist yet; the built-in one is VAWS-004).
Machines are looked up on EC2 every 10 s by the run's tag (`ec2.log`).

## Parts

| Part | Cases | Sentences | Workers at most | Minutes (tool) |
| --- | --- | --- | --- | --- |
| `VAWSA-002` | 1 (type the role may not start: m7i.2xlarge), 2 (a 12 GiB pod, types m7i.large) | 1, 2, 9, 10 | 1 x m7i.xlarge | 90 |
| `VAWSB-002` | 3 (m7i.giant), 6 (launch template that does not exist) | 3, 6, 9, 10 | 1 x m7i.large | 90 |
| `VAWSC-002` | 4 (start script ends with 1) | 4, 7, 9, 10 | 2 x m7i.large | 90 |
| `VAWSD-002` | 5 (a security group that can't reach the controller) | 5, 7, 9, 10 | 2 x m7i.large | 90 |
| `VAWSE-002` | sentence 8 | 8, 10 | 2 x m7i.large | 67 |
| `VAWSF-002` | negative control | control | 2 x m7i.large, 2 hops | 57 |

A sentence that several parts carry (7, 9, 10) passes only when it passed in each.

## Sentences

| No. | How observed | True when |
| --- | --- | --- |
| 1 to 6 | From the time stamp of the first `capacity.needed` of the case, every 3 s: `machine_scale.get().problem`, the `capacity.failed` events of that shortage, the reason of the pod that is not ready. Then the same every 30 s until 25 min after that first event, and the deliveries at a webhook the check listens on | All three show the reason within 60 s (cases 1, 2, 3, 6) or 720 s (cases 4, 5); they hold the same text; the text matches what names the thing to change (case 1 `RunInstances` or not allowed, permission, policy; 2 `m7i.large` and memory or GiB; 3 `m7i.giant`; 4 start script; 5 security group, reach, 7400 or network; 6 the template's name); over the 25 min one event and one delivery; problem and pod reason never differ from it. In cases 1, 2, 3, 6 EC2 also shows no machine of the run started |
| 7 | Cases 4 and 5: every machine EC2 showed during the case. Then the next one that is launched: the controller (`systemctl stop nca`) is switched off until it is gone | Each was `terminated` at most 600 s after its EC2 launch time with `StateReason.Code` `Client.InstanceInitiatedShutdown` (its own shutdown, not a call from outside), with and without a controller, and none joined |
| 8 | A helper whose start script writes a config that reserves 6 GiB, so that an m7i.large joins with less room than the 5 GiB the pod asks for. Watched for 35 min | The machine joined, its allocatable memory is under 5 GiB (else NOT OBSERVED), the pod never ran, and EC2 showed exactly one machine started |
| 9 | After each case the helper is deployed again, repaired | The pod runs within 1200 s, `problem` is empty and no pod reason holds the old text |
| 10 | At the end of each part: every console output of every machine (kept while they ran), the controller's journal, its store files, `GET /v3/events`, the apps, jobs, secrets and machines answers, all run logs, all webhook bodies | None holds a `ncaj_`, `nca_tok_`, `nca_v1.` value, the check's API key, or an AWS access key or session token |
| control | The handler of 1.2.5 (commit `30f96d2e9977`) as a job, with `old-handler.patch` | A pod of 80 GiB and 0.25 CPU on a controller with 0.2 CPU available: a second machine is started for it after the first joined, within 25 min, and the pod does not run |

`old-handler.patch` adds only what the test account needs to let the old program start anything: the
owner's tags on the machine and its disk, the system image and security group (the old program relied on
the launch template for them, and the account's template has neither), and a start line that installs
Docker and hands nca over. The patch preserves how many disks the handler requests, their size and when it starts a machine.

## Readings

- "names what to change": a pattern can only tell that the right thing is named. Read the printed message
  once by eye before the row is signed.
- "exactly one capacity.failed event": counted for the shortage of the case's first `capacity.needed`.
  When nca asks again under a new shortage, that shortage's events are not counted against it.

## Cannot be told apart from a defect

A machine that m7i capacity refuses (no spare spot or on-demand in the zone) gives another message than the
case's; cases 4 and 5 then fail on the pattern. A repeat of the case in another zone is the way to tell.


## Focused controller-off verification

The owner authorized one additional diagnostic of case 5, criterion (7), after the second attempt
passed the reporting deadline but did not observe a repeat launch for the refused shortage. The
record also says none is started a second time for the same need. Observe the same controller-off
condition on the first instance of a fresh shortage. The normal A–F checks above retain their
original invocation, observations and time windows.

`AWS_PROFILE=nca-test scripts/aws/check run VAWSG-002 --ref <integrated-ref>`

The separate controller uses the case 5 security group and S3 start script, with the same helper,
webhook, MachineScale and 1-CPU pod. EC2 is still polled every 10 s; wait for its first launch and
stop the controller as soon as the watcher sees it. Confirm the security group from EC2 and that
the controller is inactive while the instance has yet to end. Watch for EC2 `terminated` within
600 s from the launch time with reason `Client.InstanceInitiatedShutdown`. Confirm the controller
is still inactive at the end. Restart it to remove the test app, inspect worker join events and
verify the worker list is empty; retain the normal fixture diagnostics and cleanup. This check
repeats only the missing controller-off observation (7). No refusal reason, repair, duplicate
launch or credential-scan trial from the previous attempts is required.
