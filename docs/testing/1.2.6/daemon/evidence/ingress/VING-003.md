# VING-003 — PASS, 2026-12-24

A running cluster moved from Caddy to the new ingress automatically with zero failed requests and zero
new certificate orders. The build that skipped the check failed (6). This was the second of two attempts.

The timed AWS machine was an `m7i.2xlarge` with 8 CPUs and 30 GB on Ubuntu 26.04, kernel `7.0.0-1021-aws`.
Each cluster had three machines in containers, with two ingress machines. Each domain and ingress
machine received 100 requests a second on new connections and 10 a second on kept connections for
each of HTTP/1.1 and HTTP/2. The check used signed test releases. The hashes identify the AWS binaries
before the fixture replaced their trust key with its own.

| Build | Commit | SHA-256 |
| --- | --- | --- |
| Starting 1.2.5 | `5deee38c9` | `963fdb31d44f769350f47ca3b09485e07d525cefb509152490ffa4e54580485a` |
| 1.2.6 | `fab6016a3` checked at `b9a40f88b` | `50cff36af79ee6f58f28d90930aab91cb345e8b7eb5393af482220b010a68f68` |
| 1.2.6 with [the switch check skipped](../../helpers/VING-003/skip-check.patch) | `b9a40f88b` plus patch | `a36e3f1c067186d071b7474b1f05f5cd2c33f758906b0be3f57c28278a2ae7e0` |

| Sentence | Attempt 2 |
| --- | --- |
| (1) | With the third machine off, both ingress machines ran 1.2.6 and still answered through Caddy after 300 s. |
| (2) | The last Caddy answers on new connections were in seconds −1 and 0 relative to the third machine reporting 1.2.6. Both ingress machines then answered through the new ingress. |
| (3) | Zero failures in 675,840 requests. All 24 kept connections that ended did so between requests. |
| (4) | Both Caddy containers reached Pebble before the migration. Pebble logged zero orders during the update. Both new ingress machines presented the longest-lived existing serial for each automatic domain (`5b337ad9…` and `38825872…`) and a certificate trusted under the root of `m1`, which had the lowest ID. The uploaded certificate kept its serial. The fresh route produced one order 1.015 s after its control began. |
| (5) | Both Caddy and CoreDNS containers and images and the Caddy directory were present on each ingress machine before the move and absent on all three machines after cleanup. |
| (6) | In the second cluster, `m2` stayed with Caddy and reported that it could not read the key for `b.nca.test`. `m1` switched and gave 92,091 answers through the new ingress. Zero failures in 273,840 requests. |
| Negative control | The patched build switched both ingress machines despite the bad key. It failed (6), with 367 failures in 273,840 requests. |

The 600 s baseline served 575,040 requests without failures. The restart and kill controls recorded
104 and 216 failed requests respectively, all on the deliberately disturbed machine. The run lasted
2,680 s and passed all 11 judge lines. [Judge output](assets/VING-003/attempt-2-result.txt),
[phase marks](assets/VING-003/product-marks.jsonl), [order timestamps](assets/VING-003/order-times.json).

## Attempts

1. Ten judge lines passed. The log showed zero orders during the move and a fresh order 1.726 s after it.
   The original probe could not show that either Caddy could reach Pebble, so (4) was unobserved.
   [Attempt 1 result](assets/VING-003/attempt-1-result.txt).
2. The fixture preflight showed that both Caddy containers reached Pebble before and after the
   restart and kill. Only the isolated container failed. Both reached Pebble again after access was
   restored. A fresh route produced an order after 0.658 s. The subsequent counted run passed.
   [Fixture preflight](assets/VING-003/fixture-preflight.txt).

Run the same check using the AWS harness.

```sh
scripts/aws/check run VING-003 --ref b9a40f88b79cf5f3638938bb7f3b8baacdbf3df1
```
