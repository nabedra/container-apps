# VBOX-004

Use a fresh Linux x86_64 clone with an exclusive KVM slot, systemd,
iproute2, nftables and the [VBOX-023 prerequisites](../VBOX-023/README.md).
Use the local Ubuntu desktop image built from `scripts/sandbox/image`.
The private XFS tools belong in `$proof` and the matching five release
files including the copy-on-write engine in `$stage`. The fixture signs
the release locally and changes the trusted key only in temporary binary
copies. The volume is a sparse 72 GiB XFS file for six 8 GiB disks. The
controller uses LinuxNet and integration doubles for the app runtime and
ingress proxy.

From the Linux clone with these helpers, the commands for one run are

```bash
h=docs/testing/1.3.0/daemon/helpers
bash "$h/VBOX-013/build.sh" ../build
bash "$h/VBOX-004/run.sh" ../build "$proof" "$stage" ghcr.io/nabedra/nca-sandbox:wp7-local
```

The Python SDK creates a source with automatic sleep disabled and forks
it five times. Each VM gets one CPU and 2 GiB of RAM. The service listens
on guest loopback and hosts an empty input. Only the source fills it, via
the Chromium debugging protocol. The read checks the original tab ID,
title, URL, empty default and unsaved value. The server stores its own
random instance marker and a counter in memory. All six guests must
write different values to the same disk path and increment their own
counters before the separate readbacks.

The first check command after the forks requests one 32-byte kernel
sample from the running server, then reads the public SSH host key,
machine ID, hostname and eth0 IPv4 address. The server also samples
a disposable Python `Random` instance seeded once before the forks.
This generator deliberately skips reseeding in every copy. Its output
never feeds the kernel or the regular sample. The same distinctness
check must reject its copied state. This control exercises detection
of repeated bytes in real copies without altering guest kernel behavior.
The log contains only counts and comparison results for private values.

The requested functional scope excludes the 20-fork pause benchmark.
The helper neither records heartbeat gaps nor computes p95.
