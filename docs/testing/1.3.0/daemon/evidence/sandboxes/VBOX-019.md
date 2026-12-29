# VBOX-019 · PARTIAL_PASS

On 2026-12-29 one isolated controller and the production ingress ran at
`b2fbef211e1de6cdb8b0799635933081bcc79ff6` on x86_64 WSL Ubuntu,
Linux 6.18.58.1, systemd 259, Docker 29.1.3 and a private 16 GiB XFS
volume. Two KVM guests each had one CPU, 1 GiB RAM and a 2 GiB disk.
Each started services on ports 8111 and 8222. Load was 2.74 on the first
run and 0.73 on the final run. Both used the same build. Each run changed
the release trust root in temporary copies of the driver and ingress.

[First run and hashes](assets/VBOX-019/first.txt) ·
[Running ingress hash](assets/VBOX-019/first-ingress.txt) ·
[Final run and hashes](assets/VBOX-019/second.txt) ·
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

The final run used `remaining` with a separate web root and skipped the
successful no-domain control. In the output, the standalone hash is the
original driver, `host` the running driver, `nca` the running ingress and
`-` the guest.

- Both orders proved the delegated challenge over UDP and TCP port 53.
  Ingress refused the same three outside names on each protocol each time.
  Strict HTTPS checks saw serial 1 (60 seconds), then serial 2 (3,600
  seconds). The renewal identified serial 1 as its predecessor.
- All four `name-port.links.test` addresses served the expected unique
  marker over trusted HTTPS. Each of three private links returned 303
  to `/` and set one secure, host-only, HttpOnly cookie. The cookie
  alone returned 200. All six cross-service cookie requests returned 404.
  A fresh client got 404 on all three private services and 200 with the
  matching marker only on public `south-8222.links.test`.
- With one UDP and one TCP packet dropped on port 53, the owner upload
  returned HTTP 400. The helper sent the leaf and its key but omitted
  the new web root. The daemon trusted the release root. This leaves an
  incomplete chain under [the upload checks](../../../../../../daemon/src/certificates/parse.rs#L217).
  The helper recorded no response detail. A private link with a valid
  owner-supplied chain remains unverified.

Both attempts are used. The next check would supply the full chain and
repeat only the owner link with challenge DNS blocked.
