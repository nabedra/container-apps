# VBOX-013

Use a fresh Linux x86_64 clone on an idle KVM host. Follow the
[VBOX-023 prerequisites](../VBOX-023/README.md) for Docker, systemd,
the private XFS tools, the signed default image and the staged runtime.
Use this revision's musl guest in the tools disk. Also install Python
bcrypt, iproute2 and nftables. Have both private source images in Docker.
The runner consumes a single exclusive VM slot.

```bash
d=docs/testing/1.3.0/daemon/helpers/VBOX-013
bash "$d/build.sh" ../build-013
bash "$d/run.sh" ../build-013 "$proof" "$stage" vbox023-python:da3428a54
```

The driver uses the daemon as a path dependency. It delegates network
policy to LinuxNet. A single-machine bridge in a dedicated namespace
keeps Docker's host bridge untouched. The controller sees its own sysfs
network links while systemd can still reach the guest namespaces and
the 16 GiB XFS fixture. The app runtime and ingress use the repository
doubles. The image resolver, registry pulls, storage and VM are real.

The public registry supplies BusyBox. The private registry uses a fresh
password and a temporary Docker configuration in memory. Its tag starts
at `python:3.13-alpine` and moves to `python:3.11-alpine`. Each setup
calls the host counter once and records the reply number, script label
and Python minor version on disk. The fixture reserves gateway TCP port
53 for this counter with the cluster DNS listener disabled. There is no
external route. A scripted failure happens after writing its marker to
detect reuse of a failed disk.

The protocol fixes secret grants at issuance. For the two denials,
rotate the second key with the same labels, removing just one permission
each time. The authorized key and the cached setup stay unchanged.
The check requests the identical setup under each restricted grant and
also tries reading the marker directly from the live authorized sandbox.
