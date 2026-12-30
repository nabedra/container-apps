# VBOX-016

One EC2 machine runs the whole record. From the root of a pushed clone in WSL:

```bash
h=docs/testing/1.3.0/daemon/helpers
python3 -I -B -u $h/shared-ec2/run.py "$settings" --record VBOX-016 --commit HEAD --minutes 85 \
    --type m8i.xlarge --out ../out/VBOX-016 --image vbox023-python:da3428a54 --build $h/VBOX-016/build.sh -- \
    bash $h/VBOX-016/run.sh ../build ../proof ../stage vbox023-python:da3428a54 1h
```

A shorter last argument, such as `6m`, rehearses the fixture and is no evidence for the hour.
Any other Linux x86_64 host works with the [VBOX-023 prerequisites](../VBOX-023/README.md), the
staged runtime and a C compiler, with the exclusive guest slot. The runner waits for a one-minute
load below 8.

The VBOX-013 driver links the candidate daemon and uses LinuxNet on an isolated bridge. The app
runtime and ingress use the repository doubles. The VBOX-024 fixture signs the staged release and
substitutes a temporary trust root in the driver copy. A loopback Docker registry supplies the guest
image. A temporary 12 GiB XFS volume holds the machine data. The VBOX-025 object receiver and role
service stay local. The daemon must see the engines' control groups: without them it cannot tell
whether a sandbox is idle and never lets it sleep.

**Two clocks.** The driver alone loads `offset.so`. It adds a shared millisecond offset to
CLOCK_REALTIME and passes other clocks through unchanged. The deadlines in days read that clock. The
idle time before an automatic sleep is monotonic, so no offset reaches it, and `sleep_after=1h` takes
one real hour before the first shift. The same box then expires after 30 shifted days. The host clock
never changes. Check the controller's clock via machine metadata after each shift, which ends five
seconds before a removal deadline. Time then runs normally across it.

**Order.** First the store: sleep two machines in reverse creation order and wait for both final
copies before applying pressure. Free space to wake the evicted guest and check object downloads and
its file. Then, without a store, the box with `sleep_after=1h` gets its last use. The removals take
the first minutes of its hour and count its 2 GiB apart. With two 4 GiB disks charged, another 4 GiB
request exceeds the available space. Check the pending request and release it before removing a
running and a manually sleeping sandbox. Read the allocated disk count and check for the actual disk
file at each removal. After the hour come the shifted deadlines. The two controls run from the first
minutes of the hour through day 31, checked by guest process identity and state.

The line `exit status of each part` near the end gives eviction, begin, removal and lifetime one each.
[engines.py](../VBOX-003/README.md) writes down every engine's memory events, unit result and kernel
lines to `$RECORD_OUT`, together with the daemon's log.
