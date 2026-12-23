# Checks on AWS

```sh
scripts/aws/check run COR-305 REC-002 VLINK-007    # one machine each, all at once; returns when all are done
scripts/aws/check list                             # what runs now, and what the month has cost
```

Run it in the background: it waits for the results, copies them to a folder it prints, and exits 0 when every
check passed. It takes the product and the check from a pushed branch, by default the one you are on. GitHub
builds each commit once.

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

- The exit code of `aws.sh` is the result. Many `run.sh` scripts end with 0 on a failed check: read their result lines,
  for the product and for the control, and exit 1 when either is wrong.
- When a check has comparisons known not to hold, let it end `failed` and compare the list with the earlier run.
- Use containers as machines, as on the laptop, unless the record is about AWS, a kernel, a disk or a network.
- A bound in time that a record gives for "the laptop" holds for the reference machine (owner, 2026-12-23).
- These machines are faster than the laptop. A check that fails only here may hold a wait that was long enough only
  there: compare the wait with the product's own interval before you call it a defect.
- An EBS volume that a check makes is gp3, at most 20 GB, and carries the tag `nca-test=1`. Without the tag AWS
  refuses it. The check deletes it.
- The firmware names AWS, so NCA in containers asks for its cloud. It gets no answer, as on a host without the service.
- A build of 1.2.4 or older cannot start its network on this Ubuntu until `sudo apparmor_parser -R /etc/apparmor.d/wg`.
- Update checks: source `docs/testing/1.2.4/daemon/helpers/shared/final/aws.sh` for signed test
  releases. The machine makes its own release key; the laptop's stays there.
- `console.log` in the bucket grows while a check runs: `aws --profile nca-test s3 cp s3://.../console.log -`.

## Cost

A month has a limit, kept in the AWS stack. `run` starts nothing when the worst case of the run could pass it.
Every machine ends itself after its minutes, even when the laptop is off. Do not raise the limit, start machines
in another way, or leave one up to look around.

## Setup, once for an account

An administrator of the account does the first two steps; no key of an agent may.

1. Create the stack `nca-test` from [setup.yaml](../../../scripts/aws/setup.yaml) in CloudFormation, us-east-1.
2. Make an access key for the user the stack created.
3. In WSL, `aws configure --profile nca-test` asks for the key and puts it in `~/.aws`. It never goes into the
   repository, GitHub or a chat.
4. `scripts/aws/check list` answers when all is right.
