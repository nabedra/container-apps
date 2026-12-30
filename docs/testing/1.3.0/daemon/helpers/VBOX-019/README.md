# VBOX-019

Use a fresh Linux clone and the [VBOX-003 prerequisites](../VBOX-003/README.md)
with Python 3.11 or newer and cryptography installed for the system Python.
The check uses an exclusive KVM and ingress slot, two guests with 1 GiB RAM
and 2 GiB disk each, and a sparse 16 GiB XFS image. The build directory must
be outside the clone. From the repository root, run

```bash
h=docs/testing/1.3.0/daemon/helpers/VBOX-019
bash "$h/build.sh" ../build-019
bash "$h/run.sh" ../build-019 "$proof" "$stage" vbox023-python:da3428a54
```

Append `remaining` to the last command to skip the no-domain cases, or
`owner` to run only the supplied wildcard, in a cluster that never had
another certificate. The temporary web root includes the signing usage
required for strict X.509 validation.

The VBOX-003 launcher supplies the private network, mount and systemd setup.
VBOX-024 signs a local runtime and changes the release trust root in temporary
copies of the driver and CLI. Docker hosts the private registry. The driver
uses the app runtime double, VBOX-013 bridge and Linux policy, real KVM
guests and the production ingress on inherited sockets. The only configured
ACME directory and the parent DNS zone live in this network namespace.

The local authority verifies the account signature, nonce, wildcard order,
delegated challenge and certificate request. A 60-second first leaf triggers
normal renewal. The second order must identify its predecessor. The check
makes new TLS connections with hostname verification and compares the leaf
bytes with the expected certificate. Private cookies are deliberately sent
to other hosts, even though a browser would ordinarily prevent that.
The owner case drops TCP and UDP to the delegated server on port 53, uploads
the leaf without its issuer and prints the refusal, then uploads the full
chain. The parent still answers address queries. The link is used twice, 20
seconds apart, between two lookups of the challenge that raise both drop
counters. The authority counts its orders. Alone in its cluster this case then
removes the upload: the daemon must place an order at once, whose lookup the
same rule drops. Without the rule the nameserver answers again.
The no-domain case runs before the first deployment of a sandbox domain.
Only stdout is evidence. The launcher removes the temporary trust roots,
private keys and cluster on exit.
