# 1.2.6: our own ingress, certificates and network setup

**Status: planned on 2026-12-23, with the owner's answers of that day in [Decisions](#decisions). Records frozen on 2026-12-24: [docs/testing/1.2.6](../../docs/testing/1.2.6/daemon/STATUS.md). One step is left for the owner: [the test domain](#the-test-domain).**

NCA stops using three programs written by others: Caddy, CoreDNS and `wg`. What they did becomes part of `nca`. Written against `release/1.2.5` at `361a196e`; find each symbol by name.

## What the owner gets

```python
App("web", image="ghcr.io/acme/web:3", routes=["example.com"])
```

That line and a DNS record that points `example.com` at the cluster are all it takes. NCA gets the certificate, renews it for ever and serves it from every ingress machine. Nobody enters an email, opens an account or runs a command. The DNS record is the one step NCA can't do, because it lives at the company that sold the domain.

| | Today | 1.2.6 |
|---|---|---|
| Containers NCA adds to an ingress machine | Caddy and CoreDNS | none |
| Extra package on every machine | `wireguard-tools` | none |
| Disk NCA adds | 235 MB, of which 194 MB are those two images | about 40 MB |
| One domain on several ingress machines | Each machine asks for its own certificate, and the check can reach the wrong machine. Never seen working | One certificate, shared by all |
| Let's Encrypt refuses | NCA says nothing | The app says which DNS record or port is wrong |
| `nca update` | About half a second of failed requests when Caddy is replaced | None |
| Adding a route | A few requests can fail (12 of 4,680 in one run; Caddy's reload is the likely cause) | None |
| Traffic recorded now, opened later by a quantum computer | Only visitors are protected | Traffic between machines too |

The right column is the goal. The records at the end have to prove it.

"Our own" means our own ingress, certificate renewal and network setup. It doesn't mean our own encryption or HTTP parser. TLS stays with `rustls` and HTTP with `hyper`, libraries that are compiled into `nca` and already used by it. HTTP/2 adds `h2`, which is part of `hyper`.

## Use cases it serves

Existing, and unchanged in meaning: "I point my domain at the cluster once", "I can bring my own certificate", "My idle app can scale to zero", "NCA updates itself".

Proposed change to `USE_CASES.md`:

| | |
|---|---|
| Before | I point my domain at the cluster once. NCA gets and renews my Let's Encrypt certificate. |
| After | I point my domain at the cluster once. NCA gets and renews my Let's Encrypt certificate, and tells me what is wrong when it can't. |
| Why | Journey 1 promises "Which DNS record or port is wrong". Today NCA is silent. |

Proposed new line, for "Self-hosted operator": "Traffic to my apps and between my machines can't be recorded today and decrypted later by a quantum computer." [VPQ-001]

The certificate line turns 🟢 only after VTLS-001 to VTLS-004 pass. Journey 1 then loses its line "When Let's Encrypt refuses a certificate, NCA reports nothing".

---

## How it fits together

```text
                 leader                                   every ingress machine
 ┌──────────────────────────────────┐      ┌───────────────────────────────────────────┐
 │ certificate task                 │      │ nca daemon ──routes, pods, certificates──┐│
 │   asks Let's Encrypt, renews     │      │   may restart at any time                ▼│
 │   stores the result, sealed ─────┼─────►│                             nca ingress   ││
 └──────────────────────────────────┘      │ users ──:80 :443──────────► own process ──┼┼─► pods
                                           └───────────────────────────────────────────┘
```

**The ingress is the same `nca` binary in a second process.** The daemon restarts at every update, and apps have to keep answering meanwhile. That is why Caddy and CoreDNS were separate containers, and the reason still holds. A separate process also keeps the part that faces the internet away from the daemon, which runs as root.

**CoreDNS has no successor.** It exists only so that a change of pods doesn't reload Caddy. Our ingress swaps a table in memory instead.

---

## 1. The ingress process

`daemon/src/ingress/`. Started by a systemd unit, `nca-ingress.service`, that the daemon writes on machines with the ingress role.

### What it must do

Everything the config of `proxy/mod.rs` makes Caddy do today. The contract is `docs/api/v3.md`, and it doesn't change.

| Area | Behavior to keep |
|---|---|
| Routing | Host without case or port, then the longest path, case sensitive, `/api` and `/api/x` but not `/apix`. The path is decoded and cleaned for matching only: the pod gets the original. Unknown host: `404` |
| HTTP to HTTPS | `308` for a domain with only HTTPS routes |
| Protocols | HTTP/1.1 and HTTP/2 from clients, HTTP/1.1 to pods. WebSocket, server-sent events and bodies of any size pass through unbuffered |
| Headers | `X-Forwarded-For`, `-Proto` and `-Host` are set by us and a client's values dropped. Other headers pass, those with an underscore too. Headers that belong to one connection are removed, also from a WebSocket answer (Caddy 2.11.3 forgets those) |
| Choosing a pod | In turn. A connection gets 1 s. A pod that failed is passed over for 10 s. 3 tries with one pod, at most 5 with more. Sent again only if no pod can have seen the request, or if it is a `GET` |
| Unreachable machines | `leave_out` as today (`machine/reach.rs`) |
| No ready pod | Asks the daemon to wake the app and holds the request: the texts, `Retry-After` and times of "Sleep and wake" |
| Activity | Last request and open requests per domain, for the sleep rule |
| Time limits | 60 s for a client to send its headers, 5 min for an idle connection, none for a request in progress |
| Hostile input | Two lengths, a bad `Host`, oversized headers and the like are refused with `400` or `431`, never forwarded |

`max_runtime` gets simpler: the table carries each app's deadline, so the ingress stops serving it on time even without the daemon. `withdraw_timed_routes` goes.

### How the daemon talks to it

`/run/nca-ingress/control.sock`, usable by root only. The daemon sends the whole table with a number, and the ingress answers when it is in use. `Proxy::load` returns then, and `settled_at` is now: the waits of 50 to 500 ms for Caddy's lookups are gone. The ingress calls back over the same socket to wake an app. Ports 2019, 2053 and 2054 on `127.0.0.1` close. `caddy_admin` and `wake_listen` in `/etc/nca/config.json` are accepted and ignored.

The last table and its keys are kept in `/var/lib/nca-ingress/`, readable by that process only, so that it can start without the daemon. Caddy keeps the same on disk today.

### Nothing is lost when it changes

| Event | What happens |
|---|---|
| Routes, pods or certificates change | One pointer is swapped. Requests in progress finish with the old table |
| The daemon restarts or is down | The ingress goes on. As today, only waking an app needs the daemon |
| `nca update` | A process of the new version starts beside the running one and shares its ports, which systemd holds. When it says it is ready, the old one takes no new connections, finishes its requests and keeps WebSockets open for up to 24 h |
| The ingress crashes | systemd holds the open ports and starts it again, so new connections wait instead of failing. Open connections are lost, as with any proxy |
| `nca uninstall` | As today: the pods and the ingress stay. `--purge` removes both |

A daemon always brings the ingress to its own version, up or down. During an update it does so before it confirms the move: if the new ingress doesn't come up, the old one never stopped and `nca-update-guard` puts the old version back.

An old process with open WebSockets still counts for the sleep rule: the daemon adds up all ingress processes.

### Locked down

Its own user without root and without any special right (systemd opens the ports for it), a read-only view of the system, no access to Docker, the cluster's state or the daemon's keys. All of it through the systemd unit.

---

## 2. Automatic certificates

`daemon/src/acme/`: the protocol client (ACME, RFC 8555) and a `LeaderTask`. The rest of the code already has the parts: `rcgen` makes the request, `rustls` and `hyper` call Let's Encrypt, and the store seals keys.

### Getting one

1. A deploy adds a route with `https=true` for a domain that no stored certificate covers.
2. The leader looks the domain up. No DNS record: it says so and looks again every 30 s.
3. It places an order. Let's Encrypt visits `http://example.com/.well-known/acme-challenge/<token>`.
4. Whichever ingress machine is visited gives the right answer.
5. The leader stores the certificate with its key sealed. Every ingress machine loads it.

Step 4 is what makes several ingress machines work. The answer is made from the token in the visited address and a fingerprint of the cluster's one account. Every ingress machine has the fingerprint beforehand, so nothing has to reach them in time. They answer only for domains with an automatic certificate.

If port 80 can't be reached, the leader at once tries the check on port 443 (TLS-ALPN-01). That one needs a token on every ingress machine first, so the leader waits until each reachable one has loaded it. Caddy has this second way too, and a cluster with only 443 open can depend on it.

A new leader takes over an order in progress: its address and sealed key are stored before the order is completed. One certificate covers one domain, as today.

### Renewing

Let's Encrypt says when each certificate should be renewed (ARI, RFC 9773). The leader asks twice a day and renews at a random time in the given window. Without an answer it renews when a third of the lifetime is left, or half for a lifetime under 10 days. No number of days is written into the code: Let's Encrypt goes from 90 days to 64 on 2027-02-10 and to 45 on 2028-02-16.

Renewals that follow ARI don't count against any of Let's Encrypt's limits.

### When it fails

The old certificate keeps being served. The first try uses port 80 and then port 443. Later tries use one of them in turn: after 5 and 15 min, then every hour for a day, then every 6 h, and at once when the domain's DNS record changes. Let's Encrypt blocks a domain after 5 failures in an hour, and each port counts as one. So the leader counts them and never goes past 4, whatever asks for the next try. After a week of failures it tries once a day, because Let's Encrypt pauses a name that fails more often than that for months.

| Cause | What the app and `nca cert list` say |
|---|---|
| No DNS record | `example.com has no DNS record. Point it at 203.0.113.7` |
| It points somewhere else | `example.com points at 198.51.100.4, which is not answering as this cluster` |
| Port closed | `Let's Encrypt can't reach 203.0.113.7 on port 80 or 443. Open them in your firewall` |
| Port taken | `another program on machine 0000000000000002 uses port 80` |
| The domain forbids it | `the CAA record of example.com doesn't allow letsencrypt.org` |
| A limit | `Let's Encrypt allows 50 new certificates a week for example.com. Next try: …. A wildcard certificate of your own avoids this` |
| No way out | `this cluster can't reach Let's Encrypt` |

NCA knows the addresses its machines were given, which can be private ones. In that case the message names the machine instead of an address.

### State

```sql
CREATE TABLE acme_account (directory TEXT PRIMARY KEY, url TEXT, key BLOB NOT NULL);  -- key sealed
CREATE TABLE automatic_certificate (
  domain TEXT PRIMARY KEY, issuer TEXT NOT NULL,          -- acme | internal
  state TEXT NOT NULL, reason TEXT,                       -- waiting | issuing | ready | failing
  id TEXT, chain TEXT, key BLOB, not_before INTEGER, not_after INTEGER,
  renew_at INTEGER, next_try INTEGER, tries INTEGER NOT NULL,
  order_url TEXT, order_key BLOB);                        -- keys sealed
```

- It is in the backup, so a restored cluster asks for nothing new.
- A removed route keeps its certificate until it expires, without renewal. Adding the domain again then costs no new one.
- There is no limit on their number. The limit of 1,000 stays for uploaded ones.
- A machine's view lists only domain and ID. Today it carries whole chains, which at 10,000 domains would be about 35 MB. The ingress machine fetches chain and key by ID and caches them sealed, as `machine/certificates.rs` does for keys.

### What a user can see

Nothing has to be called. For those who look:

- An app's status gains, for each HTTPS route, the certificate's state, reason and end date. `wait_ready` doesn't wait for it.
- `GET /v3/certificates` and `nca cert list` also list automatic ones, marked `automatic`. Removing one is refused with the reason: remove the route, or add your own.
- New events `certificate.issued` (`domain`, `expires_at`, `renewed`) and `certificate.failed` (`domain`, `reason`, `next_try`): once when it starts failing, and again 14, 7 and 1 days before the end.

## 3. Your own certificates

Nothing changes for the user: `nca cert add` with the files, in any order. The checks, the selection rules and the events of 1.2.1 stay, and so does the store.

- An uploaded certificate that covers the domain wins over the automatic one, which is then no longer renewed.
- When the uploaded one is removed, the domain goes back to an automatic one at once if it still has a valid one, else as soon as it is issued.
- NCA can't renew an uploaded certificate, because only its issuer can. It warns 30, 14, 7 and 1 days before the end, as today.
- A wildcard (`*.example.com`) has to be uploaded, as today. Let's Encrypt gives one only to whoever can change the domain's DNS records.

`https="internal"` gets one root for the whole cluster in place of one for each machine. The same task issues and renews these. A cluster that comes from 1.2.5 adopts the root of its ingress machine with the lowest ID, so clients that trust it go on working.

## 4. The network without `wg`

[Step 2 of the accepted plan](../wireguard-netlink.md), unchanged: `net/wireguard.rs` replaces the 11 calls in `overlay.rs`. `net/netlink.rs`, new in 1.2.5, already has the socket and the message code. WireGuard itself stays in the Linux kernel. `wg` leaves the host check, `README.md` and `v3.md`.

## 5. Safe against future quantum computers

A quantum computer that breaks today's key exchange doesn't exist yet. But someone can record encrypted traffic now and open it when it does. The defence is a key exchange that such a computer can't break, used from now on: X25519MLKEM768, which combines the usual one with a new one.

| Connection | 1.2.5 | 1.2.6 |
|---|---|---|
| Visitors to the ingress | Protected, if their browser can (Caddy) | The same |
| Machine to machine: API, state, joining | **Not protected** | Required. A machine without it is refused |
| App traffic between machines (WireGuard) | **Not protected** | Protected |
| CLI to the cluster | **Not protected** | Protected |
| Python SDK to the cluster | **Not protected** | Protected when Python uses OpenSSL 3.5 or newer |
| The cluster to webhooks, a linked website, Let's Encrypt | **Not protected** | Protected when the other side can |
| Stored secrets | AES-256, which holds | The same |

**TLS** gets it from `aws-lc-rs`, for every connection at once. Machines require it from each other only when all of them run 1.2.6, so that the update isn't cut off.

**WireGuard's own key exchange isn't safe against this.** It accepts one more secret for each pair of machines (a "preshared key"), meant for exactly this case. The cluster creates one sealed secret, and only after every machine runs 1.2.6, so that it never crosses an unprotected connection. The controllers derive a key for each pair from it and give each machine only its own. A pair switches it on when both have theirs. WireGuard uses it from its next handshake on, about every two minutes, so open connections stay. `net/wireguard.rs` sets it like the other settings.

Not covered, and why:

- **Clients that can't do it** still get in, without this protection. Refusing them would lock out visitors with older browsers.
- **Signatures**, in certificates and in our releases. Recording them helps nobody: they can only be forged once such a computer exists. Let's Encrypt has quantum-safe certificates only on its test server so far. Our updates already accept several release keys, so a quantum-safe one can be added in time.
- **Membership messages** between machines are signed but not encrypted, as today. They hold addresses and states, no secrets.

---

## 6. Moving a running cluster

The owner does nothing. The rule of 1.2.4 holds: apps and deploys never stop.

1. **Machines move to 1.2.6 one by one and keep Caddy.** The new daemon drives it exactly as 1.2.5 does. A machine can go back at any point, and a cluster with a machine that is off stays like this for as long as it takes.
2. **When every machine runs 1.2.6** (the gate of `AllocateSurge`), each ingress machine hands its Let's Encrypt certificates and its internal root to the cluster. For each domain the one that lasts longest wins. Nothing is ordered again.
3. **Ingress machines switch one at a time.** The new ingress starts beside Caddy and is checked on a private port: every domain has a route and a certificate that opens. No request goes to an app for this. Then it takes over the ports.
4. **Caddy keeps the connections it has** and gets no new ones. It stops when none is left, when a route or certificate changes (its reload cuts WebSockets in 1.2.5 too), or after a day. Browsers on HTTP/3 then go on with HTTP/2. A day after the switch both containers, their images and `/var/lib/nca/caddy` are removed. Until then a failed check gives the ports back to Caddy, and the machine reports why. A machine that can't switch doesn't stop the others, nor the cluster's certificates.

For step 3 both programs hold port 80 and 443 for a moment. Linux allows that when both ask for it (`SO_REUSEPORT`), and Caddy does. Root opens the ports and tells Linux to give every new connection to ours. The experiment of 2026-12-24 lost none of 600,000 new connections this way, and no request on a kept connection or WebSocket.

A new cluster on 1.2.6 never downloads either image.

**Caddy leaves every machine in 1.2.6, but the code that drives it stays in the repository a little longer.** A cluster still on 1.2.5 needs it to move. It is deleted with the first release that no longer lists `1.2.5` in `updates_from`. It moves unchanged to `proxy/caddy.rs`, so that this is one deletion.

## 7. What is different afterwards

| Change | Who notices |
|---|---|
| No HTTP/3, and port 443/udp is closed | Nobody by an error: browsers use HTTP/2. Answers tell them to forget Caddy's old offer. Pages can load a little slower on poor mobile connections |
| Let's Encrypt is asked by the leader, not by each ingress machine | A cluster whose controllers can't reach the internet. Updates already need that |
| Answers no longer carry `Server: Caddy` and `Via` | Someone who reads them |
| No revocation proof (OCSP) attached to an uploaded certificate | Someone whose certificate demands it ("must-staple"). `nca cert add` warns. Let's Encrypt no longer offers it |
| Ports 2019, 2053 and 2054 on `127.0.0.1` are closed | Someone who used Caddy's admin port |
| Broken requests are refused with `400` (`505` for an unknown HTTP version) and no longer repaired and forwarded: a length together with `chunked`, bare line feeds, a folded header, a bad port in `Host`, a malformed chunk | A client that sends them. They are how attackers smuggle requests past a proxy |
| `CONNECT` gets `405`, a target over 64 KiB `414`, more than 1,000 headers `431` | Nobody known |
| Requests to a pod no longer carry `Via`, or an `Accept-Encoding: gzip` that the client never sent | An app that reads them |
| An answer without a `Content-Type` stays without one. Caddy guessed it | An app that never sets it: browsers guess by themselves |
| `103 Early Hints` from a pod isn't passed on. Trailers of an answer reach an HTTP/1.1 client only if it asks for them (`TE: trailers`). Trailers of a request are now passed on | An app that uses them |

### Found when the finished ingress was compared with Caddy

These were written down on 24 December, after 1,108 requests had been sent to both; the three lines about a short body, trailers like `:path` and an ignored upgrade came after VING-001 itself. VING-001 is still judged by the table above, as it stood before the ingress was built, and counts these apart.

| Change | Who notices |
|---|---|
| The head of a request may have 64 KiB and 1,000 headers. A larger one gets `431`, over HTTP/2 the connection may end instead. Caddy took 1 MiB, which let one visitor hold much memory. This replaces the `414` above | A client with very large cookies or tokens |
| The head of a pod's answer may have about 256 KiB, else the visitor gets `502` | Nobody known. Chrome takes no more either |
| `X_Forwarded_For`, `X_Forwarded_Proto` and `X_Forwarded_Host` from a client are dropped, as many servers read `_` like `-` | An app that reads them |
| Trailers named like these three, `Host`, `Content-Length` or `Transfer-Encoding` never reach a pod | Nobody |
| `Upgrade: h2c` and `HTTP2-Settings` aren't passed on: HTTP/2 inside would get past everything the ingress looks at | An app that switches to HTTP/2 without TLS |
| `Upgrade` is ignored in HTTP/1.0 and on a request with a body | Nobody known |
| Headers that belong to one connection are removed from a WebSocket's answer too | Nobody known |
| `http://user@host/` and a target like `host:80` get `400`, and so does a user name in HTTP/2's `:authority` | Nobody known |
| A first line that can't be read gets `400` at once on port 80, where Caddy said nothing. Over TLS an HTTP/0.9 line gets no answer | Nobody |
| Chunk extensions with spaces or over 4 KiB are accepted. A chunk line over 16 KiB and bad or huge trailers get `400`, not `502` | Nobody known |
| `100 Continue` comes once, from the ingress. None comes from the pod, over HTTP/2, to HTTP/1.0 or without a body | Nobody known |
| A `GET` isn't sent again after an answer that can't be read, or when it has a body. Caddy tried up to 3 times | Nobody |
| When a pod breaks off its answer, the visitor gets what came until then, and the connection ends. Caddy sent nothing | A client that reads the part |
| A pod's `101` that nobody asked for gives `502`. Caddy made it an empty `200` | Nobody |
| A client that closes its sending side before the answer gets none, and the pod may still run the request. Caddy sent an empty `200` and didn't ask the pod | A rare script |
| A body shorter than its `Content-Length` gets `400`; Caddy sent `200` or `502`. Over HTTP/2 such a request no longer reaches the pod | Nobody |
| An HTTP/2 request whose trailers hold a name like `:path` is served without that trailer. Caddy refused the request. The HTTP/2 library drops such names before the ingress sees them, so no pod gets one either | Nobody |
| When an upgrade is ignored, the pod reads `Sec-Websocket-Key` instead of `Sec-WebSocket-Key`. Names of headers don't depend on upper and lower case | Nobody known |
| An answer given before the whole request has come says `Connection: close` | Nobody |
| A stopped app that a request can wake says `app is stopped`. One with a fixed `scale` says `no ready upstream`, as before | Its visitors |
| A broken HTTP/2 request ends with a reset of its stream, without a text | Nobody |
| A connection that sends nothing is closed after 60 s | Nobody known |
| HTTP/2 without TLS announces other settings than Caddy | Nobody |

---

## Decisions

By the owner, on 2026-12-23:

1. **HTTP/2 is in 1.2.6, HTTP/3 is not.** The library for it, `h3`, calls itself "still very experimental". It can be added later without changing anything else.
2. **`aws-lc-rs` replaces `ring`**, and the cluster has to be protected against future quantum computers. That goes beyond the ingress, so section 5 was added.
3. **The real domain is `testing.nabedra.com`.**

### The test domain

VTLS-004 uses names below `testing.nabedra.com`. Everything else runs against Pebble, Let's Encrypt's own test server.

The DNS of `nabedra.com` is at Cloudflare, and the check uses it directly, by the owner's decision: no zone at AWS and nothing to pay for DNS.

**One step for the owner, before this check and not earlier:** a Cloudflare API token with the template "Edit zone DNS", for the zone `nabedra.com` only, as `CLOUDFLARE_API_TOKEN` in `nabedra-infra/.env`. None was found on 2026-12-23 in the `.env` files of this repository, `nabedra-web` and `nabedra-infra`, nor in the Windows and WSL environments.

Cloudflare can't limit a token to `testing`, so the script does:

- It refuses every name that doesn't end in `.testing.nabedra.com`, before it calls Cloudflare.
- It changes and deletes only records that it made itself, and removes them at the end.
- Its records are "DNS only". With Cloudflare's proxy on, visitors would get Cloudflare's certificate, and the check would prove nothing.
- The token is never printed or written to evidence.

**The limit is shared.** Let's Encrypt allows 50 new certificates a week for `nabedra.com` with everything below it, the real services included. So VTLS-004 orders at most 5 real certificates and does its repetitions on Let's Encrypt's staging server.

A normal certificate is renewed after about 60 days. To see a real renewal, the check asks for Let's Encrypt's short-lived kind (160 hours), which is renewed after 3 to 4 days. The one small AWS machine is stopped in between: it runs for about an hour on the first day and an hour on the last. Let's Encrypt has to reach a public address, so the laptop can't take its place.

---

## Work packages

Branch `release/1.2.6`, cut from `release/1.2.5` once that is finished. One PR each.

| WP | What | Needs | At the same time as |
|---|---|---|---|
| 0 | **Prove it first.** A throwaway ingress. Measures speed and memory beside Caddy 2.11.3, the takeover of the ports under load, the size of the binary with every new library, and where Caddy keeps its certificates | | 1, 2 |
| 1 | A stripped binary, `aws-lc-rs` in place of `ring`, `serde_json` 1.0.157 (security notice RUSTSEC-2026-0650) | | 0, 2 |
| 2 | `wg` replaced (section 4) | | 0, 1 |
| 3 | The ingress process: table, proxy, TLS from given certificates, handover, unit (section 1) | 0, 1 | 4, 7 |
| 4 | Certificates: client, task, state, status, events, CLI and SDK (sections 2 and 3) | 1 | 3, 7 |
| 5 | The daemon uses the ingress: load, wake, activity, reach, setup, join, uninstall. New clusters run without Caddy | 3, 4 | 7 |
| 6 | Moving a cluster from 1.2.5 (section 6) | 5 | 7 |
| 7 | Quantum-safe between machines (section 5) | 1, 2 | 3 to 6 |
| 8 | `v3.md`, `ARCHITECTURE.md` (its picture names Caddy), journeys, README | 6, 7 | |

**WP0 is a gate.** If our ingress is slower than Caddy or the takeover loses requests, work on sections 1 and 6 stops and the owner decides with the numbers. Sections 2, 4 and 5 are worth doing either way, but section 2 would then need a way to hand certificates to Caddy.

Rough size, as an estimate: 2,500 lines for the ingress, 1,200 for certificates, 500 for the move, 300 for `wg`, 300 for section 5. About 1,900 go later with the Caddy driver.

The binary has 1.2 MB left under the 40 MB of PERF-001, and WP1 and WP3 add to it. Stripping took 4.6 MB off the 1.2.5 binary (38.8 to 34.2), so it comes first. Crash reports then show addresses instead of function names, and the symbols are kept beside each release.

## How we know it works

New records, frozen before the work starts. More than a patch release usually has, because this is the part every user's visitor goes through.

| Record | Passes when | Negative control |
|---|---|---|
| VTLS-001 Out of the box | Three ingress machines, one deploy with a route, nothing else: valid HTTPS on all three within 30 s, with the same certificate, whichever machine each check visits. With port 80 closed, within 60 s | 1.2.5 on the same three machines |
| VTLS-002 Renewal | Certificates that last minutes are renewed at least three times. No handshake fails. The leader is killed during an order and one ingress machine is off for one renewal | A build that never renews |
| VTLS-003 Told what is wrong | Each cause of the table shows its message in the app's status and one event. After the cause is fixed, HTTPS works without a command. Never more than 5 failures an hour for a domain | 1.2.5, which says nothing |
| VTLS-004 The real one | A name below `testing.nabedra.com`, on AWS, gets its certificate from Let's Encrypt, and a renewal is seen | A domain that points elsewhere |
| VING-001 Same behavior | One set of requests, normal and hostile, over HTTP/1.1 and HTTP/2, through Caddy on 1.2.5 and through ours: equal except for section 7 | A build with one rule changed |
| VING-002 Nothing lost | Steady load on new and on open connections, over HTTP/1.1 and HTTP/2, while routes are added, apps roll out, certificates change, the daemon restarts and the ingress is updated: no failed request, no cut WebSocket. A crash refuses no new connection | 1.2.5 |
| VING-003 The move from 1.2.5 | A cluster with automatic, uploaded and internal certificates moves by itself under load. No request on a new connection fails, nothing is ordered from Let's Encrypt, both containers and images are gone. With one machine off it waits. A failed check goes back to Caddy | A build that skips the check |
| VING-004 Fast and small | Beside Caddy 2.11.3 on the same machine: at least its requests/s, at most its p99, less memory than Caddy and CoreDNS. 10,000 domains on one machine | A build with a 5 ms delay |
| VPQ-001 Nothing to open later | Recorded handshakes show X25519MLKEM768 between machines, from the CLI, and from a current browser's library. A machine that offers only the old exchange is refused. Every pair of machines has its own extra WireGuard secret. Switching it on, a machine that joins and one that leaves cut no open connection between pods | 1.2.5 |

VNET-004 is run in full, now with its sentence (2): machines without `wg`.

Run again because the code under them moved: VCERT-001 to 004, COR-079 to 084, FT-026 to 028, PERF-001, PERF-018, PERF-019, REC-019, SEC-001, SEC-014, VFAST-005, VZERO-001, VZERO-002, VUPD-001 to 005, VSET-001. REC-019 and SEC-001 name the proxy container and its ports. Their new reading is written down before the run, with both texts.

## Risks

| Risk | What we do |
|---|---|
| An ingress bug hits every user at once | WP0, VING-001 against real Caddy, one machine at a time with a check first, and Caddy kept for a day |
| We now own code that faces the internet | It runs without rights (section 1). HTTP and TLS parsing stay with `hyper` and `rustls`, which many others test. A vulnerability check of our libraries runs in CI |
| Let's Encrypt changes its rules | Renewal follows what Let's Encrypt says for each certificate. Its test server gets each change about a month early |
| A platform puts more than 50 new subdomains a week under one domain | Let's Encrypt's limit, today as well. The message says so, and an uploaded wildcard certificate avoids it |
