# VBOX-010 Linux clients

Use a fresh Linux x86_64 clone with the [VBOX-023 prerequisites](../VBOX-023/README.md),
iproute2, nftables, OpenSSH and rsync. Have the Ubuntu image, BusyBox
and registry in the local Docker cache. Use an exclusive KVM host. Set
`proof` to the XFS tools directory and `stage` to the staged runtime.
The staged disk includes the guest and static SSH tools.

```bash
h=docs/testing/1.3.0/daemon/helpers
bash "$h/VBOX-013/build.sh" ../build-010
bash "$h/VBOX-010/run.sh" ../build-010 "$proof" "$stage" ghcr.io/nabedra/nca-sandbox:wp7-local
```

The [VBOX-013 driver](../VBOX-013/README.md) runs one controller with
the real network policy and KVM guests. The app runtime and ingress use
integration doubles. The loopback registry supplies Ubuntu by digest and
BusyBox by tag. Only the running controller copy uses the fixture's
release trust key. The client runs the unmodified Linux CLI in a debug
build over HTTPS with a private home directory. The VBOX-023 controller
gets 600 seconds for image conversion in this fixture.

OpenSSH reads the generated config with `-F` so it uses the test home.
Only the result of comparing session and host identities leaves memory.
The upload by scp and download by rsync use the same 1 MiB file.
The guest service echoes bytes on loopback. A separate admin session
keeps it alive through both controls. For each control the check times
SSH and command process exits and the first EOF or reset on the forwarded
socket. It attempts to reopen SSH, send bytes through the forwarder and
follow the original command's output by ID over HTTPS. The helper does
not drive VS Code or claim native macOS or Windows coverage.
