# Checks on AWS

## When to use AWS

Ask which observation would be missing on the laptop. Decide separately for debugging and for
the verdict. Calling a live AWS service from the laptop still counts as AWS.

| What the check must show | Where to run it |
| --- | --- |
| SDK and CLI contracts, scaling thresholds, HTTP concurrency, private wake, elections, failover or signed updates | Laptop. The [1.2.11 scaling checks](../../../docs/testing/1.2.11/README.md) used local traffic and controlled inputs. |
| Placement across labelled zones, API request shapes or Linux packet forwarding | Laptop with simulated metadata or provider replies. [1.2.8 NAT](../../../docs/testing/1.2.8/README.md) and [1.2.9](../../../docs/testing/1.2.9/README.md) VRLT-003 and VRLT-012 fit here. Record what was simulated. |
| Actual zone loss and recovery, EC2 launch and identity, IAM denial, EBS attachment, EFS mounts, NAT routes, load balancer drain or CloudFormation rollback | Use the real service. In 1.2.9 this covered VRLT-002, 004–010 and 013. A simulated response cannot prove what AWS did. |
| Both kinds of observation | Keep valid local evidence. [VCTL-006](../../../docs/testing/1.2.10/daemon/evidence/controllers/VCTL-006.md) checked worker limits and disk handoff locally. Only promotion under enforced three-zone placement went to AWS. |

Use AWS for required independent hosts, public reachability or hardware only when the cheaper
options cannot supply them. Preserve the environment for the product and its control.
[VFAST-005](../../../docs/testing/1.2.6/daemon/helpers/shared-older/READINGS-older.md)
needed four CPUs because the broken control met the bound on eight.

**When both places give the same evidence**, compare time until the round can finish. Include the
queue for a quiet laptop, builds, provisioning, the control and cleanup. Count time overlapping
other work only once. Use comparable past runs and current load. With no evidence of a saving,
stay local or use a free runner. Never run both just to time them.

Aim for at most 10% extra time. Use the laptop or free runner if the round takes up to 20% longer
there (24 minutes locally for 20 on AWS).
Above that, use the cheapest approved AWS capacity that removes the delay if its estimated cost
is small for the time saved. Move only the work holding up the round. If another check takes
30 minutes in parallel, saving those four minutes changes nothing. In the run note, name the
missing observation or give both time estimates and why extra capacity helps.

## Before reserving machines

- Inspect the existing helper locally for bad inputs, image references, setup order and assertions.
  Capture separate, non-sensitive observations for each assertion. In [VRLT-010](../../../docs/testing/1.2.9/daemon/evidence/rollout/VRLT-010.md)
  a DNS case mismatch stopped the SDK check. The failed run took 44 minutes.
