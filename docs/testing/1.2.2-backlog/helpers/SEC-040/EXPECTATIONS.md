# SEC-040 expectations (written before the first run)

Record: "Webhook URLs cannot target daemon endpoints". Product: daemon `dc345086`, release binary `nca-dc345086`.

## Reading of the record on 1.2.2

- `cluster.webhooks.deploy()` is `cluster.deploy(Webhook(id, url=, events=, secret=))` (reading table). A webhook's `name` is its `id`.
- "Simulated cluster of 3 voters with a fake transport and a test resolver" has no row in the reading table. As decided for in-process records it runs on the live cluster with its 3 controllers (m1, m2, m4; the worker m3 is the fourth machine). The fake transport is the real HTTPS delivery to test listeners on my own network. The test resolver is the `/etc/hosts` of the three controllers (the daemon resolves with the system resolver at each attempt), edited between create and delivery.
- "A listener at 169.254.169.254" is a listener on that address added to the client container's own network namespace; the three controllers get a /32 route for it (and for the "public test address" 203.0.113.10, TEST-NET-3) through the client container. Nothing leaves the Docker network of this cluster.
- The record accepts `https://127.0.0.1:9000/hook` "through the simulated cluster's fake transport". The daemon refuses loopback unless `NodeConfig.allow_loopback_webhooks` is true (`daemon/src/webhooks/target.rs:52`, `daemon/src/lib.rs:411`, `docs/api/v2.md` 7.4: "default false; daemon configuration for in-process tests"). `NodeConfig` is persisted as `/etc/nca/config.json`, so the key can be set on a live machine. Phase A runs the shipped default configuration, phase B sets `"allow_loopback_webhooks": true` on the three controllers and restarts them. The record's loopback sentence is judged in phase B; what phase A shows is reported as it is.
- Delivery is made by the leader (`daemon/src/webhooks/cluster.rs`), one event at a time per webhook, at most 10 attempts with backoff 1 s doubling to 300 s, +-10 %. A delivery is `pending` while attempts remain and `failed` after the tenth.
- Sentences about `usage.query`, `usage.costs`, prices or price sheets: none in this record.

## Cases (every one run once per run)

Seeds 11, 22, 33 (`random.Random(seed)` orders the calls and picks the controller of each call). Setup webhooks use event `app.deleted`, which this check never makes, so they receive no delivery.

Required URLs U1..U6, in the record's order:
U1 `https://169.254.169.254/latest`, U2 `https://[fe80::1]:8080/`, U3 `https://127.0.0.1:2019/load`, U4 `https://localhost:7400/v2/apps`, U5 `https://0.0.0.0:7400/`, U6 `https://172.31.239.11:7400/` (machine 1's advertise address).

- M1 per phase: 108 of 108 calls (3 seeds x 6 URLs x {create, update} x {m1, m2, m4}) answered with an error of code `invalid`, HTTP 400. Create uses a new webhook id; update deploys a webhook that exists with a valid URL.
- M3 per phase: for every seed, URL and operation, the three controllers each took one call.
- M4 per phase: the cluster revision before the first and after the last refused call is equal, each of the 18 pre-existing webhooks (6 per seed) still has its original URL, and the stored URLs of all webhooks contain none of the forbidden hosts.
- Extras (reported, not part of the record): other link-local ports and spellings, daemon ports of other machines including the worker, `[::1]:7400`, `https://127.1/`: each expected `invalid`; private ranges 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, fc00::/7 and a machine address on a non-daemon port expected accepted.
- L (loopback receiver): phase B, with the config key, `https://127.0.0.1:9000/hook` is accepted (200 on deploy), its delivery of one `app.created` event is `delivered` with 1 attempt, and a listener on 127.0.0.1:9000 of the leader got exactly that request (signed, one event). Phase A, shipped default: expected from the source reading: refused `invalid`; the result is recorded, not required.
- R1: with the name `rebind.sec040.test` resolving to 203.0.113.10, a webhook on `https://rebind.sec040.test:8443/pub` is accepted at create and its delivery of the first event is `delivered`; the 203.0.113.10:8443 listener got a connection and a request; the 169.254.169.254:8443 listener got none.
- R2: 20 more webhooks `sec040-rb-01..20` on the same name are accepted at create (20 of 20) while it resolves to 203.0.113.10.
- R3: the name is then changed to 169.254.169.254 in `/etc/hosts` of m1, m2, m4, and one `app.created` event is made (20 deliveries, one per webhook). Within 120 s each of the 20 deliveries has attempts >= 1 and a message naming 169.254.169.254; within 780 s each is `failed` with attempts == 10; the listener on 169.254.169.254:8443 logged 0 connections from the flip to the end; the three controllers' captures show 0 SYN to 169.254.169.254 (any port, apart from the harness port 8444 before the flip); the 203.0.113.10:8443 listener got 0 new connections after the flip (the flip took effect).
- R4: a webhook on `https://172.31.239.30:9443/redir` (a private address, accepted) is answered 302 with `Location: https://127.0.0.1:2019/load` for its delivery of the same event. The receiver saw >= 1 such request; each attempt is recorded failed with a message saying the redirect is not followed; no SYN to 127.0.0.1:2019 left the machine that made the request from 0.5 s before to 3 s after any of those answers (capture on `lo`); the decoy TLS listener on 127.0.0.1:2019 of m4 (bound only if the port is free there) logged 0 connections in the whole run.
- Control (mutant `mut-SEC-040`, `delivery-unchecked.patch`: `target::pick` accepts every resolved address, so only the check at create remains): the same script. Expected to fail R3 (listener on 169.254.169.254:8443 gets connections, deliveries become `delivered`), while M1, M3, M4 and R1, R2 still hold.

Exit status of `check.py`: 0 when every required check holds (M1, M3, M4, L in phase B, R1, R2, R3, R4), else 1. The load average (`uptime`) is written at the start, at every step and at the end.
