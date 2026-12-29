# VBOX-008 · PASS

On 2026-12-29 a replacement on a second EC2 worker recovered **7.115 s**
after fencing. The newest recovered write was **250.795 s** old. Both
measurements were inside the 600 s and 300 s limits. One run at
`e9b95e0fa4ac0880a7ac067fa891820c386ecef6` included the negative control.

[Repeat the check](../../helpers/VBOX-008/README.md) ·
[Measurements and numbered writes](assets/VBOX-008/run.txt) ·
[Runner result](assets/VBOX-008/done.json) ·
[EC2 and cleanup](assets/VBOX-008/ec2.json)

The guest synced a numbered timestamp every second, starting at time
zero. The witness saw 661 writes by minute 11 and 60 more during 60.0 s
of isolation from the controller. In total it read 722 consecutive
writes on the original disk, 0.9998–1.0002 s apart. The second host
had no writer or disk trace in 1,790 samples before the fence.

The observer used SSH and read both virtual disks outside the guests.
After stopping the first worker daemon and hypervisor, the check waited
for the controller to mark it unreachable and forced removal. Machine 3
booted in place of machine 2 with a different boot ID and a new
`restarted_at` of 21:04:04.245 UTC. The recovered log matched entries
1–472 exactly. The SHA-256 of the original 64 KiB file matched on both
boots. The first worker restarted with its old state. In 30.086 s it
made zero writes while the replacement wrote 31 entries.

The check saved a named disk, then wrote distinct markers and immediately
slept each of two guests on machine 3. After both copies completed,
`machine.idle` named their worker. A custom responder drained it and
requested shutdown. EC2 confirmed termination before either wake. Both
guests returned their own final markers on machine 4, a fresh enrollment
on the first EC2 host with a new XFS filesystem. The saved disk started
there with its separate marker.

**Without a store**, a sleeping disk kept machine 4 running for two
eligible windows of 20.814 and 20.756 s. Neither produced an idle event
with the threshold set to 15 s. After permanent EC2 termination and
removal, the guest reported a failed disk with no machine, copy or restart
even with another ready host.

Three on-demand m8i.xlarge instances in us-east-1 used nested KVM,
Intel Xeon 6975P-C, Ubuntu 26.04, Linux 7.0.0-1021-aws and Docker 29.1.3.
All loads were below 8. The daemon library ran in a signed-fixture driver
with SHA-256 `b61dbb491b9686a9658d8ba9a65900feb6ca4c3cb5fe64fa1693c694e5c93ced`.
The runner recorded 19 minutes and $0.29 against a $0.706 reservation.
All instances terminated. Zero run volumes or temporary S3 objects remained.

**Scope.** Recovery and return used live EC2. The test controller role
does not grant nested types or the sandbox object prefix. The runner
provisioned the hosts and the cluster used the VBOX-025 controlled store.
This run does not establish real S3 permissions or automatic return by the
stock AWS handler. AWS denied the local runner's quota lookup. The recent
32-vCPU VBOX-001 launch and zero other on-demand usage informed the
12-vCPU reservation.
