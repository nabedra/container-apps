# VBOX-016

Use a fresh Linux x86_64 clone with the [VBOX-023 prerequisites](../VBOX-023/README.md),
the staged runtime and a C compiler. Reserve the exclusive guest slot.
The runner waits for a one-minute load below 8. The clock moves forward
only in this run's controller process. Never set the host clock.

```bash
h=docs/testing/1.3.0/daemon/helpers/VBOX-016
bash "$h/build.sh" ../build-016
bash "$h/run.sh" ../build-016 "$proof" "$stage" vbox023-python:da3428a54
```

The VBOX-013 driver links the candidate daemon and uses LinuxNet on an
isolated bridge. The app runtime and ingress use the repository doubles.
The VBOX-024 fixture signs the staged release and substitutes a temporary
trust root in the driver copy. A loopback Docker registry supplies the
guest image. A temporary 12 GiB XFS volume holds the machine data. The
VBOX-025 object receiver and role service stay local.

With two 4 GiB disks charged, another 4 GiB request exceeds available
space. Check the pending request without a store and release it before
removing a running and a manually sleeping sandbox. Read the allocated
disk count and check for the actual disk file at each removal. Enable the
store, sleep two machines in reverse creation order and wait for both
final copies before applying pressure. Free space to wake the evicted
guest and check object downloads and its file.

The driver alone loads `offset.so`. It reads a shared millisecond offset
for CLOCK_REALTIME and passes other clock requests through unchanged.
Check the controller's clock via machine metadata. Advance to five
seconds before each removal deadline and let time run normally across
it. Verify the two controls through day 31 using guest process identity
and state. The 1 h automatic sleep boundary is outside this run by
owner request. All sleep transitions used here are explicit.
