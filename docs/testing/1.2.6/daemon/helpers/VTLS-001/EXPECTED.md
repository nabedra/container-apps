# VTLS-001: what is observed and what counts

The row and [READINGS](../../../READINGS.md) are frozen. `run.sh` builds the cluster, `check.py` prints one line per sentence, `aws.sh` runs it on the timed machine. Exit 0 only if every sentence is PASS on the product and 1.2.5 fails (1) or (2).

## Set-up

| The row | Here |
| --- | --- |
| 3 machines, all ingress | Three machine containers (1.2.5 fixture, `shared/cluster.sh`), `nca setup` on m1, `nca join --ingress` on m2 and m3, all controllers |
| Pebble, validation on, nonce errors at the default rate | [shared/acme](../shared/acme/README.md): one profile, 90 days, `PEBBLE_WFE_NONCEREJECT` not set (5%), authz reuse not set (50%, no effect on a name's first order). No random validation sleep. Every request passes the fixture's door, which changes nothing here |
| A DNS server whose answers the check sets | The fixture's, which is each machine's resolver and Pebble's. Zone `nca.test` |
| No certificate, account or ACME state at the start | New machines and a new Pebble. Line (0) |
| Nothing but the deploy is asked | After `setup` and `join` the check only deploys (SDK) and sets DNS |

The product is told where the test authority is: `acme_directory` and `extra_acme_roots` in `/etc/nca/config.json`, before `setup` and `join`. That stands for the default, Let's Encrypt, which a test can't use; it is not something a user sets.

**The control.** 1.2.5 has no setting for the authority, and its Caddy config is left exactly as NCA writes it. Caddy goes to `acme-v02.api.letsencrypt.org` as on the internet. The machines' resolver answers that name with the fixture's door, which holds a certificate for it, and the fixture's root is appended to the trust store inside the Caddy container, which is restarted before the first deploy. Let's Encrypt's staging server, which Caddy turns to after a failure, is another authority and does not exist here. Nothing else differs.

## The sentences

| Line | The row | Observed | True when |
| --- | --- | --- | --- |
| (0) | No state at the start | The authority's log before the first deploy | 0 accounts, 0 orders |
| (1) | Within 30 s of the deploy's answer a client that trusts only Pebble's root gets `200` over HTTPS for each of 4 domains from each of 3 machines, same serial on the three | `d1`, `d2`, `d3` point at m1, m2, m3, `all` at all three. 12 probes, one per domain and machine, each with SNI of the domain, to the machine's own address, every 0.5 s from before the deploy. Trust: Pebble's `/roots/0` alone. Time from the SDK's `deploy` returning to the first `200`. Serial from the same handshake | All 12 at most 30 s, and one serial per domain. A probe goes on to 75 s to say how late |
| (2) | Pebble's log shows 1 account and exactly 1 finalized order for each domain | Accounts: Pebble's `There are now N accounts in memory`. Finalized: Pebble's `Issued certificate ... for order`, matched to the order's domain. Read at the end of the whole check, so it covers 45 s after (1), the port test and the late record. An order that ended because its check failed isn't finalized (reading) | 1 account; exactly 1 for each of the 4 domains, and never more than 1 for `five` and `late` (whether they got one at all is (3) and (5)). The counts 45 s after (1) are printed too |
| (3) | With port 80 of all three machines closed to Pebble, a fifth domain gets the same within 60 s, and Pebble's log shows that TLS-ALPN-01 validated it | On each machine `iptables -t raw -I PREROUTING -s <Pebble> --dport 80 -j DROP` (a firewall that drops; Pebble gives up after 15 s). `five` points at all three and is added to the app's routes | 3 probes `200` at most 60 s after the deploy's answer, one serial; a `tls-alpn-01` check of `five` VALID and no `http-01` one. The dropped packets are printed: 0 means the product never tried port 80, which the row allows |
| (4) | A request to `http://` of each domain is redirected with `308` | `GET /` on port 80 of each machine with `Host` of each of the 5 domains, after port 80 is open again | 15 answers `308` with `Location: https://<domain>/` |
| (5) | A route added for a domain with no DNS record gets HTTPS within 60 s of the record's creation, without a command | `late` is added to the routes while the DNS server says NXDOMAIN, and stays so for 90 s (the product looks every 30 s). Then `A` for all three | Not served before; 3 probes `200` at most 60 s after the record, one serial. The check runs no command |
| Control | 1.2.5 fails (1) or (2) | The same check | `aws.sh` requires (1) or (2) `FAIL`. `NOT OBSERVED` is not a failure |

Every wait and event carries a time of day (UTC).

## What this can't see

- One authority visit per try in real life can come from several places; Pebble visits three times from one address.
- Which machine Pebble visits: Pebble takes the first address of an answer. `d1` to `d3` make each machine the visited one once, so a product that answers on one machine only fails.
- (5) with a TTL of 1 s: a resolver that remembers "does not exist" for minutes is not tried (`acme_negative_ttl` would, but the row does not ask).

## Running it

```bash
scripts/aws/check run VTLS-001          # from a pushed branch that holds the product and this directory
```

The control is the release build of 1.2.5 at `5deee38c`, the final head of `release/1.2.5`.

## The smoke run

A pushed commit with `mode=smoke` in `aws.sh` runs one small pass instead: one domain, a second one with port 80 closed, and on the control one domain. It prints `FOUND` or `MISSING` for each observation and judges none of the sentences. It is no attempt.
