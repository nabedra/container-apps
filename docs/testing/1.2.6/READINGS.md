# How the 1.2.6 records are read

Written before any check ran. The rows in [daemon/rubrics](daemon/rubrics) are frozen. Where a row leaves something open, or two texts can't both hold, the reading is fixed here.

| Record | The row says | The reading |
|---|---|---|
| VTLS-001, VTLS-002, VTLS-003 | An ACME authority, Pebble | Pebble's configuration holds exactly one certificate profile: it picks a random one when an order names none. Texts name the authority by its host, because it isn't Let's Encrypt |
| VTLS-001 (2) | "exactly 1 finalized order for each domain" | An order that ended because its check failed isn't finalized. A try on port 443 after port 80 needs a second order: the authority ends an order with its first failed check |
| VTLS-003 (d) | "another program holds port 80 on the ingress machine" shows its message | The plan also says that port 443 is tried when port 80 can't be reached. So with only port 80 taken the certificate has to be there within 60 s, and the machine names the program. With ports 80 and 443 taken the app's status shows the message |
| VTLS-003 (e), (f) | The authority answers `caa` and `rateLimited` | Pebble has neither. A small program in front of it gives these answers |
| VING-001 (1) | "listed in section 7" of the plan | Section 7 as it stands since 2026-12-24, before the ingress was built: five lines were added after 117 requests had been sent to Caddy 2.11.3 and to an experiment |
| VING-002 | "0 requests fail" over HTTP/2 | A request that the server's `GOAWAY` says was never processed may be sent again by the client, as RFC 9113 allows and browsers do. It counts as failed only if the second try fails |
| VING-003 (3), (5) | A kept connection "is only ended between two requests"; the clean-up time is shortened | Caddy keeps its open connections for up to a day. The shortened time also ends that wait |
| VING-003 (6) | A certificate "is made unreadable for the new ingress" | Caddy's stored file for a domain that Caddy still serves from memory is made unusable |
| VING-004 (6) | "2,000 requests a second spread over all domains" | Every fourth request opens a new connection, the others use kept ones |
| VPQ-001 (3) | "A peer connection that offers only X25519 to the machine port is refused in the handshake" | The connection presents a machine's certificate or names `nca-peer`. The port also serves the CLI and SDK, and the plan lets clients without the new exchange in |
| VPQ-001 (5) | The secret is "in the state only sealed" | The cluster's secret is in the state. The key of a pair is derived and never stored there |
