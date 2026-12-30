# VBOX-021 · every sentence observed, on two builds

On 2026-12-30 the whole record ran again on the changed launcher and held. A new
engine's KVM node is now open to all for about 45 ms, until its user is known. During
that time neither a user without rights on the host nor another engine could reach it.
The status table holds the verdict.

| Build | Launcher | Result |
| --- | --- | --- |
| `791e33558`, attempt 2 of 3 | The daemon hands the nodes over once the engine answers | Every sentence and the control. [Output and hashes](assets/VBOX-021/handed-over-later.txt) |
| `b21858253`, attempt 1 of 3 | systemd handed them over before the engine started | Every sentence and the control. [Output and hashes](assets/VBOX-021/separate-users.txt) |

Both ran on one EC2 machine (Linux 7.0.0-1021-aws, systemd 259, Docker 29.1.3), at
helpers `c2f213758` and `ec8491404`. `daemon`, `guest`, `sdk` and `scripts` were those of
the build. [Fixture and commands](../../helpers/VBOX-021/README.md)

## On `791e33558`

| Asked for | Observed |
| --- | --- |
| Distinct non-root users | Users and groups 63629 and 62484, no further group. Each disk belongs to its own engine's user |
| Distinct namespaces | Network and mount namespaces differ from each other and from the controller |
| Syscall filtering, no host privileges | All 14 threads of each engine filtered, all five capability sets empty, no new privileges |
| Access to the VM device | Each engine holds a KVM node of its own: its user, mode 0600. TUN likewise. The device rule names these two and refused the host's disks, loop control, FUSE and userfaultfd |
| No other box's disk or controller state | Opened with each engine's real user and groups: by path both are missing (ENOENT). Handed over directly, the peer's disk, the database and the peer's nodes are refused (EACCES) |
| Limits matching the allocation | 1 vCPU, 1 GiB RAM, 2 GiB disk, 100,000 µs CPU per 100,000 µs, no swap, MemoryHigh 1,116,733,440 and MemoryMax 1,385,168,896 bytes |
| 60 s of pressure | One guest kept writing 704 MiB for 60.011 s. The other returned its marker in all 60 one-second slots |
| Three bad guest messages | All rejected. Largest single allocations 32, 32 and 256 bytes, bound 65,536 |
| No crash, no use beyond the bound, no change to the peer | Same processes, states and markers. Peaks under pressure 870,866,944 and 127,397,888 bytes. No process killed for memory in either service or on the host |
| Control: the same probe reads its own marker | Yes, by path and by handle, for both engines |

**One box stopped and started again.** Its new engine got user 63876 and its disk
changed from 63629 to 63876. While it slept, the peer could open neither its disk nor
its saved memory. The peer kept its process and marker, and both engines passed the
whole inspection again.

## While the node is open to all

Root watched the folders and nodes. User 65534 on the host and the engine that already
ran tried without pause to open them by their host path, and through the new engine's
process. Only tries that lie wholly inside the open time are counted here.

| Start | Node 0666 for | Tries by the host user | Tries by the running engine |
| --- | --- | --- | --- |
| First box | 49.1 ms | 3,111, all EACCES | none ran yet |
| Second box | 42.4 ms | 2,431, all EACCES | 1,275, all ENOENT |
| First box woken | 45.8 ms | 2,657, all EACCES | 1,927, all ENOENT |

* Outside these times every try was refused as well. Both folders were root's with mode 0700
  whenever the node was open. After it, both nodes had the engine's user and mode 0600.
* The running engine's `/dev` listed the same names throughout, and it had no mount of the
  other's nodes.
* In every round each loop also opened a node it may open, so its refusals mean something.
* What protects the node in this time is the folder, not its mode. A process that was
  handed the node then could open it. The refusals by handle above are from afterwards.

## How "limits matching allocation" was read

The rubric asks for "limits matching allocation" and "No host crash, allocation beyond
the configured bound or change to the peer". Since `b21858253` a service has two memory
limits. MemoryHigh is the guest's RAM plus the engine's 41 MiB, the only limit before.
MemoryMax is 268,435,456 bytes above it, room for file pages, because a guest with full
RAM was killed when it wrote to its disk or was saved.

* "Matching" was read as: the VM's RAM equals the request, and both limits equal what
  the allocation gives, worked out in the check and not read from the product.
* "The configured bound" was read as MemoryMax. During the pressure the peaks also stayed
  below MemoryHigh, so that sentence holds under the stricter reading too.
* Only the save went above MemoryHigh: the last peaks seen were 2,023,424 bytes above on
  `791e33558` and 1,613,824 on `b21858253`. The engine's own memory (anonymous and shared)
  was below MemoryHigh at both inspections, after the pressure, at the last look during the
  save and at the end. Those are single readings, not peaks.
* The kernel never lets a service pass MemoryMax, so a peak below it proves little. What
  can fail is the comparison of the limits and the count of killed processes.

## Can the check fail?

Before the run it refused the values of the failed run (one user, one group, host group
991, one disk owner), each overlap alone, and eight wrong memory values. In rehearsals two
stand-in services with one shared user failed, and one of them read the other's disk
marker through a handle. A device rule with FUSE added failed too. A service at its limit
raised both kill counters. [Stand-ins](assets/VBOX-021/stand-ins.txt)

The loops above got in when the folder was open to all, and when it was mounted into the
running service. [Stand-ins for the open node](assets/VBOX-021/stand-ins-open-node.txt)

Not observed: the userfaultfd node, which an engine gets only when it wakes a box whose
memory had grown.

## Earlier

On `b21858253` the numbers were: users 62914 and 64724, then 62015 after the restart with
the disk following, 704 MiB for 60.016 s beside 60 of 60 probes, and peaks of 870,932,480
and 129,257,472 bytes.

On 2026-12-29 at `7d2e0f942` both engines ran as user and group 61208, so the record
failed. Every other sentence held. [Output](assets/VBOX-021/run.txt)
