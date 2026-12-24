# VING-004: our ingress is at least as fast as Caddy and smaller

`aws.sh` on the timed machine. `run.sh` records, `judge.py` prints one line per sentence: `PASS`, `FAIL` or
`NOT OBSERVED` with the numbers, and ends 0 only when every line says `PASS`.

## Beside (1): restarts of the ingress

Not a sentence of the row. The daemon ends an ingress process that does not answer three questions in a
row if it used no CPU meanwhile, ten if it did, logs "the ingress does not answer; it is started again",
and systemd starts it again. Load alone must never do that. After each load phase, and 60 s after the last
(longer than the 45 s ten questions can take), `run.sh` counts that line in the journal of `nca` and takes
the number, `NRestarts` and pid of each `nca-ingress@N`, on each machine. A line can come one phase after
the hang began. `judge.py` prints both beside (1). A count above 0 is a finding: the ingress was restarted
during the measurement. The journals of `nca` and `nca-ingress*` of the whole run are brought back with the
results (`journal-*.log.gz`), for whoever explains a failure; they are not committed.

## Setup

| The row says | Here |
|---|---|
| The timed AWS machine, release builds | `m7i.2xlarge`, `timed: yes`. Both binaries are release builds from GitHub |
| Caddy 2.11.3 in the configuration of 1.2.5 | A one-machine cluster of the release build of 1.2.5 as released (`5deee38c`) in a systemd container (`nca setup`, `nca deploy`, `nca cert add`). Its daemon writes Caddy's config and CoreDNS's files; nothing is written by hand. Both are saved (`caddy-config.json`, `coredns-files.txt`) |
| Ours | The same in a second container beside it, from the build under test (a new cluster, so no Caddy: checked). Only one is loaded at a time. Pinned by a drop-in of `nca-ingress@.service` and `systemctl restart nca-ingress`, which starts the next process |
| One 1-replica app that answers 1 KiB | `nginx:stable-alpine`, 2 workers, `return 200` with 1,024 bytes, deployed with `nca deploy` |
| Client, ingress and pod have fixed separate CPUs | Whole physical cores: ingress 1 core (Caddy and CoreDNS, or `nca ingress`), pod 1, client 2. The daemons and Docker are on the client's cores. Caddy and CoreDNS are restarted after pinning, so that Go counts 2 CPUs. Recorded in `pinning.txt` |
| Caddy and ours take turns, 5 runs of 30 s each after a warm-up of 10 s | For each of 5 runs and each test: one system, then the other; who goes first changes with each run |

Before each measurement the run waits until the system has at most 2,000 connections in `TIME_WAIT`: a proxy that
opened many connections to its pod would otherwise take the failure into the next test.

Both sides serve the same uploaded ECDSA P-256 certificate on `tls.ving.test`, so a handshake costs both the same.

## The sentences

| Sentence | How it is observed | What counts as true |
|---|---|---|
| (1) highest requests a second with 64 connections, HTTP/1.1 clear, over TLS, HTTP/2 | `wrk -c64` (h1, h1 over TLS), `h2load -c64 -m1` and `-m10` (HTTP/2) | For each of the four: median of ours >= median of Caddy. The row does not say how many streams a connection carries, so both are judged |
| (2) p99 at 2,000 a second | `load.go rate`: 64 kept connections, one request every 0.5 ms in turn over them, so they never send in step. A request that waited for the one before it counts from when it was due; a timer that woke late does not count | Every run held 2,000 a second. Median p99 of ours <= Caddy's, or <= Caddy's + 0.2 ms when both are under 2 ms. For each of the three protocols |
| (3) no request fails | Every error, timeout and status other than 200 of (1), (2) and (4) | 0 for ours. Caddy's is reported |
| (4) new TLS connections a second, without resumption | `load.go shake`: 64 at a time, a full handshake, one request, close. A resumed one counts as failed | Median of ours >= Caddy's |
| (5) highest resident memory over (1) to (4) | `VmHWM` of each ingress process, read after the last run | Ours (all `nca ingress` processes) < Caddy + CoreDNS |
| (6) 10,000 domains, each with its own certificate and route. Ours only; the Caddy machine is stopped | One app with 10,000 routes `https="internal"` and the 2 others. `load.go sweep` visits each once | All 10,000 answer, each with a certificate of its own name only and its own serial number |
| (6) one more is served within 1 s | The deploy with one route more. `load.go until` tries it with a new connection every 10 ms | 200 within 1,000 ms from when `nca deploy` was started. The time from when it returned is reported too |
| (6) 2,000 a second spread over all domains | `load.go spread`, 30 s, over 10,001 domains, every fourth request on a new connection (READINGS), evenly spaced | 0 failed, p99 < 5 ms |
| (6) memory | `VmHWM` after it | < 400 MB (400,000,000 bytes) |
| Report every value | Medians and every run are printed; `results.jsonl`, `raw.txt` | |

## When a number says nothing

- Caddy of 1.2.5 fails requests with 10 streams on each of 64 HTTP/2 connections (seen on the first run). Its HTTP/2 value
  is then the one with 1 stream; the line with 10 compares with a broken number and proves little. Failures anywhere else
  make `reference` fail.
- `reference`: in every test of the highest rate Caddy's CPUs are at least 90 % busy and the pod's and client's under 90 %, and the pod alone
  serves more than 1.5 times Caddy's highest rate. Otherwise Caddy's value is not Caddy's.
- (1), (4): ours under Caddy while our CPUs are not busy is `NOT OBSERVED`, not `FAIL`.
- (2), (6): a generator whose timers woke more than 5 ms late (p99) says nothing.

## Negative control

"A build that waits 5 ms in each request fails (2)": `control.patch`, one line at the start of the ingress's handler
of a request. It takes turns with Caddy in one run of each protocol, and all three lines of (2) must say `FAIL`.

## Caddy's values on 1.2.5 (2026-12-24, commit 20ae874b, `m7i.2xlarge`, `reference-1.2.5/`)

Medians of 5 runs. The counted run takes them again, in turns with ours; these say what to expect.

| Test | Caddy |
|---|---|
| HTTP/1.1 clear, TLS; HTTP/2 with 1 stream (requests a second) | 19,524; 18,937; 12,811 |
| HTTP/2 with 10 streams | 756, with about 27,000 failures a run: `cannot assign requested address` to the pod (its ports run out) |
| p99 at 2,000 a second: clear, TLS, HTTP/2 | 1.10, 1.12, 1.17 ms. So ours has about 1.3 ms |
| New TLS connections a second | 3,205. The client's CPUs were 44 % busy: with a faster ingress the client can be the limit, and our number is then a lower bound |
| Highest memory, Caddy + CoreDNS | 138,164 + 53,868 KiB |
| 10,000 domains | All served with own certificates, 77 s after the deploy. One more: the deploy ends after 44 s with `unknown_outcome: proposal timed out`, served 77 s after it began. At 2,000 a second p99 48 s, 28 failed. Caddy's memory 13.9 GB |
| A trial with 5 ms on the pod's link, to show that the judge can fail | p99 6.0, 5.9, 6.6 ms: all three lines of (2) said `FAIL` |
