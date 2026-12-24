# How the 1.2.6 records are read

Written before any check ran. The rows in [daemon/rubrics](daemon/rubrics) are frozen. Where a row leaves something open, or two texts can't both hold, the reading is fixed here.

| Record | The row says | The reading |
|---|---|---|
| VTLS-001, VTLS-002, VTLS-003 | An ACME authority, Pebble | Pebble's configuration holds exactly one certificate profile: it picks a random one when an order names none. Texts name the authority by its host, because it isn't Let's Encrypt |
| VTLS-001 (2) | "exactly 1 finalized order for each domain" | An order that ended because its check failed isn't finalized. A try on port 443 after port 80 needs a second order: the authority ends an order with its first failed check |
| VTLS-002 (2), (4) | "No handshake fails … except on a machine that the check has switched off", and "at most 10 s after its daemon is back it presents the newest certificate" | A machine is switched off from the moment the check begins to stop it until its `nca` daemon is active again. From then on each connection that is refused, silent or fails counts under (2). That is each connection begun from then on, and each one begun earlier that is refused or fails from then on. One that was begun while the machine was off and never got an answer belongs to the time it was off: a trial saw four of them at each start, begun 3 s before the machine was started and given up by the client 0.2 s after `nca` was active, while all 124 begun later succeeded. Settled after that trial and before the counted run. The 10 s of (4) are for the newest certificate, not for connections. The check had excused refused connections in those 10 s after its trial run; that is taken back |
| VTLS-003 (b) | "a record that points at a host outside the cluster", "with the real domain and address" | The host has a public address, such as the plan's `198.51.100.4`. For an address inside a private network the message says only that it is one, because everybody who can read an app's status would learn it |
| VTLS-003 (d) | "another program holds port 80 on the ingress machine" shows its message | The plan also says that port 443 is tried when port 80 can't be reached. So with only port 80 taken the certificate has to be there within 60 s, and the machine names the program. With ports 80 and 443 taken the app's status shows the message |
| VTLS-003 (e), (f) | The authority answers `caa` and `rateLimited` | Pebble has neither. A small program in front of it gives these answers |
| VING-001 (1) | "listed in section 7" of the plan | Section 7 as it stands since 2026-12-24, before the ingress was built: five lines were added after 117 requests had been sent to Caddy 2.11.3 and to an experiment |
| VING-001 (1), (2) | "or the difference is listed in section 7" | Section 7 got a second table on 24 December, after a trial of the finished ingress. It doesn't count for the verdict: a difference that only the second table names is a difference. The check counts three groups: named before the ingress was built, named after the trial, named nowhere. A difference named nowhere is a defect until it is explained |
| VING-002 | "0 requests fail" over HTTP/2 | A request that the server's `GOAWAY` says was never processed may be sent again by the client, as RFC 9113 allows and browsers do. It counts as failed only if the second try fails |
| VING-003 (3), (5) | A kept connection "is only ended between two requests"; the clean-up time is shortened | Caddy keeps its open connections for up to a day. The shortened time also ends that wait |
| VING-003 (6) | A certificate "is made unreadable for the new ingress" | Caddy's stored file for a domain that Caddy still serves from memory is made unusable |
| VING-004 (6) | "2,000 requests a second spread over all domains" | Every fourth request opens a new connection, the others use kept ones |
| VPQ-001 (1), (7) | (1) "Every TLS handshake between machines" selects `0x11ec`; (7) all machines reach each other while one still runs 1.2.5 | 1.2.5 can't choose `0x11ec`. So (1) counts the handshakes whose two ends run 1.2.6 at that moment. The others are listed and not counted. Written in the check before its counted run |
| VPQ-001 (3) | "A peer connection that offers only X25519 to the machine port is refused in the handshake" | The connection presents a machine's certificate or names `nca-peer`. The port also serves the CLI and SDK, and the plan lets clients without the new exchange in |
| VPQ-001 (5) | The secret is "in the state only sealed" | The cluster's secret is in the state. The key of a pair is derived and never stored there |
| VING-003 (3) | "a kept connection is only ended between two requests" | When Caddy stops at the end, it closes its idle connections. A request that was on its way at that moment never reached Caddy, so the connection ended between two requests. The check proves it: the pod has not seen the request, and the client got no byte of an answer. These cases are counted and printed. A request that reached the pod and got no answer is a failure |
| VING-003 (6) | "one certificate that Caddy held is made unreadable for the new ingress" | No other machine may hold a good copy, because the cluster would use that one and the move would succeed. So the domain's DNS name points at that machine only, and only its Caddy ever got a certificate for it |
| VING-003 (4) | Certificates "keep their serial numbers" | 1.2.5 gives each ingress machine its own certificate for a domain, 1.2.6 keeps one for the cluster. So no new certificate is ordered, and every machine presents one of the serials from before: the one that lasts longest |
| VTLS-004 | A machine that is reached from the internet | The test machines accept nothing from outside until the owner updates the AWS stack. The record stays PENDING until then |

