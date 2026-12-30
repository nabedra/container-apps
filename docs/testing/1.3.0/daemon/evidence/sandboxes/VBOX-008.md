# VBOX-008 · every sentence observed

On 2026-12-30 the whole record ran on the final product commit `18ad54a4c`
with the engine and tools disk built for it. A replacement on a second EC2
worker recovered **8.118 s** after fencing. The newest recovered write was
**250.740 s** old. The limits are 600 s and 300 s. The run included the
negative control. It was attempt 1 of 3 in this round. The status table
holds the verdict.

[Repeat the check](../../helpers/VBOX-008/README.md) ·
[Measurements and numbered writes](assets/VBOX-008/second.txt) ·
[Runner result](assets/VBOX-008/second-done.json) ·
[EC2 and cleanup](assets/VBOX-008/second-ec2.json)

**Why again.** `0268faaec` and `eb8cefe67` (merged as #1093) changed what a
sandbox becomes when its engine ends or a start fails, and how the disk of a
stopped sandbox is copied to the store. The first run was on `e9b95e0fa`.

## Machine loss

The guest synced a numbered timestamp every second, starting at time zero.
The witness saw 661 writes by minute 11 and 60 more during 60.0 s of
isolation from the controller. In total it read 722 consecutive writes on
the original disk, 0.9998 to 1.0002 s apart. The second host had no running
engine for this sandbox and no trace of its disk in 1,786 samples before the
fence. The observer used SSH and read both virtual disks outside the guests.

| After the fence | Observed |
| --- | --- |
| Replacement | Machine 3 instead of machine 2, with a different boot ID and `restarted_at` 06:09:14.133 UTC |
| Numbered writes | Entries 1 to 472, equal to the observed ones. The next 250 were newer than the last copy and are lost |
| Original 64 KiB file | The same SHA-256 on both boots |
| First worker, restarted with its old state | 0 writes and no running engine in 30.074 s, while the replacement wrote 31 entries |

The fence stopped the first worker's daemon and then its hypervisor. The
check waited until the controller called the machine unreachable, and
removed it by force. The replacement continued at entry 473.

## Return of a machine that holds only sleeping sandboxes

The check saved a named disk, then wrote distinct markers and immediately
slept each of two guests on machine 3. Both final copies were confirmed, and
two seconds after the second `machine.idle` named their worker. A custom
responder drained it and requested its shutdown. EC2 confirmed termination
before either wake. Both guests returned their own final markers on machine
4, a fresh enrollment on the first EC2 host with a new XFS filesystem. The
saved disk started there with its separate marker.

## Negative control, without a store

A sleeping disk kept machine 4 running for two eligible windows of 20.797
and 20.747 s. Neither produced an idle event with the threshold set to 15 s,
although another machine was ready. After permanent EC2 termination and
removal, the sandbox reported a lost disk: `failed`, with no machine, copy or
restart, and the reason names the missing stored disk.

## Fixture

Three on-demand m8i.xlarge instances in us-east-1 used nested KVM, Intel
Xeon 6975P-C, Ubuntu 26.04, Linux 7.0.0-1021-aws, systemd 259 and Docker
29.1.3. All loads were below 8. The daemon library ran in a signed-fixture
driver with SHA-256 `8809df24…`, the engine is `03463470…` and the tools
disk `40f65d51…`. The runner recorded 18 minutes and $0.29 against a $0.706
reservation. All instances terminated. No volume or temporary S3 object
remained.

**Adaptations of the helper** (`655555cb7`). No limit, count, control or
assertion changed.

- `ec2.py` names the final commit as the only one it accepts.
- `check.py` prints the error, the sandboxes and machines with their
  reasons, and the engines' results and journal when a step fails. It was
  not needed in this run.
- The local side used the Python environment of the shared EC2 runner, the
  round's shared cargo slots and `docker save --platform linux/amd64`.

A rehearsal of the fixture ran before with an earlier engine: both workers
joined and one guest wrote, slept and was copied. It judged no sentence and
cost $0.03.

**Scope.** Recovery and return used live EC2. The test controller role does
not grant nested types or the sandbox object prefix. The runner provisioned
the hosts and the cluster used the VBOX-025 controlled store. This run does
not establish real S3 permissions or automatic return by the stock AWS
handler. Two paths of #1093 are outside this record and did not happen
here: the copy of a disk whose engine ended by itself, and a start from the
store while the bucket can't be reached.

## Earlier run

**2026-12-29**, `e9b95e0fa`: the same result. Recovery after 7.115 s, newest
write 250.795 s old, the same 472 of 722 writes, control included, 19
minutes and $0.29. [Output](assets/VBOX-008/run.txt) ·
[result](assets/VBOX-008/done.json) · [EC2](assets/VBOX-008/ec2.json)
