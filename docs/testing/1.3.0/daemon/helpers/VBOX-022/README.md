# VBOX-022

The check starts one EC2 machine with the [shared runner](../shared-ec2/README.md). Push the
candidate with this helper first. Then, from the root of the clone in WSL:

```bash
h=docs/testing/1.3.0/daemon/helpers
python3 -I -B -u $h/shared-ec2/run.py "$settings" --record VBOX-022 --commit HEAD --minutes 60 --quiet \
    --out "$out" --build $h/VBOX-022/build.sh \
    --image nca-live-machine:1 --image python:3.11-slim-bookworm --image busybox:stable \
    --image vbox023-python:da3428a54 -- \
    bash $h/VBOX-022/run.sh ../build ../proof ../stage vbox023-python:da3428a54
```

With `rehearse` as a fifth argument the run ends after a guest of the first update has started,
slept and woken, and judges nothing. With `second` it starts on 1.3.0 and rehearses what follows the
first update, again without judging. The images come from `scripts/live` (the machine) and
[VBOX-023](../VBOX-023/README.md) (the guest).

## The three versions

**1.2.12 is the published program.** `build.sh` downloads it from the GitHub release and checks the
release signature and the SHA-256. Only a release signed with the project's key would be accepted,
so the 113 bytes of that public key are replaced by the public key of this run. Nothing else
changes, the daily check included. The old SDK is the one of the tag.

**1.3.0 and 1.3.1 are the candidate,** built with that key and a check every 60 seconds, as in
VUPD-002, so that the second update does not take a day. 1.3.1 changes the version number. Its
sandbox runtime holds the same engine with one more byte at the end: another file with another
hash, which can read the memory of the first. The release profile uses 16 codegen units and no LTO.
The versions that may move to 1.3.0 come from `scripts/release/updates_from.json`, as in a release.

## The cluster

The [update fixture of 1.2.4](../../../../1.2.4/daemon/helpers/shared/final/README.md) starts three
controllers and two workers, each a Docker machine with its own systemd and Docker, a private HTTPS
source at 8 MB/s and a registry. `cluster.patch` changes one thing: the time of the daily check
follows from the random ID of the cluster, so `first.sh` creates and purges clusters on the
three controllers until that time is 5 to 17 minutes away. The others join the one that is kept.

Only worker 4 gets the formatting tools and a 20 GiB XFS filesystem, so both guests land there. Its
`/dev/kvm` belongs to a group without a name and `/dev/net/tun` is open to root only.

## What is asked

The only update actions are the initial source declaration and two changes of the files offered
there. The HTTP clients call a route and a pod on another machine, the deploy client rotates over
five apps as in VUPD-001. They start 45 seconds before the daily check, and before the publication
of 1.3.1. The status is read every 200 ms.

While a controller and then a worker moves, one updated controller, and one on 1.2.12 as long as
there is one, are asked for a sandbox and a sandbox key. A write that 1.2 knows goes to the same
controller just before and after each. All of them have to be on every controller at the end.

A server in each guest keeps a random value in its memory only. `/proof` is a synced file. The
engine is compared by process ID, start time, installation and hash. The two controls change the
memory image of a sleeping guest: the CPU model it was saved on, and then a state the engine
cannot read. Neither touches the disk.

Samples and the journals of the five machines come back in `files/`.
