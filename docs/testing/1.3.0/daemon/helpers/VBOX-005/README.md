# VBOX-005

Use a fresh Linux x86_64 clone with the [VBOX-023 prerequisites](../VBOX-023/README.md).
Keep this KVM slot exclusive. The fixture needs systemd, Docker, the private
XFS tools, iproute2, nsenter, nftables, br_netfilter and the signed release
inputs. Use a staged runtime with the matching musl guest in tools.ext4.
Have `vbox023-python:da3428a54`, `registry:2.8.3` and `busybox:latest` local.

```bash
h=docs/testing/1.3.0/daemon/helpers/VBOX-005
bash "$h/build.sh" ../build-005
bash "$h/run.sh" ../build-005 "$proof" "$stage" vbox023-python:da3428a54
```

The driver links the daemon with both daemon feature flags. VBOX-024
signs the release and replaces the trust root only on temporary binary
copies. VBOX-023 sets up the controller. A second daemon joins as a worker.
Both get a separate Linux network namespace, sysfs and 16 GiB XFS volume.
Both start before any guest because their systemd manager and the namespace
directory are shared. The worker reserves capacity to fit just one guest.

The driver reuses the VBOX-013 bridge adapter with DNS enabled.
LinuxNet applies the service and sandbox policy. An isolated routed veth
pair stands in for the encrypted inter-machine link. The app scheduler
uses the integration runtime double and ingress double. For each of its
two app allocations the fixture starts a real Docker container and puts
its interface on nca0 at the assigned address. All sandboxes are KVM guests.

A third isolated network namespace hosts the public, decoy, private,
link-local and simulated metadata listeners. None has a default route
to an outside network. The daemon's private hosts file resolves all
web names to 11.55.0.1. The client supplies 11.55.0.2 for exact.test.
The TLS server certificate covers all five names. The client verifies
the proxy certificate against the guest trust bundle.

Each attempt opens one new socket, with a unique request path. The probe
checks the response and each listener records TCP accepts before parsing,
plus the request path, HTTP host and TLS server name. A connection to the
transparent proxy can close before reaching an origin. Only accepts at the
actual destination count toward that destination. Compare all recorded
events with the complete expected set, including the ordinary app control.
