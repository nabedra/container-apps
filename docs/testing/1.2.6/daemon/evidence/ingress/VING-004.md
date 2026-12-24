# VING-004: PASS (2026-12-24)

Our ingress served more requests than Caddy 2.11.3 as 1.2.5 configures it, with a lower p99, in less memory, and
served 10,000 domains. **Its median latency at 2,000 requests a second is higher than Caddy's** ([below](#slower-than-caddy)).

| | |
| --- | --- |
| Product | `fab6016a3` (`daemon/`, `sdk/python/src` and `.cargo/` equal to it); program of 36,961,552 bytes |
| Check | `b61fcb6bb`, [helpers/VING-004](../../helpers/VING-004/EXPECTED.md) |
| Machine | AWS `m7i.2xlarge`, Linux 7.0.0-1021-aws. Ingress on CPUs 0,4, pod on 1,5, client on 2,3,6,7 |
| Caddy side | release build of 1.2.5 (`5deee38c`) driving Caddy 2.11.3 and CoreDNS 1.13.1; same certificate |
| Negative control | the product with 5 ms of waiting in each request, same run |
| Attempts | 1 of 2 |

## Sentences

Medians of 5 runs of 30 s after 10 s of warm-up; Caddy and ours in turns. Every run: [verdict](assets/VING-004/verdict.txt),
[raw lines](assets/VING-004/results.jsonl), [who ran on which CPUs](assets/VING-004/pinning.txt).

| Sentence | Ours | Caddy | Verdict |
| --- | --- | --- | --- |
| (1) requests a second, HTTP/1.1 | 72,027 | 20,047 | PASS |
| (1) HTTP/1.1 over TLS | 67,418 | 19,336 | PASS |
| (1) HTTP/2 over TLS, 1 stream a connection | 55,000 | 12,607 | PASS |
| (1) HTTP/2 over TLS, 10 streams a connection | 61,147 | 732, failing | PASS |
| (2) p99 at 2,000 a second: clear, TLS, HTTP/2 (ms) | 0.871, 0.887, 0.916 | 1.023, 1.042, 1.153 | PASS |
| (3) failed requests in 40 measurements each | 0 | 112,502 | PASS |
| (4) new TLS connections a second | 6,425 | 3,185 | PASS |
| (5) highest memory, KiB | 69,292 | 190,080 (Caddy 136,324, CoreDNS 53,756) | PASS |
| (6) 10,000 domains, each with its own certificate and route | 10,000 served | | PASS |
| (6) one more domain served, limit 1 s | 751 ms after the deploy began, 406 ms after it returned | | PASS |
| (6) 2,000 a second over all domains | 0 of 60,000 failed, p99 1.279 ms (limit 5) | | PASS |
| (6) memory, limit 400 MB | 145 MB | | PASS |

(6) is one deploy of 10,000 routes, one more deploy and one load of 30 s. Every fourth request opens a new
connection (`READINGS.md`). Caddy got no (6) in this run.

All of Caddy's failures are with 10 streams a connection ([its own words](assets/VING-004/caddy-errors.txt):
upstream lookups cancelled, no port left towards the pod). So the 1-stream line is the fair HTTP/2 comparison.
In the other tests at full load Caddy's CPUs were 99 to 100 % busy and the pod alone serves 177,625 a second.

## Slower than Caddy

Only the median latency at 2,000 requests a second, in all three protocols. The row judges p99, not this.

| p50 at 2,000 a second (ms) | Ours | Caddy | Difference |
| --- | --- | --- | --- |
| HTTP/1.1 | 0.577 | 0.434 | +0.143 |
| HTTP/1.1 over TLS | 0.596 | 0.442 | +0.154 |
| HTTP/2 over TLS | 0.611 | 0.389 | +0.222 |

The p999 at the same rate is lower for us (0.99 to 1.03 ms against 3.18 to 4.62), and at full load every latency
the load tools give is lower.

In (4) our figure is a floor: the load generator's CPUs were 99 % busy and ours 77 %, with one run at 5,035 and
four between 6,419 and 6,431. Ours negotiated TLS with AES-256-GCM, Caddy with AES-128-GCM, both with
X25519MLKEM768.

## Negative control

With 5 ms in each request, (2) fails in all three: p99 7.320, 7.353 and 7.398 ms against Caddy's 0.985, 0.993
and 1.011 ([lines](assets/VING-004/control.txt), [raw](assets/VING-004/control-results.jsonl)).

## Beside (1): the ingress was never restarted

"the ingress does not answer" came 0 times, `NRestarts` stayed 0 and one process (number 2) served from the start
to the end, over 86 looks. The journals of the run were read and not committed: ours has no warning or error.

## Run again

With `scripts/aws` from `origin/main`: `scripts/aws/check run VING-004 --ref check/VING-004`. 71 minutes on the
machine, after two builds.
