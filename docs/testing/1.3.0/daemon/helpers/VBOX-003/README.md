# VBOX-003

Use an exclusive Linux x86_64 KVM host with the
[VBOX-023 prerequisites](../VBOX-023/README.md), Python 3.11 or newer,
OpenSSH, strace, iproute2 and nftables. The console must have no existing
sandbox units, sandbox namespaces or ingress. Run on a quiet machine with a
unified cgroup hierarchy, at least 10 GiB of memory and room for a sparse
40 GiB XFS image. The driver leaves 9 GiB available for sandbox placement.
The outer Docker engine must have the registry, BusyBox and the Python image
described in VBOX-023. Use the same signed release staging scheme and XFS
tools as that record.

```bash
d=docs/testing/1.3.0/daemon/helpers/VBOX-003
bash "$d/build.sh" ../build-003
bash "$d/run.sh" ../build-003 "$proof" "$stage" vbox023-python:da3428a54 all
```

For scheduling, replace `all` with `first` and then `rest` in separate
invocations. The two subsets are disjoint. The first is the single
command group, including the metadata and reservation checks. The rest
covers all other cases. Do not run `all` after the two subsets.

The runner uses the repository's app runtime double, VBOX-013's private
bridge and real Linux policy, the production daemon, the production HTTPS
ingress on loopback sockets and real guests. The cluster lives in a private
network namespace. Its mount namespace preserves the system manager's
view of named network namespaces and exposes the host's CPU counters.
Ingress activation uses inherited sockets and private directories.
The wrapper refuses changes to the host's ingress units. Guest systemd
units run normally. The driver and CLI copies use the temporary public
release key from VBOX-024. Only the local inventory, counts, timing,
fixed error categories, guest boot IDs and SHA-256 values go to stdout.

Each group starts a Python server with a fresh random marker and a buffer
of the requested size in memory. The server reports its Linux resident
size and boot ID. A barrier releases all callers together. Commands and
OpenSSH also read their current boot ID independently of the server.
The forwarded TCP and HTTPS clients each open a fresh connection. HTTPS
uses the sandbox URL and verifies its host against a temporary wildcard
certificate. Check the committed waking, starting and running events
and the incarnation counter in the controller's read-only SQLite view.
The record has no `updated_at` field. The runner reports the latest event
time in `last_change`, plus `used_at` and `restarted_at`, in milliseconds.

Only the single functional command group uses a temporary strace reader
for the daemon's engine calls. The reader classifies messages in memory and
emits fixed labels. The 20 + 20 timed command groups use no tracing. They
measure from the SDK call to the complete command response and use the 19th
of 20 sorted durations for p95. A lost program fails the sample. When a
disk boot changes the boot ID, the next sample gets a fresh resident
program so its input is still valid. Report fallback durations separately
from successful wake durations.

Each hold has its own sandbox. The CPU loop spends six seconds of process
time over 60 seconds of wall time as a background job. Check no sleep
event through release, then read the state without accessing the guest.
The idle control and default sandbox have no commands. The capacity case
fills the remaining available memory with a separate live sandbox and
times one guest write on the box whose disk is pinned there.

After the first recorded failure, use `resume` in a fresh clone for the
remaining attempt. It runs the failed command group and the outstanding
cases and skips the successful reads and lists. No retry is automatic.
For the original `first` output saved as `first.txt`, extract only the
relevant system log entries with the following command on the same host.

```bash
sudo -n python3 -I -B "$d/journal.py" first.txt
```
