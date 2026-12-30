# VBOX-002

Start it with the [shared runner](../shared-ec2/README.md), from the root of a clone whose commit
is on GitHub. It uses the [Docker machines](../../../../1.2.4/daemon/helpers/shared/final/cluster.sh)
of the update checks.

```bash
h=docs/testing/1.3.0/daemon/helpers
image=vbox023-python:da3428a54   # from VBOX-023/Dockerfile
python3 -I -B -u $h/shared-ec2/run.py "$settings_root" --record VBOX-002 --out "$out" --minutes 40 \
    --image $image --image nca-live-machine:1 --image python:3.11-slim-bookworm --image busybox:stable \
    --build $h/VBOX-002/build.sh -- bash $h/VBOX-002/run.sh ../build ../proof ../stage $image
```

With `rehearse` as the last word it leaves out the leader change and the update. That tries the
readers and the comparisons on a calm cluster and is not a result of the record.

Use a new private build directory each time. It holds a disposable signing
key, local logs and binaries. Discard it after cleanup. The builder exports
the same product commit twice, substitutes a local public key on the two
exports and bumps the second package version to 1.3.1. The runner serves
the signed releases over HTTPS. On the worker the group of `/dev/kvm` has
no name and only root may open `/dev/net/tun`, the two things that stopped
an engine before `8d5278bfb`. Only the worker gets the disk formatters,
after the guest image has been pinned and included in the signed manifest.
The cluster uses a manual update request. All four running daemon hashes
must match the new binary.

A separate SDK process starts the foreground command and sends its first
acknowledged chunks to the observer over a pipe. The observer kills that
client with SIGKILL while it still has the stream open, then waits two
seconds so that output appears that nobody reads. After each event a
new client attaches through the next controller and consumes the backlog
plus 20 more lines. Stop the initial leader's daemon until the other voters
elect a replacement. Restore the follower before requesting the update.

The producer appends a marker on each start and flushes one eight-digit
line plus LF every 50 ms, odd lines to stdout and even lines to stderr.
After the update the last reader signals the producer to finish at a
whole second. The producer saves the count and elapsed time independently
and exits 17. Compare every offset, byte and per-byte stream label with
the generated expectations, then do the same on a fresh replay. For the
negative control a reader starts at zero while the command runs and
checks whether it repeats the acknowledged prefix.

The second command emits 4,352 numbered 4 KiB blocks. After it exits,
request byte zero and check the truncation signal, absolute offsets and
each retained byte against blocks 256 through 4,351 inclusive.
