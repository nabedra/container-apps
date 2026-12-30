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

## Events

Each request records what it must cause: the sandbox, the event types in
order, the state, machine, labels and size of each, and the clock before
the request and after its answer. This list comes from the answers of the
sandbox routes and the plan of the check, never from the event log.
systemd says whether the engine of a sandbox runs when the API reports it
running, asleep or removed.

After the operations the check reads every page of `GET /v3/events`.
`events.py` compares the sandbox events with the recorded causes: the same
types in the same order for each ID, the same data, a time within the
request and exactly the documented fields. It then spoils the transcript in
one place at a time, for example by removing one event, and requires that
the comparison notices each of them. The run prints both lists, so the
comparison can be repeated without a cluster:

```bash
python3 "$h/events.py" docs/testing/1.3.0/daemon/evidence/sandboxes/assets/VBOX-020/second.txt
```

The public list must also equal the committed events in the first
controller's database, read in read-only mode, and the list each of the
three controllers shows. Type filters are read directly, through the link
and with `Cluster.watch(events=...)` of the Python SDK. One Python watch
stays open from before the first sandbox until the end, across the leader
change. The check plants random values in an environment variable, a setup
script, its output, a command, a file and its path. It searches all public
events for them, for the guests' addresses, the URL tokens, the link token
and the API key. As the control, the same search must find a label in the
events and the first two values in the private sandbox records.
