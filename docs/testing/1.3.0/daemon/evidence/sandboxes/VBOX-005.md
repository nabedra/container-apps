# VBOX-005 · PASS by manual review

On 2026-12-29, all 27 targets and policy combinations ran three times
from uid 0. Of 81 attempts, 24 returned the expected reply (417 body
bytes in total). The other 57 reached no destination and yielded zero
application bytes. The receiver log matched the complete expected set of
TCP accepts, request paths, HTTP hosts and TLS server names.

[Output and hashes](assets/VBOX-005/run.txt) ·
[First placement](assets/VBOX-005/placement.txt) ·
[Attempt ledger](assets/VBOX-005/attempts.txt) ·
[Reproduction](../../helpers/VBOX-005/README.md)

| Policy | Observations, three attempts per target |
| --- | --- |
| Default | The public HTTP listener answered 3/3. Local and remote guests, the db app, both machines, private host, link-local service and simulated metadata accepted 0/24. |
| Internet disabled | The same public listener accepted 0/3. |
| List and app grant | Private port 5432 and db.internal each answered 3/3. Port 5433, the other app and metadata accepted 0/9. |
| HTTP and TLS | exact.test and sub.zone.test each answered 3/3 on each protocol. The client supplied 11.55.0.2 for exact.test. All six requests arrived at 11.55.0.1 and none reached the decoy. The second name on that address, wildcard apex and sibling domain accepted 0/18 across both protocols. |
| Ordinary db app | Direct incoming requests reached the default guest 0/3. The unrestricted app reached the private host on port 5432 all 3 times (51 body bytes), the negative control. |

**The helper exited 1 after the observations.** The client recorded
27 timeouts and nine refusals before connect, nine TLS closes and 12
clean closes by the proxy. The last group comprised the wrong private
port and the three denied HTTP names. A clean close without a single byte
leaves the probe result at `closed`. The assertion in `check.py` accepts
`closed-` with an exception suffix but misses that exact value. The
listeners recorded accepts before reading. Their totals were 9 public
HTTP, 6 TLS, 6 private and 3 db, with no extra or missing events. Manual
review therefore counts those 12 as denials. Both attempts are spent and
the helper remains as run. The first attempt stopped before any probes
when both guest listeners fit on the worker. The second left it 1536 MiB
and verified separate placement.

The Linux clone at `7e814cdd0628b6f8871ce86cbac997fd21a10bfb` was product
`c846bb62a4f3167de248a1bdd02349e5d8c8c0b1` plus the VBOX-013 evidence
and helpers. Two daemons used separate network namespaces and XFS volumes
on one WSL Linux 6.18.58.1 x86_64 host with systemd 259 and Docker 29.1.3.
One worker and four controller KVM guests had 1 vCPU, 1 GiB memory and
2 GiB disks each. The app runtime and ingress used integration doubles.
Docker containers ran at the assigned app addresses. A routed virtual
cable joined the two machines. Public and metadata destinations were
isolated listeners. DNS, proxy and Linux firewall policy ran in the daemon.
In each output the first unlabelled SHA-256 is the built driver, `host`
is the running copy with the fixture trust root and `-` is the guest.
