# VBOX-006

Use a fresh Linux x86_64 clone with the [VBOX-023 prerequisites](../VBOX-023/README.md)
and the local Python image built from its Dockerfile. The [VBOX-013 driver](../VBOX-013/driver.rs)
runs one controller and uses the Linux network policy adapter. The app runtime
and ingress use integration doubles. Reserve the KVM host for this run because
fresh clusters can address the same systemd unit. Wait for one-minute load below 8.

```bash
h=docs/testing/1.3.0/daemon/helpers
bash "$h/VBOX-013/build.sh" ../build-006
bash "$h/VBOX-006/run.sh" ../build-006 "$proof" "$stage" vbox023-python:da3428a54
```

The recorded diagnostic appended `--remaining` to skip the completed
workload rejections and the two-guest trust and stand-in checks.

As in [VBOX-005](../VBOX-005/README.md), two network namespaces isolate the
controller and the web origin. Neither has a default route. A private hosts
file maps exact.test and second.test to 11.55.0.1. The guest connects to that
address, provides the hostname during the TLS handshake and sends the matching
HTTP Host header. A disposable certificate covers both names. Only the test
client adds the origin CA to reach second.test over end-to-end TLS.

Use two independent restricted guests. Compare their proxy roots and require
each guest to establish TLS with its own bundle and reject the other bundle
on a fresh connection. Only the first guest sends HTTP requests. Each POST
carries the same stand-in in the body and in a Bearer or Basic header. The
origin checks the received name and port and compares both values in memory.
A 307 redirects the client to second.test with the original stand-in. The
allowed echo sends the received Authorization field back in a header and body.

A random value stays in the controller fixture, origin and negative control.
The restricted guest receives only public format prefixes, lengths and SHA-256
digests for detecting the clear and Basic forms. The client keeps all replies
in memory and scans its own readable mappings except kernel clock and vsyscall
pages. At each phase a new command scans its environment and regular files
outside /dev, /proc and /sys. The host checks returned command output, the
stored replies and all command logs. The same client scans again after wake
and in the fork. The unrestricted guest runs the same environment search.
Record counts only. The runner removes the temporary trust material, registry,
volume and network namespaces on exit.
