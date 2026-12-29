# VBOX-020

Use a fresh Linux x86_64 clone with the [VBOX-023 prerequisites](../VBOX-023/README.md)
and no other sandbox guests. Systemd, Docker, KVM, a private mkfs.xfs and the
staged runtime are required. The Python image and the two registry fixture
images must already be local. Run from the repository root.

```bash
h=docs/testing/1.3.0/daemon/helpers/VBOX-020
bash "$h/build.sh" ../build
bash "$h/run.sh" ../build "$proof" "$stage" vbox023-python:da3428a54
```

The VBOX-024 fixture signs private release inputs and changes the release
trust root in temporary binary copies. Three daemon processes have separate
state directories, sockets and addresses on one isolated network. The first
uses a private 16 GiB XFS volume and the VBOX-013 bridge. Only this machine
has the XFS tool in its search path. The other voters use the integration
network double. All three use the app runtime and ingress doubles. Sandbox
guests use the real engine and systemd. The controllers join through
confirmed invitations. The driver asks the current leader to transfer
leadership to another voter and checks agreement using local status.

The direct client uses v3 over the first controller's Unix socket. The
HTTPS website from the 1.2.5 link checks queues requests for an admin link.
No external website is used. The binary file and folder cases use the link
protocol's base64 encoding. The two main fixtures differ in name length.
Compare the same resource fields across operations, ignoring generated IDs
and times. Check IDs separately across removal and recreation. Use a 1 TiB
request to observe capacity waiting and an explicit exit 19 to fail setup.
The TCP control requires a byte exchange after the HTTP upgrade. The
follow control reads output while the command is still alive.

After the operations, read every page of public events. Compare them with
the observed transitions and with the committed sandbox events read from
the first controller's database in read-only mode. The database is a
diagnostic source. The criterion concerns visible API behaviour.
