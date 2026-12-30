# VBOX-021

Use a fresh Linux x86_64 clone and an exclusive KVM slot with the
[VBOX-023 prerequisites](../VBOX-023/README.md), iproute2, nftables,
cgroup v2 and unshare. The driver uses VBOX-013's private Linux bridge,
real policy and VM services, and the repository doubles for ordinary
app containers and ingress. VBOX-024 signs a temporary release and
replaces the embedded trust root on temporary executable copies.
The single controller gets a 16 GiB XFS volume and an isolated network.
Use a release stage containing the matching guest and engine.

```bash
h=docs/testing/1.3.0/daemon/helpers/VBOX-021
bash "$h/build.sh" ../build-021
bash "$h/run.sh" ../build-021 "$proof" "$stage" vbox023-python:da3428a54
```

On the [shared EC2 runner](../shared-ec2/README.md) use `--build $h/build.sh --image vbox023-python:da3428a54`
and `bash $h/run.sh ../build ../proof ../stage vbox023-python:da3428a54`. With `rehearse` as a fifth argument
the run starts both guests and stops before the first statement of the record. It then tries the probes on
stand-in services (`rehearsal.py`): separate ones must pass, and ones that share a user, use the host's KVM
node or have a wider device rule must fail.

* Both guests request one vCPU, 1 GiB RAM and 2 GiB disk. Compare the
  SDK allocation with live VM configuration, disk length and service
  limits. For this size MemoryHigh includes a 41 MiB system reserve
  (32 MiB plus 1 MiB per CPU and 1/128 of RAM). MemoryMax is 256 MiB above
  it, for file pages. `excess` compares both, the peak, the RAM held and
  the kills with the allocation, and must first refuse eight wrong values.
  Inspect every live engine thread for syscall filtering and privileges.
* Read memory.events of both services after the pressure, while one is
  being saved and at the end. No process may have been killed for memory,
  by either service or anywhere on the host, and the limits may not move
  during the save.
* `mixed` compares the two live identities: users, groups, further
  groups and disk owners. Before each run it must refuse the values of the
  failed run of 2026-12-29 (one user and group, 61208, and host group 991)
  and each single overlap.
* Each guest writes a different marker, syncs it and reports the on-disk
  byte offset via FIEMAP, the Linux file extent operation. A separate
  reader enters that engine's filesystem root, drops to its groups and
  UID, and tries the two disks and controller database. The own-disk
  read is the control. Also check the live mounts and open descriptors.
* Paths of the peer do not exist in an engine's root, so the reader also gets
  unopened handles to both disks, the database and both KVM nodes. Now only
  owner and mode decide: it must open its own two and be refused the others.
* Each engine must have its own KVM and TUN node, and userfaultfd if it woke
  a box whose memory had grown: its user, mode 0600, the host's device
  number, not the host's node and not the peer's. No further
  host group may remain. `devices.py` opens host devices as root inside the
  service's cgroup, so only the device rule can refuse: KVM and tun open,
  the host's disks, loop control, FUSE and userfaultfd do not. Outside
  the cgroup all of them open.
* A new engine opens KVM before its user is known, so its node is open to all
  until then and only a folder of root keeps others out. `watch.py` runs during
  both starts and the wake. A user without rights on the host, and each engine
  that already runs, try over and over to open the folders and nodes by their
  host path and through the new process. Root records when the node was open:
  tries count only if some lie inside that time. Each loop must also open a
  node it may open. In the rehearsal the same loops must get in when the folder
  is open to all, or mounted into the running service.
* One guest touches 704 MiB continuously for 60 seconds. Starting on its
  ready signal, issue one marker command per second with a one-second
  timeout on a separate SDK connection to the peer.
* A standalone host reader links the same daemon library. After inspecting
  the first VM it substitutes a disposable socket in a private mount
  namespace visible only to this reader. The fixture sends exactly three
  replies to activity requests. Record the rejection and largest Rust heap
  allocation from each reply through the return of the reader. Compare
  this with the 65,536-byte frame limit. The controller and both real
  guests retain their normal sockets. Verify both processes, states
  and markers afterwards.
* Last, put one box to sleep and wake it with a command. While it sleeps the
  peer may open neither its disk nor its saved memory. Afterwards its disk
  belongs to the new engine's user, the peer is unchanged and both engines
  pass the inspection again. A woken engine may also use userfaultfd.
