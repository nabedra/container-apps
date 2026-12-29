# VBOX-002

Run from a fresh Linux x86_64 clone with an exclusive VM slot. Use the
[Docker machines](../../../../1.2.4/daemon/helpers/shared/final/cluster.sh)
and preloaded images for that fixture, including `nca-live-machine:1`.
The worker needs nested KVM, tun, systemd, a loop mount, passwordless sudo,
the [private XFS tools](../VBOX-024/README.md) at `$proof`, and the five
release files from `scripts/sandbox/build-runtime` at `$stage`.
Preload [the Python guest](../VBOX-023/Dockerfile) as `vbox023-python:da3428a54`.

```bash
h=docs/testing/1.3.0/daemon/helpers/VBOX-002
bash "$h/build.sh" ../build-002
bash "$h/run.sh" ../build-002 "$proof" "$stage" vbox023-python:da3428a54
```

Use a new private build directory each time. It holds a disposable signing
key, local logs and binaries. Discard it after cleanup. The builder exports
the same product commit twice, substitutes a local public key on the two
exports and bumps the second package version to 1.3.1. The runner serves
the signed releases over HTTPS. The worker resolves the existing nonzero
group ID of `/dev/kvm` in its own group database. The device must already
allow group reads and writes. Only the worker gets the disk formatters,
after the guest image has been pinned and included in the signed manifest.
The cluster uses a manual update request. All four running daemon hashes
must match the new binary.

A separate SDK process starts the foreground command and sends its first
acknowledged chunks to the observer over a pipe. The observer kills that
client with SIGKILL while it still has the stream open. After each event a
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
