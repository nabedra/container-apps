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

* Both guests request one vCPU, 1 GiB RAM and 2 GiB disk. Compare the
  SDK allocation with live VM configuration, disk length and service
  limits. For this size the service includes a 41 MiB system reserve
  (32 MiB plus 1 MiB per CPU and 1/128 of RAM). Inspect every live
  engine thread for syscall filtering and privileges.
* Each guest writes a different marker, syncs it and reports the on-disk
  byte offset via FIEMAP, the Linux file extent operation. A separate
  reader enters that engine's filesystem root, drops to its groups and
  UID, and tries the two disks and controller database. The own-disk
  read is the control. Also check the live mounts and open descriptors.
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