## Older records

These rows were written when Caddy and CoreDNS ran on every ingress machine. They are not reworded. Where a row names a part that 1.2.6 no longer has, the same property is observed on what took its place. A sentence that the product can't meet stays a failed sentence.

| Record | The row says | The reading |
|---|---|---|
| All | "ingress proxy", "proxy container", "Caddy" | The units `nca-ingress@N.service` behind the sockets `nca-ingress-80.socket` and `nca-ingress-443.socket` |
| All | The configuration at `127.0.0.1:2019`, the autosave file | The table the ingress uses: `table.json` in its state directory |
| VCERT-003 | "one proxy load of the same class as adding a route" | One table sent to the ingress |
| VCERT-004 | The key is in the clear "only" in `certs/<id>/key.pem` | Only in the ingress's own state directory, 0600 in a 0700 directory. That directory, the units' journal, the table and the control socket are searched too |
| COR-080 | "the proxy's local root read from that machine" | The one internal root of the cluster, as the API gives it |
| COR-082 | "at least 6,000 per run" during the update "plus 30 s" | The load goes on for 40 s after the update, because the update got faster. No request of it may fail |
| COR-083 | "appended after any value the client sent" | The client's value is dropped, as since 1.2.2. The sentence isn't met, so the best verdict is PARTIAL_PASS. The machines' own probes on port 80 are not requests of a client |
| FT-026 | "the proxy's loaded configuration identical"; "posts the same route configuration" | The table is identical before and after; sending it again changes nothing |
| FT-027 | "ingress proxy container stopped" | The sockets and the units are stopped. A kill alone is repaired by systemd |
| REC-019 | The container is restarted, killed, removed, or comes back empty; a post fails | The serving unit is restarted; killed; stopped with its state directory removed; started without `table.json`; the control socket refuses. The cut from the other voters is the voters' traffic, as in the 1.2.2 rerun |
| REC-019, control | "fails (a)" | It can't on 1.2.5 or 1.2.6, because the ingress starts from its last table. It has to fail "comes back empty". The row's sentence isn't observed, so the best verdict is PARTIAL_PASS |
| SEC-001 | Port 443/udp "can" be exposed; the admin endpoint listens on `127.0.0.1:2019` | Nothing listens on 443/udp, 2019, 2053 or 2054. The control socket opens for root and the ingress user only |
| SEC-014 | The admin endpoint at `127.0.0.1:2019`; the control with a NAT rule to port 2019 | The check puts its own listener on that port, so that the control still can fail |
| PERF-001 | The disk use includes the "ingress proxy image" | Binary, configuration, state, the ingress's state directory, and any growth of Docker's images. The copy of the program that the ingress runs, `/usr/local/libexec/nca/nca`, counts as disk that the cluster adds. The limit of 40 MB is for the program `nca` itself |
| PERF-018 | "the same ingress proxy image run alone" | Caddy 2.11.3 alone, the proxy that 1.2.5 ran. The 5,000 requests a second and the 10 ms stay absolute |
| PERF-019 | The absolute bounds include the 10 s hold of a new pod; "both medians are at most 1.5 times those of k3s" | As written. k3s doesn't hold a new pod, so the comparison of the first answer fails on 1.2.5 and will fail on 1.2.6. The time without the hold is reported next to it and changes no verdict |
| VZERO-001 | "the route is served while the ingress daemon is stopped"; "logs no wake call" | The `nca` daemon of the ingress machine is stopped, the ingress process goes on. A wake call is the daemon's `wake call` line |
| VSET-001 (3) | "`nca setup` with the `wg` program missing" exits nonzero | 1.2.6 doesn't use `wg`, so without it `nca setup` succeeds, which COR-001 and PERF-001 ask for. The property, a missing program is named and nothing is left behind, is observed with `nft` |
| VUPD-001 to VUPD-005 | The two releases | From 1.2.5 to 1.2.6, and from 1.2.6 to a build that calls itself 1.2.7 |
