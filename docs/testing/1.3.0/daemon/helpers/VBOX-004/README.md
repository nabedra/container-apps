# VBOX-004

One sandbox, five live copies of it, 20 forks in all, the pause each fork causes in the original,
and a guest whose random state is really copied, which has to fail the random-state check.

It runs on its own EC2 machine through the [shared runner](../shared-ec2/README.md). From the root of
a clone in WSL, after a push, with `SETTINGS_ROOT` as the folder of the Nabedra repositories and `STAGE` as
the folder `scripts/sandbox/build-runtime` made from the same commit:

```bash
h=docs/testing/1.3.0/daemon/helpers
image=ghcr.io/nabedra/nca-sandbox:pyimport-local # built from scripts/sandbox/image
python3 -I -B -u $h/shared-ec2/run.py "$SETTINGS_ROOT" --record VBOX-004 \
    --commit HEAD --minutes 45 --disk 150 --quiet --stage "$STAGE" --out ~/nca130r/out/VBOX-004-1 \
    --image vbox023-python:da3428a54 --image $image --build $h/VBOX-004/build.sh -- \
    "sudo chmod 600 /dev/net/tun && bash $h/VBOX-004/record.sh ../build ../proof ../stage $image vbox023-python:da3428a54"
```

`--copies 2 --forks 3` at the end of the command gives a short rehearsal.

| File | What it does |
| --- | --- |
| `record.sh` | The control, then the record, each with its own cluster. Both always run. |
| `run.sh` | One signed private release, one controller, one XFS volume and one listener, all removed at the end. |
| `check.py` | Drives the Python SDK and prints every compared value. `NO` marks a false sentence. |
| `server.py`, `beat.py` | The programs in the source. They reach a copy only with its RAM. |
| `page.mjs` | Types into the page in the product's own Chromium, and reads the same tab in a copy. |
| `build.sh`, `unseeded.sh` | The driver, and the runtime of the control. |

## How each sentence is observed

**The source** has 1 CPU, 2 GiB of RAM and an 8 GiB disk. `server.py` keeps 1 GiB of random bytes
resident, a random instance name and a counter in memory. It also rewrites 10 MiB a second, so it is busy.
A page in `nca-browser` holds a typed, never submitted value. `/marker` and `/data/notes` are on the disk.

**Random state.** The first command each copy ever gets reads 32 bytes from the kernel, then 2,047 more
such samples. The six first samples have to differ, and no sample may appear in two guests. `beat.py`
does the same from inside a program that was already running: it draws 32 bytes every 10 ms, and the
draws since the copy are compared too. Only digests leave a guest.

**The pause.** `beat.py` sends a datagram every 10 ms to a listener outside the guest. The kernel of the
host stamps its arrival, because the guest's own clock can stand still together with the guest. The pause
of a fork is the longest gap from the call until one second after its answer. The 95th percentile is the
19th of 20. `forks.txt` has one line for each fork and `gaps.txt` every gap from 15 ms.

**1 GiB resident** is shown at each fork. Inside, the server's own resident size. On the host, the pages the
engine holds for the guest's RAM just before and just after the fork, and what it wrote while it saved them.
All three have to be at least 1 GiB each time, and `forks.txt` has them beside the pause.

**The control** is a disposable runtime with two changes. The kernel's VMGENID driver no longer finds its
device, because its two ACPI names are overwritten in a copy of `vmlinux`. The guest agent is built from a
copy of `guest/` without its one call to `lifecycle::reseed`. Nothing in the product tree changes. Two
copies of such a guest go through the same check, which has to reject one. The kernel still renews its
state by itself every 60 seconds, so one of two copies can escape. The control also stops the engine of its
guest for 1.5 seconds, and the heartbeat has to show it.

At each fork the check prints the engine unit's result, its memory limits and `memory.events`, how much the
source's engine wrote and when, what it waited for, and what is new in the kernel's log. After a failure it adds the unit's journal.
