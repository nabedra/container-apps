# VBOX-018

Use a fresh Linux x86_64 clone with the [VBOX-023 prerequisites](../VBOX-023/README.md),
KVM, Docker, systemd, nftables, br_netfilter and the [VBOX-024 XFS tools](../VBOX-024/README.md)
in `$proof`. Set `$stage` to the release runtime directory containing the engine,
remote, kernel, notice and guest tools disk. Use the local Python image built by
VBOX-023. Leave the host free of other sandbox runs and timed measurements.

```bash
h=docs/testing/1.3.0/daemon/helpers/VBOX-018
bash "$h/build.sh" ../build-018
bash "$h/run.sh" ../build-018 "$proof" "$stage" vbox023-python:da3428a54
```

Or on [one EC2 machine](../shared-ec2/README.md), which builds it too. It takes 6 minutes:

```bash
h=docs/testing/1.3.0/daemon/helpers
python3 -I -B -u $h/shared-ec2/run.py "$settings" --record VBOX-018 --commit HEAD --minutes 30 \
    --out ../out-018 --image vbox023-python:da3428a54 --build $h/VBOX-018/build.sh -- \
    bash $h/VBOX-018/run.sh ../build ../proof ../stage vbox023-python:da3428a54
```

The VBOX-024 signing fixture puts its temporary public key in copies of the
binaries. A private registry and release server supply the Python image and
runtime. The controller runs with an 80 GiB sparse XFS volume in a separate
network namespace. The VBOX-023 controller setup gets a 600 s readiness
deadline. The app runtime and ingress use integration doubles. A Docker
listener gets the address the controller assigns to the db app. A second
listener in a routed namespace stands in for the external service. No route
leaves this network. LinuxNet installs the policy and reads the kernel
counters. Each transfer uses a separate window of signed webhook records.

The external listener is on the same host as the guest, so several CPUs would
handle its one connection. Packets then overtake each other, TCP sends some
again and the meter rightly counts them twice. A network card keeps one
connection on one CPU, so run.sh sets `rps_cpus` of the `outside` link to 4.
Around each transfer the check prints the segments sent again (RetransSegs)
and those received twice (TCPDSACKRecvSegs) at the origin and in the guest, the
packets and bytes in `nca_meter`, and the errors of the guest and the listeners.
During the sleep and the wake it follows the engine's memory events.

The HTTPS receiver verifies every delivery with the Python SDK and checks
one modified copy. It counts a batch ID only once. The check compares the
signed start and end times with controller events in the read-only state
database. CPU and memory reservations start at placement, change at the
resize request, stop when the machine is asleep and resume on placement
after wake. The disk stays reserved through sleep. Removal ends all three.
A window may begin before placement or end after removal, so only the
overlap with each reservation counts. The check compares each quantity
within 25 ms at its applicable rate and compares holdings at window end.
It prints the ID, kind, resource and both label sets of every record. The
machine labels are `pool=west`, set by the check, and `ingress=true`, which the
first machine has by itself.

The resized guest stays up while a second request waits under a zero-pod
quota for 30 s. The check reads its state, quota and disk holding at both
ends, then checks the event stream and all verified deliveries. The main
guest uses explicit sleep. There is no wake-latency target in this record.
