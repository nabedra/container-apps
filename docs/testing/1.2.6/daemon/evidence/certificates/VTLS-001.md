# VTLS-001: PASS (2026-12-24)

A route is all it takes to get HTTPS.

- **Product:** commit `22de10b6`, whose daemon and SDK are those of `71880554a` (`nca` 1.2.6).
- **Control:** the release build of 1.2.5 at `5deee38c`.
- **Machine:** one AWS `m7i.2xlarge` (8 CPUs, 30 GB). The cluster is 3 containers with systemd, all controllers and ingress. Pebble and the DNS server run beside them ([fixture](../../helpers/shared/acme/README.md)).
- **Attempts:** 1 of 2.

## Sentences

| Sentence | Result | Observed |
| --- | --- | --- |
| No certificate, account or ACME state at the start | PASS | 0 accounts, 0 orders |
| (1) 4 domains, each of 3 machines: `200` within 30 s of the deploy's answer, one serial per domain | PASS | All 12 in 4.0 to 6.3 s, 1 serial per domain |
| (2) 1 account, exactly 1 finalized order for each domain | PASS | 1 account; 1 finalized order for each of the 4, and for the two domains added later |
| (3) Port 80 closed to Pebble: a fifth domain within 60 s, validated by TLS-ALPN-01 | PASS | 23.6 s on all 3, 1 serial. `http-01` failed, `tls-alpn-01` passed; 27 packets to port 80 dropped |
| (4) `http://` answers `308` | PASS | 15 of 15 (5 domains, 3 machines) go to `https://<domain>/` |
| (5) A route without a DNS record gets HTTPS within 60 s of the record, without a command | PASS | No order in the 90 s without a record; then 5.5 s on all 3, 1 serial |

The fifth domain has 2 orders: the first ended when its check on port 80 failed, so it was not finalized ([reading](../../../READINGS.md)).

## Negative control

The same check on 1.2.5, with Caddy sent to the same Pebble ([how](../../helpers/VTLS-001/EXPECTED.md)). The row asks that it fails (1) or (2). It fails both.

| Sentence | 1.2.5 |
| --- | --- |
| (1) | FAIL: each domain is served by 1 of 3 machines (7.6 to 8.6 s); the other two never |
| (2) | FAIL: 3 accounts, one for each machine |
| (3) | FAIL: 1 of 3 machines (22.6 s) |
| (4) | PASS: 15 of 15 |
| (5) | FAIL: 0 of 3 within 60 s |

## Limits of this check

- The product is pointed at Pebble with `acme_directory` and `extra_acme_roots`. A user sets neither.
- The DNS server has a private address, so the product asked the machine's resolver. Asking a domain's own public name servers was not tried.
- Pebble's random pause before a visit was off. Its nonce errors were at the default 5%.
- For a name with all three addresses Pebble visits the first machine. The three one-address domains cover the others.

## Run it again

```bash
scripts/aws/check run VTLS-001 --ref <branch with the product and the check>
```

About 13 minutes, and about 12 more if the binary has to be built. What counts is in [EXPECTED.md](../../helpers/VTLS-001/EXPECTED.md).

## Raw files

[product.log](assets/VTLS-001/product.log), [control.log](assets/VTLS-001/control.log), [the authority's requests](assets/VTLS-001/product-events.jsonl), Pebble's own lines for [1.2.6](assets/VTLS-001/product-pebble.log) and [1.2.5](assets/VTLS-001/control-pebble.log), [the run's result](assets/VTLS-001/done.json).
