# VBOX-014

Use a fresh Linux x86_64 clone with an exclusive KVM slot and the
[VBOX-023 prerequisites](../VBOX-023/README.md), including the local
Python image, the private XFS tools in `$proof` and the matching guest
in `$stage`. The real network policy also needs iproute2 and nftables.
From the root of the clone run

```bash
d=docs/testing/1.3.0/daemon/helpers
bash "$d/VBOX-013/build.sh" ../build
bash "$d/VBOX-014/run.sh" ../build "$proof" "$stage" vbox023-python:da3428a54
```

The runner adapts VBOX-013's one-controller LinuxNet fixture in the
build directory. It skips the extra credentialed registry and runs this
check against the signed default image in the loopback registry. Only
the temporary driver and CLI copies use the fixture trust root.

A Python service in the source guest keeps a random 32-byte value in
memory and answers on the loopback interface. The probe compares the
digest of its replies without logging them. The file contains byte
values 0 through 255 repeated 65,536 times. The expected digest is
computed independently on the host.

The SDK uses a sandbox scope with two labels. The local controller
socket supplies the team's quota and serves the CLI create with both
labels. All three guests write to the same file path before any reads
of the changed file. Each guest reads its own value again after the
save is removed. The last create uses the same scoped SDK and size as
the first two restores.
