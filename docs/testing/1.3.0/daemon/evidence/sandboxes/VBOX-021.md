# VBOX-021 · every sentence observed

On 2026-12-30 the whole record ran again in one run, the restart of one box
included. Each engine now has a host user and a group of its own, and neither
could open anything of the other. The status table holds the verdict.

It ran on one EC2 machine at `ec8491404`, whose `daemon`, `guest`, `sdk` and
`scripts` are those of `b21858253` (Linux 7.0.0-1021-aws, systemd 259, Docker
29.1.3). This was attempt 1 of 3 in this round.
[Output and hashes](assets/VBOX-021/separate-users.txt) ·
[Stand-ins](assets/VBOX-021/stand-ins.txt) ·
[Fixture and commands](../../helpers/VBOX-021/README.md)

| Asked for | Observed |
| --- | --- |
| Distinct non-root users | Users and groups 62914 and 64724, no further group. Each disk belongs to its own engine's user |
| Distinct namespaces | Network and mount namespaces differ from each other and from the controller |
| Syscall filtering, no host privileges | All 14 threads of each engine filtered, all five capability sets empty, no new privileges |
| Access to the VM device | Each engine holds a KVM node of its own: its user, mode 0600. TUN likewise. The device rule names these two and refused the host's disks, loop control, FUSE and userfaultfd |
| No other box's disk or controller state | Opened with each engine's real user and groups: by path both are missing (ENOENT). Handed over directly, the peer's disk, the database and the peer's nodes are refused (EACCES) |
| Limits matching the allocation | 1 vCPU, 1 GiB RAM, 2 GiB disk, 100,000 µs CPU per 100,000 µs, no swap, MemoryHigh 1,116,733,440 and MemoryMax 1,385,168,896 bytes |
| 60 s of pressure | One guest kept writing 704 MiB for 60.016 s. The other returned its marker in all 60 one-second slots |
| Three bad guest messages | All rejected. Largest single allocations 32, 32 and 256 bytes, bound 65,536 |
| No crash, no use beyond the bound, no change to the peer | Same processes, states and markers. Peaks under pressure 870,932,480 and 129,257,472 bytes. No process killed for memory in either service or on the host |
| Control: the same probe reads its own marker | Yes, by path and by handle, for both engines |

**One box stopped and started again.** Its new engine got user 62015 and its disk
changed from 62914 to 62015. While it slept, the peer could open neither its disk nor
its saved memory. The peer kept its process and marker, and both engines passed the
whole inspection again.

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
* Only the save went above MemoryHigh: the last peak seen was 1,118,347,264 bytes, 1,613,824
  above. The engine's own memory (anonymous and shared) was below MemoryHigh at both
  inspections, after the pressure, at the last look during the save and at the end. Those
  are single readings, not peaks.
* The kernel never lets a service pass MemoryMax, so a peak below it proves little. What
  can fail is the comparison of the limits and the count of killed processes.

## Can the check fail?

Before the run it refused the values of the failed run (one user, one group, host group
991, one disk owner), each overlap alone, and eight wrong memory values. In a rehearsal two
stand-in services with one shared user failed, and one of them read the other's disk
marker through a handle. A device rule with FUSE added failed too. A service at its limit
raised both kill counters.

Not observed: the userfaultfd node, which an engine gets only when it wakes a box whose
memory had grown.

## Earlier

On 2026-12-29 at `7d2e0f942` both engines ran as user and group 61208, so the record
failed. Every other sentence held. [Output](assets/VBOX-021/run.txt)