- Follow [This machine](../../../AGENTS.md#this-machine) for credentials, STS and region. Check
  permissions where the call runs, quota, shared resources and the full reservation before launch.
  Use the bounded runner below. Keep its budget, lifetime, ownership tags and cleanup checks.
- Debug from saved observations locally when possible. Confirm provider-dependent fixes live.
  Within the remaining attempts, rerun only the failed part with its required dependencies.
  [VRLT-006](../../../docs/testing/1.2.9/daemon/evidence/rollout/VRLT-006.md) proved denial and rollback
  without launching the workers again. If live evidence is missing, report the gap. A change of
  venue grants no extra attempt.

## Running a check

```sh
scripts/aws/check run VCTL-006                     # only the live placement check
scripts/aws/check list                             # active machines and the monthly budget ledger
scripts/aws/check clean                            # removes what a dead run left over
```

Run independent AWS records together when they share no resources. Pass their IDs to one
`run` where supported. Run it in the background. It prints the results folder and exits 0
only for `passed` or `recorded`. It reads the product and check from a pushed branch,
by default the one you are on. GitHub builds the binaries.

| State | Meaning |
| --- | --- |
| `passed`, `failed` | What the check said. The verdict is still yours to write |
| `recorded` | The check ran to its end and only records (`judged: no`). Compare its results with `EXPECTED.md` |
| `machine` | The machine broke or ran out of time. It says nothing about the product and is no attempt of the record |

## What a record needs

`helpers/<ID>/aws.sh` runs the check, and its comments say what the machine must be. Leave out what you do not
need. It starts in the root of the commit.

```sh
#!/usr/bin/env bash
# minutes: 90
# timed: yes
# build: control docs/testing/1.2.5/daemon/helpers/VLINK-007/control.patch
set -euo pipefail
here=$(dirname "$0")
bash "$here/run.sh" "$NCA_BIN" "$RECORD_OUT/product"
if bash "$here/run.sh" "$NCA_BIN_control" "$RECORD_OUT/control"; then echo "the control passed"; exit 1; fi
```

| Line | Gives |
| --- | --- |
| `minutes: N` | How long the machine may live, 60 by default. Ask for what the check needs: the limit counts it |
| `timed: yes` | The reference machine: `m7i.2xlarge`, 8 CPUs, 32 GB, never taken back. Without it: 4 CPUs, 16 GB, spot |
| `machines: N` | N real machines. The check runs on `m1` and reaches the others with `ssh m2 sudo ...`; addresses in `$NCA_MACHINES` |
| `build: NAME PATCH...` | The product built with these patches, as `$NCA_BIN_NAME` |
| `build: NAME COMMIT` | The product of that commit, as `$NCA_BIN_NAME` |
| `judged: no` | The scripts only record. The good end is `recorded`, never `passed` |
| `ubuntu: 24.04` | Another Ubuntu than 26.04 |
| `role: helpers` | One machine that is a real controller: NCA on it may start and end EC2 workers. See below |
| `workers: N TYPE` | With `role: helpers`: the most NCA may have running at once. Several lines add up. Their price counts before the start |
| `hops: 2` | How many network hops from the machine its metadata service answers, 1 by default as on AWS |

- The exit code of `aws.sh` is the result. Many `run.sh` scripts end with 0 on a failed check: read their result lines,
  for the product and for the control, and exit 1 when either is wrong.
- When a check has comparisons known not to hold, let it end `failed` and compare the list with the earlier run.
- Use containers as machines, as on the laptop, unless the record is about AWS, a kernel, a disk or a network.
- A bound in time that a record gives for "the laptop" holds for the reference machine (owner, 2026-12-23).
- Machine speeds vary. A check that fails only here may hold a wait that was long enough only
  there: compare the wait with the product's own interval before you call it a defect.
- An EBS volume that a check makes is gp3, at most 20 GB, and carries the tag `nca-test=1`. Without the tag AWS
  refuses it. The check deletes it.
- The firmware names AWS, so NCA in containers asks for its cloud. It gets no answer, as on a host without the service.
- A build of 1.2.4 or older cannot start its network on this Ubuntu until `sudo apparmor_parser -R /etc/apparmor.d/wg`.
- Update checks: source `docs/testing/1.2.4/daemon/helpers/shared/final/aws.sh` for signed test
  releases. The machine makes its own release key; the laptop's stays there.
- `console.log` in the bucket grows while a check runs: `aws s3 cp s3://.../console.log -`.

## When NCA starts the machines

`role: helpers` gives the machine an IAM role that starts, tags and ends EC2 workers, makes disks and uses one EFS file
system. AWS itself refuses anything beyond the limits, with the same answer as for a role without the right.

```sh
# minutes: 90
# ubuntu: 24.04
# role: helpers
# workers: 4 m7i.xlarge
```

The check finds this in its environment:

| Variable | Holds |
| --- | --- |
| `NCA_TEST_TAGS` | A JSON object, for `tags=` of both helpers. Everything NCA makes needs all of these tags, and so does a disk that the check makes |
| `NCA_TEST_SUBNETS` | Three subnets in three zones, with commas. The controller is in one of them |
| `NCA_TEST_GROUP` | The controller's security group: its members reach each other |
| `NCA_TEST_OTHER_GROUP` | A group whose members do not reach a controller |
| `NCA_TEST_WORKER_PROFILE` | The only value for `role=`. It reads the binaries below and nothing else |
| `NCA_TEST_TEMPLATE` | A launch template for Ubuntu that differs from the defaults: `t3.small`, 40 GB with 150 MB/s, instance tags in the metadata. Its start script writes `/var/lib/nca-test-template` |
| `NCA_TEST_EFS` | The file system, empty at the start. Records that use it do not run at the same time |
| `NCA_S3`, `NCA_S3_<NAME>` | The binaries of `$NCA_BIN` and `$NCA_BIN_<NAME>` as `s3://...`. A worker without the role gets a link from `aws s3 presign` |

- Types: `t3.small`, `t3.medium`, `t4g.medium` (ARM), `m7i.large`, `m7i.xlarge`. Each takes 13 disks and more. System disks up to
  100 GB, others up to 20 GB, all gp3. Images of Amazon, Canonical and Debian.
- For a refusal by AWS, ask for something outside these limits, such as `m7i.2xlarge`.
- NCA above the number of `workers` ends the check as `failed`. A record that wants to see more than its bound allows for it.
- When the check ends, however it ends, all with its tags is removed: by the machine, again by `run`, and by the next `run` or
  `clean` if both died. Do not remove or change the three tags.

## Cost

Aim to cut AWS testing cost by at least 80% for comparable work. Compare billed cost and elapsed
time for rounds with the same coverage. Track reservations separately. The
[network runner](../../../scripts/aws/network.py) can book the full allowance even when setup fails
before any machine starts.

A month has a limit, kept in the AWS stack. `run` starts nothing when the worst case of the run could pass it.
Every machine ends itself after its minutes, even when the laptop is off. Do not raise the limit, start machines
in another way, or leave one up to look around.

## Setup, once for an account

An administrator of the account does the first two steps; no key of an agent may.

1. Create the stack `nca-test` from [setup.yaml](../../../scripts/aws/setup.yaml) in CloudFormation, us-east-1. After a
   change of that file, update it. Until then only records that need the new part refuse to start.
2. Make an access key for the user the stack created.
3. In WSL, `aws configure --profile nca-test` asks for the key and puts it in `~/.aws`. It never goes into the
   repository, GitHub or a chat.
4. `scripts/aws/check list` answers when all is right.
