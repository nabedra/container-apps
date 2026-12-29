# VBOX-019 · PARTIAL_PASS

On 2026-12-29 one isolated controller and the production ingress ran at
`b2fbef211e1de6cdb8b0799635933081bcc79ff6` on x86_64 WSL Ubuntu,
Linux 6.18.58.1, systemd 259, Docker 29.1.3 and a private 16 GiB XFS
volume. Two KVM guests each had one CPU, 1 GiB RAM and a 2 GiB disk.
Each started services on ports 8111 and 8222. Load was 2.74.

[First run and hashes](assets/VBOX-019/first.txt) ·
[Running ingress hash](assets/VBOX-019/first-ingress.txt) ·
[Attempt count](assets/VBOX-019/attempts.md) ·
[Commands and fixture](../../helpers/VBOX-019/README.md)

- With no sandbox domain, `url(8111)` returned HTTP 400 with instructions
  for configuring a domain and forwarding the port. The forwarded
  request returned HTTP 200 and the expected marker `north:8111`.
- The local ACME authority accepted a single wildcard order. It followed
  the delegated challenge to ingress, matched the DNS proof over UDP and
  TCP port 53 and received REFUSED for three outside names on each.
  It signed a 60-second certificate for `*.links.test`.
- The first client did not confirm a trusted handshake within 30 seconds.
  The helper suppressed the specific error. Its release root lacked
  signing key usage required for strict TLS. The firewall blocked an
  outbound DNS packet with a permission error that stopped the owner case.

One attempt remains. Use the same build with the helper's `remaining`
argument and the corrected web root. Verify automatic issue and renewal
on ingress, all four trusted addresses and markers, cookie exchange and
isolation, public access to only one service and an owner-supplied
wildcard with challenge DNS blocked. The no-domain control is complete.
In the first output the standalone hash is the unmodified driver,
`host` is the running driver and the hash marked `-` is the guest.
