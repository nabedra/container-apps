# VBOX-019

On 2026-12-30 every sentence and the control were observed on one build, the
missing one included: a private link worked on the owner's wildcard while
nobody could look up the DNS challenge.

[Output of both runs and hashes](assets/VBOX-019/third.txt) ·
[Machine](assets/VBOX-019/third-machine.txt) ·
[Commands and fixture](../../helpers/VBOX-019/README.md)

The product is `d3c858e34`, the helpers are `5426bd917`. One EC2 m8i.2xlarge
with nested KVM (Ubuntu 26.04, Linux 7.0.0-1021-aws, systemd 259, Docker
29.1.3) built the programs and ran two clusters one after the other, each with
one controller, the production ingress and guests of 1 CPU, 1 GiB RAM and 2 GiB
disk. It cost $0.04 and nothing was left.

## Owner's wildcard with DNS validation blocked

This cluster had one guest and never had another certificate. A firewall rule
dropped UDP and TCP to the ingress nameserver on port 53 from the start.

| Step | Observed |
| --- | --- |
| Leaf and key without the signer | HTTP 400: `the chain is incomplete: missing the certificate of "fixture-web". Ask your CA for the full chain file`. Nothing stored |
| Leaf, signer and key | Stored as uploaded and ready for `*.links.test` |
| Challenge lookup before the link | No answer over UDP or TCP. Drop counters 0, 0 to 1, 1 |
| Private link, strict TLS check | 303, one cookie. The cookie alone gives 200 and `north:8111`. A fresh client gets 404. The leaf served is the uploaded one |
| Private link 20 seconds later | The same |
| Challenge lookup after the link | No answer over UDP or TCP. Drop counters 1, 1 to 2, 2 |
| Requests to the ACME authority | 0, so 0 orders |

The block mattered. With the upload removed, the same cluster placed an order
within a minute. The authority's own lookup was dropped over UDP and TCP
(counters 2, 2 to 3, 5), nothing was signed and the address gave a TLS error.
The daemon reported: `couldn't verify *.links.test. Delegate
_acme-challenge.links.test to ingress and open TCP and UDP port 53, or supply a
wildcard with nca cert add`. Without the rule the nameserver answered over both.

## The other sentences, on the same build

The second cluster had two guests with services on ports 8111 and 8222.

- With no domain, `url(8111)` gave HTTP 400 with instructions for a domain and
  for forwarding. The forwarded request returned 200 and `north:8111`.
- The authority issued one wildcard for 60 seconds and one renewal that named
  it. Both proofs matched over UDP and TCP port 53. Three names outside the
  challenge were refused each time.
- All four addresses served their own marker with a trusted certificate. Three
  private links gave one secure, host-only, HttpOnly cookie each, and the cookie
  alone gave 200. All six uses of a cookie on another service gave 404. A fresh
  client got 404 on the three private services and 200 on the public one.
- After the renewal the owner's wildcard was uploaded with DNS blocked. The link
  worked on it and the authority saw no further order.

The authority, the parent DNS zone and the certificates are local fixtures.

## Earlier attempts on 2026-12-29

Both ran at `b2fbef211` on WSL Ubuntu with two guests.
[First run](assets/VBOX-019/first.txt) ·
[Its ingress hash](assets/VBOX-019/first-ingress.txt) ·
[Second run](assets/VBOX-019/second.txt) ·
[Attempt count](assets/VBOX-019/attempts.md)

- The first run showed the no-domain control and one issue. The client then
  timed out because the fixture's root lacked the key usage that strict TLS needs.
- The second run showed issue, renewal, links, cookies and the public port. The
  owner's upload gave HTTP 400 because the helper sent the leaf without its
  signer. [The refusal](../../../../../../daemon/src/certificates/parse.rs#L217)
  was right, and its text was not kept.
