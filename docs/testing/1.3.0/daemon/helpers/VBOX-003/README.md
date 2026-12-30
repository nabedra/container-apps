# VBOX-003

One EC2 machine runs the whole record in one build. From the root of a pushed clone in WSL:

```bash
h=docs/testing/1.3.0/daemon/helpers
python3 -I -B -u $h/shared-ec2/run.py "$settings" --record VBOX-003 --commit HEAD --minutes 45 \
    --out ../out/VBOX-003 --image vbox023-python:da3428a54 --quiet --build $h/VBOX-003/build.sh -- \
    bash $h/VBOX-003/run.sh ../build ../proof ../stage vbox023-python:da3428a54 all
```

`rehearse` in place of `all` leaves out the two waits of 660 s and takes 3 timed wakes in place of
20. It tests the fixture and is no evidence. `wakes` repeats only what a change to every wake
touches, described below, and `wakes-rehearse` does that with 3 timed wakes. [shared-ec2](../shared-ec2/README.md) explains the
runner. Any other exclusive Linux x86_64 KVM host works with the
[VBOX-023 prerequisites](../VBOX-023/README.md), Python 3.11 or newer, OpenSSH, iproute2, nftables,
10 GiB of memory and room for a sparse 40 GiB XFS image. It must have no sandbox units, sandbox
namespaces or ingress. The driver leaves 9 GiB available for sandbox placement.

The runner uses the repository's app runtime double, VBOX-013's private bridge and real Linux
policy, the production daemon, the production HTTPS ingress on loopback sockets and real guests.
The cluster lives in a private network namespace. Its mount namespace keeps the system manager's
view of named network namespaces and shows the host's CPU counters. Ingress activation uses
inherited sockets and private directories. The wrapper refuses changes to the host's ingress units.
Guest units run normally. The driver and CLI copies use the temporary public release key from
VBOX-024.

**Order.** The default box, the control and the three holds start together, each in its own
sandbox. The wakes through each route run beside them, then the forced sleep. The capacity case and
the timed wakes come last. From 500 s on they wait until the default box is asleep and the control
is over, so no timed wake runs beside the save of another box's memory.

**Uses.** Each group starts a Python server with a fresh random marker and a buffer of the
requested size in memory. The server reports its Linux resident size and boot ID. A barrier releases
all callers together. Commands and OpenSSH also read the current boot ID independently of the
server. The forwarded TCP and HTTPS clients each open a fresh connection. HTTPS uses the sandbox URL
and verifies its host against a temporary wildcard certificate from VBOX-019's web root. The release
root has no key usage, so strict clients refuse it: that was the HTTPS timeout of 2026-12-29.

**Counts and times.** The committed waking, starting and running events and the incarnation counter
come from the controller's read-only SQLite view. The runner reports the latest event time in
`last_change`, plus `used_at` and `restarted_at`, in milliseconds. A timed wake runs from the SDK
call to the complete command response, and p95 is the 19th of 20 sorted durations. A lost program
fails the sample. When a disk boot changes the boot ID, the next sample gets a fresh resident
program so its input is still valid. The CPU loop spends six seconds of process time over 60 seconds
as a background job. The capacity case fills the remaining memory with a separate live sandbox and
times one command on the box whose disk is pinned there.

**The short mode `wakes`** takes about three minutes. Judged: one burst of 50 commands, one forced sleep
with an open connection, and the 20 timed wakes at each size. Reported and not judged: five more wakes
at each size with the host's page cache emptied before each, to show what a wake from the disk
costs. They have their own exit status under `not_judged`, which the runner's exit status leaves
out. The line `dropped` gives the MiB in the page cache before and after, for the saved memory and for
the file that holds the volume. `disk_read_mib` in every group is what the machine's disk delivered
meanwhile. The line `checkpoint` shows the disk settings that the engine really used.

The volume is a file on the machine's disk, mounted through a loop device. The product does the same
where the data directory is not on XFS with reflink, such as Ubuntu's ext4. The host then holds the
file's pages in memory, even when the engine asks for direct I/O, and a wake soon after a sleep reads
nothing from the disk. The saved memory itself is a reflink and never has pages of its own in the
cache. So the wakes with an emptied cache also stand for a data directory that is on XFS already.

**A start from the disk is no wake.** When a sandbox can't get its memory back, the product starts it
from its disk in the same call and sets `restarted_at`. Every group shows that as `from_disk` and
fails. The line `finished` counts all groups and lists the ones that started from the disk.

**Exit status.** Every part prints a line `"case":"part"` with its own exit status and what failed, and
the last line lists them all. A failed part does not stop the others. A timed wake that loses its box
counts as infinitely slow and the next one gets a new box, up to three times.

**When an engine is killed or hangs.** `engines.py` reads the control group of every engine ten
times a second. The line `engines` in the output counts kills, waits at the memory limits and units
that failed. `$RECORD_OUT` gets one line for each engine with its limits and memory events, the
committed sandbox events, the units' journal, the kernel's lines about memory, processes and disks,
the daemon's log, and the threads of an engine that is starting for 5 s or going to sleep for 15 s. The
line `stuck` then shows how much CPU each of those threads used over half a second.
